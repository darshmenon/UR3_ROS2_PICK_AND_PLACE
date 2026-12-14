"""Hybrid force/position in the MuJoCo closed loop: z force-controlled (5 N), x position-controlled (slides 40 mm).
Run with python3.12 (has mujoco): python3.12 testing/mujoco_admittance_loop.py [--gif out.gif]
--gif films the run (software rendering, MUJOCO_GL=osmesa is set automatically): arm, the wall, and the true / estimated force.
MuJoCo closed loop: Cartesian impedance + gravity comp + wrench estimate + filter + admittance, tool pressing a spring wall."""
import os
import sys
import numpy as np
REC = False
if REC:
    os.environ.setdefault("MUJOCO_GL", "osmesa")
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
adm = Admittance(selection=np.array([0.0, 0.0, 1.0]), max_speed=float(os.environ.get("ADM_MAX_SPEED", 0.02)), damping=np.full(3, float(os.environ.get("ADM_DAMPING", 150.0)))); adm.reset(x0)
cond = WrenchConditioner(cutoff_hz=5.0, deadband=(0.5,) * 3 + (1e9,) * 3)
x_ref = x0 - np.array([0, 0, 0.05])      # reference below the wall: 5 N is added through the force bias below
rows = []
frames = []
if REC:
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.load_default(size=32)
    gif_path = sys.argv[sys.argv.index("--gif") + 1]
    sys.path.insert(0, "testing")
    import ur3_visual_model as uvm
    vm = uvm.load(wall_z=wall_z, wall_xy=(x0[0], x0[1])); vd = mujoco.MjData(vm)
    rend = mujoco.Renderer(vm, 960, 1280)
    cam = mujoco.MjvCamera()
    cam.lookat[:] = np.array([x0[0] * 0.55, x0[1] * 0.55, 0.17]); cam.distance = 0.8; cam.azimuth = 125; cam.elevation = -15
tau_cmd = np.zeros(6)
rows = []
SLIDE, T_SLIDE0, T_SLIDE1 = 0.04, 2.0, 7.0
for i in range(int(8.0 / dt)):
    t = i * dt
    jacp = np.zeros((3, m.nv)); mujoco.mj_jacSite(m, d, jacp, None, sid)
    J = jacp[:, :6]
    x = d.site_xpos[sid].copy(); v = J @ d.qvel[:6]
    pen = max(0.0, wall_z - x[2])
    f_wall = np.array([0, 0, WALL_K * pen])
    est = np.linalg.solve(J @ J.T + 0.05**2 * np.eye(3), J @ (tau_cmd - d.qfrc_bias[:6]))
    f_env_est = -cond.step(np.r_[est, 0, 0, 0], dt)[:3]
    ramp = np.clip((t - T_SLIDE0) / (T_SLIDE1 - T_SLIDE0), 0, 1)
    x_ref = x0 + np.array([SLIDE * ramp, 0, 0])
    if t < 1.0:
        target = x0 + np.array([0, 0, -0.005 * t]); adm.reset(target)
    else:
        err = f_env_est - np.array([0, 0, des_press])
        adm.step(err, x_ref, dt)
        target = adm.pos
    F = K @ (target - x) - D @ v
    tau_cmd = J.T @ F + d.qfrc_bias[:6]
    d.qfrc_applied[:6] = tau_cmd + J.T @ f_wall
    mujoco.mj_step(m, d)
    rows.append((t, f_wall[2], f_env_est[2], x[0] - x0[0], x[2] - x0[2], x_ref[0] - x0[0]))
r = np.array(rows)
late = r[r[:, 0] > 7.0]
print("z force 7-8 s: true mean %.2f N std %.2f; estimate mean %.2f N" % (late[:, 1].mean(), late[:, 1].std(), late[:, 2].mean()))
print("peak z force %.2f N; x travelled %.1f mm of %.0f; x tracking error at end %.2f mm" % (r[:, 1].max(), 1000 * r[-1, 3], 1000 * SLIDE, 1000 * (r[-1, 5] - r[-1, 3])))
