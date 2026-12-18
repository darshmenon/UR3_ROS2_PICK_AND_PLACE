#!/usr/bin/env python3
"""Two UR3 arms, each servoing to its own ArUco marker from its own wrist camera, with arrival sync.

Per arm: image -> marker pose -> shared frame (TF) -> Kalman filter -> PBVS -> damped least-squares step ->
/<side>_arm_controller/joint_trajectory. DualServo makes both arms arrive together and slows them when the two
tool tips get close.

Params: base_frame (shared TF frame), left/right_marker_id, marker_size, hover_offset_z, left/right_marker_guess
([x,y,z] in base_frame, used for the initial look-down pose), grasp_offset_z, tool_heading, look_height, tcp_offset_xyz, min_tip_distance
Services: /dual_marker_servo/look_down, /start, /descend, /lift, /stop   Topic: /dual_marker_servo/status
"""
import os
import time

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):   # tiny matrices: BLAS threads only burn CPU
    os.environ.setdefault(_v, "1")

import numpy as np
import rclpy
from rclpy.parameter import Parameter
import tf2_ros
from builtin_interfaces.msg import Duration
from cv_bridge import CvBridge
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import CameraInfo, Image, JointState
from std_msgs.msg import String
from std_srvs.srv import Trigger
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

from ur_visual_servo import ur3_kinematics as kin
from ur_visual_servo.arm_clearance import stacked_distance
from ur_visual_servo.dual_servo import ArmModel, ArmServo, DualServo, grip_reason
from ur_visual_servo.marker_pose import consistent_sample, detect_marker_poses, rvec_to_matrix
from ur_visual_servo.marker_servo_node import _tf_to_matrix
from ur_visual_servo.pbvs import rotation_error

SENSOR_QOS = QoSProfile(reliability=ReliabilityPolicy.BEST_EFFORT, history=HistoryPolicy.KEEP_LAST, depth=1)
LATCHED = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL, reliability=ReliabilityPolicy.RELIABLE)
SIDES = ("left", "right")


