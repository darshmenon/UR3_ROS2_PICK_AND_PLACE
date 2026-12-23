#!/usr/bin/env python3
"""Summarise position_admittance_sim result.json files into one table.

  summarize_press_runs.py [DIR_OR_RESULT ...]    (default: testing/_out/position_admittance_sim)

Each argument is a result.json, or a folder searched for result.json one or two levels down.
Prints one row per run and a total line: runs, passed, and the median of peak, steady mean and steady std.
"""
import json
import statistics
import sys
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent / "_out" / "position_admittance_sim"


def find_results(paths):
    out = []
    for p in map(Path, paths):
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            out += sorted(p.glob("result.json")) + sorted(p.glob("*/result.json")) + sorted(p.glob("*/*/result.json"))
    return sorted(set(out))


def load(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def fmt(v, spec):
    return "-" if v is None else format(v, spec)


def summarize(rows):
    """rows: list of result dicts. Returns the aggregate: counts and medians over the runs that have the value."""
    def med(key):
        vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
        return statistics.median(vals) if vals else None
    return dict(runs=len(rows), passed=sum(1 for r in rows if r.get("passed")),
                peak_n=med("peak_n"), steady_mean_n=med("steady_mean_n"), steady_std_n=med("steady_std_n"))


def main(argv):
    files = find_results(argv or [DEFAULT])
    rows = []
    print("%-28s %-26s %8s %8s %8s %6s" % ("run", "status", "peak N", "mean N", "std N", "pass"))
    for f in files:
        r = load(f)
        if r is None:
            print("%-28s unreadable" % f.parent.name)
            continue
        rows.append(r)
        print("%-28s %-26s %8s %8s %8s %6s" % (f.parent.name, str(r.get("status"))[:26], fmt(r.get("peak_n"), ".2f"),
              fmt(r.get("steady_mean_n"), ".3f"), fmt(r.get("steady_std_n"), ".4f"), "yes" if r.get("passed") else "no"))
    s = summarize(rows)
    print("total: %d runs, %d passed; median peak %s N, steady mean %s N, steady std %s N" % (
        s["runs"], s["passed"], fmt(s["peak_n"], ".2f"), fmt(s["steady_mean_n"], ".3f"), fmt(s["steady_std_n"], ".4f")))
    return 0 if rows else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
