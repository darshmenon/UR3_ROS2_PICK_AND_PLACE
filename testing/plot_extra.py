"""Extra force-control graphs, built on the same press model as plot_all.py. Pure numpy + matplotlib.
  python3 testing/plot_extra.py [--out assets] [--runs 100]
Figures: bode_closed_loop, step_metrics, stability_heatmap, phase_portrait, impact_vs_speed, handoff_timeline,
spiral_force_map, impedance_ellipse, montecarlo_boxplot, noise_sensitivity, passivity_energy.
The contact is a spring wall (k N/m) at z = -20 mm; the handoff and spiral figures use stated stand-ins (fakes / a
synthetic surface), noted in each title."""
import argparse
import sys
from collections import deque
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_force_control"))
from ur_force_control.admittance import Admittance, hole_found, spiral  # noqa: E402
from ur_force_control.controller_handoff import Handoff  # noqa: E402

DT, TARGET, WALL = 0.002, 5.0, -0.02
TUNINGS = {"default (D=60, 50 mm/s)": (60.0, 0.05), "tuned (D=150, 20 mm/s)": (150.0, 0.02)}


def sim(damping=150.0, max_speed=0.02, k=20000.0, delay_s=0.0, T=4.0, noise=0.0, bias=0.0, seed=0, mass=2.0):
    """z force press: returns t, z, fz (true contact force). Sensor adds bias + gaussian noise, then delay."""
    rng = np.random.default_rng(seed)
    a = Admittance(mass=np.full(3, mass), damping=np.full(3, damping), max_speed=max_speed,
                   selection=np.array([0.0, 0.0, 1.0]))
    a.reset([0, 0, 0])
    n = int(round(delay_s / DT)) + 1
    buf = deque([0.0] * n, maxlen=n)
    t = np.arange(int(T / DT)) * DT
    z, fz = np.zeros(len(t)), np.zeros(len(t))
    for i in range(len(t)):
        f = k * (WALL - a.pos[2]) if a.pos[2] < WALL else 0.0
        buf.append(f + bias + noise * rng.standard_normal())
        a.step(np.array([0.0, 0.0, buf[0] - TARGET]), np.zeros(3), DT)
        z[i], fz[i] = a.pos[2], f
    return t, z, fz


