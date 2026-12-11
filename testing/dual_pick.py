#!/usr/bin/env python3
"""Pick named objects with the dual-arm UR3 in Gazebo, one at a time: find each from a depth point cloud, decide from
its shape where to grip (two hands for long objects, one for short ones), lift it, hold it in the air and measure slip.

    python3 testing/dual_pick.py cylinder
    python3 testing/dual_pick.py cylinder cube can --hold 20
    python3 testing/dual_pick.py bar cylinder --staggered --record-dir logs/dual_gifs

Source ROS and the workspace first. Positions are printed against Gazebo ground truth.
"""
import argparse
import os
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "testing"), str(REPO / "ur_dual_coordination"), str(REPO / "ur_perception")]
from doctor_run import score_hold  # noqa: E402
import benchmark_grippers as bench  # noqa: E402
import dual_sim_test as dst  # noqa: E402
from ur_dual_coordination.shape_grasp import Grasp, classify, plan_grasp, segment  # noqa: E402

TABLE_Z = 1.055          # work table top, world frame
MOUNT_Z = 1.015          # the kinematic model's origin sits this far above the world origin
# gripper: (pad centre below tool0 when closed on a ~5 cm object, close command, finger joint). The pads swing down as they close.
GRIPPERS = {"onrobot_rg2": (0.197, 1.3, "gripper_joint"), "robotiq_2f_85": (0.152, 0.8, "finger_joint")}
PAD, FINGER = 0.197, "gripper_joint"      # set from --gripper
TILT = np.radians(30.0)  # hands lean back towards their own bases: upright they reach only a few cm up, at 30 deg over 20 cm
HOVER, LIFT = 0.08, 0.08     # the RG2 is long: higher than this the UR3 cannot reach with a tool-down hand
CAM = np.array([0.35, 0.0, 1.80])

# name: (geometry, size, height of the centre above the table, mass). A "rod" is a cylinder lying along y.
OBJECTS = {
    # long: both hands
    "bar": ("box", (0.04, 0.26, 0.04), 0.020, 0.08),
    "cylinder": ("rod", (0.02, 0.26), 0.020, 0.08),
    "thin_bar": ("box", (0.03, 0.24, 0.035), 0.0175, 0.05),
    "thick_rod": ("rod", (0.024, 0.24), 0.024, 0.09),
    # short: one hand
    "cube": ("box", (0.04, 0.04, 0.04), 0.020, 0.05),
    "small_cube": ("box", (0.03, 0.03, 0.03), 0.015, 0.03),
    "brick": ("box", (0.035, 0.09, 0.035), 0.0175, 0.05),
    "tall_block": ("box", (0.035, 0.035, 0.07), 0.035, 0.05),
    "can": ("cylinder", (0.022, 0.08), 0.040, 0.06),
    "puck": ("cylinder", (0.025, 0.035), 0.0175, 0.05),
    "marker": ("rod", (0.016, 0.12), 0.016, 0.03),
    "ball": ("sphere", (0.024,), 0.024, 0.04),
    "wide_box": ("box", (0.09, 0.26, 0.04), 0.020, 0.10),      # wider than the gripper: should be refused
}


def object_sdf(name, x, y, yaw):
    kind, size, zc, mass = OBJECTS[name]
    roll = 0.0
    if kind == "box":
        geom = "<box><size>%g %g %g</size></box>" % size
    elif kind in ("cylinder", "rod"):
        geom = "<cylinder><radius>%g</radius><length>%g</length></cylinder>" % size
        roll = 1.5708 if kind == "rod" else 0.0
    else:
        geom = "<sphere><radius>%g</radius></sphere>" % size
    i = mass * max(size) ** 2 / 12
    color = "<ambient>0.9 0.2 0.1 1</ambient><diffuse>0.9 0.2 0.1 1</diffuse>"
    return (f"<sdf version='1.9'><model name='{name}'><pose>{x} {y} {TABLE_Z + zc + 0.002} {roll} 0 {yaw}</pose><link name='l'>"
            f"<inertial><mass>{mass}</mass><inertia><ixx>{i:.2e}</ixx><iyy>{i:.2e}</iyy><izz>{i:.2e}</izz></inertia></inertial>"
            f"<collision name='c'><geometry>{geom}</geometry><surface><friction><ode><mu>4</mu><mu2>4</mu2></ode>"
            f"<bullet><friction>4</friction><friction2>4</friction2><rolling_friction>0.01</rolling_friction></bullet>"
            f"<torsional><coefficient>1</coefficient><patch_radius>0.02</patch_radius></torsional></friction></surface></collision>"
            f"<visual name='v'><geometry>{geom}</geometry><material>{color}</material></visual></link></model></sdf>")


CAMERA_SDF = (f"<sdf version='1.9'><model name='overhead_cam'><static>true</static><pose>{CAM[0]} {CAM[1]} {CAM[2]} 0 1.5708 0</pose>"
              "<link name='l'><sensor name='d' type='depth_camera'><always_on>1</always_on><update_rate>5</update_rate>"
              "<topic>overhead/depth</topic><camera><horizontal_fov>1.0</horizontal_fov><image><width>640</width><height>480</height>"
              "<format>R_FLOAT32</format></image><clip><near>0.1</near><far>3</far></clip></camera></sensor></link></model></sdf>")


def gz_remove(name):
    subprocess.run(["gz", "service", "-s", "/world/default/remove", "--reqtype", "gz.msgs.Entity", "--reptype", "gz.msgs.Boolean",
                    "--timeout", "5000", "--req", f'name: "{name}" type: MODEL'], check=False, capture_output=True)


def truth(name):
    bench.OBJECT = name
    p = bench.object_pose()
    return None if p is None else np.array(p)


