"""Linter for imitation-learning demonstration data (offline, numpy only; h5py only for .h5 files).

Reads demos recorded in this repo and flags episodes that would hurt a behaviour-cloning or ACT run:

    NAN               non-finite value in time, state or action
    SHORT             fewer than MIN_SAMPLES samples or shorter than MIN_SECONDS
    TIME_ORDER        timestamps repeat or go backwards
    TIME_GAP          a sample interval above GAP_FACTOR times the median interval
    IDLE              arm speed under IDLE_SPEED for more than IDLE_FRAC of the episode,
                      or IDLE_EDGE_S seconds of standing still at the start or the end
    JERK_SPIKE        a jerk sample above JERK_RATIO times the 90th percentile and above JERK_FLOOR
    FAILED            the object did not end up moved (MTC .npz), or the episode never reached `done`
                      (transition .npz); episodes saved only after a success will not trip this
    ACTION_MISMATCH   action does not match the next state, under either reading (absolute or delta)

Formats (auto-detected by suffix and keys):
    MTC .npz        t, joints, q, obj      (testing/benchmark_mtc.py --demo-dir; no action stored)
    transition .npz obs, act, done         (ur_rl_training/scripts/expert_demos.py; no clock stored)
    .h5             joint_positions, actions, timestamps   (ur_data_collector episodes)

Thresholds are module constants below and CLI options. Checks that need a missing field are skipped,
not passed, and the report says which were skipped.

Usage:
    python3 testing/demo_lint.py ~/ur3_rl_demos/mtc            # a directory or files
    python3 testing/demo_lint.py ~/ur3_rl_demos/expert.npz --json report.json
Exit status: 0 no hard flags, 1 any hard flag (all but the advisory IDLE and JERK_SPIKE) or any file unreadable, 2 nothing readable.

Limits: JERK_* and IDLE thresholds are uncalibrated guesses (see overnight/ur3.md); FAILED uses 2-D object travel only
(a dragged object passes) and, for transition files, `done` also ends on timeout or collision; ACTION_SCALE 0.1 is
assumed from expert_demos.py; derived speed is max-joint, so noisy real data will rarely look idle.
"""
import argparse
import glob
import json
import os
import sys
from dataclasses import dataclass, field

import numpy as np

MIN_SAMPLES = 20
MIN_SECONDS = 2.0
GAP_FACTOR = 3.0
IDLE_SPEED = 0.002        # rad/s
IDLE_FRAC = 0.5
IDLE_EDGE_S = 2.0
JERK_GRID_DT = 0.05       # s; jerk is taken on a resampled grid so sensor noise does not dominate
JERK_RATIO = 20.0
JERK_FLOOR = 5.0          # rad/s^3
MISMATCH_TOL = 0.05       # rad, median |action - next state| (absolute) or |action - delta|
MOVED_MIN = 0.05          # m, object travel that counts as a pick and place
ARM_DOF = 6
ACTION_SCALE = 0.1        # expert_demos.py actions are joint deltas in units of the env's 0.1 rad scale


# Thresholds that could not be justified from known-good data are advisory: reported, but they do not change the exit
# status. IDLE and JERK_SPIKE: no independently known-good real demo exists to calibrate on (the 20 MTC demos are
# the only real set; using them to set the limit would just make them pass).
ADVISORY = {"IDLE", "JERK_SPIKE"}


def hard(flags):
    return [f for f in flags if f[0] not in ADVISORY]


@dataclass
class Episode:
    name: str
    state: np.ndarray                      # (N, D) joint positions, arm joints first
    t: np.ndarray = None                   # (N,) seconds, None if not recorded
    action: np.ndarray = None              # (N, A) or None
    speed: np.ndarray = None               # (N, >=6) joint velocity if recorded, else derived from t
    obj: np.ndarray = None                 # (M, 4) time, x, y, z
    done: bool = None                      # transition files: episode ended with done
    meta: dict = field(default_factory=dict)


def _split(arr_done, n):
    ends = list(np.nonzero(arr_done > 0.5)[0])
    endset = set(ends)
    starts = [0] + [e + 1 for e in ends]
    stops = ends + [n - 1]
    return [(s, e + 1, e in endset) for s, e in zip(starts, stops) if e + 1 > s]


def _npz(path):
    """Open without pickle: a corrupt or hostile file must not run code. These files hold only numeric/string arrays."""
    try:
        return np.load(path, allow_pickle=False)
    except ValueError as e:
        if "pickle" in str(e):                   # numpy's wording for "this is not an .npz file"
            raise ValueError("not a numpy .npz recording (or it needs pickle, which is not allowed)") from e
        raise


def load_mtc_npz(path):
    d = _npz(path)
    names = list(d["joints"])
    arm = [i for i, n in enumerate(names) if n.endswith("_joint") and "finger" not in n and "knuckle" not in n]
    return [Episode(os.path.basename(path), np.asarray(d["q"], float)[:, arm], t=np.asarray(d["t"], float),
                    obj=np.asarray(d["obj"], float) if "obj" in d.files else None)]


