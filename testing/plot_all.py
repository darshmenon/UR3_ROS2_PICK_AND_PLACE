"""All force-control graphs in one go: CSVs in testing/_out/, PNGs in assets/. Pure Python (numpy, matplotlib).
  python3 testing/plot_all.py [--out assets]     then in MATLAB/Octave:  run('testing/plot_all.m')
Figures: sweep_selection, sweep_stiffness, sweep_latency, spiral_search, compare_controllers."""
import argparse
import sys
from collections import deque
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_force_control"))
from ur_force_control.admittance import Admittance, AdmittanceRot, hole_found, spiral  # noqa: E402

OUT = Path(__file__).resolve().parent / "_out"
DT = 0.002


def press(selection=(0, 0, 1), damping=150.0, max_speed=0.02, k=20000.0, delay_s=0.0, T=6.0, target=5.0, wall_z=-0.02, mu=0.3, ref_z=0.0, wall_move=None):
    a = Admittance(damping=np.full(3, float(damping)), max_speed=max_speed, selection=np.array(selection, float))
    a.reset([0, 0, 0])
    buf = deque([np.zeros(3)] * (int(round(delay_s / DT)) + 1), maxlen=int(round(delay_s / DT)) + 1)
    rows = []
    for i in range(int(T / DT)):
        t = i * DT
        xref = np.array([0.05 * min(t / T, 1.0), 0.0, ref_z])
        wz = wall_z + (wall_move(t) if wall_move else 0.0)
        fz = k * (wz - a.pos[2]) if a.pos[2] < wz else 0.0
        fx = -mu * fz                                   # friction drags the tool backwards while it presses
        buf.append(np.array([fx, 0.0, fz]))
        a.step(buf[0] - np.array([0.0, 0.0, target]), xref, DT)
        rows.append((t, a.pos[0], a.pos[2], fz))
    return np.array(rows)


