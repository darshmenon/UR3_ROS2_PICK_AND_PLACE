"""Run with python3.12: python3.12 testing/mujoco_payload_estimate.py
Payload mass and centre of mass from joint torque on the UR3 model. The payload is added to the last link (mass and
centre moved), so the 'measured' torque is MuJoCo's own gravity torque; the arm-only model's torque is subtracted, as the
wrench estimator does. The estimate uses ur_force_control.payload."""
import sys

import mujoco
import numpy as np

sys.path.insert(0, "ur_force_control")
from ur_force_control.payload import PayloadEstimator, compensate  # noqa: E402

SRC = "ur_rl_training/models/ur3/ur3.xml"
POSES = [np.array([0, -1.2, 1.6, -1.9, -1.57, 0.0]), np.array([0.4, -1.4, 1.9, -2.1, -1.2, 0.8]),
         np.array([-0.3, -1.0, 1.3, -1.5, -1.9, -0.6]), np.array([0.2, -0.9, 1.1, -1.2, -1.0, 1.4])]


def load():
    m = mujoco.MjModel.from_xml_path(SRC)
    m.dof_damping[:] = 0
    sid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, "attachment_site")
    return m, sid, int(m.site_bodyid[sid])


def wrench(m, d, sid, q, noise=0.0, rng=None):
    """Wrench the tool applies at rest, base axes: solve J^T w = tau (tau = gravity torque), and the tool rotation."""
    d.qpos[:6], d.qvel[:] = q, 0
    mujoco.mj_forward(m, d)
    jp, jr = np.zeros((3, m.nv)), np.zeros((3, m.nv))
    mujoco.mj_jacSite(m, d, jp, jr, sid)
    tau = d.qfrc_bias[:6] + (rng.normal(0, noise, 6) if noise else 0)
    return np.linalg.solve(np.vstack([jp, jr])[:, :6].T, tau), d.site_xmat[sid].reshape(3, 3).copy()


def run(mass, com_tool, noise=0.0, seed=0):
    base, sid, _ = load()
    loaded, _, body = load()
    # tool frame -> body frame, to place the centre of mass given in the tool frame
    mujoco.mj_forward(loaded, d1 := mujoco.MjData(loaded))
    R_site_in_body = np.zeros(9)
    mujoco.mju_quat2Mat(R_site_in_body, loaded.site_quat[sid])
    r_body = loaded.site_pos[sid] + R_site_in_body.reshape(3, 3) @ com_tool
    m0, c0 = loaded.body_mass[body], loaded.body_ipos[body].copy()
    loaded.body_mass[body] = m0 + mass
    loaded.body_ipos[body] = (m0 * c0 + mass * r_body) / (m0 + mass)
    d0, d1, rng = mujoco.MjData(base), mujoco.MjData(loaded), np.random.default_rng(seed)
    est, held = PayloadEstimator(), []
    for q in POSES * (10 if noise else 1):
        w0, _ = wrench(base, d0, sid, q)
        w1, R = wrench(loaded, d1, sid, q, noise, rng)
        est.add(w1 - w0, R)
        held.append((w1 - w0, R))
    m, r, ok = est.solve()
    resid = max(np.abs(compensate(w, m, r, R)).max() for w, R in held)
    return m, r, ok, resid


if __name__ == "__main__":
    cases = [("light cube", 0.05, (0, 0, 0.05)), ("bottle", 0.3, (0, 0, 0.07)), ("bar off-centre", 0.08, (0.04, 0, 0.05)),
             ("heavy block", 0.8, (0, 0.02, 0.06)), ("1.5 kg", 1.5, (0.01, -0.01, 0.08))]
    for noise in (0.0, 0.1):
        print(f"\njoint torque noise {noise} Nm")
        print(f"{'payload':16}{'mass true':>10}{'est':>8}{'err %':>7}  com true mm        est mm            left after compensation")
        for name, mass, com in cases:
            m, r, ok, resid = run(mass, np.array(com), noise)
            print(f"{name:16}{mass:10.3f}{m:8.3f}{100 * (m - mass) / mass:7.1f}  {str(np.round(1000 * np.array(com))):18}{str(np.round(1000 * r)):18}{resid:.2g} {'' if ok else '(offset not determined)'}")
