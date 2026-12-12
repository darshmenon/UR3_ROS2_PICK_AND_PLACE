"""Figures for the force-control README, from the MuJoCo scripts (no ROS, no Gazebo).

Step 1 (python3.12, has mujoco) writes the data:
  for v in 0.05 0.02; do ADM_MAX_SPEED=$v ADM_NPY=testing/_out/adm_$v.npy python3.12 testing/mujoco_admittance_loop.py; done
  python3.12 testing/plot_force_figs.py --dump-payload testing/_out/payload.json
Step 2 (system python3, has matplotlib):
  python3 testing/plot_force_figs.py --data testing/_out --out assets
"""
import argparse
import json
import sys
from pathlib import Path

CASES = [("light cube", 0.05, (0, 0, 0.05)), ("bottle", 0.3, (0, 0, 0.07)), ("bar off-centre", 0.08, (0.04, 0, 0.05)),
         ("heavy block", 0.8, (0, 0.02, 0.06)), ("1.5 kg", 1.5, (0.01, -0.01, 0.08))]


def dump_payload(path):
    import numpy as np
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from mujoco_payload_estimate import run
    out = []
    for noise in (0.0, 0.1):
        for name, mass, com in CASES:
            m, r, ok, resid = run(mass, np.array(com), noise)
            out.append(dict(noise=noise, name=name, mass=mass, est=float(m), com=list(com),
                            com_est=[float(x) for x in r], ok=bool(ok)))
    Path(path).write_text(json.dumps(out, indent=1))
    print("wrote", path)


def plot(data, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    data, out = Path(data), Path(out)
    fig, ax = plt.subplots(figsize=(7, 3.6), dpi=150)
    for v, col in (("0.05", "#c0392b"), ("0.02", "#2471a3")):
        r = np.load(data / f"adm_{v}.npy")
        ax.plot(r[:, 0], r[:, 1], color=col, lw=1.8, label=f"max_speed {v} m/s (peak {r[:, 1].max():.1f} N)")
    ax.axhline(5.0, color="#555", ls="--", lw=1, label="target 5 N")
    ax.set_xlabel("time (s)"); ax.set_ylabel("wall force (N)")
    ax.set_title("Admittance press on a 20 kN/m wall, MuJoCo")
    ax.grid(alpha=0.3); ax.legend(frameon=False); fig.tight_layout()
    fig.savefig(out / "admittance_overshoot.png"); plt.close(fig)

    rows = json.loads((data / "payload.json").read_text())
    fig, axs = plt.subplots(1, 2, figsize=(8, 3.4), dpi=150, sharey=True)
    for ax, noise in zip(axs, (0.0, 0.1)):
        sel = [r for r in rows if r["noise"] == noise]
        err = [100 * (r["est"] - r["mass"]) / r["mass"] for r in sel]
        ax.bar(range(len(sel)), err, color="#2471a3")
        for i, e in enumerate(err):
            ax.text(i, e - 0.9 if e < -0.05 else 0.4, f"{e:.1f}%", ha="center", va="top" if e < -0.05 else "bottom", fontsize=7)
        ax.set_xticks(range(len(sel))); ax.set_xticklabels([r["name"] for r in sel], rotation=30, ha="right", fontsize=8)
        ax.set_title(f"joint torque noise {noise} Nm"); ax.grid(axis="y", alpha=0.3)
    axs[0].set_ylim(-24, 3)
    axs[0].set_ylabel("mass error (%)")
    fig.suptitle("Payload mass estimate against truth, MuJoCo", fontsize=10)
    fig.tight_layout(); fig.savefig(out / "payload_estimate.png"); plt.close(fig)
    print("wrote", out / "admittance_overshoot.png", out / "payload_estimate.png")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dump-payload")
    ap.add_argument("--data")
    ap.add_argument("--out", default="assets")
    a = ap.parse_args()
    if a.dump_payload:
        dump_payload(a.dump_payload)
    if a.data:
        plot(a.data, a.out)
