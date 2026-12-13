"""Two UR3 arms servo to the two ends of a bar, grasp it and lift it together (MuJoCo, no Gazebo, no camera).

Run with python3.12 (has mujoco):  /usr/bin/python3.12 testing/mujoco_dual_lift.py [--gif out.gif] [--seed N] [--noise 0.002]

The marker positions are the true bar-end points plus Gaussian noise, so this tests the servo, grasp and lift logic with
the same ROS-free modules the Gazebo nodes use (ur_visual_servo.dual_servo, kalman, dls_ik); it does not test camera
detection. Prints PASS/FAIL against the rule in RULE below, declared before the runs.
"""
import argparse
import os
import re
import sys

import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument("--gif", default="")
ap.add_argument("--seed", type=int, default=0)
ap.add_argument("--noise", type=float, default=0.002, help="marker position noise, metres (std)")
ap.add_argument("--jitter", type=float, default=0.0, help="random bar x/y offset, +- metres (arms start over the nominal pose)")
ap.add_argument("--no-grip", action="store_true", help="negative control: never close the fingers (must FAIL)")
ap.add_argument("--handover", action="store_true", help="after the lift the left hand lets go and retreats, the right hand carries the bar down and sets it on the table")
ap.add_argument("--lift", type=float, default=0.10)
args = ap.parse_args()
if args.gif:
    os.environ.setdefault("MUJOCO_GL", "osmesa")
import mujoco  # noqa: E402

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(REPO, "ur_visual_servo"))
from ur_visual_servo.dual_servo import ArmModel, ArmServo, DualServo  # noqa: E402
from ur_visual_servo.pbvs import rotation_error  # noqa: E402

RULE = "bar rises >= 0.08 m, tilt < 15 deg, bar xy drift < 0.05 m, both fingers closed on the bar (gap 0.03-0.07 m)"
BAR_HALF = (0.025, 0.13, 0.025)       # x (width), y (length), z
END_Y = 0.10                          # hands grip 3 cm in from each bar end
BASE_Y = 0.28                         # arm bases at (0, +-BASE_Y)
TCP_LOCAL_Z = 0.10                    # tcp point along the tool axis, between the finger tips and the palm


def arm_xml(side, y):
    src = open(os.path.join(REPO, "ur_rl_training/models/ur3/ur3.xml")).read()
    body = re.search(r'(<body name="base".*</body>)\s*</worldbody>', src, re.S).group(1)
    acts = re.search(r"<actuator>(.*?)</actuator>", src, re.S).group(1)
    body = re.sub(r'name="([^"]+)"', lambda m: f'name="{side}_{m.group(1)}"', body)
    acts = re.sub(r'(name|joint)="([^"]+)"', lambda m: f'{m.group(1)}="{side}_{m.group(2)}"', acts)
    # gripper on wrist_3 at the attachment-site pose: local z along the tool, fingers open along local y
    grip = f"""
    <body name="{side}_grip" pos="0 0.0819 0" quat="-1 1 0 0">
      <geom type="box" size="0.045 0.07 0.012" pos="0 0 0.02" rgba="0.2 0.2 0.2 1" mass="0.3"/>
      <site name="{side}_tcp" pos="0 0 {TCP_LOCAL_Z}" size="0.004" rgba="1 0 0 1"/>
      <body name="{side}_f1" pos="0 0.065 0.075">
        <joint name="{side}_f1" type="slide" axis="0 -1 0" range="0 0.06" damping="20"/>
        <geom type="box" size="0.02 0.008 0.045" friction="2 0.02 0.01" condim="4" rgba="0.8 0.8 0.8 1" mass="0.05"/>
      </body>
      <body name="{side}_f2" pos="0 -0.065 0.075">
        <joint name="{side}_f2" type="slide" axis="0 1 0" range="0 0.06" damping="20"/>
        <geom type="box" size="0.02 0.008 0.045" friction="2 0.02 0.01" condim="4" rgba="0.8 0.8 0.8 1" mass="0.05"/>
      </body>
    </body>"""
    body = body.replace(f'<site name="{side}_attachment_site"', grip + f'\n<site name="{side}_attachment_site"', 1)
    return f'<body name="{side}_mount" pos="0 {y} 0">{body}</body>', acts