class Robot:
    def __init__(self, node, dual):
        from sensor_msgs.msg import JointState, PointCloud2
        from trajectory_msgs.msg import JointTrajectory
        self.node, self.dual, self.js, self.cloud = node, dual, dst.JS, None
        self.pubs = {s: node.create_publisher(JointTrajectory, f"/{s}_arm_controller/joint_trajectory", 10) for s in ("left", "right")}
        node.create_subscription(JointState, "/joint_states", lambda m: self.js.update(zip(m.name, m.position)), 5)
        node.create_subscription(PointCloud2, "/overhead/depth/points", lambda m: setattr(self, "cloud", m), 2)

    def cols(self, side):
        return self.dual.left_cols if side == "left" else self.dual.right_cols

    def measured(self):
        from ur_dual_coordination.kinematics import ARM_JOINTS
        return self.dual.q_from_dict({f"{s}_{j}": self.js[f"{s}_{j}"] for s in ("left", "right") for j in ARM_JOINTS})

    def hand(self, side):
        """tool0 position from the measured joints, world frame."""
        self.dual.update(self.measured())
        return self.dual.placement(self.dual.tool[side]).translation + np.array([0, 0, MOUNT_Z])

    def move(self, waypoints, step, what, watch=None, patience=None, max_joint_speed=0.5):
        """Both arms follow the same timed waypoints; wait until they arrive.

        time_from_start uses the coordinator's adaptive horizon (max of the
        nominal step and 1.3 * joint_delta / max_joint_speed) so a large joint
        jump is not replaced before the arm arrives — the same stall that used
        to leave dual_sim_test's return ~30 mm short. Default speed 0.5 rad/s
        (not 1.0) so park→hover jumps get enough time under the UR3 effort limit.
        """
        from builtin_interfaces.msg import Duration
        from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint
        from ur_dual_coordination.kinematics import ARM_JOINTS
        q_prev = self.measured()
        times = []
        t = 0.0
        for q in waypoints:
            delta = float(np.max(np.abs(q - q_prev)))
            t += max(float(step), 1.3 * delta / max(max_joint_speed, 1e-3), 0.05)
            times.append(t)
            q_prev = q
        msgs = {}
        for side in ("left", "right"):
            m = JointTrajectory(joint_names=[f"{side}_{j}" for j in ARM_JOINTS])
            for q, t in zip(waypoints, times):
                m.points.append(JointTrajectoryPoint(positions=[float(q[c]) for c in self.cols(side)],
                                                     time_from_start=Duration(sec=int(t), nanosec=int((t % 1) * 1e9))))
            msgs[side] = m
        for side, m in msgs.items():
            self.pubs[side].publish(m)
        goal, err = waypoints[-1], 9.9
        end = time.time() + (patience or 40 + 15 * times[-1])
        while time.time() < end:
            err = max(float(np.abs(self.measured() - goal)[self.cols(s)].max()) for s in ("left", "right"))
            if watch:
                watch()
            if err < 0.025:
                return True
            time.sleep(0.5)
        gap = self.measured() - goal
        print(f"   {what}: arms stopped short, left {np.round(gap[self.cols('left')], 2)} right {np.round(gap[self.cols('right')], 2)} rad", flush=True)
        return False

    def points(self):
        """A fresh overhead cloud in the world frame."""
        self.cloud, end = None, time.time() + 60
        while self.cloud is None and time.time() < end:
            time.sleep(0.2)
        if self.cloud is None:
            # Bridge or camera model can vanish after a failed attempt; respawn once.
            dst.gz_create(CAMERA_SDF)
            end = time.time() + 30
            while self.cloud is None and time.time() < end:
                time.sleep(0.2)
        if self.cloud is None:
            raise RuntimeError("no point cloud from the overhead camera")
        m = self.cloud
        raw = np.frombuffer(bytes(m.data), np.uint8).reshape(-1, m.point_step)
        off = {f.name: f.offset for f in m.fields}
        x, y, z = (raw[:, off[k]:off[k] + 4].copy().view(np.float32)[:, 0] for k in "xyz")
        ok = np.isfinite(x) & np.isfinite(y) & np.isfinite(z)
        # sensor frame is x forward, y left, z up; the camera is pitched 90 deg to look straight down
        return np.c_[CAM[0] + z[ok], CAM[1] + y[ok], CAM[2] - x[ok]]


LEVEL = 0.008        # m one hand may rise ahead of the other before the leading arm is held back
GIVE_UP = 0.035      # m of height difference that no longer counts as holding it together


def along(path, s):
    """Joint position a fraction `s` (0..1) of the way along equally spaced waypoints."""
    x = min(max(s, 0.0), 1.0) * (len(path) - 1)
    i = min(int(x), len(path) - 2)
    return path[i] + (x - i) * (path[i + 1] - path[i])


def lift_together(robot, path, what, steps=14):
    """Both hands along `path` in small steps, going by what is measured: if one hand falls behind, the other is held
    back at the same height so they do not twist the object out of each other. Returns None, or why it gave up."""
    z0 = {s: robot.hand(s)[2] for s in ("left", "right")}
    plan = []                                    # planned height change of each hand at fine points of the path
    for s in np.linspace(0.0, 1.0, 101):
        robot.dual.update(along(path, s))
        plan.append({side: robot.dual.placement(robot.dual.tool[side]).translation[2] for side in z0})
    # 2 s nominal per step + long patience: the right wrist saturates at 12 Nm and needs time to catch up.
    step_t, patience = 2.0, 45
    for k in range(1, steps + 1):
        s = k / steps
        robot.move([along(path, s)], step_t, f"{what} step {k}", patience=patience)
        rise = {side: robot.hand(side)[2] - z0[side] for side in z0}
        lead = max(rise, key=lambda side: abs(rise[side]))
        lag = "right" if lead == "left" else "left"
        diff = abs(rise["left"] - rise["right"])
        if diff > LEVEL:
            held = min(range(101), key=lambda i: abs((plan[i][lead] - plan[0][lead]) - rise[lag])) / 100
            q = along(path, s).copy()
            q[robot.cols(lead)] = along(path, held)[robot.cols(lead)]
            print(f"   {what} step {k}: {lag} hand {1000 * diff:.0f} mm behind, holding the {lead} arm back", flush=True)
            robot.move([q], step_t, f"{what} level", patience=patience)
            diff = abs(float(robot.hand("left")[2] - z0["left"] - robot.hand("right")[2] + z0["right"]))
        lost = [side for side in z0 if robot.js.get(f"{side}_{FINGER}", 0.0) > 0.97 * dst.CLOSE_POS]
        if lost:
            return f"{' and '.join(lost)} hand closed on nothing during the {what}"
        if diff > GIVE_UP:
            return f"{lag} hand {1000 * diff:.0f} mm behind during the {what}"
    return None


