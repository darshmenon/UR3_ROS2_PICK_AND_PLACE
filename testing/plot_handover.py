"""Plot the bar and gap traces printed by dual_sim_test.py --transfer.

Usage: plot_handover.py LOG OUT.png
Reads the 'transfer t=' lines (simulation only) and draws the receiver-hand offset, the hand gap and the bar height.
"""
import re
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

LINE = re.compile(r"transfer t=\s*([\d.]+) \[[^\]]*transfer=(\w+)\]\s+bar \(([-\d.]+), ([-\d.]+), ([-\d.]+)\) "
                  r"right-hand offset (\d+) mm gap ([\d.]+) m")


def parse(path):
    rows = []
    for line in open(path):
        m = LINE.search(line)
        if m:
            rows.append((float(m[1]), m[2], float(m[5]), float(m[6]), float(m[7])))
    return rows


def main(log, out):
    rows = parse(log)
    if not rows:
        sys.exit("no transfer lines in " + log)
    t = [r[0] for r in rows]
    fig, ax = plt.subplots(3, 1, sharex=True, figsize=(7, 7))
    ax[0].plot(t, [r[3] for r in rows]); ax[0].set_ylabel("bar offset from right hand (mm)")
    ax[1].plot(t, [r[4] for r in rows]); ax[1].set_ylabel("hand gap (m)")
    ax[2].plot(t, [r[2] for r in rows]); ax[2].set_ylabel("bar z (m)"); ax[2].set_xlabel("time since transfer (s)")
    for a in ax:
        prev = None
        for r in rows:
            if r[1] != prev:
                a.axvline(r[0], color="grey", lw=0.5, ls="--")
                prev = r[1]
    ax[0].set_title("Dual UR3 handover (Gazebo simulation)")
    fig.tight_layout()
    fig.savefig(out, dpi=120)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