def build_xml():
    src = open(os.path.join(REPO, "ur_rl_training/models/ur3/ur3.xml")).read()
    DEFAULTS = re.search(r"<default>.*?</default>\s*(?=<worldbody>)", src, re.S).group(0)
    lb, la = arm_xml("left", BASE_Y)
    rb, ra = arm_xml("right", -BASE_Y)
    fing = "".join(f'<position name="{s}_{f}" joint="{s}_{f}" kp="600" ctrlrange="0 0.06" forcerange="-40 40"/>'
                   for s in ("left", "right") for f in ("f1", "f2"))
    return f"""<mujoco model="dual_ur3_lift">
  <compiler angle="radian" autolimits="true"/>
  <option timestep="0.002" integrator="implicitfast" gravity="0 0 -9.81"/>
  <visual><global offwidth="1280" offheight="720"/></visual>
  {DEFAULTS}
  <asset><texture type="skybox" builtin="gradient" rgb1="0.8 0.9 1" rgb2="0.9 0.9 0.9" width="64" height="64"/></asset>
  <worldbody>
    <light pos="0.3 0 2" dir="0 0 -1"/>
    <geom name="floor" type="plane" size="2 2 0.1" rgba="0.78 0.74 0.66 1" friction="1 0.005 0.0001"/>
    {lb}
    {rb}
    <body name="bar" pos="0.30 0 {BAR_HALF[2]}">
      <freejoint name="bar_free"/>
      <geom type="box" size="{BAR_HALF[0]} {BAR_HALF[1]} {BAR_HALF[2]}" mass="0.3" friction="1.5 0.02 0.001" condim="4" rgba="0.9 0.4 0.2 1"/>
    </body>
  </worldbody>
  <actuator>{la}{ra}{fing}</actuator>
</mujoco>"""


m = mujoco.MjModel.from_xml_string(build_xml())
d = mujoco.MjData(m)
rng = np.random.default_rng(args.seed)
J_NAMES = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]
SIDES = ("left", "right")
qadr = {s: [m.jnt_qposadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, f"{s}_{j}")] for j in J_NAMES] for s in SIDES}
dadr = {s: [m.jnt_dofadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, f"{s}_{j}")] for j in J_NAMES] for s in SIDES}
tcp = {s: mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, f"{s}_tcp") for s in SIDES}
act = {s: [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, f"{s}_{n}") for n in
           ("shoulder_pan", "shoulder_lift", "elbow", "wrist_1", "wrist_2", "wrist_3")] for s in SIDES}
fact = {s: [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, f"{s}_{f}") for f in ("f1", "f2")] for s in SIDES}
fq = {s: [m.jnt_qposadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, f"{s}_{f}")] for f in ("f1", "f2")] for s in SIDES}
bar_body = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, "bar")
bar_q = m.jnt_qposadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, "bar_free")]
scratch = mujoco.MjData(m)             # model queries at hypothetical joint values
LOW = np.full(6, -2 * np.pi); UP = np.full(6, 2 * np.pi)
R_DES = np.array([[0.0, 1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, -1.0]])   # tool z down, finger axis (tool y) along world x


def kin(s, q):
    scratch.qpos[:] = d.qpos
    scratch.qpos[qadr[s]] = q
    mujoco.mj_kinematics(m, scratch)
    mujoco.mj_comPos(m, scratch)
    jp, jr = np.zeros((3, m.nv)), np.zeros((3, m.nv))
    mujoco.mj_jacSite(m, scratch, jp, jr, tcp[s])
    cols = dadr[s]
    return scratch.site_xpos[tcp[s]].copy(), scratch.site_xmat[tcp[s]].reshape(3, 3).copy(), jp[:, cols], jr[:, cols]


def arm_model(s):
    return ArmModel(tcp=lambda q: kin(s, q)[0], jacobian=lambda q: kin(s, q)[2], lower=LOW, upper=UP,
                    rot_error=lambda q: rotation_error(kin(s, q)[1], R_DES),
                    jacobian6=lambda q: np.vstack([kin(s, q)[2], kin(s, q)[3]]))


def ik(s, target, q0):
    """6D damped least squares to a tool-down pose at `target` (used only to place the arm at its start)."""
    q = np.array(q0, float)
    for _ in range(400):
        p, R, jp, jr = kin(s, q)
        e = np.concatenate([target - p, rotation_error(R, R_DES)])
        if np.linalg.norm(e[:3]) < 1e-4 and np.linalg.norm(e[3:]) < 1e-3:
            break
        J = np.vstack([jp, jr])
        q += J.T @ np.linalg.solve(J @ J.T + 1e-3 * np.eye(6), e) * 0.5
    return q, float(np.linalg.norm(e[:3])), float(np.linalg.norm(e[3:]))