def ensure_closed(robot, arms, retries=2, squeeze=1.5):
    """Close until each finger is holding (not open, not shut on air) and has stopped moving, then squeeze once harder
    so the grip is tight before the lift. Returns None or why it failed."""
    empty = 0.97 * dst.CLOSE_POS
    open_below = 0.08 * dst.CLOSE_POS
    steady = 0.01            # finger joint change over the 0.8 s window that counts as settled
    base_effort = dst.PICK_EFFORT
    try:
        for attempt in range(retries + 1):
            dst.close_grippers(robot.node, sides=tuple(arms))
            hist, end = [], time.time() + 4.0
            vals = {}
            while time.time() < end:
                time.sleep(0.2)
                vals = {s: robot.js.get(f"{s}_{FINGER}", float("nan")) for s in arms}
                if any(not np.isfinite(v) for v in vals.values()):
                    continue
                hist.append(dict(vals))
                holding = all(open_below < v < empty for v in vals.values())
                still = len(hist) > 4 and all(abs(vals[s] - hist[-5][s]) < steady for s in arms)
                if holding and still:
                    print("   grip settled: " + ", ".join(f"{s} finger {vals[s]:.2f}" for s in arms), flush=True)
                    if squeeze > 1.0:
                        dst.PICK_EFFORT = base_effort * squeeze
                        dst.close_grippers(robot.node, sides=tuple(arms))
                        dst.PICK_EFFORT = base_effort
                        vals = {s: robot.js.get(f"{s}_{FINGER}", float("nan")) for s in arms}
                        if not all(open_below < v < empty for v in vals.values()):
                            break        # squeezing slipped it out: treat as not settled and retry
                        print("   grip sure: squeezed at %.0f N, " % (base_effort * squeeze)
                              + ", ".join(f"{s} finger {vals[s]:.2f}" for s in arms), flush=True)
                    return None
            lost = [s for s, v in vals.items() if v >= empty]
            still_open = [s for s, v in vals.items() if v <= open_below]
            if lost:
                return f"{' and '.join(lost)} hand closed on nothing (finger >= {empty:.2f})"
            print(f"   grip not settled (open={still_open or '-'}), re-closing ({attempt + 1}/{retries})", flush=True)
        return "grippers never settled on the object"
    finally:
        dst.PICK_EFFORT = base_effort


def solve(dual, q_park, grasp, heights):
    """Joint waypoints putting each grasping hand `h` above its grip point; the other arm stays parked."""
    import pinocchio as pin
    from ur_dual_coordination.controller import reach_poses
    dual.update(q_park)
    parked = {s: dual.placement(dual.tool[s]).copy() for s in ("left", "right")}
    seed = q_park.copy()          # shoulder pans turned towards the table, so the solve does not run into a joint limit
    seed[dual.left_cols[0]], seed[dual.right_cols[0]] = -1.2, -2.45
    def approach(side):
        """Direction the fingers point: down, turned about the jaw axis so the wrist leans towards that arm's base."""
        j, down = grasp.jaw / np.linalg.norm(grasp.jaw), np.array([0.0, 0.0, -1.0])
        a = pin.AngleAxis(TILT, j).toRotationMatrix() @ down
        if -a[1] * (1 if side == "left" else -1) < 0:
            a = pin.AngleAxis(-TILT, j).toRotationMatrix() @ down
        return a

    best = None
    for signs in ((1, 1), (1, -1), (-1, 1), (-1, -1)):          # the gripper is symmetric: each hand may flip its jaws
        rots = {s: np.column_stack([np.cross(k * grasp.jaw, approach(s)), k * grasp.jaw, approach(s)])
                for s, k in zip(("left", "right"), signs)}

        def targets(h):
            t = dict(parked)
            for side, p in zip(grasp.arms, grasp.points):
                t[side] = pin.SE3(rots[side], p - PAD * approach(side) + np.array([0, 0, h - MOUNT_Z]))
            return t["left"], t["right"]
        start = q_park.copy()
        for side in grasp.arms:
            cols = dual.left_cols if side == "left" else dual.right_cols
            start[cols] = seed[cols]
        q, el, er = reach_poses(dual, start, *targets(heights[0]), iterations=800, q_ref=start, posture_gain=0.3)
        way, worst = [q], max(el, er)
        for h in heights[1:]:
            q, el, er = reach_poses(dual, q, *targets(h), iterations=300, q_ref=start, posture_gain=0.3)
            way.append(q)
            worst = max(worst, el, er)
        score = (worst > 0.01, float(np.abs(way[0] - start).sum()))
        if best is None or score < best[0]:
            best = (score, worst, way)
    return best[1], best[2]