def load_transition_npz(path):
    d = _npz(path)
    obs, act, done = d["obs"], d["act"], d["done"]
    out = []
    for k, (a, b, ended) in enumerate(_split(done, len(obs))):
        out.append(Episode(f"{os.path.basename(path)}#{k}", obs[a:b, :ARM_DOF].astype(float),
                           action=act[a:b, :ARM_DOF].astype(float) * ACTION_SCALE, speed=obs[a:b, ARM_DOF:2 * ARM_DOF].astype(float),
                           done=ended, meta={"clock": False}))
    return out


def load_h5(path):
    import h5py
    with h5py.File(path, "r") as f:
        q = f["joint_positions"][:].astype(float)
        a = f["actions"][:].astype(float) if "actions" in f else None
        t = f["timestamps"][:].astype(float) if "timestamps" in f else None
    return [Episode(os.path.basename(path), q, t=t, action=a)]


def load(path):
    if path.endswith(".h5") or path.endswith(".hdf5"):
        return load_h5(path)
    with _npz(path) as z:
        keys = set(z.files)
    if {"obs", "act", "done"} <= keys:
        return load_transition_npz(path)
    if {"t", "q"} <= keys:
        return load_mtc_npz(path)
    raise ValueError(f"unrecognised keys {sorted(keys)}")


def _joint_speed(ep):
    if ep.speed is not None:
        return np.abs(ep.speed).max(axis=1)
    if ep.t is None or len(ep.t) < 2:
        return None
    dt = np.diff(ep.t)
    ok = dt > 0
    v = np.zeros(len(dt))
    v[ok] = np.abs(np.diff(ep.state[:, :ARM_DOF], axis=0)).max(axis=1)[ok] / dt[ok]
    return v


def lint(ep, **kw):
    """Return (flags, stats, skipped) for one episode. Each flag is (code, detail)."""
    c = dict(min_samples=MIN_SAMPLES, min_seconds=MIN_SECONDS, gap_factor=GAP_FACTOR, idle_speed=IDLE_SPEED,
             idle_frac=IDLE_FRAC, idle_edge_s=IDLE_EDGE_S, jerk_ratio=JERK_RATIO, jerk_floor=JERK_FLOOR,
             mismatch_tol=MISMATCH_TOL, moved_min=MOVED_MIN)
    c.update(kw)
    flags, stats, skipped = [], {"samples": len(ep.state)}, []

    bad = ~np.isfinite(ep.state).all()
    bad |= ep.t is not None and not np.isfinite(ep.t).all()
    bad |= ep.action is not None and not np.isfinite(ep.action).all()
    bad |= ep.obj is not None and not np.isfinite(ep.obj).all()
    bad |= ep.speed is not None and not np.isfinite(ep.speed).all()
    if bad:
        flags.append(("NAN", "non-finite value"))
        return flags, stats, skipped          # the rest is meaningless with NaNs

    n = len(ep.state)
    dur = float(ep.t[-1] - ep.t[0]) if ep.t is not None and n > 1 else None
    stats["seconds"] = None if dur is None else round(dur, 2)
    if n < c["min_samples"] or (dur is not None and dur < c["min_seconds"]):
        flags.append(("SHORT", f"{n} samples" + ("" if dur is None else f", {dur:.2f} s")))

    if ep.t is None:
        skipped += ["TIME_ORDER", "TIME_GAP", "JERK_SPIKE", "IDLE_EDGE"]
    else:
        dt = np.diff(ep.t)
        if (dt <= 0).any():
            flags.append(("TIME_ORDER", f"{int((dt <= 0).sum())} non-increasing steps"))
        else:
            med = np.median(dt)
            gaps = dt > c["gap_factor"] * med
            stats["median_dt_ms"] = round(1000 * med, 2)
            if gaps.any():
                flags.append(("TIME_GAP", f"{int(gaps.sum())} gaps, longest {dt.max():.3f} s vs median {med:.3f} s"))
            _jerk(ep, c, flags, stats)

    v = _joint_speed(ep)
    if v is None:
        skipped.append("IDLE")
    else:
        still = v < c["idle_speed"]
        stats["idle_frac"] = round(float(still.mean()), 3)
        step = np.median(np.diff(ep.t)) if ep.t is not None and n > 1 else None
        if still.mean() > c["idle_frac"]:
            flags.append(("IDLE", f"{100 * still.mean():.0f}% of samples under {c['idle_speed']} rad/s"))
        elif step:
            lead = np.argmin(still) if not still.all() else len(still)
            tail = np.argmin(still[::-1]) if not still.all() else len(still)
            for where, k in (("start", lead), ("end", tail)):
                if k * step > c["idle_edge_s"]:
                    flags.append(("IDLE", f"{k * step:.1f} s still at the {where}"))

    if ep.obj is not None and len(ep.obj) > 1:
        travel = float(np.linalg.norm(ep.obj[-1, 1:3] - ep.obj[0, 1:3]))
        stats["object_travel_m"] = round(travel, 3)
        if travel < c["moved_min"]:
            flags.append(("FAILED", f"object moved {100 * travel:.1f} cm"))
    elif ep.done is not None:
        if not ep.done:
            flags.append(("FAILED", "episode never reached done"))
    else:
        skipped.append("FAILED")

    if ep.action is None or ep.action.shape[0] != n:
        skipped.append("ACTION_MISMATCH")
    else:
        _mismatch(ep, c, flags, stats)
    return flags, stats, skipped


