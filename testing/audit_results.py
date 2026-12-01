"""Audit saved benchmark CSVs without rerunning anything. No ROS, no sim, stdlib only; never edits a file.

For each file and gripper/object pair it counts the stored successes and then the rows that still count as a success
after the object-pose rules of object_success.py: resting at the start height, and (when the file records it) lifted.
Rows that contradict themselves, and duplicate trial numbers, are listed so nobody trusts the stored number blindly.

  python3 testing/audit_results.py testing/benchmark_*.csv
"""
import argparse
import csv
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from object_success import LIFT_MIN, still_successful  # noqa: E402


def _num(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return math.nan


def _flag(text):
    return str(text).strip().lower() in ("true", "1", "yes")


def audit_rows(rows):
    """rows: dicts as read from a benchmark CSV. Returns (per-group counts, list of problem strings)."""
    groups = defaultdict(lambda: Counter())
    problems = []
    seen = Counter()
    for r in rows:
        key = (r.get("gripper", "?"), r.get("object", "?"))
        tag = f"{key[0]}/{key[1]} trial {r.get('trial', '?')}"
        seen[key + (r.get("trial"),)] += 1
        g = groups[key]
        g["trials"] += 1
        stored = _flag(r.get("success"))
        executed = _flag(r.get("executed"))
        dz = _num(r.get("error_z_m"))
        lifted = _num(r.get("lifted_m")) if "lifted_m" in r else None
        g["stored"] += stored
        if not stored:
            continue
        reasons = []
        if not executed:
            reasons.append("success without execution")
        if not math.isfinite(dz):
            reasons.append("no end height")
        elif not still_successful(True, dz):
            reasons.append(f"not resting (dz {dz * 1000:.0f} mm)")
        if lifted is not None and not (math.isfinite(lifted) and lifted > LIFT_MIN):
            reasons.append("never lifted")
        if reasons:
            g["contradicted"] += 1
            problems.append(f"{tag}: stored success but " + ", ".join(reasons))
        else:
            g["confirmed"] += 1
    problems += [f"{k[0]}/{k[1]} trial {k[2]}: appears {n} times" for k, n in seen.items() if n > 1]
    return groups, problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+")
    args = ap.parse_args(argv)
    bad = 0
    for path in args.files:
        with open(path, newline="") as f:
            rows = list(csv.DictReader(f))
        groups, problems = audit_rows(rows)
        print(path)
        for (grip, obj), g in sorted(groups.items()):
            print(f"  {grip:18s} {obj:12s} trials {g['trials']:3d}  stored {g['stored']:3d}  confirmed {g['confirmed']:3d}"
                  f"  contradicted {g['contradicted']:3d}")
        for p in problems:
            print("  PROBLEM", p)
        bad += len(problems)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