class Recorder:
    """Saves captioned camera frames per object while `stage` is set, then turns each folder into a GIF."""

    def __init__(self, node, folder):
        from sensor_msgs.msg import Image
        self.folder, self.name, self.stage, self.image, self.n = Path(folder), None, None, None, 0
        node.create_subscription(Image, "/showcase_cam_dual/image", lambda m: setattr(self, "image", m), 2)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        import cv2
        while True:
            time.sleep(0.4)
            m, self.image = self.image, None
            if m is None or self.stage is None:
                continue
            im = cv2.cvtColor(np.frombuffer(m.data, np.uint8).reshape(m.height, m.width, 3), cv2.COLOR_RGB2BGR)
            cv2.rectangle(im, (0, 0), (im.shape[1], 54), (30, 30, 30), -1)
            cv2.putText(im, f"{self.name}: {self.stage}", (20, 38), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (255, 255, 255), 2, cv2.LINE_AA)
            (self.folder / self.name).mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(self.folder / self.name / f"f{self.n:05d}.png"), im)
            self.n += 1

    def gifs(self, names):
        for name in names:
            if (self.folder / name).is_dir():
                out = self.folder / f"{name}.gif"
                subprocess.run([sys.executable, str(REPO / "testing" / "make_gif.py"), str(self.folder / name), str(out),
                                "--width", "640", "--fps", "6", "--max-mb", "4"], check=False)


def merge(q_park, per_arm):
    """One 12-joint waypoint taking each arm's joints from its own solution."""
    dual, q = per_arm[0], q_park.copy()
    for side, sol in per_arm[1].items():
        cols = dual.left_cols if side == "left" else dual.right_cols
        q[cols] = sol[cols]
    return q


def short_of_table(waypoints, step=HOVER / 5):
    """The same descent ending ~8 mm higher, so a held object that slid a little is not driven into the table."""
    return waypoints[1:-1] + [waypoints[-2] + (waypoints[-1] - waypoints[-2]) * (1 - 0.008 / step)]


def rigid_path(dual, q_start, arms, q, frm, to, n=8):
    """Waypoints moving the grasping hands as one rigid body from offset/yaw `frm` to `to`, both relative to q_start."""
    import pinocchio as pin
    from ur_dual_coordination.controller import reach_poses
    dual.update(q_start)
    top = {s: dual.placement(dual.tool[s]).copy() for s in ("left", "right")}
    centre = np.mean([top[s].translation for s in arms], axis=0)
    way = []
    for k in range(1, n + 1):
        o, a = frm[0] + (k / n) * (to[0] - frm[0]), frm[1] + (k / n) * (to[1] - frm[1])
        rz = pin.rpy.rpyToMatrix(0.0, 0.0, a)
        goal = dict(top)
        for s in arms:
            goal[s] = pin.SE3(rz @ top[s].rotation, centre + o + rz @ (top[s].translation - centre))
        q, el, er = reach_poses(dual, q, goal["left"], goal["right"], iterations=250, q_ref=q, posture_gain=0.0)
        if max(el, er) > 0.01:
            raise ValueError(f"carry pose out of reach (residual {max(el, er):.3f})")
        way.append(q)
    return way


def raise_path(dual, q_top, arms, max_extra=0.12, step=0.02):
    """Waypoints going higher than the first lift, drifting back towards the bases, as far as the arms reach with one
    step to spare. Returns (waypoints, extra height)."""
    q, prev, path = q_top, np.zeros(3), []
    for z in np.arange(step, max_extra + step + 1e-9, step):
        to = np.array([-0.4 * z, 0.0, z])
        try:
            q = rigid_path(dual, q_top, arms, q, (prev, 0.0), (to, 0.0), n=1)[0]
        except ValueError:
            break
        prev = to
        path.append(q)
    path = path[:-1]
    return path, step * len(path)


def carry(robot, name, arms, q_start, stage):
    """Move the held object forward, sideways and turn it, hands moving as one rigid body; returns (passed, text)."""
    import pinocchio as pin
    from ur_dual_coordination.controller import reach_poses
    dual = robot.dual

    def hands(q):
        dual.update(q)
        return {s: dual.placement(dual.tool[s]).copy() for s in ("left", "right")}

    top = hands(q_start)
    rel0 = top["left"].inverse() * top["right"]

    p0 = truth(name) - np.mean([robot.hand(s) for s in arms], axis=0)
    drift = [0.0]

    def watch():
        if len(arms) == 2:
            now = hands(robot.measured())
            drift[0] = max(drift[0], float(np.linalg.norm((rel0.inverse() * (now["left"].inverse() * now["right"])).translation)))

    legs = [("moving forward", [0.03, 0, 0], 0.0), ("moving sideways", [0.03, 0.02, 0], 0.0),
            ("turning it", [0.03, 0.02, 0], 0.12), ("coming back", [0, 0, 0], 0.0)]
    q, off, yaw = q_start, np.zeros(3), 0.0
    for text, offset, angle in legs:
        offset = np.array(offset, dtype=float)
        try:
            way = rigid_path(dual, q_start, arms, q, (off, yaw), (offset, angle))
        except ValueError as exc:
            print(f"   {text}: skipped, {exc}", flush=True)
            continue
        stage(text + (" together" if len(arms) == 2 else ""))
        robot.move(way, 1.0, text, watch=watch)
        q, off, yaw = way[-1], offset, angle
        slip = 1000 * np.linalg.norm(truth(name) - np.mean([robot.hand(s) for s in arms], axis=0) - p0)
        together = f"hands drifted at most {1000 * drift[0]:.0f} mm from each other, " if len(arms) == 2 else ""
        print(f"   {text}: {together}object offset from the hands changed {slip:.0f} mm", flush=True)
    lost = [s for s in arms if robot.js.get(f"{s}_{FINGER}", 0.0) > 0.97 * dst.CLOSE_POS]
    if lost:
        return False, f"{' and '.join(lost)} hand lost it while carrying"
    return drift[0] < 0.03, f"carried, hand drift {1000 * drift[0]:.0f} mm"