class DualMarkerServoNode(Node):
    def __init__(self):
        super().__init__("dual_marker_servo_node")
        p = self.declare_parameter
        p("base_frame", "dual_mount"); p("left_marker_id", 0); p("right_marker_id", 1); p("marker_size", 0.10)
        p("hover_offset_z", 0.20); p("look_height", 0.22); p("descend_tol", 0.015); p("tcp_offset_xyz", [0.0, 0.0, 0.145])
        p("left_marker_guess", [0.30, 0.20, 1.056]); p("right_marker_guess", [0.30, -0.20, 1.056])
        p("grasp_offset_z", -0.03); p("lift_z", 0.08); p("left_tool_yaw", 0.0); p("right_tool_yaw", 0.0); p("tool_heading", 99.0); p("hold_orientation", True); p("min_tip_distance", 0.12); p("rate_hz", 20.0); p("lost_timeout_s", 6.0); p("track", True)
        p("require_grip", True); p("grip_open_below", 0.08); p("grip_empty_above", 0.72); p("grip_joint", "finger_joint")
        g = lambda n: self.get_parameter(n).value
        self.base = str(g("base_frame")); self.size = float(g("marker_size")); self.hover = float(g("hover_offset_z"))
        self.look_h = float(g("look_height")); self.tcp = np.array(g("tcp_offset_xyz"), dtype=float)
        self.ids = {"left": int(g("left_marker_id")), "right": int(g("right_marker_id"))}
        self.guess = {"left": np.array(g("left_marker_guess"), dtype=float), "right": np.array(g("right_marker_guess"), dtype=float)}
        self.d_thr = float(g("min_tip_distance")); self.lost_timeout = float(g("lost_timeout_s"))
        self.dt = 1.0 / float(g("rate_hz"))

        self.q = {s: None for s in SIDES}
        self.K = {s: None for s in SIDES}
        self.dist = {s: None for s in SIDES}
        self.cal = {s: None for s in SIDES}       # (R, t): shared frame <- DH base frame
        self.seen = {s: 0.0 for s in SIDES}
        self.samples = {s: [] for s in SIDES}
        self.finger = {s: None for s in SIDES}
        self.servo = None
        self.active = False
        self.descending = False   # below the hover point the markers leave the wrist cameras' view, so keep going on the estimate
        self.sim_t = 0.0
        self.yaw_bar = {s: 0.0 for s in SIDES}   # bar heading seen in the markers, relative to the nominal (radians)
        self.last = 0.0
        self.bridge = CvBridge()
        self.tf_buffer = tf2_ros.Buffer()
        self.tf_listener = tf2_ros.TransformListener(self.tf_buffer, self)
        self.pubs = {s: self.create_publisher(JointTrajectory, f"/{s}_arm_controller/joint_trajectory", 10) for s in SIDES}
        self.status = self.create_publisher(String, "/dual_marker_servo/status", 10)
        self.create_subscription(JointState, "/joint_states", self._js, SENSOR_QOS)
        self.arm_distance = None      # whole-arm clearance from the URDF; until it arrives only the tool-tip gap is guarded
        self.create_subscription(String, "/robot_description", self._on_description, LATCHED)
        for s in SIDES:
            self.create_subscription(CameraInfo, f"/{s}_camera_wrist/camera_info", lambda m, s=s: self._info(s, m), SENSOR_QOS)
            self.create_subscription(Image, f"/{s}_camera_wrist/color/image_raw", lambda m, s=s: self._img(s, m), SENSOR_QOS)
        self.create_service(Trigger, "/dual_marker_servo/look_down", self._look)
        self.create_service(Trigger, "/dual_marker_servo/start", self._start)
        self.create_service(Trigger, "/dual_marker_servo/stop", self._stop)
        self.create_service(Trigger, "/dual_marker_servo/descend", self._descend)
        self.create_service(Trigger, "/dual_marker_servo/lift", self._lift)
        self.create_service(Trigger, "/dual_marker_servo/hold", self._hold)
        self.create_timer(self.dt, self._tick)
        self.get_logger().info("dual marker servo ready")

    def _on_description(self, msg):
        try:
            from ur_dual_coordination.kinematics import DualArm   # optional: needs pinocchio and ur_dual_coordination
            self.arm_distance = stacked_distance(DualArm(msg.data))
            self.get_logger().info("whole-arm clearance guard enabled")
        except Exception as e:
            self.get_logger().warn(f"whole-arm clearance guard unavailable, using tool-tip gap only: {e}")

    def _now(self):
        """Simulation seconds, from the joint-state stamps (the dual launch does not bridge /clock). Commands are spaced by
        sim time, so a slow simulator does not make the trajectory controller restart every few ms of sim time."""
        return self.sim_t

    def _say(self, t):
        self.status.publish(String(data=t))

    def _js(self, msg):
        self.sim_t = msg.header.stamp.sec + msg.header.stamp.nanosec * 1e-9
        pos = dict(zip(msg.name, msg.position))
        for s in SIDES:
            names = [f"{s}_{j}" for j in kin.JOINT_NAMES]
            if all(n in pos for n in names):
                self.q[s] = np.array([pos[n] for n in names])
            finger = pos.get(f"{s}_{self.get_parameter('grip_joint').value}")
            if finger is not None:
                self.finger[s] = float(finger)

    def _info(self, s, msg):
        self.K[s] = np.array(msg.k, dtype=float).reshape(3, 3); self.dist[s] = np.array(msg.d, dtype=float)

    def _calibrate(self, s):
        if self.cal[s] is not None:
            return True
        if self.q[s] is None:
            return False
        try:
            tf = self.tf_buffer.lookup_transform(self.base, f"{s}_tool0", rclpy.time.Time())
        except Exception:
            return False
        T = _tf_to_matrix(tf) @ np.linalg.inv(kin.fk(self.q[s]))
        self.cal[s] = (T[:3, :3], T[:3, 3])
        return True

    def _img(self, s, msg):
        if self.K[s] is None or self.servo is None:
            return
        try:
            tf = self.tf_buffer.lookup_transform(self.base, f"{s}_camera_wrist_depth_optical_frame", rclpy.time.Time())
        except Exception:
            return
        if not bool(self.get_parameter("track").value):
            return
        poses = detect_marker_poses(self.bridge.imgmsg_to_cv2(msg, "bgr8"), self.K[s], self.dist[s], self.size)
        if self.ids[s] not in poses:
            self.get_logger().info(f"{s}: marker {self.ids[s]} not in view (saw ids {sorted(poses)})", throttle_duration_sec=5.0)
        if self.ids[s] in poses:
            Tm = _tf_to_matrix(tf)
            p = (Tm @ np.append(poses[self.ids[s]][1], 1.0))[:3]
            Rm = Tm[:3, :3] @ rvec_to_matrix(poses[self.ids[s]][0])
            psi = float(np.arctan2(Rm[1, 0], Rm[0, 0]))         # marker x axis heading; the marker is square, so mod 90 degrees
            yb = (psi + np.pi / 4) % (np.pi / 2) - np.pi / 4
            self.yaw_bar[s] += 0.2 * (yb - self.yaw_bar[s])
            guess = self.guess[s]
            if float(np.linalg.norm(p - guess)) > 0.08 or abs(float(p[2] - guess[2])) > 0.035:
                self.get_logger().warn(f"{s}: marker measurement far from the guess at {p.round(3).tolist()}", throttle_duration_sec=5.0)
                return
            accepted, self.samples[s] = consistent_sample(self.samples[s], p)
            if accepted is None:
                return
            if self.servo.observe(s, accepted):
                self.seen[s] = self._now()
            else:
                self.get_logger().warn(f"{s}: marker measurement rejected by the filter gate at {accepted.round(3).tolist()}", throttle_duration_sec=5.0)

    def _model(self, s):
        R, t = self.cal[s]
        m = ArmModel(tcp=lambda q: R @ kin.tcp_position(q, self.tcp) + t,
                     jacobian=lambda q: R @ kin.position_jacobian(q, self.tcp), lower=kin.LOWER, upper=kin.UPPER)
        if self.get_parameter("hold_orientation").value:
            heading = float(self.get_parameter("tool_heading").value)
            if abs(heading) < 10.0:
                def R_target():       # tool z down, tool x along the bar (nominal heading plus the yaw the markers show)
                    h = heading + self.yaw_bar[s]
                    x = np.array([np.cos(h), np.sin(h), 0.0]); z = np.array([0.0, 0.0, -1.0])
                    return np.column_stack([x, np.cross(z, x), z])
            else:
                R_hold = R @ kin.fk(self.q[s])[:3, :3]     # keep the attitude the arm has when servoing starts
                def R_target():
                    return R_hold
            Rb = np.block([[R, np.zeros((3, 3))], [np.zeros((3, 3)), R]])
            held = {"R": None}
            m.held = held
            m.rot_error = lambda q, held=held, R=R, R_target=R_target: rotation_error(
                R @ kin.fk(q)[:3, :3], held["R"] if held["R"] is not None else R_target())
            m.jacobian6 = lambda q: Rb @ kin.pose_jacobian(q, self.tcp)
        return m

    def _build(self):
        if self.servo is None:
            if not all(self._calibrate(s) for s in SIDES):
                return False
            arms = [ArmServo(self._model(s), hover=(0.0, 0.0, self.hover)) for s in SIDES]

            def tip_distance(ql, qr):
                d = float(np.linalg.norm(arms[0].m.tcp(ql) - arms[1].m.tcp(qr)))
                return d if self.arm_distance is None else min(d, float(self.arm_distance(ql, qr)))
            self.servo = DualServo(arms[0], arms[1], min_distance=tip_distance, distance_threshold=self.d_thr,
                                   distance_stop=self.d_thr / 2.0)
        return True

    def _send(self, s, q, secs):
        m = JointTrajectory(joint_names=[f"{s}_{j}" for j in kin.JOINT_NAMES])
        pt = JointTrajectoryPoint(positions=[float(x) for x in q])
        pt.time_from_start = Duration(sec=int(secs), nanosec=int((secs % 1) * 1e9))
        m.points.append(pt); self.pubs[s].publish(m)

    def _look_poses(self, height):
        qs = {}
        for s in SIDES:
            R, t = self.cal[s]
            target_dh = R.T @ (self.guess[s] + np.array([0.0, 0.0, height]) - t)
            q, ok = kin.look_down_q(target_dh, self.q[s])
            if not ok:
                return None, s
            q = np.array(q); q[5] += float(self.get_parameter(f"{s}_tool_yaw").value)   # turn the gripper about the tool axis
            heading = float(self.get_parameter("tool_heading").value)
            if abs(heading) < 10.0:    # absolute: tool x axis along this world heading (modulo 180 deg, the gripper is symmetric)
                Rt = R @ kin.fk(q)[:3, :3]
                psi = float(np.arctan2(Rt[1, 0], Rt[0, 0]))
                q[5] -= (heading - psi + np.pi / 2) % np.pi - np.pi / 2
            qs[s] = q
        return qs, None

    def _look(self, req, res):
        if not self._build():
            res.success, res.message = False, "no TF/joint states yet"; return res
        h0 = float(self.get_parameter("look_height").value)
        tried, bad = [], None
        for h in (h0, h0 - 0.03, h0 - 0.06):     # a height one arm cannot reach: try lower ones rather than leave both cameras blind
            qs, bad = self._look_poses(h)
            tried.append(round(h, 2))
            if qs is not None:
                for s in SIDES:
                    self._send(s, qs[s], 6.0)
                res.success, res.message = True, f"moving both arms to look-down poses at {h:.2f} m above the marker guess"
                self.get_logger().info(res.message)
                return res
        res.success, res.message = False, f"no look-down solution for {bad} arm at heights {tried} m"
        self.get_logger().error(res.message)
        return res

    def _start(self, req, res):
        self.set_parameters([Parameter("track", Parameter.Type.BOOL, True)])
        ok = self._build(); self.active = ok; self.descending = False
        self.samples = {s: [] for s in SIDES}
        if self.servo is not None:
            for a in self.servo.arms:
                a.hover = np.array([0.0, 0.0, self.hover])
                a.lifting = False
                a.lift_goal = None
                if getattr(a.m, "held", None) is not None:
                    a.m.held["R"] = None
        res.success, res.message = ok, "started" if ok else "not ready (TF or joint states missing)"
        return res

    def _descend(self, req, res):
        """Lower the servo target from the hover point to the grasp height (grasp_offset_z above the marker)."""
        if self.servo is None:
            res.success, res.message = False, "not started"; return res
        ql, qr = self.q["left"], self.q["right"]
        errs = [a.error(q) for a, q in zip(self.servo.arms, (ql, qr))]
        tol = float(self.get_parameter("descend_tol").value)
        if any(e is None for e in errs) or max(float(np.linalg.norm(e)) for e in errs) > tol:
            msg = "not descending: hover error " + ("unknown" if any(e is None for e in errs) else
                  " / ".join(f"{float(np.linalg.norm(e)) * 1000:.0f} mm" for e in errs)) + f" is above {tol * 1000:.0f} mm"
            self.get_logger().warn(msg)
            res.success, res.message = False, msg; return res
        for a in self.servo.arms:
            a.hover = np.array([0.0, 0.0, float(self.get_parameter("grasp_offset_z").value)])
        # Keep the hover estimate. Closing and contact move the markers, and chasing them pulls the grasp off the bar.
        self.set_parameters([Parameter("track", Parameter.Type.BOOL, False)])
        self.active = True; self.descending = True
        for a in self.servo.arms:
            a.lifting = False
            a.lift_goal = None
            if getattr(a.m, "held", None) is not None:
                a.m.held["R"] = None
        res.success, res.message = True, "descending"
        return res

    def _grip_reason(self):
        """None when both fingers are holding something, otherwise why the lift should not start."""
        lo = float(self.get_parameter("grip_open_below").value)
        hi = float(self.get_parameter("grip_empty_above").value)
        return grip_reason({s: self.finger[s] for s in SIDES}, lo, hi)

    def _lift(self, req, res):
        """Freeze the marker estimate and raise both hover targets by lift_z so the grasped bar comes up together."""
        if self.servo is None:
            res.success, res.message = False, "not started"; return res
        if bool(self.get_parameter("require_grip").value):
            why = self._grip_reason()
            if why:
                res.success, res.message = False, "not lifting: " + why
                self.get_logger().warn(res.message)
                return res
        self.set_parameters([Parameter("track", Parameter.Type.BOOL, False)])
        lift = float(self.get_parameter("lift_z").value)
        ql, qr = self.q["left"], self.q["right"]
        if ql is None or qr is None:
            res.success, res.message = False, "not lifting: joint state missing"
            return res
        for s, a, q in zip(SIDES, self.servo.arms, (ql, qr)):
            a.lifting = True
            # Raise from the grasped pose. Moving back onto the marker XY while the fingers hold pulls the bar sideways.
            a.lift_goal = np.asarray(a.m.tcp(q), dtype=float) + np.array([0.0, 0.0, lift])
            if getattr(a.m, "held", None) is not None:
                R, _t = self.cal[s]
                a.m.held["R"] = R @ kin.fk(q)[:3, :3]
        self.active = True
        res.success, res.message = True, "lifting"
        return res

    def _hold(self, req, res):
        """Stop commanding and ignore later marker motion so the fingers can close on a still pose."""
        self.set_parameters([Parameter("track", Parameter.Type.BOOL, False)])
        self.active = False
        res.success, res.message = True, "holding"
        return res

    def _stop(self, req, res):
        self.active = False; res.success, res.message = True, "stopped"; return res

    def _tick(self):
        if not self.active or self.servo is None or any(self.q[s] is None for s in SIDES):
            return
        now = self._now()
        if now - self.last < 0.8 * self.dt:      # nothing new in sim time yet (slow simulator): do not re-send
            return
        dt = min(max(now - self.last, 1e-3), 0.2); self.last = now
        lost = [] if not bool(self.get_parameter("track").value) else [
            s for s in SIDES if now - self.seen[s] > float(self.get_parameter("lost_timeout_s").value)]
        ql, qr = self.q["left"], self.q["right"]
        if lost and not self.descending:    # the markers are static, so coast on the filtered estimate; give up only after lost_timeout_s
            self._say(f"marker lost on {', '.join(lost)} for too long, holding"); return
        dql, dqr, info = self.servo.step(ql, qr, dt)
        if self.servo.done(ql, qr):
            self._say("converged"); return
        for s, q, dq in (("left", ql, dql), ("right", qr, dqr)):
            self._send(s, q + dq * 2 * self.dt, 2 * self.dt)
        e, exyz = [], []
        for a, q in zip(self.servo.arms, (ql, qr)):
            err = a.error(q)
            e.append(float("nan") if err is None else float(np.linalg.norm(err)) * 1000)
            exyz.append(None if err is None else np.asarray(err, dtype=float) * 1000)
        if any(np.isnan(v) for v in e):
            self._say("waiting for both markers")
            return
        dqn = [float(np.linalg.norm(d)) for d in (dql, dqr)]
        z = [float(a.m.tcp(q)[2]) for a, q in zip(self.servo.arms, (ql, qr))]
        tz = [float(a.target[2]) for a in self.servo.arms]
        self._say(f"servoing, error left {e[0]:.1f} mm right {e[1]:.1f} mm, tip gap {info['distance'] * 1000:.0f} mm")
        self.get_logger().info(
            f"diag |dq| {dqn[0]:.3f}/{dqn[1]:.3f} scales {np.round(info['scales'], 2).tolist()} guard {info['guard']:.2f} "
            f"tcp z {z[0]:.3f}/{z[1]:.3f} target z {tz[0]:.3f}/{tz[1]:.3f} "
            f"err mm L {np.round(exyz[0], 1).tolist()} R {np.round(exyz[1], 1).tolist()}",
            throttle_duration_sec=2.0)


def main(args=None):
    rclpy.init(args=args)
    node = DualMarkerServoNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node(); rclpy.shutdown()


if __name__ == "__main__":
    main()