def _jerk(ep, c, flags, stats):
    t = ep.t - ep.t[0]
    if t[-1] < 4 * JERK_GRID_DT:
        stats["jerk"] = "skipped: episode under 0.2 s"
        return
    grid = np.arange(0, t[-1], JERK_GRID_DT)
    q = np.stack([np.interp(grid, t, ep.state[:, i]) for i in range(min(ARM_DOF, ep.state.shape[1]))], 1)
    j = np.abs(np.diff(q, 3, axis=0)).max(axis=1) / JERK_GRID_DT ** 3
    if len(j) < 5:
        return
    p90 = np.percentile(j, 90)
    stats["jerk_max"] = round(float(j.max()), 1)
    spikes = (j > c["jerk_ratio"] * max(p90, 1e-9)) & (j > c["jerk_floor"])
    if spikes.any():
        flags.append(("JERK_SPIKE", f"{int(spikes.sum())} spikes, max {j.max():.0f} rad/s^3, p90 {p90:.1f}"))


def _mismatch(ep, c, flags, stats):
    a = ep.action[:-1, :ARM_DOF]
    q0, q1 = ep.state[:-1, :ARM_DOF], ep.state[1:, :ARM_DOF]
    if a.shape[1] != q0.shape[1]:
        return
    e_abs = float(np.median(np.abs(a - q1), axis=0).max())      # worst joint, so one wrong joint is caught
    e_del = float(np.median(np.abs(a - (q1 - q0)), axis=0).max())
    best = min(e_abs, e_del)
    stats["action_residual_rad"] = round(best, 4)
    stats["action_reading"] = "absolute" if e_abs <= e_del else "delta"
    if best > c["mismatch_tol"]:
        flags.append(("ACTION_MISMATCH", f"worst-joint median residual {best:.3f} rad (abs {e_abs:.3f}, delta {e_del:.3f})"))


def collect(paths):
    files = []
    for p in paths:
        p = os.path.expanduser(p)
        if os.path.isdir(p):
            files += sorted(glob.glob(os.path.join(p, "*.npz")) + glob.glob(os.path.join(p, "*.h5")) + glob.glob(os.path.join(p, "*.hdf5")))
        else:
            files.append(p)
    return files


def run(paths, **kw):
    results, unreadable = [], []
    for f in collect(paths):
        try:
            eps = load(f)
        except Exception as e:  # noqa: BLE001
            unreadable.append((f, str(e)))
            continue
        for ep in eps:
            flags, stats, skipped = lint(ep, **kw)
            results.append({"episode": ep.name, "flags": flags, "stats": stats, "skipped": skipped})
    return results, unreadable


def summarise(results, unreadable):
    codes = {}
    for r in results:
        for code, _ in r["flags"]:
            codes[code] = codes.get(code, 0) + 1
    bad = sum(1 for r in results if hard(r["flags"]))
    adv = sum(1 for r in results if r["flags"] and not hard(r["flags"]))
    lines = [f"{len(results)} episodes, {len(results) - bad - adv} clean, {bad} flagged, {adv} advisory-only, "
             f"{len(unreadable)} unreadable files"]
    lines += [f"  {k}{' (advisory)' if k in ADVISORY else ''}: {v}" for k, v in sorted(codes.items())]
    skipped = sorted({s for r in results for s in r["skipped"]})
    if skipped:
        lines.append("  checks skipped for missing fields: " + ", ".join(skipped))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("paths", nargs="+", help=".npz/.h5 files or directories")
    ap.add_argument("--json", help="also write the full report here")
    ap.add_argument("--quiet", action="store_true", help="print only the summary")
    ap.add_argument("--min-seconds", type=float, default=MIN_SECONDS)
    ap.add_argument("--idle-speed", type=float, default=IDLE_SPEED)
    ap.add_argument("--jerk-ratio", type=float, default=JERK_RATIO)
    ap.add_argument("--mismatch-tol", type=float, default=MISMATCH_TOL)
    a = ap.parse_args(argv)
    results, unreadable = run(a.paths, min_seconds=a.min_seconds, idle_speed=a.idle_speed,
                              jerk_ratio=a.jerk_ratio, mismatch_tol=a.mismatch_tol)
    if not a.quiet:
        for r in results:
            if r["flags"]:
                print(r["episode"], "; ".join(f"{c} ({d})" for c, d in r["flags"]))
        for f, e in unreadable:
            print("unreadable", f, e)
    print(summarise(results, unreadable))
    if a.json:
        with open(a.json, "w") as fh:
            json.dump({"results": results, "unreadable": unreadable}, fh, indent=1, default=float)
    if not results:
        return 2
    return 1 if unreadable or any(hard(r["flags"]) for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