def hold(robot, name, arms, seconds):
    """Watch the object against the hands for `seconds`; returns (passed, text)."""
    def offset():
        p = truth(name)
        return p, p - np.mean([robot.hand(s) for s in arms], axis=0)

    start, off0 = offset()
    t0, slip, drop = time.time(), 0.0, 0.0
    while time.time() - t0 < seconds:
        time.sleep(4.0)
        p, off = offset()
        slip, drop = float(np.linalg.norm(off - off0)), float(start[2] - p[2])
        fingers = " ".join(f"{s} {robot.js.get(f'{s}_{FINGER}', float('nan')):.2f}" for s in arms)
        print(f"      t={time.time() - t0:4.0f}s  slip in the hand {1000 * slip:5.1f} mm  drop {1000 * drop:5.1f} mm  fingers {fingers}", flush=True)
    lost = [s for s in arms if robot.js.get(f"{s}_{FINGER}", 0.0) > 0.97 * dst.CLOSE_POS]
    if lost:
        return False, f"{' and '.join(lost)} hand closed on nothing"
    return slip < 0.02 and drop < 0.02, f"slip {1000 * slip:.0f} mm, drop {1000 * drop:.0f} mm in {seconds:.0f} s"


def attempt(robot, stage, q_park, name, grasp, before, args):
    """One pick with the hand(s) as planned: reach, grip, lift, hold, put back."""

    def set_down(why, higher, down, up):
        stage("setting it down after a failed lift")
        if higher:
            robot.move(higher[::-1][1:] + [up[-1]], 2.0, "back down")
        robot.move(short_of_table(down), 2.0, "lower")
        dst.close_grippers(robot.node, 0.0, sides=tuple(grasp.arms))
        robot.move(up[1:], 1.5, "back off")
        return "FAIL", why

    hands = "both hands" if len(grasp.arms) == 2 else f"the {grasp.arms[0]} hand"
    arms = tuple(grasp.arms)
    print(f"   grip with {hands} at " + ", ".join("(%.3f, %.3f, %.3f)" % tuple(p) for p in grasp.points), flush=True)
    res, down = solve(robot.dual, q_park, grasp, np.linspace(HOVER, 0.0, 6))
    if res > 0.01:
        return "FAIL", f"out of reach (IK residual {res:.3f})"
    up = down[::-1]          # lift straight back up the way the hands came down

    def log(at):
        """Where the object, each hand and each finger are after a stage, to see where a grip is lost."""
        p = truth(name)
        hands_now = ", ".join("%s (%.3f, %.3f, %.3f) finger %.2f" % (s, *robot.hand(s), robot.js.get(f"{s}_{FINGER}", float("nan")))
                              for s in arms)
        if p is None:
            print(f"   [{at}] object GONE; {hands_now}", flush=True)
            return
        print(f"   [{at}] object ({p[0]:.3f}, {p[1]:.3f}, {p[2]:.3f}) tilt {tilt_deg(name):.0f} deg; {hands_now}", flush=True)
    dst.close_grippers(robot.node, 0.0, sides=arms)
    stage(f"{hands} moving above it")
    if not robot.move([down[0]], 8.0, "hover", patience=150):
        return "FAIL", "did not reach the hover pose"
    log("hover")
    stage(f"{hands} going down")
    if not robot.move(down[1:], 1.5, "descent"):
        return "FAIL", "did not reach the grasp pose"
    log("at grasp, open")
    stage("gripping")
    grip_fail = ensure_closed(robot, arms, squeeze=args.squeeze)
    log("closed")
    if grip_fail:
        dst.close_grippers(robot.node, 0.0, sides=tuple(arms))
        robot.move(up[1:], 1.5, "back off")
        return "FAIL", grip_fail
    stage("lifting")
    trouble = None
    if len(arms) == 2 and not args.open_loop:
        trouble = lift_together(robot, up, "lift")
    else:
        robot.move(up[1:], 2.0, "lift")
    time.sleep(3.0)
    log("lifted")
    if trouble:
        return set_down(trouble, [], down, up)
    after = truth(name)
    if after is None:
        return set_down("object disappeared after the lift", [], down, up)
    rise = after[2] - before[2]
    if rise < 0.05:
        return set_down(f"not lifted (rose {1000 * rise:.0f} mm)", [], down, up)
    print(f"   lifted {1000 * rise:.0f} mm, holding {args.hold:.0f} s", flush=True)
    higher, extra = ([], 0.0) if args.no_raise else raise_path(robot.dual, up[-1], arms, max_extra=args.raise_max)
    if higher:
        stage("lifting higher, slowly")
        if len(arms) == 2 and not args.open_loop:
            trouble = lift_together(robot, [up[-1]] + higher, "raise")
            if trouble:
                return set_down(trouble, higher, down, up)
        else:
            robot.move(higher, 2.0, "raise")
        time.sleep(2.0)
    after = truth(name)
    if after is None:
        return set_down("object disappeared during the raise/hold", higher, down, up)
    height = after[2] - before[2]
    print(f"   holding {1000 * height:.0f} mm above where it lay ({1000 * extra:.0f} mm raised after the first lift)", flush=True)
    stage(f"holding {100 * height:.0f} cm up with {hands}")
    ok, detail = hold(robot, name, arms, args.hold)
    detail = f"{100 * height:.0f} cm up, {detail}"
    if args.carry and ok:
        ok, moved = carry(robot, name, arms, up[-1], stage)
        detail += f"; {moved}"
    stage("setting it down")
    if higher:
        robot.move(higher[::-1][1:] + [up[-1]], 2.0, "back down")
    robot.move(short_of_table(down), 2.0, "lower")
    dst.close_grippers(robot.node, 0.0, sides=arms)
    robot.move(up[1:], 1.5, "back off")
    time.sleep(1.0)
    scored = score_hold(before, before[2] + height, truth(name), reported=ok)
    detail = f"{detail} [doctor {scored['code']}]"
    if ok and not scored["ok"]:
        ok = False
    return ("PASS" if ok else "FAIL"), f"{hands}, {detail}"