def save(name, header, arr):
    OUT.mkdir(exist_ok=True)
    np.savetxt(OUT / f"{name}.csv", arr, delimiter=",", header=header, comments="")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="assets")
    out = Path(ap.parse_args().out)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    def fig2(name, title):
        fig, ax = plt.subplots(1, 2, figsize=(9, 3.4), dpi=150)
        ax[0].set(xlabel="time (s)", ylabel="z contact force (N)", title=title); ax[0].axhline(5, color="#555", ls="--", lw=1)
        ax[1].set(xlabel="time (s)", ylabel="x (mm)", title="x position")
        for a in ax: a.grid(alpha=.3)
        return fig, ax

    # 1 selection sweep (columns: t, then fz and x per case)
    cases = {"z force only": (0, 0, 1), "all axes force": (1, 1, 1), "all axes position": (0, 0, 0)}
    fig, ax = fig2("sel", "z force by selection")
    cols, hdr = [], ["t"]
    for n, sel in cases.items():
        r = press(sel, ref_z=-0.021 if sel == (0, 0, 0) else 0.0)
        if not cols: cols.append(r[:, 0])
        cols += [r[:, 3], r[:, 1] * 1000]; hdr += [f"fz_{n.replace(' ', '_')}", f"x_{n.replace(' ', '_')}"]
        ax[0].plot(r[:, 0], r[:, 3], label=n); ax[1].plot(r[:, 0], r[:, 1] * 1000, label=n)
    ax[0].legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / "sweep_selection.png"); plt.close(fig)
    save("sweep_selection", ",".join(hdr), np.column_stack(cols))

    # 2 wall stiffness sweep
    fig, ax = plt.subplots(figsize=(6, 3.4), dpi=150)
    cols, hdr = [], ["t"]
    for k in (1000, 5000, 20000, 100000):
        r = press(k=float(k), mu=0.0)
        if not cols: cols.append(r[:, 0])
        cols.append(r[:, 3]); hdr.append(f"fz_k{k}")
        ax.plot(r[:, 0], r[:, 3], label=f"{k/1000:g} kN/m")
    ax.axhline(5, color="#555", ls="--", lw=1); ax.set(xlabel="time (s)", ylabel="z contact force (N)", title="Press force vs wall stiffness")
    ax.grid(alpha=.3); ax.legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / "sweep_stiffness.png"); plt.close(fig)
    save("sweep_stiffness", ",".join(hdr), np.column_stack(cols))

    # 3 latency sweep
    fig, ax = plt.subplots(figsize=(6, 3.4), dpi=150)
    cols, hdr = [], ["t"]
    for ms in (0, 5, 15, 30):
        r = press(delay_s=ms / 1000, mu=0.0)
        if not cols: cols.append(r[:, 0])
        cols.append(r[:, 3]); hdr.append(f"fz_{ms}ms")
        ax.plot(r[:, 0], r[:, 3], label=f"{ms} ms")
    ax.axhline(5, color="#555", ls="--", lw=1); ax.set(xlabel="time (s)", ylabel="z contact force (N)", title="Press force vs wrench latency")
    ax.grid(alpha=.3); ax.legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / "sweep_latency.png"); plt.close(fig)
    save("sweep_latency", ",".join(hdr), np.column_stack(cols))

    # 4 spiral search: hole at (4, 2) mm; found when the tip drops (force vanishes with depth)
    hole = np.array([0.004, 0.002]); pts = np.array(list(spiral())); found = None
    for p in pts:
        if np.linalg.norm(p - hole) < 0.001 and hole_found(0.0, 0.005):
            found = p; break
    fig, ax = plt.subplots(figsize=(4.2, 4.2), dpi=150)
    ax.plot(pts[:, 0] * 1000, pts[:, 1] * 1000, lw=1, color="#2471a3", label="spiral path")
    ax.add_patch(plt.Circle(hole * 1000, 1.0, fill=False, color="#c0392b", label="hole"))
    if found is not None: ax.plot(*(found * 1000), "o", color="#c0392b", label="hole found")
    ax.set(xlabel="x (mm)", ylabel="y (mm)", title="Peg-in-hole spiral search", aspect="equal"); ax.grid(alpha=.3)
    ax.legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / "spiral_search.png"); plt.close(fig)
    save("spiral_search", "x,y", pts)

    # 5 controller comparison: wall moves +-1 mm at 0.5 Hz, how much does the contact force wobble
    ke, wall = 20000.0, lambda t: 0.001 * np.sin(2 * np.pi * 0.5 * t)
    t = np.arange(0, 6, DT); wz = -0.02 + np.array([wall(x) for x in t])
    kp = 50000.0   # position control: stiff tool holds a ref 0.3 mm inside the nominal wall; series stiffness x penetration
    f_pos = np.maximum(0, (kp * ke / (kp + ke)) * (wz + 0.0203))
    ki = 500.0     # impedance: spring to a ref 10 mm inside the wall, softer than the wall
    f_imp = np.maximum(0, (ki * ke / (ki + ke)) * (wz + 0.03))
    adm = press(mu=0.0, wall_move=wall)[:, 3]
    fig, ax = plt.subplots(figsize=(6.5, 3.4), dpi=150)
    for f, n in ((f_pos, "position control (stiff)"), (f_imp, "impedance (soft)"), (adm, "admittance 5 N")):
        ax.plot(t, f[:len(t)], label=n)
    ax.set(xlabel="time (s)", ylabel="z contact force (N)", title="Wall moves +-1 mm: contact force by controller")
    ax.grid(alpha=.3); ax.legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / "compare_controllers.png"); plt.close(fig)
    save("compare_controllers", "t,fz_position,fz_impedance,fz_admittance", np.column_stack([t, f_pos, f_imp, adm[:len(t)]]))

    # 6 damping sweep and 7 approach-speed sweep (peak force on first contact)
    for name, vals, kw, lab, ttl in (
            ("sweep_damping", (60, 100, 150, 300), "damping", "{} N s/m", "Press force vs admittance damping"),
            ("sweep_speed", (0.01, 0.02, 0.05, 0.1), "max_speed", "{} m/s", "Press force vs approach speed limit")):
        fig, ax = plt.subplots(figsize=(6, 3.4), dpi=150)
        cols, hdr = [], ["t"]
        for v in vals:
            r = press(mu=0.0, **{kw: v})
            if not cols: cols.append(r[:, 0])
            cols.append(r[:, 3]); hdr.append(f"fz_{v}")
            ax.plot(r[:, 0], r[:, 3], label=lab.format(v) + f" (peak {r[:, 3].max():.1f} N)")
        ax.axhline(5, color="#555", ls="--", lw=1); ax.set(xlabel="time (s)", ylabel="z contact force (N)", title=ttl)
        ax.grid(alpha=.3); ax.legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / f"{name}.png"); plt.close(fig)
        save(name, ",".join(hdr), np.column_stack(cols))

    # 8 rotational admittance: 0.3 Nm moment applied 1-4 s, angle for three rotational dampings
    fig, ax = plt.subplots(figsize=(6, 3.4), dpi=150)
    tt = np.arange(0, 6, DT); cols = [tt]; hdr = ["t"]
    for dmp in (1.5, 3.0, 6.0):
        rot = AdmittanceRot(damping=np.full(3, dmp)); th = []
        for x in tt:
            th.append(rot.step([0.0, 0.0, 0.3 if 1.0 <= x < 4.0 else 0.0], DT)[2])
        cols.append(np.degrees(th)); hdr.append(f"theta_deg_d{dmp}")
        ax.plot(tt, np.degrees(th), label=f"damping {dmp} N m s/rad")
    ax.set(xlabel="time (s)", ylabel="tool rotation about z (deg)", title="Rotational admittance, 0.3 Nm from 1 to 4 s")
    ax.grid(alpha=.3); ax.legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / "rot_admittance.png"); plt.close(fig)
    save("rot_admittance", ",".join(hdr), np.column_stack(cols))

    # 9 virtual mass sweep
    fig, ax = plt.subplots(figsize=(6, 3.4), dpi=150)
    cols, hdr = [], ["t"]
    for m in (0.5, 1.0, 2.0, 5.0):
        a = Admittance(mass=np.full(3, m), damping=np.full(3, 150.0), max_speed=0.02); a.reset([0, 0, 0]); fzs = []
        for i in range(int(6 / DT)):
            fz = 20000.0 * (-0.02 - a.pos[2]) if a.pos[2] < -0.02 else 0.0
            a.step(np.array([0, 0, fz - 5.0]), [0, 0, 0], DT); fzs.append(fz)
        if not cols: cols.append(np.arange(len(fzs)) * DT)
        cols.append(fzs); hdr.append(f"fz_m{m}")
        ax.plot(cols[0], fzs, label=f"mass {m} kg (peak {max(fzs):.1f} N)")
    ax.axhline(5, color="#555", ls="--", lw=1); ax.set(xlabel="time (s)", ylabel="z contact force (N)", title="Press force vs virtual mass")
    ax.grid(alpha=.3); ax.legend(frameon=False, fontsize=7); fig.tight_layout(); fig.savefig(out / "sweep_mass.png"); plt.close(fig)
    save("sweep_mass", ",".join(hdr), np.column_stack(cols))
    print("wrote 9 PNGs to", out, "and CSVs to", OUT)
    for n, f in (("position", f_pos), ("impedance", f_imp), ("admittance", adm)):
        print(f"{n}: force min {f.min():.1f} max {f.max():.1f} N")


if __name__ == "__main__":
    main()
