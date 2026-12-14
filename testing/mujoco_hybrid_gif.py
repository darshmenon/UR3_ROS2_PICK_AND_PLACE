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
sys.path.insert(0, "ur_force_control"); sys.path.insert(0, "testing")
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
rows, qlog = [], []
SLIDE, T_SLIDE0, T_SLIDE1, T_END = 0.04, 2.0, 7.0, 8.0
for i in range(int(T_END / dt)):
    t = i * dt
    jacp = np.zeros((3, m.nv)); mujoco.mj_jacSite(m, d, jacp, None, sid)
    J = jacp[:, :6]
    x = d.site_xpos[sid].copy(); v = J @ d.qvel[:6]
    f_wall = np.array([0, 0, WALL_K * max(0.0, wall_z - x[2])])
    est = np.linalg.solve(J @ J.T + 0.05**2 * np.eye(3), J @ (tau_cmd - d.qfrc_bias[:6]))
    f_env_est = -cond.step(np.r_[est, 0, 0, 0], dt)[:3]
    ramp = np.clip((t - T_SLIDE0) / (T_SLIDE1 - T_SLIDE0), 0, 1)
    x_ref = x0 + np.array([SLIDE * ramp, 0, 0])
    if t < 1.0:
        target = x0 + np.array([0, 0, -0.005 * t]); adm.reset(target)
    else:
        adm.step(f_env_est - np.array([0, 0, des_press]), x_ref, dt); target = adm.pos
    tau_cmd = J.T @ (K @ (target - x) - D @ v) + d.qfrc_bias[:6]
    d.qfrc_applied[:6] = tau_cmd + J.T @ f_wall
    mujoco.mj_step(m, d)
    rows.append((t, f_wall[2], 1000 * (x[0] - x0[0]), 1000 * (x_ref[0] - x0[0])))
    qlog.append(d.qpos[:6].copy())
r = np.array(rows)
print("z force 7-8 s: mean %.2f N; x travelled %.1f mm of %.0f" % (r[r[:, 0] > 7, 1].mean(), r[-1, 2], 1000 * SLIDE))

# ---- render: arm on top, graph below with a moving cursor
from PIL import Image, ImageDraw, ImageFont
import ur3_visual_model as uvm
vm = uvm.load(wall_z=wall_z, wall_xy=(x0[0] + SLIDE / 2, x0[1])); vd = mujoco.MjData(vm)
AW, AH, GH = 960, 600, 360
rend = mujoco.Renderer(vm, AH, AW)
cam = mujoco.MjvCamera()
cam.lookat[:] = np.array([x0[0] * 0.6, x0[1] * 0.6, 0.17]); cam.distance = 0.8; cam.azimuth = 125; cam.elevation = -15
f_big, f_small = ImageFont.load_default(size=26), ImageFont.load_default(size=18)
INK, GRID, BLUE, ORANGE, GREY = (30, 32, 40), (215, 218, 224), (31, 119, 180), (214, 95, 20), (120, 124, 132)
PL, PR = 78, 30
panels = [("wall force on tool, z (N)  [force-controlled, target 5 N]", 1, (0, 12), BLUE, 5.0),
          ("tool position along x (mm)  [position-controlled]", 2, (-5, 45), ORANGE, None)]
def draw_panel(dr, y0, y1, title, col, lim, color, target, tcur):
    dr.text((PL, y0 - 26), title, fill=INK, font=f_small)
    X = lambda tt: PL + (AW - PL - PR) * tt / T_END
    Y = lambda vv: y1 - (y1 - y0) * (vv - lim[0]) / (lim[1] - lim[0])
    for tick in np.linspace(lim[0], lim[1], 6 if lim[1] == 45 else 5):
        dr.line([(PL, Y(tick)), (AW - PR, Y(tick))], fill=GRID); dr.text((PL - 8, Y(tick) - 9), "%g" % round(tick, 1), fill=GREY, font=f_small, anchor="ra")
    if target is not None:
        dr.line([(PL, Y(target)), (AW - PR, Y(target))], fill=GREY, width=2)
    else:
        dr.line([(X(rr), Y(v)) for rr, v in zip(r[:, 0][::10], r[:, 3][::10])], fill=GREY, width=2)   # reference ramp
    pts = [(X(rr), Y(v)) for rr, v in zip(r[:, 0][::10], r[:, col][::10]) if rr <= tcur]
    if len(pts) > 1:
        dr.line(pts, fill=color, width=3)
    dr.line([(X(tcur), y0), (X(tcur), y1)], fill=INK, width=1)
    dr.rectangle([PL, y0, AW - PR, y1], outline=GRID)
frames = []
step = int(0.06 / dt)
for i in range(0, len(qlog), step):
    tcur = i * dt
    uvm.set_q(vm, vd, qlog[i]); rend.update_scene(vd, cam)
    im = Image.new("RGB", (AW, AH + GH), (255, 255, 255)); im.paste(Image.fromarray(rend.render()), (0, 0))
    dr = ImageDraw.Draw(im)
    ph = "approach" if tcur < 1 else ("press, hold 5 N" if tcur < T_SLIDE0 else ("press + slide in x" if tcur < T_SLIDE1 else "hold"))
    dr.text((18, 12), "hybrid force/position   t %.1f s   %s" % (tcur, ph), fill=INK, font=f_big)
    draw_panel(dr, AH + 34, AH + 160, panels[0][0], 1, panels[0][2], panels[0][3], panels[0][4], tcur)
    draw_panel(dr, AH + 214, AH + 330, panels[1][0], 2, panels[1][2], panels[1][3], panels[1][4], tcur)
    dr.text((AW // 2, AH + GH - 22), "time (s), 0 to %.0f" % T_END, fill=GREY, font=f_small, anchor="ma")
    frames.append(im.quantize(colors=96, method=Image.Quantize.MEDIANCUT))
out = sys.argv[sys.argv.index("--gif") + 1] if "--gif" in sys.argv else "hybrid_motion.gif"
frames[0].save(out, save_all=True, append_images=frames[1:], duration=60, loop=0, optimize=True)
print("wrote", out, len(frames), "frames", round(os.path.getsize(out) / 1e6, 1), "MB")