def pick_one(robot, rec, q_park, name, args, rng):
    long_object = max(OBJECTS[name][1]) >= 0.2
    x = 0.22 + rng.uniform(-0.02, 0.03)
    y = rng.uniform(-0.02, 0.02) if long_object else rng.choice((-1, 1)) * rng.uniform(0.09, 0.13)
    yaw = rng.uniform(-args.max_yaw, args.max_yaw)
    dst.gz_create(object_sdf(name, x, y, yaw))
    time.sleep(args.settle_object)

    def stage(text):
        if rec:
            rec.name, rec.stage = name, text

    try:
        before = truth(name)
        if before is None:
            return "FAIL", "object did not spawn"
        stage("finding it in the point cloud")
        try:
            shape = classify(segment(robot.points(), TABLE_Z), TABLE_Z)
            err = 1000 * np.linalg.norm(shape.center[:2] - before[:2])
            print(f"   seen: {shape.kind} {100 * shape.length:.1f} x {100 * shape.width:.1f} x {100 * shape.height:.1f} cm at "
                  f"({shape.center[0]:.3f}, {shape.center[1]:.3f}), {err:.0f} mm from the true position", flush=True)
            grasp = plan_grasp(shape, TABLE_Z)
            print(f"   strategy: {grasp.why}", flush=True)
            if len(grasp.arms) == 1:
                grasp.points = [grasp.points[0] + np.array([0, 0, args.grip_dz])]
        except ValueError as exc:
            return "REFUSED", str(exc)
        if args.staggered and len(grasp.arms) == 2:
            return staggered(robot, stage, q_park, name, shape, grasp, before, args)

        first = attempt(robot, stage, q_park, name, grasp, before, args)
        if first[0] == "PASS" or len(grasp.arms) != 2 or args.open_loop:
            return first
        for how in ("re-gripping", "handover"):
            print(f"   {first[1]}; trying again: {how}", flush=True)
            robot.move([q_park], 6.0, "park")
            before = truth(name)
            try:                                  # it may have moved: look again before touching it
                shape = classify(segment(robot.points(), TABLE_Z), TABLE_Z)
                grasp = plan_grasp(shape, TABLE_Z)
            except ValueError as exc:
                return "FAIL", f"{first[1]}; could not find it again ({exc})"
            if len(grasp.arms) != 2:
                return "FAIL", f"{first[1]}; no longer seen as a long object"
            if how == "handover":
                result, detail = staggered(robot, stage, q_park, name, shape, grasp, before, args)
                return result, f"two-hand lift failed twice, handover: {detail}"
            second = attempt(robot, stage, q_park, name, grasp, before, args)
            if second[0] == "PASS":
                return second[0], f"second grip: {second[1]}"
    finally:
        robot.move([q_park], 6.0, "park")
        if rec:
            rec.stage = None
        gz_remove(name)
        time.sleep(2.0)


HANDOVER_OFFSET = 0.055      # m from the centre of mass to each hand; closer and the two wrists collide


def tilt_deg(name):
    """How far the object's long axis is from horizontal, deg (long objects lie along their own y axis, rods their z)."""
    out = subprocess.run(["gz", "model", "-m", name, "-p"], capture_output=True, text=True, timeout=10).stdout
    import re
    found = re.findall(r"\[([-\d.e+ ]+)\]", out)
    if len(found) < 2:
        return float("nan")
    roll, pitch, yaw = (float(v) for v in found[-1].split())
    import pinocchio as pin
    r = pin.rpy.rpyToMatrix(roll, pitch, yaw)
    axis = r[:, 2] if OBJECTS[name][0] == "rod" else r[:, 1]
    return float(np.degrees(np.arcsin(min(1.0, abs(axis[2])))))


def handover_plan(dual, q_park, first, second, heights):
    """The first height both arms reach: (height, holder's descent, receiver's approach in the air, receiver's way down)."""
    for h in heights:
        raised = Grasp(second.arms, [second.points[0] + np.array([0, 0, h])], second.jaw)
        r1, h_down = solve(dual, q_park, first, np.linspace(h, 0.0, 6))
        r2, j_air = solve(dual, q_park, raised, np.linspace(0.04, 0.0, 4))
        r3, j_low = solve(dual, q_park, second, np.linspace(h, 0.0, 6))
        if max(r1, r2, r3) <= 0.01:
            return h, h_down, j_air, j_low
    return None


def wait_still(name, timeout=30.0):
    """Wait until the object moves less than 1 mm over 2 s; returns the last movement seen."""
    end, last, moved = time.time() + timeout, truth(name), 1.0
    while time.time() < end and moved > 0.001:
        time.sleep(2.0)
        now = truth(name)
        moved, last = float(np.linalg.norm(now - last)), now
    return moved


def where_now(points, target, top):
    """Correction (dx, dz) of a grip point from a fresh cloud: the held object may have sagged or swung since planning.
    `target` is the planned pad centre in the air, `top` the planned height of the object's surface there."""
    near = points[(np.abs(points[:, 1] - target[1]) < 0.012) & (np.abs(points[:, 0] - target[0]) < 0.06)
                  & (np.abs(points[:, 2] - top) < 0.05)]
    if len(near) < 20:
        return None
    seen_top = float(np.percentile(near[:, 2], 98))
    face = near[near[:, 2] > seen_top - 0.01]
    return float(0.5 * (face[:, 0].min() + face[:, 0].max()) - target[0]), seen_top - top