def metrics(t, fz, band=0.05):
    """overshoot (N over target), settling time into +-5 % of target (nan if never), steady rms error."""
    over = max(0.0, fz.max() - TARGET)
    out = np.abs(fz - TARGET) > band * TARGET
    idx = np.nonzero(out)[0]
    settle = 0.0 if len(idx) == 0 else (t[idx[-1] + 1] if idx[-1] + 1 < len(t) else np.nan)
    tail = fz[t > t[-1] - 1.0]
    return over, settle, float(np.sqrt(np.mean((tail - TARGET) ** 2)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="assets")
    ap.add_argument("--runs", type=int, default=100)
    ap.add_argument("--formats", default="png", help="comma list, e.g. png,pdf,svg (pdf/svg are vector, for papers)")
    ap.add_argument("--paper", action="store_true", help="serif fonts, Okabe-Ito colourblind-safe colours, 300 dpi")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(exist_ok=True)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    if args.paper:
        plt.rcParams.update({"font.family": "serif", "mathtext.fontset": "cm", "savefig.dpi": 300, "axes.spines.top": False,
                             "axes.spines.right": False, "pdf.fonttype": 42, "ps.fonttype": 42,
                             "axes.prop_cycle": plt.cycler(color=["#0072B2", "#D55E00", "#009E73", "#E69F00", "#56B4E9", "#CC79A7"])})
    fmts = [f.strip() for f in args.formats.split(",") if f.strip()]
    from matplotlib.colors import ListedColormap
    from matplotlib.patches import Ellipse

    def done(fig, name):
        fig.tight_layout()
        for f in fmts: fig.savefig(out / f"{name}.{f}")
        plt.close(fig); print("wrote", name, ",".join(fmts))

    def ax1(w=6.2, h=3.6, **kw):
        fig, ax = plt.subplots(figsize=(w, h), dpi=150)
        ax.set(**kw); ax.grid(alpha=.3)
        return fig, ax

    # 1 closed-loop Bode of the force loop: L = k / (s (M s + D)) * exp(-s tau); closed loop L / (1 + L)
    w = np.logspace(-1, 2.5, 600); s = 1j * w
    fig, ax = plt.subplots(2, 1, figsize=(6.4, 5.2), dpi=150, sharex=True)
    for (name, (D, _)), c in zip(TUNINGS.items(), ("#c0392b", "#2471a3")):
        for tau, ls in ((0.0, "-"), (0.015, "--")):
            L = 20000.0 / (s * (2.0 * s + D)) * np.exp(-s * tau)
            G = L / (1 + L)
            ax[0].semilogx(w / 2 / np.pi, 20 * np.log10(np.abs(G)), color=c, ls=ls, label=f"{name}, {tau*1000:g} ms")
            ax[1].semilogx(w / 2 / np.pi, np.unwrap(np.angle(G, deg=False)) * 180 / np.pi, color=c, ls=ls)
    ax[0].set(ylabel="|F / F_target| (dB)", title="Closed-loop force response (k = 20 kN/m)"); ax[0].legend(frameon=False, fontsize=6)
    ax[1].set(xlabel="frequency (Hz)", ylabel="phase (deg)")
    for a in ax: a.grid(alpha=.3, which="both")
    done(fig, "bode_closed_loop")

    # 2 step response with overshoot / settling annotated, both tunings
    fig, ax = ax1(title="Press step response", xlabel="time (s)", ylabel="z contact force (N)")
    for (name, (D, vmax)), c in zip(TUNINGS.items(), ("#c0392b", "#2471a3")):
        t, _, fz = sim(D, vmax, T=4.0)
        ov, st, rms = metrics(t, fz)
        ax.plot(t, fz, color=c, label=f"{name}: overshoot {ov:.2f} N, settle {st:.2f} s")
        if np.isfinite(st): ax.axvline(st, color=c, ls=":", lw=1)
    ax.axhspan(TARGET * .95, TARGET * 1.05, color="#999", alpha=.2, lw=0)
    ax.axhline(TARGET, color="#555", ls="--", lw=1); ax.legend(frameon=False, fontsize=7)
    done(fig, "step_metrics")

    # 3 stability heatmap: damping vs wall stiffness
    Ds, Ks = np.linspace(20, 900, 15), np.logspace(3, 5.3, 15)
    cls = np.zeros((len(Ds), len(Ks)))
    for i, D in enumerate(Ds):
        for j, k in enumerate(Ks):
            t, _, fz = sim(D, 0.05, k=k, delay_s=0.015, T=3.0)
            tail = fz[t > 2.0]
            err = np.sqrt(np.mean((tail - TARGET) ** 2))
            cls[i, j] = 0 if err < 0.25 else (1 if err < 1.5 else 2)
    fig, ax = ax1(6.4, 4.0, xlabel="wall stiffness (kN/m)", ylabel="virtual damping D (N s/m)",
                  title="Force-loop stability, 15 ms latency, M = 2 kg")
    ax.grid(False)
    ax.pcolormesh(Ks / 1000, Ds, cls, cmap=ListedColormap(["#58a65c", "#e0b84a", "#c0392b"]), shading="nearest", vmin=0, vmax=2)
    ax.set_xscale("log")
    for lab, c in (("settles (rms < 0.25 N)", "#58a65c"), ("marginal", "#e0b84a"), ("oscillates", "#c0392b")):
        ax.plot([], [], "s", color=c, label=lab)
    ax.legend(frameon=True, fontsize=7, loc="upper right")
    done(fig, "stability_heatmap")

    # 4 phase portrait of force error vs its rate
    fig, ax = ax1(5.0, 4.4, xlabel="force error (N)", ylabel="d(force)/dt (N/s)", title="Press phase portrait (tuned gains)")
    for k, c in zip((5000, 20000, 100000), ("#2471a3", "#58a65c", "#c0392b")):
        t, _, fz = sim(150.0, 0.02, k=float(k), T=4.0)
        ax.plot(fz - TARGET, np.gradient(fz, DT), color=c, lw=1, label=f"{k/1000:g} kN/m")
        ax.plot(fz[-1] - TARGET, 0, "o", color=c, ms=4)
    ax.axhline(0, color="#999", lw=.8); ax.axvline(0, color="#999", lw=.8); ax.legend(frameon=False, fontsize=7)
    done(fig, "phase_portrait")

    # 5 impact force vs approach speed (speed clamp), wall stiffness as parameter
    fig, ax = ax1(title="Peak contact force vs approach speed limit", xlabel="max approach speed (mm/s)", ylabel="peak force (N)")
    speeds = np.array([5, 10, 20, 30, 50, 80, 120]) / 1000.0
    for k, c in zip((5000, 20000, 100000), ("#2471a3", "#58a65c", "#c0392b")):
        pk = [sim(150.0, v, k=float(k), T=3.0)[2].max() for v in speeds]
        ax.plot(speeds * 1000, pk, "o-", ms=3, color=c, label=f"{k/1000:g} kN/m")
    ax.axhline(TARGET, color="#555", ls="--", lw=1); ax.legend(frameon=False, fontsize=7)
    done(fig, "impact_vs_speed")

    # 6 controller handoff timeline, driven by the real Handoff class with a fake clock and fake joints
    def run_handoff(drift_after_switch):
        clock = {"t": 0.0}; log = []; q = {"j": 0.0}; active = {"c": "arm_controller"}
        def sleep(dt): clock["t"] += dt
        def read():
            if clock["t"] > 0.5 and active["c"] != "arm_controller":
                q["j"] = drift_after_switch * min(1.0, (clock["t"] - 0.5) / 0.4)
            log.append((clock["t"], q["j"], active["c"])); return dict(q)
        def switch(act, deact): clock["t"] += 0.5; active["c"] = act[0]; return True
        h = Handoff(switch, read, hold_pose=lambda: True, sleep=sleep, clock=lambda: clock["t"], settle_s=1.0, period_s=0.05)
        return h.to_effort(), np.array([(a, b) for a, b, _ in log]), log
    fig, ax = plt.subplots(1, 2, figsize=(9, 3.4), dpi=150, sharey=True)
    for a, (title, d) in zip(ax, (("clean handoff", 0.0), ("pose jumps after switch", 0.06))):
        res, arr, log = run_handoff(d)
        a.plot(arr[:, 0], arr[:, 1] * 1000, color="#2471a3")
        a.axhline(20, color="#c0392b", ls="--", lw=1, label="drift limit 0.02 rad")
        sw = next(t for t, _, c in log if c != "arm_controller")
        a.axvline(sw, color="#555", ls=":", label="switch to effort")
        a.set(xlabel="time (s, simulated)", title=f"{title}: {'ok' if res.ok else 'FAILED'}"); a.grid(alpha=.3)
    ax[0].set_ylabel("joint drift (mrad)"); ax[0].legend(frameon=False, fontsize=7)
    done(fig, "handoff_timeline")

    # 7 spiral search over a synthetic surface: 5 N on the plate, 0 N inside the hole, path coloured by force
    hole = np.array([0.004, 0.002]); pts = np.array(list(spiral()))
    force, hit = [], None
    for i, p in enumerate(pts):
        inside = np.linalg.norm(p - hole) < 0.001
        force.append(0.0 if inside else TARGET)
        if inside and hole_found(0.0, 0.005): hit = i; break
    pts, force = pts[:len(force)], np.array(force)
    fig, ax = plt.subplots(figsize=(5.0, 4.4), dpi=150)
    sc = ax.scatter(pts[:, 0] * 1000, pts[:, 1] * 1000, c=force, cmap="viridis", s=6, vmin=0, vmax=TARGET)
    ax.add_patch(plt.Circle(hole * 1000, 1.0, fill=False, color="#c0392b"))
    if hit is not None: ax.plot(*(pts[hit] * 1000), "o", color="#c0392b", label=f"hole found after {hit} points")
    fig.colorbar(sc, ax=ax, label="contact force (N)"); ax.set(xlabel="x (mm)", ylabel="y (mm)", aspect="equal", title="Spiral search (synthetic surface)")
    ax.grid(alpha=.3); ax.legend(frameon=False, fontsize=7); done(fig, "spiral_force_map")

    # 8 compliance ellipse of the hybrid controller: stiff along the tool axis, soft across, frame rotated 30 deg
    fig, ax = ax1(4.6, 4.6, xlabel="x (mm per N)", ylabel="y (mm per N)", title="Compliance ellipse, tool frame rotated 30 deg")
    ax.set_aspect("equal")
    for (kx, ky), c, n in (((800.0, 800.0), "#999", "isotropic 800 N/m"), ((3000.0, 400.0), "#2471a3", "3000 / 400 N/m")):
        ang = np.deg2rad(30); R = np.array([[np.cos(ang), -np.sin(ang)], [np.sin(ang), np.cos(ang)]])
        C = R @ np.diag([1 / kx, 1 / ky]) @ R.T * 1000
        ev, evec = np.linalg.eigh(C)
        ax.add_patch(Ellipse((0, 0), 2 * ev[1], 2 * ev[0], angle=np.degrees(np.arctan2(evec[1, 1], evec[0, 1])), fill=False, color=c, label=n))
    ax.set_xlim(-3, 3); ax.set_ylim(-3, 3); ax.legend(frameon=False, fontsize=7)
    done(fig, "impedance_ellipse")

    # 9 Monte Carlo: random wall stiffness, sensor bias, noise, latency; box plots per tuning
    rng = np.random.default_rng(7); res = {n: {"peak": [], "settle": [], "rms": []} for n in TUNINGS}
    for r in range(args.runs):
        k = 10 ** rng.uniform(np.log10(2000), np.log10(150000)); bias = rng.uniform(-0.5, 0.5)
        noise = rng.uniform(0.05, 0.4); lat = rng.uniform(0, 0.02)
        for n, (D, vmax) in TUNINGS.items():
            t, _, fz = sim(D, vmax, k=k, delay_s=lat, noise=noise, bias=bias, T=3.0, seed=r)
            ov, st, rms = metrics(t, fz, band=0.1)
            res[n]["peak"].append(fz.max()); res[n]["settle"].append(st if np.isfinite(st) else 3.0); res[n]["rms"].append(rms)
    fig, ax = plt.subplots(1, 3, figsize=(10, 3.6), dpi=150)
    names = ["default", "tuned"]
    for a, key, lab in zip(ax[:2], ("peak", "rms"), ("peak force (N)", "steady rms force error (N)")):
        bp = a.boxplot([res[n][key] for n in TUNINGS], tick_labels=names, patch_artist=True)
        for patch, c in zip(bp["boxes"], ("#e8b4ae", "#a9cce3")): patch.set_facecolor(c)
        a.set_ylabel(lab); a.grid(alpha=.3, axis="y")
    ok = [100 * np.mean(np.array(res[n]["rms"]) < 1.0) for n in TUNINGS]
    ax[2].bar(names, ok, color=["#e8b4ae", "#a9cce3"]); ax[2].set(ylabel="runs with steady rms < 1 N (%)", ylim=(0, 100))
    ax[2].grid(alpha=.3, axis="y")
    fig.suptitle(f"Monte Carlo, {args.runs} runs: k 2-150 kN/m, bias +-0.5 N, noise 0.05-0.4 N, latency 0-20 ms", fontsize=9)
    done(fig, "montecarlo_boxplot")
    for n in TUNINGS:
        print(f"  {n}: median peak {np.median(res[n]['peak']):.1f} N, median settle {np.median(res[n]['settle']):.2f} s, "
              f"median rms {np.median(res[n]['rms']):.2f} N")

    # 10 noise sensitivity
    fig, ax = ax1(title="Steady force error vs sensor noise (20 kN/m)", xlabel="sensor noise sigma (N)", ylabel="steady rms force error (N)")
    sig = np.array([0, .05, .1, .2, .4, .8, 1.6])
    for (n, (D, vmax)), c in zip(TUNINGS.items(), ("#c0392b", "#2471a3")):
        ax.plot(sig, [np.mean([metrics(*(lambda r: (r[0], r[2]))(sim(D, vmax, noise=s, T=4.0, seed=q)))[2] for q in range(5)]) for s in sig],
                "o-", ms=3, color=c, label=n)
    ax.legend(frameon=False, fontsize=7); done(fig, "noise_sensitivity")

    # 11 energy and power delivered to the wall: P = f * (-dz/dt) while pressing
    fig, ax = plt.subplots(2, 1, figsize=(6.2, 4.6), dpi=150, sharex=True)
    for (n, (D, vmax)), c in zip(TUNINGS.items(), ("#c0392b", "#2471a3")):
        t, z, fz = sim(D, vmax, T=4.0)
        p = fz * -np.gradient(z, DT)
        ax[0].plot(t, p, color=c, label=n); ax[1].plot(t, np.cumsum(p) * DT * 1000, color=c)
    ax[0].set(ylabel="power into wall (W)", title="Contact power and energy (press, 20 kN/m)"); ax[0].legend(frameon=False, fontsize=7)
    ax[1].set(xlabel="time (s)", ylabel="energy delivered (mJ)")
    for a in ax: a.grid(alpha=.3)
    done(fig, "passivity_energy")


if __name__ == "__main__":
    main()
