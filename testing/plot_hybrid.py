"""Hybrid force/position demo against a 20 kN/m wall (pure Python, no sim). Writes CSV, a PNG, and the MATLAB script
testing/plot_hybrid.m reads the same CSV.  Usage: python3 testing/plot_hybrid.py [--out assets]"""
import argparse
import csv
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_force_control"))
from ur_force_control.admittance import Admittance  # noqa: E402


def run(selection, dt=0.002, T=6.0, k=20000.0, wall_z=-0.02, target=5.0):
    a = Admittance(damping=np.full(3, 150.0), max_speed=0.02, selection=np.array(selection, float))
    a.reset([0, 0, 0])
    rows = []
    for i in range(int(T / dt)):
        t = i * dt
        x_ref = np.array([0.05 * min(t / T, 1.0), 0.0, 0.0])        # slide along x while pressing in z
        z = a.pos[2]
        fz = k * (wall_z - z) if z < wall_z else 0.0                 # wall pushes up on the tool
        f = np.array([0.0, 0.0, fz])
        a.step(f - np.array([0.0, 0.0, target]), x_ref, dt)
        rows.append((t, a.pos[0], a.pos[2], fz))
    return np.array(rows)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="assets")
    out = Path(ap.parse_args().out)
    r = run([0, 0, 1])
    Path("testing/_out").mkdir(exist_ok=True)
    with open("testing/_out/hybrid.csv", "w", newline="") as fh:
        w = csv.writer(fh); w.writerow(["t", "x", "z", "fz"]); w.writerows(r)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(1, 2, figsize=(9, 3.4), dpi=150)
    ax[0].plot(r[:, 0], r[:, 3], color="#2471a3"); ax[0].axhline(5, color="#555", ls="--", lw=1)
    ax[0].set(xlabel="time (s)", ylabel="z contact force (N)", title="Force axis (z) holds 5 N"); ax[0].grid(alpha=.3)
    ax[1].plot(r[:, 0], r[:, 1] * 1000, color="#c0392b"); ax[1].plot(r[:, 0], 50 * np.minimum(r[:, 0] / 6, 1), "k--", lw=1)
    ax[1].set(xlabel="time (s)", ylabel="x (mm)", title="Position axis (x) tracks reference"); ax[1].grid(alpha=.3)
    fig.tight_layout(); fig.savefig(out / "hybrid_force_position.png")
    print("final fz %.2f N, final x %.1f mm" % (r[-1, 3], r[-1, 1] * 1000))