def bar_pose():
    return d.xpos[bar_body].copy(), d.xmat[bar_body].reshape(3, 3).copy()


def marker(side):
    """Noisy true marker position: top-surface point 0.10 m from the bar end on this arm's side."""
    p, R = bar_pose()
    sgn = 1.0 if side == "left" else -1.0
    return p + R @ np.array([0.0, sgn * END_Y, BAR_HALF[2]]) + rng.normal(0, args.noise, 3)


def tilt_deg():
    _, R = bar_pose()
    return float(np.degrees(np.arccos(np.clip(R[2, 2], -1, 1))))


if args.jitter > 0:
    d.qpos[bar_q:bar_q + 2] += rng.uniform(-args.jitter, args.jitter, 2)
# ---- start: both arms above their bar ends, fingers open
HOVER = 0.12
for s in SIDES:
    sgn = 1.0 if s == "left" else -1.0
    q0 = np.array([np.arctan2(0.0, 0.3) - 1.57 * sgn, -1.2, 1.6, -1.9, -1.57, 0.0])
    best = None
    for pan in np.linspace(-3.0, 3.0, 13):
        for wr3 in (0.0, 1.57, -1.57, 3.14):
            seed = np.array([pan, -1.2, 1.6, -1.9, -1.57, wr3])
            q, ep, er = ik(s, np.array([0.30, sgn * END_Y, BAR_HALF[2] * 2 + HOVER + 0.05]), seed)
            if ep < 2e-3 and er < 1e-2 and (best is None or np.abs(q).sum() < np.abs(best).sum()):
                best = q
    if best is None:
        sys.exit(f"no tool-down start pose found for the {s} arm")
    d.qpos[qadr[s]] = best
    d.ctrl[act[s]] = best
    d.ctrl[fact[s]] = 0.0
mujoco.mj_forward(m, d)

arms = [ArmServo(arm_model(s), hover=(0.0, 0.0, HOVER), v_max=0.10) for s in SIDES]


def tip_gap(ql, qr):
    return float(np.linalg.norm(kin("left", ql)[0] - kin("right", qr)[0]))


servo = DualServo(arms[0], arms[1], min_distance=tip_gap, distance_threshold=0.10, distance_stop=0.05)
for s, a in zip(SIDES, arms):
    for _ in range(10):
        a.observe(marker(s))

DT = 0.02
SUB = int(round(DT / m.opt.timestep))
qcmd = {s: d.qpos[qadr[s]].copy() for s in SIDES}
frames = []
if args.gif:
    from PIL import Image
    sys.path.insert(0, os.path.join(REPO, "testing"))
    import ur3_visual_model as uvm
    vm = mujoco.MjModel.from_xml_string(uvm.dual_mjcf(BASE_Y, BAR_HALF))
    vd = mujoco.MjData(vm)
    rend = mujoco.Renderer(vm, 540, 960)
    cam = mujoco.MjvCamera()
    cam.lookat[:] = [0.22, 0.0, 0.15]; cam.distance = 1.25; cam.azimuth = 145; cam.elevation = -18
    v_joint = {s: [vm.jnt_qposadr[mujoco.mj_name2id(vm, mujoco.mjtObj.mjOBJ_JOINT, f"{s}_{j}")] for j in J_NAMES] for s in SIDES}
    mocap = {n: (vm.body_mocapid[mujoco.mj_name2id(vm, mujoco.mjtObj.mjOBJ_BODY, n)], mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, n))
             for n in ["bar"] + [f"{s}_{b}" for s in SIDES for b in ("grip", "f1", "f2")]}

    def render_frame():
        for s in SIDES:
            vd.qpos[v_joint[s]] = d.qpos[qadr[s]]
        for mid, pid in mocap.values():
            vd.mocap_pos[mid] = d.xpos[pid]
            vd.mocap_quat[mid] = d.xquat[pid]
        mujoco.mj_forward(vm, vd)
        rend.update_scene(vd, cam)
        return rend.render().copy()


def step(n=1):
    for _ in range(n):
        for _ in range(SUB):
            mujoco.mj_step(m, d)
    if args.gif and int(d.time / DT) % 3 == 0:
        frames.append(render_frame())


