"""Run with python3.12 (has mujoco): python3.12 testing/mujoco_admittance_loop.py
MuJoCo closed loop: Cartesian impedance + gravity comp + wrench estimate + filter + admittance, tool pressing a spring wall."""
import sys
import numpy as np
import mujoco
sys.path.insert(0, "ur_force_control")
from ur_force_control.admittance import Admittance
from ur_force_control.wrench_conditioner import WrenchConditioner

m = mujoco.MjModel.from_xml_path("ur_rl_training/models/ur3/ur3.xml")
m.dof_damping[:] = 0
m.actuator_gear[:] = 0     # model has position actuators; drive by qfrc_applied only
dt = m.opt.timestep = 0.002
d = mujoco.MjData(m)
q0 = np.array([0, -1.2, 1.6, -1.9, -1.57, 0.0])
d.qpos[:6] = q0
mujoco.mj_forward(m, d)
sid = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, "attachment_site")
x0 = d.site_xpos[sid].copy()
wall_z = x0[2] - 0.02          # wall 2 cm below the tool, spring 20 kN/m
WALL_K = 20000.0
K = np.diag([800.0] * 3); D = np.diag([60.0] * 3)
des_press = 5.0
adm = Admittance(max_speed=0.02, damping=np.full(3, 150.0)); adm.reset(x0)
cond = WrenchConditioner(cutoff_hz=5.0, deadband=(0.5,) * 3 + (1e9,) * 3)
x_ref = x0 - np.array([0, 0, 0.05])      # reference below the wall: 5 N is added through the force bias below
rows = []
tau_cmd = np.zeros(6)
for i in range(int(8.0 / dt)):
    t = i * dt
    jacp = np.zeros((3, m.nv)); mujoco.mj_jacSite(m, d, jacp, None, sid)
    J = jacp[:, :6]
    x = d.site_xpos[sid].copy(); v = J @ d.qvel[:6]
    pen = max(0.0, wall_z - x[2])
    f_wall = np.array([0, 0, WALL_K * pen])              # force of the environment on the tool
    # estimate: tau_cmd - g = -J^T F_env  ->  F_est = pinv(J^T) (tau_cmd - g) = force the tool applies
    lam = 0.05
    JT = J.T
    est = np.linalg.solve(J @ J.T + lam**2 * np.eye(3), J @ (tau_cmd - d.qfrc_bias[:6]))
    raw = np.r_[est, 0, 0, 0]
    filt = cond.step(raw, dt)[:3]
    f_env_est = -filt                                    # sign: environment on tool
    if t < 1.0:                                          # free-space approach: go down at 5 mm/s
        target = x0 + np.array([0, 0, -0.005 * t])
        adm.reset(target)
    else:                                                # admittance: wanted force 5 N, error drives target
        err = f_env_est - np.array([0, 0, des_press])    # env pushes up (+z) 5 N when pressing as wanted
        adm.step(err, adm.pos, dt)                       # pure admittance on the force error
        target = adm.pos
    F = K @ (target - x) - D @ v
    tau_cmd = J.T @ F + d.qfrc_bias[:6]
    d.qfrc_applied[:6] = tau_cmd
    d.xfrc_applied[:] = 0
    # apply the wall force at the site through the Jacobian, as a joint torque
    d.qfrc_applied[:6] += J.T @ f_wall
    mujoco.mj_step(m, d)
    rows.append((t, f_wall[2], f_env_est[2], x[2] - x0[2]))
r = np.array(rows)
np.save("/tmp/mujoco_admittance_loop.npy", r)
late = r[r[:, 0] > 6.0]
print("true wall force 6-8 s: mean %.2f N std %.2f; estimate mean %.2f N" % (late[:, 1].mean(), late[:, 1].std(), late[:, 2].mean()))
print("peak true force %.2f N at t=%.2f s; tool depth %.1f mm" % (r[:, 1].max(), r[r[:, 1].argmax(), 0], 1000 * (r[-1, 3] - (wall_z - x0[2]))))