def staggered(robot, stage, q_park, name, shape, grasp, before, args):
    """Left arm lifts the object near its middle and waits in the air; the right arm then comes and takes the other end."""
    axis = shape.axis if shape.axis[1] >= 0 else -shape.axis
    mid = np.array([shape.center[0], shape.center[1], grasp.points[0][2]])
    # each hand takes it alone at some point (the giver before the handover, the receiver after), so both grips sit the
    # same short distance either side of the centre of mass (taken as the middle of the seen shape: uniform objects only)
    first = Grasp(["left"], [mid + HANDOVER_OFFSET * axis], grasp.jaw)
    second = Grasp(["right"], [mid - HANDOVER_OFFSET * axis], grasp.jaw)
    wanted = [args.handover_height] if args.handover_height else [0.18, 0.15, 0.12, 0.09]
    found = handover_plan(robot.dual, q_park, first, second, wanted)
    if found is None:
        return "FAIL", f"no handover height in {[round(100 * h) for h in wanted]} cm is reachable by both arms"
    height, h_down, j_air, j_low = found
    print(f"   handover height {100 * height:.0f} cm", flush=True)

    def both(left, right):
        return merge(q_park, (robot.dual, {"left": left, "right": right}))

    dst.close_grippers(robot.node, 0.0)
    stage("left arm moving above it")
    if not robot.move([h_down[0]], 6.0, "hover") or not robot.move(h_down[1:], 1.5, "descent"):
        return "FAIL", "left arm did not reach the grasp pose"
    stage("left hand gripping")
    dst.close_grippers(robot.node, sides=("left",))
    time.sleep(2.0)
    stage("left arm lifting alone")
    robot.move(h_down[::-1][1:], 2.0, "lift")
    time.sleep(3.0)
    rise = truth(name)[2] - before[2]
    if rise < 0.05:
        return "FAIL", f"left arm did not lift it (rose {1000 * rise:.0f} mm)"
    holder = h_down[0]
    print(f"   left arm holds it {1000 * rise:.0f} mm up, waiting for the right arm", flush=True)
    stage("left holds it mid-air, waiting for right")
    ok1, d1 = hold(robot, name, ("left",), args.hold / 2)
    still = wait_still(name)
    if still > 0.001:
        return "FAIL", f"the object never came to rest in the left hand (still moving {1000 * still:.0f} mm per 2 s)"
    print(f"   object is still ({1000 * still:.1f} mm in 2 s), looking again before the right arm moves", flush=True)
    target = second.points[0] + np.array([0.0, 0.0, height])
    fix = where_now(robot.points(), target, TABLE_Z + shape.height + height)
    if fix is None:
        return "FAIL", "the point cloud does not show the object where the right hand should take it"
    shift = np.array([fix[0], 0.0, fix[1]])
    print(f"   the object is {1000 * fix[0]:+.0f} mm in x and {1000 * fix[1]:+.0f} mm in height from the plan there", flush=True)
    r_air, j_air = solve(robot.dual, q_park, Grasp(second.arms, [target + shift], grasp.jaw), np.linspace(0.04, 0.0, 4))
    if r_air > 0.01:
        return "FAIL", f"right hand cannot reach the corrected grip (IK residual {r_air:.3f})"
    seen = truth(name)
    stage("right arm coming to take the other end")
    robot.move([both(holder, j_air[0])], 8.0, "right hover")
    robot.move([both(holder, q) for q in j_air[1:]], 1.5, "right approach")
    stage("right hand gripping")
    dst.close_grippers(robot.node, sides=("right",))
    time.sleep(2.0)
    print(f"   right arm joined, object moved {1000 * np.linalg.norm(truth(name) - seen):.0f} mm while it did", flush=True)
    stage("both hands holding mid-air")
    ok2, d2 = hold(robot, name, ("left", "right"), args.hold / 2)
    d2 = f"both: {d2}"
    if args.carry and ok2:
        ok2, moved = carry(robot, name, ("left", "right"), both(holder, j_air[-1]), stage)
        d2 += f"; {moved}"
    if args.keep_both or not ok2:
        stage("setting it down together")
        robot.move([both(h, j) for h, j in zip(short_of_table(h_down, height / 5), short_of_table(j_low, height / 5))], 2.5, "lower")
        dst.close_grippers(robot.node, 0.0)
        robot.move([both(h, j) for h, j in zip(h_down[::-1][1:], j_low[::-1][1:])], 1.5, "back off")
        return ("PASS" if ok1 and ok2 else "FAIL"), f"left alone: {d1}; {d2}"

    stage("left lets go and moves away")
    q_both, before_release = robot.measured(), truth(name)
    dst.close_grippers(robot.node, 0.0, sides=("left",))
    time.sleep(2.0)
    away = None
    robot.dual.update(q_both)
    back = -robot.dual.placement(robot.dual.tool["left"]).rotation[:, 2]          # out along the fingers
    for offset in (0.07 * back, np.array([0.0, 0.0, 0.05]), np.array([0.0, 0.04, 0.03])):
        try:
            away = rigid_path(robot.dual, q_both, ("left",), q_both, (np.zeros(3), 0.0), (offset, 0.0), n=4)
            break
        except ValueError:
            continue
    if away is None:
        return "FAIL", "no reachable way for the left hand to back away"
    robot.move(away, 1.5, "left retreat")
    right_only = merge(q_park, (robot.dual, {"right": away[-1]}))
    robot.move([right_only], 6.0, "left park")
    moved = 1000 * np.linalg.norm(truth(name) - before_release)
    print(f"   left let go and left: object moved {moved:.0f} mm, tilted {tilt_deg(name):.0f} deg", flush=True)
    stage("right hand holds it alone")
    ok3, d3 = hold(robot, name, ("right",), args.hold / 2)
    tilt = tilt_deg(name)
    d3 = f"right alone: {d3}, tilt {tilt:.0f} deg"
    stage("right sets it down")
    robot.move([merge(q_park, (robot.dual, {"right": q})) for q in short_of_table(j_low, height / 5)], 2.5, "lower")
    dst.close_grippers(robot.node, 0.0, sides=("right",))
    robot.move([merge(q_park, (robot.dual, {"right": q})) for q in j_low[::-1][1:]], 1.5, "back off")
    ok = ok1 and ok2 and ok3 and tilt < 20.0
    return ("PASS" if ok else "FAIL"), f"left alone: {d1}; {d2}; {d3}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("objects", nargs="+", choices=list(OBJECTS) + ["all"], help="objects to pick, in order")
    ap.add_argument("--hold", type=float, default=20.0, help="seconds to hold each object in the air")
    ap.add_argument("--max-yaw", type=float, default=0.25, help="random yaw of the object, rad")
    ap.add_argument("--settle-object", type=float, default=4.0)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--domain", type=int, default=91)
    ap.add_argument("--gui", action="store_true")
    ap.add_argument("--grip-dz", type=float, default=0.0, help="raise (+) or lower the one-hand grip height, m")
    ap.add_argument("--carry", action="store_true", help="after the hold, move and turn the object with the hands moving together")
    ap.add_argument("--no-raise", action="store_true", help="stay at the 8 cm lift instead of going as high as the arms reach")
    ap.add_argument("--handover-height", type=float, default=None,
                    help="with --staggered: lift height (m) where the first arm waits; default is the highest of 18/15/12/9 cm both reach")
    ap.add_argument("--tilt", type=float, default=30.0, help="how far the hands lean back towards their bases, deg")
    ap.add_argument("--staggered", action="store_true",
                    help="long objects: handover. Left lifts alone and waits, right takes hold, left lets go and moves away")
    ap.add_argument("--keep-both", action="store_true", help="with --staggered: keep both hands on it instead of the left letting go")
    ap.add_argument("--record-dir", default="", help="save camera frames and one GIF per object here (slows the sim)")
    ap.add_argument("--gripper", choices=list(GRIPPERS), default="onrobot_rg2")
    ap.add_argument("--squeeze", type=float, default=1.5, help="after the grip settles, close once more at effort x this (1 = off)")
    ap.add_argument("--effort", type=float, default=40.0, help="gripper closing effort, N")
    ap.add_argument("--joint-limits", default="", help="diagnostic: UR joint_limits.yaml for the sim, e.g. with scaled efforts")
    ap.add_argument("--raise-max", type=float, default=0.04, help="extra height after the first lift, m; the left wrist loses a long bar above ~4 cm at its real torque limit")
    ap.add_argument("--open-loop", action="store_true", help="two hands: lift blind as before, no levelling, re-grip or handover")
    args = ap.parse_args()
    if "all" in args.objects:
        args.objects = list(OBJECTS)
    if bench.sim_running():
        sys.exit("a Gazebo sim is already running, stop it first")
    os.environ["ROS_DOMAIN_ID"] = str(args.domain)
    global PAD, FINGER, TILT
    TILT = np.radians(args.tilt)
    PAD, dst.CLOSE_POS, FINGER = GRIPPERS[args.gripper]
    dst.PICK_EFFORT = args.effort

    import rclpy
    from rclpy.node import Node
    from ur_dual_coordination.kinematics import ARM_JOINTS, DualArm

    xml = subprocess.run(["xacro", f"{REPO}/moveit_config/config/dual_ur.urdf.xacro", f"gripper:={args.gripper}"],
                         capture_output=True, text=True, check=True).stdout
    dual = DualArm(xml)
    dual.lower, dual.upper = np.maximum(dual.lower, -3.0), np.minimum(dual.upper, 3.0)
    q_park = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})

    (REPO / "logs").mkdir(exist_ok=True)
    procs, results, node = [], [], None

    def start(cmd, log):
        procs.append(subprocess.Popen(cmd, stdout=open(REPO / "logs" / log, "w"), stderr=subprocess.STDOUT, preexec_fn=os.setsid))

    try:
        start(["ros2", "launch", "ur_gazebo", "dual_ur.gazebo.launch.py", f"use_gazebo_gui:={'true' if args.gui else 'false'}",
               "use_rviz:=false", "use_move_group:=false", f"gripper:={args.gripper}"]
              + ([f"joint_limit_params:={args.joint_limits}"] if args.joint_limits else []), "dual_pick_sim.log")
        rclpy.init()
        node = Node("dual_pick")
        robot = Robot(node, dual)
        threading.Thread(target=rclpy.spin, args=(node,), daemon=True).start()
        end = time.time() + 150
        need = [f"{s}_{j}" for s in ("left", "right") for j in ARM_JOINTS]
        while not (all(n in robot.js for n in need) and all(p.get_subscription_count() for p in robot.pubs.values())):
            if time.time() > end:
                raise RuntimeError("the sim never published joint states, see logs/dual_pick_sim.log")
            time.sleep(1.0)
        time.sleep(10.0)
        for stale in ("red_box", "carry_bar"):
            gz_remove(stale)
        dst.gz_create(CAMERA_SDF)
        start(["ros2", "run", "ros_gz_bridge", "parameter_bridge",
               "/overhead/depth/points@sensor_msgs/msg/PointCloud2[gz.msgs.PointCloudPacked"], "dual_pick_bridge.log")
        rec = None
        if args.record_dir:
            start(["ros2", "run", "ros_gz_image", "image_bridge", "/showcase_cam_dual/image"], "dual_pick_image.log")
            rec = Recorder(node, args.record_dir)
        robot.move([q_park], 6.0, "park")
        rng = random.Random(args.seed)
        for name in args.objects:
            print(f"== {name}", flush=True)
            try:
                result, detail = pick_one(robot, rec, q_park, name, args, rng)
            except Exception as exc:       # noqa: BLE001 - one bad object must not end the run
                result, detail = "ERROR", f"{type(exc).__name__}: {exc}"
            results.append((name, result, detail))
            print(f"   {result}: {detail}", flush=True)
    finally:
        for p in reversed(procs):
            for sig in (signal.SIGINT, signal.SIGKILL):
                try:
                    os.killpg(os.getpgid(p.pid), sig)
                    p.wait(timeout=20)
                    break
                except (subprocess.TimeoutExpired, ProcessLookupError):
                    continue
        bench.stop_sim([])
    if args.record_dir and rec:
        rec.gifs(args.objects)
    print("\nsummary")
    for row in results:
        print("  %-10s %-8s %s" % row)
    return 0 if results and all(r[1] in ("PASS", "REFUSED") for r in results) else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)          # the daemon spin thread aborts the interpreter on a normal exit
