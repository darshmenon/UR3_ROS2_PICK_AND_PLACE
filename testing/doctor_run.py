#!/usr/bin/env python3
"""Pre-flight and offline score a UR3 pick-and-place trial with the doctor tools.

Uses armdoc for live readiness (ROS 2), then object_success / trajlens / forcetrace for
offline scoring. Offline score needs no sim and no ROS.

Examples:
  # live pre-flight (ROS sourced, arm or Gazebo up)
  python3 testing/doctor_run.py ready --ns /ur --moveit --hints

  # offline score from poses (+ optional logs)
  python3 testing/doctor_run.py score \\
      --before 0.35,0.0,1.095 --after 0.355,-0.196,1.095 --target 0.35,-0.20 \\
      --max-z 1.23 --reported --tol 0.02 --json -

  python3 testing/doctor_run.py score --trial-json trial.json \\
      --traj /path/to/joints.csv --force /path/to/force.csv --json out.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path.home()
sys.path.insert(0, str(HERE))
from object_success import judge  # noqa: E402

DOCTOR_VENV = HOME / "doctor-venv" / "bin"
TRAJLENS_ROOT = HOME / "trajlens"
FORCETRACE_ROOT = HOME / "forcetrace"

# Map object_success reasons to doctor-style codes (grasp/place layer armdoc does not cover).
REASON_CODE = {
    "object not moved": "OBJECT_NOT_MOVED",
    "object never lifted": "OBJECT_NEVER_LIFTED",
    "object not resting at table height": "OBJECT_NOT_RESTING",
    "object outside the target tolerance": "OUTSIDE_TOLERANCE",
    "no object pose": "NO_OBJECT_POSE",
}


def _parse_xyz(s: str) -> tuple[float, ...]:
    parts = [p.strip() for p in s.split(",")]
    if len(parts) not in (2, 3):
        raise argparse.ArgumentTypeError(f"expected 2 or 3 comma-separated numbers, got {s!r}")
    try:
        return tuple(float(p) for p in parts)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _find_bin(name: str) -> str | None:
    path = shutil.which(name)
    if path:
        return path
    cand = DOCTOR_VENV / name
    return str(cand) if cand.is_file() and os.access(cand, os.X_OK) else None


def _run_tool(argv: list[str], *, env: dict | None = None, timeout: float | None = 120) -> dict:
    """Run an external doctor CLI. Return dict(ok, exit_code, stdout, stderr, missing)."""
    if not argv or not argv[0]:
        return dict(ok=False, exit_code=127, stdout="", stderr="", missing=True)
    try:
        r = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=timeout)
    except FileNotFoundError:
        return dict(ok=False, exit_code=127, stdout="", stderr="", missing=True)
    except subprocess.TimeoutExpired as e:
        return dict(ok=False, exit_code=124, stdout=e.stdout or "", stderr=e.stderr or "timeout",
                    missing=False)
    return dict(ok=r.returncode == 0, exit_code=r.returncode, stdout=r.stdout, stderr=r.stderr,
                missing=False)


def cmd_ready(args: argparse.Namespace) -> int:
    armdoc = _find_bin("armdoc")
    if not armdoc:
        print("armdoc not found (install into ~/doctor-venv or PATH)", file=sys.stderr)
        return 2
    argv = [armdoc, "--ready", str(args.seconds)]
    if args.ns:
        argv += ["--ns", args.ns]
    if args.moveit:
        argv.append("--moveit")
    if args.hints:
        argv.append("--hints")
    if args.json:
        argv.append("--json")
    print(f"# armdoc {' '.join(argv[1:])}", file=sys.stderr)
    r = _run_tool(argv, timeout=max(30.0, args.seconds + 20.0))
    sys.stdout.write(r["stdout"])
    if r["stderr"]:
        sys.stderr.write(r["stderr"])
    if r["missing"]:
        return 2
    code = 0 if r["ok"] else 1

    if args.percept:
        percept = _find_bin("percept_doctor")
        if not percept:
            print("percept_doctor not found; skip", file=sys.stderr)
        else:
            pav = [percept, "--once", str(args.seconds)]
            if args.hints:
                pav.append("--hints")
            if args.json:
                pav.append("--json")
            print(f"# percept_doctor {' '.join(pav[1:])}", file=sys.stderr)
            pr = _run_tool(pav, timeout=max(30.0, args.seconds + 20.0))
            sys.stdout.write(pr["stdout"])
            if pr["stderr"]:
                sys.stderr.write(pr["stderr"])
            if not pr["ok"]:
                code = 1
    return code


def _score_place(before, after, target_xy, tol, max_z, reported, require_lift) -> dict:
    j = judge(before, after, target_xy, tol, max_z=max_z, reported=reported,
              require_lift=require_lift)
    code = REASON_CODE.get(j["reason"], "") if j["reason"] else "PLACE_OK"
    findings = []
    if j["false_success"]:
        findings.append(dict(level="ERROR", code="FALSE_SUCCESS",
                             msg=f"pipeline reported success but {j['reason']}",
                             hint="trust true object pose; check grasp close / lift / tip"))
    elif j["reason"]:
        findings.append(dict(level="ERROR", code=code, msg=j["reason"],
                             hint="inspect grasp, lift height, and place settle"))
    else:
        findings.append(dict(level="OK", code="PLACE_OK", msg="object meets place criteria",
                             hint=""))
    return dict(place=j, code=code, findings=findings)


def score_trial(before, after, target_xy, tol=0.02, max_z=None, reported=False,
                require_lift=True) -> dict:
    """Importable single-trial score for the benchmarks: same verdict and code as `score`.

    Returns dict(ok, code, reason, false_success). code is PLACE_OK, FALSE_SUCCESS or a
    REASON_CODE value, so every benchmark CSV can carry one comparable `doctor_code` column.
    """
    r = _score_place(before, after, target_xy, tol, max_z, reported, require_lift)
    j = r["place"]
    code = "FALSE_SUCCESS" if j["false_success"] else r["code"]
    return dict(ok=bool(j["success"]), code=code or "UNKNOWN", reason=j["reason"],
                false_success=bool(j["false_success"]))


def score_hold(before, peak_z, after, reported=True) -> dict:
    """Score a lift-hold-set-down trial (dual_pick) from the object's true pose.

    before/after are (x, y, z); peak_z is the highest object z seen. Codes: HOLD_OK,
    OBJECT_NEVER_LIFTED, OBJECT_NOT_RESTING (dropped, toppled or still in a hand),
    NO_OBJECT_POSE, and FALSE_SUCCESS when `reported` is True but the pose says otherwise.
    """
    from object_success import LIFT_MIN, REST_Z_TOL
    if before is None or after is None:
        return dict(ok=False, code="NO_OBJECT_POSE", false_success=False)
    if peak_z is None or not peak_z - before[2] > LIFT_MIN:
        code = "OBJECT_NEVER_LIFTED"
    elif not abs(after[2] - before[2]) < REST_Z_TOL:
        code = "OBJECT_NOT_RESTING"
    else:
        code = "HOLD_OK"
    ok = code == "HOLD_OK"
    fs = bool(reported) and not ok
    return dict(ok=ok, code="FALSE_SUCCESS" if fs else code, false_success=fs)


def _tool_json_file(argv_prefix: list[str], path: Path, env: dict) -> dict:
    """Run tool with --json <tmpdir>/out.json; return run result + parsed JSON."""
    with tempfile.TemporaryDirectory(prefix="doctor_run_") as td:
        out_path = Path(td) / "out.json"
        argv = list(argv_prefix) + [str(path), "--json", str(out_path)]
        r = _run_tool(argv, env=env)
        parsed = None
        raw = ""
        if out_path.is_file():
            raw = out_path.read_text()
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        return dict(run=r, parsed=parsed, raw=raw or (r.get("stdout") or ""))


def _findings_from_traj_text(text: str) -> list[dict]:
    """Fallback: parse WARN/ERROR [CODE] lines from trajlens human output."""
    findings = []
    for m in re.finditer(r"^\s*(WARN|ERROR)\s+\[([A-Z0-9_]+)\]\s+(.*)$", text or "", re.M):
        findings.append(dict(level=m.group(1), code=m.group(2), msg=m.group(3).strip(), hint=""))
    return findings


def _score_traj(path: Path) -> dict:
    env = os.environ.copy()
    if TRAJLENS_ROOT.is_dir():
        env["PYTHONPATH"] = f"{TRAJLENS_ROOT}{os.pathsep}{env.get('PYTHONPATH', '')}"
    py = _find_bin("python3") or sys.executable
    traj = _find_bin("trajlens")
    prefix = [traj, "analyze"] if traj else [py, "-m", "trajlens", "analyze"]
    got = _tool_json_file(prefix, path, env)
    r, parsed, raw = got["run"], got["parsed"], got["raw"]
    err_blob = (r.get("stderr") or "") + (r.get("stdout") or "")
    if r["missing"] or "No module named trajlens" in err_blob:
        return dict(ok=False, missing=True, findings=[], raw="")
    findings = []
    if isinstance(parsed, dict):
        for f in parsed.get("findings") or []:
            if isinstance(f, dict):
                level = str(f.get("level") or f.get("severity") or "WARN").upper()
                findings.append(dict(level=level, code=f.get("code", "TRAJ"),
                                     msg=f.get("msg") or f.get("message") or str(f), hint=f.get("hint", "")))
            else:
                findings.append(dict(level="WARN", code="TRAJ", msg=str(f), hint=""))
    if not findings:
        findings = _findings_from_traj_text(r.get("stdout") or "")
    if not r["ok"] and not findings and not parsed:
        findings.append(dict(level="WARN", code="TRAJLENS_FAIL",
                             msg=(r["stderr"] or r["stdout"] or "trajlens failed")[:400],
                             hint="check CSV columns (t + joint positions)"))
    return dict(ok=r["ok"], missing=False, findings=findings, raw=raw, parsed=parsed)


def _force_verdict(parsed: dict | None) -> str | None:
    if not isinstance(parsed, dict):
        return None
    if parsed.get("verdict"):
        return str(parsed["verdict"])
    if parsed.get("jammed") is True:
        return "JAMMED"
    if parsed.get("inserted") is True:
        return "INSERTED"
    if parsed.get("max_depth_m") is None and parsed.get("final_depth_m") is None:
        return "NO_DEPTH_DATA"
    return None


def _score_force(path: Path) -> dict:
    env = os.environ.copy()
    if FORCETRACE_ROOT.is_dir():
        env["PYTHONPATH"] = f"{FORCETRACE_ROOT}{os.pathsep}{env.get('PYTHONPATH', '')}"
    py = _find_bin("python3") or sys.executable
    ft = _find_bin("forcetrace")
    prefix = [ft, "analyze"] if ft else [py, "-m", "forcetrace", "analyze"]
    got = _tool_json_file(prefix, path, env)
    r, parsed, raw = got["run"], got["parsed"], got["raw"]
    err_blob = (r.get("stderr") or "") + (r.get("stdout") or "")
    if r["missing"] or "No module named forcetrace" in err_blob:
        return dict(ok=False, missing=True, findings=[], raw="")
    findings = []
    verdict = _force_verdict(parsed)
    if verdict:
        up = verdict.upper().replace(" ", "_")
        if up in ("JAMMED", "NO_DEPTH_DATA"):
            findings.append(dict(level="ERROR" if up == "JAMMED" else "WARN",
                                 code=f"FORCE_{up}", msg=f"forcetrace verdict {verdict}",
                                 hint="check insertion depth and peak force"))
        else:
            findings.append(dict(level="OK", code=f"FORCE_{up}",
                                 msg=f"forcetrace verdict {verdict}", hint=""))
    elif not r["ok"]:
        findings.append(dict(level="WARN", code="FORCETRACE_FAIL",
                             msg=(r["stderr"] or r["stdout"] or "forcetrace failed")[:400],
                             hint="need time + force columns; depth for insert/jam"))
    return dict(ok=r["ok"], missing=False, findings=findings, raw=raw, parsed=parsed,
                verdict=verdict)


def _load_trial(args: argparse.Namespace) -> dict:
    if args.trial_json:
        data = json.loads(Path(args.trial_json).read_text())
    else:
        data = {}
    before = args.before or data.get("before")
    after = args.after or data.get("after")
    target = args.target or data.get("target") or data.get("target_xy")
    max_z = args.max_z if args.max_z is not None else data.get("max_z")
    tol = args.tol if args.tol is not None else data.get("tol", 0.02)
    reported = args.reported if args.reported is not None else bool(data.get("reported", False))
    if args.no_lift_required:
        require_lift = False
    elif "require_lift" in data:
        require_lift = bool(data["require_lift"])
    else:
        require_lift = True
    if before is not None and not isinstance(before, (list, tuple)):
        before = list(before)
    if after is not None and not isinstance(after, (list, tuple)):
        after = list(after)
    if target is not None and not isinstance(target, (list, tuple)):
        target = list(target)
    if before is None or after is None or target is None:
        raise SystemExit("score needs --before/--after/--target or --trial-json with those fields")
    if len(target) < 2:
        raise SystemExit("target needs at least x,y")
    return dict(before=tuple(before[:3]), after=tuple(after[:3]), target_xy=tuple(target[:2]),
                max_z=max_z, tol=float(tol), reported=bool(reported), require_lift=bool(require_lift),
                traj=args.traj or data.get("traj"), force=args.force or data.get("force"))


def cmd_score(args: argparse.Namespace) -> int:
    trial = _load_trial(args)
    place = _score_place(trial["before"], trial["after"], trial["target_xy"], trial["tol"],
                         trial["max_z"], trial["reported"], trial["require_lift"])
    report = dict(
        ok=bool(place["place"]["success"]),
        place=place["place"],
        findings=list(place["findings"]),
        traj=None,
        force=None,
    )
    if trial["traj"]:
        tr = _score_traj(Path(trial["traj"]))
        report["traj"] = {k: tr[k] for k in ("ok", "missing", "findings", "parsed") if k in tr}
        if tr.get("missing"):
            report["findings"].append(dict(level="WARN", code="TRAJLENS_MISSING",
                                           msg="trajlens not installed; skipped",
                                           hint="pip install -e ~/trajlens or set PYTHONPATH"))
        else:
            report["findings"].extend(tr.get("findings") or [])
            if tr.get("findings") and any(
                    str(f.get("level", "")).upper() in ("ERROR", "WARN") for f in tr["findings"]):
                # trajectory warnings do not flip place success, but mark overall soft-fail
                pass
    if trial["force"]:
        fr = _score_force(Path(trial["force"]))
        report["force"] = {k: fr[k] for k in ("ok", "missing", "findings", "verdict", "parsed")
                           if k in fr}
        if fr.get("missing"):
            report["findings"].append(dict(level="WARN", code="FORCETRACE_MISSING",
                                           msg="forcetrace not installed; skipped",
                                           hint="pip install -e ~/forcetrace or set PYTHONPATH"))
        else:
            report["findings"].extend(fr.get("findings") or [])
            if (fr.get("verdict") or "").upper() == "JAMMED":
                report["ok"] = False

    # Overall ok: place success and no ERROR findings (WARN ok).
    errors = [f for f in report["findings"] if str(f.get("level", "")).upper() == "ERROR"]
    report["ok"] = bool(place["place"]["success"]) and not errors
    report["error_count"] = len(errors)
    report["summary"] = (
        f"{len(errors)} error(s); place={'ok' if place['place']['success'] else place['place']['reason'] or 'fail'}"
    )

    text = json.dumps(report, indent=2, sort_keys=True)
    if args.json == "-":
        print(text)
    elif args.json:
        Path(args.json).write_text(text + "\n")
        print(f"wrote {args.json}", file=sys.stderr)
    else:
        print(report["summary"])
        for f in report["findings"]:
            hint = f"\n      -> {f['hint']}" if f.get("hint") else ""
            print(f"{f.get('level', '?'):5} [{f.get('code', '')}] {f.get('msg', '')}{hint}")
    return 0 if report["ok"] else 1


def cmd_batch(args) -> int:
    """Run graspdoc over a whole benchmark CSV (needs ~/graspdoc and ~/shared_judge; override with GRASPDOC_DIR / SHARED_JUDGE)."""
    gd = os.environ.get("GRASPDOC_DIR", str(Path.home() / "graspdoc"))
    sj = os.environ.get("SHARED_JUDGE", str(Path.home() / "shared_judge"))
    if not Path(gd, "graspdoc").is_dir():
        print(f"SKIPPED: graspdoc not found at {gd}", file=sys.stderr)
        return 2
    cmd = [sys.executable, "-m", "graspdoc", "--csv"] + ([] if args.verbose else ["--quiet"])
    if args.closed_joint is not None:
        cmd += ["--closed-joint", str(args.closed_joint)]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([gd, sj, os.environ.get("PYTHONPATH", "")]), SHARED_JUDGE=sj)
    return subprocess.run(cmd + [args.csv], env=env).returncode


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    ready = sub.add_parser("ready", help="armdoc --ready pre-flight (needs ROS + arm/sim)")
    ready.add_argument("--seconds", type=float, default=10.0)
    ready.add_argument("--ns", default="", help="arm namespace, e.g. /ur")
    ready.add_argument("--moveit", action="store_true")
    ready.add_argument("--hints", action="store_true")
    ready.add_argument("--json", action="store_true", help="ask armdoc for JSON")
    ready.add_argument("--percept", action="store_true", help="also run percept_doctor --once")
    ready.set_defaults(func=cmd_ready)

    score = sub.add_parser("score", help="offline place/traj/force score (no ROS)")
    score.add_argument("--trial-json", help="JSON with before/after/target/max_z/reported/tol")
    score.add_argument("--before", type=_parse_xyz, help="object xyz before pick")
    score.add_argument("--after", type=_parse_xyz, help="object xyz after place")
    score.add_argument("--target", type=_parse_xyz, help="place target xy (or xyz, z ignored)")
    score.add_argument("--max-z", type=float, default=None, help="peak object height during trial")
    score.add_argument("--tol", type=float, default=None, help="xy place tolerance (m), default 0.02")
    score.add_argument("--reported", action=argparse.BooleanOptionalAction, default=None,
                       help="pipeline claimed success (for FALSE_SUCCESS)")
    score.add_argument("--no-lift-required", action="store_true")
    score.add_argument("--traj", help="joint trajectory CSV for trajlens")
    score.add_argument("--force", help="force CSV for forcetrace")
    score.add_argument("--json", default="", help="write report JSON ('-' = stdout)")
    score.set_defaults(func=cmd_score)

    batch = sub.add_parser("batch", help="graspdoc over a whole benchmark CSV (95%% Wilson interval, finding counts)")
    batch.add_argument("csv")
    batch.add_argument("--closed-joint", type=float, default=None,
                       help="finger_joint angle (rad) of a gripper closed on nothing; enables EMPTY_GRASP")
    batch.add_argument("--verbose", action="store_true", help="print every trial, not just the summary")
    batch.set_defaults(func=cmd_batch)
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