def servo_until(label, seconds, observe=True, done_mm=4.0):
    n = int(seconds / DT)
    for i in range(n):
        ql, qr = d.qpos[qadr["left"]].copy(), d.qpos[qadr["right"]].copy()
        if observe:
            for s, a in zip(SIDES, arms):
                a.observe(marker(s))
        dql, dqr, info = servo.step(ql, qr, DT)
        for s, dq in (("left", dql), ("right", dqr)):
            qcmd[s] = qcmd[s] + dq * DT
            d.ctrl[act[s]] = qcmd[s]
        step()
        e = [np.linalg.norm(a.error(q)) * 1000 for a, q in zip(arms, (d.qpos[qadr["left"]], d.qpos[qadr["right"]]))]
        if max(e) < done_mm:
            break
    print(f"{label}: error L {e[0]:.1f} R {e[1]:.1f} mm after {(i + 1) * DT:.1f} s, gap {info['distance'] * 1000:.0f} mm, "
          f"bar z {bar_pose()[0][2]:.3f}")
    return max(e)


p0, _ = bar_pose()
step(25)
print("start: bar", p0.round(3), "tool tilt ok; hover error check")
servo_until("hover", 8.0)
for a in arms:                                   # descend: tcp to the bar mid-height (marker is on the top surface)
    a.hover = np.array([0.0, 0.0, -BAR_HALF[2]])
servo_until("descend", 10.0, done_mm=5.0)
tip_z = [kin(s, d.qpos[qadr[s]])[0][2] for s in SIDES]
print("tcp z at grasp", np.round(tip_z, 3), "bar centre z", round(float(bar_pose()[0][2]), 3))

for s in SIDES:                                  # close the fingers
    d.ctrl[fact[s]] = 0.0 if args.no_grip else 0.06
step(int(1.5 / DT))
gaps = {s: float(sum(d.qpos[fq[s]]) * 0 + (0.13 - d.qpos[fq[s][0]] - d.qpos[fq[s][1]])) for s in SIDES}
print("finger gaps (m)", {k: round(v, 3) for k, v in gaps.items()})

for a in arms:                                   # lift: keep the last marker estimate, raise the target
    a.hover = np.array([0.0, 0.0, -BAR_HALF[2] + args.lift])
servo_until("lift", 8.0, observe=False, done_mm=3.0)
step(int(1.0 / DT))

p1, _ = bar_pose()
if args.handover:
    print("--- handover: left lets go and retreats, right carries the bar down")
    d.ctrl[fact["left"]] = 0.0
    step(int(1.0 / DT))
    pl, _ = bar_pose()
    print(f"after left release: bar z {pl[2]:.3f}, tilt {tilt_deg():.1f} deg")
    arms[0].hover = np.array([0.0, 0.0, -BAR_HALF[2] + args.lift + 0.15])
    servo_until("left retreat", 5.0, observe=False, done_mm=5.0)
    held = bar_pose()[0][2] - p0[2] >= 0.06 and tilt_deg() < 25.0
    print(f"right alone holds: bar rise {(bar_pose()[0][2] - p0[2]) * 1000:.0f} mm, tilt {tilt_deg():.1f} deg -> {'OK' if held else 'DROPPED'}")
    arms[1].hover = np.array([0.0, 0.0, -BAR_HALF[2] + 0.004])
    servo_until("right sets bar down", 8.0, observe=False, done_mm=4.0)
    d.ctrl[fact["right"]] = 0.0
    step(int(1.0 / DT))
    pf, _ = bar_pose()
    placed = held and pf[2] < p0[2] + 0.01 and tilt_deg() < 10.0
    print(f"HANDOVER bar z {pf[2]:.3f} (start {p0[2]:.3f}), tilt {tilt_deg():.1f} deg, moved {np.linalg.norm(pf[:2] - p0[:2]) * 1000:.0f} mm: {'PASS' if placed else 'FAIL'}")
    p1 = pl
rise, drift, tilt = float(p1[2] - p0[2]), float(np.linalg.norm(p1[:2] - p0[:2])), tilt_deg()
ok_grip = all(0.03 <= g <= 0.07 for g in gaps.values())
passed = rise >= 0.08 and tilt < 15.0 and drift < 0.05 and ok_grip
print(f"RESULT rise {rise * 1000:.0f} mm, tilt {tilt:.1f} deg, drift {drift * 1000:.0f} mm, grip ok {ok_grip}: "
      f"{'PASS' if passed else 'FAIL'}   (rule: {RULE})")

if args.gif and frames:
    Image.fromarray(frames[0]).save(args.gif.replace(".gif", "_first.png"))
    pil = [Image.fromarray(f) for f in frames]
    pil[0].save(args.gif, save_all=True, append_images=pil[1:], duration=60, loop=0, optimize=True)
    print("wrote", args.gif, len(pil), "frames")
sys.exit(0 if passed else 1)
