#!/usr/bin/env python3
"""Marker-guided servoing of the UR3 TCP.

camera image -> ArUco pose -> base_link (TF) -> Kalman filter -> position-based law
-> damped least-squares joint velocity with null-space joint centring -> /arm_controller/joint_trajectory

Params: marker_id, marker_size, image_topic, camera_info_topic, camera_frame (empty = image header frame),
hover_offset_z, gain, v_max, rate_hz, tolerance, tcp_offset_xyz, null_gain, dq_max, lost_timeout_s
Services: /marker_servo/start, /marker_servo/stop   Topic: /marker_servo/status (String)
"""
import os
import time

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):   # tiny matrices: BLAS threads only burn CPU
    os.environ.setdefault(_v, "1")

import numpy as np
import rclpy
import tf2_ros
from builtin_interfaces.msg import Duration
from cv_bridge import CvBridge
from geometry_msgs.msg import PoseStamped
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import CameraInfo, Image, JointState
from std_msgs.msg import String
from std_srvs.srv import Trigger
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

from ur_visual_servo import ur3_kinematics as kin
from ur_visual_servo.dls_ik import dls_step
from ur_visual_servo.kalman import PositionKalman
from ur_visual_servo.marker_pose import detect_marker_poses, rvec_to_matrix
from ur_visual_servo.pbvs import pbvs_twist

SENSOR_QOS = QoSProfile(reliability=ReliabilityPolicy.BEST_EFFORT, history=HistoryPolicy.KEEP_LAST, depth=1)
BASE = "base_link"


def _tf_to_matrix(tf) -> np.ndarray:
    t, q = tf.transform.translation, tf.transform.rotation
    x, y, z, w = q.x, q.y, q.z, q.w
    R = np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                  [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                  [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])
    T = np.eye(4)
    T[:3, :3], T[:3, 3] = R, [t.x, t.y, t.z]
    return T


class MarkerServoNode(Node):
    def __init__(self):
        super().__init__("marker_servo_node")
        p = self.declare_parameter
        p("marker_id", 0); p("marker_size", 0.10)
        p("image_topic", "/camera_wrist/color/image_raw"); p("camera_info_topic", "/camera_wrist/camera_info")
        p("camera_frame", ""); p("hover_offset_z", 0.10); p("gain", 1.5); p("v_max", 0.08); p("rate_hz", 20.0)
        p("tolerance", 0.004); p("tcp_offset_xyz", [0.0, 0.0, 0.145]); p("null_gain", 0.3); p("hold_tilt", True); p("align_yaw", True); p("dq_max", 0.6)
        p("lost_timeout_s", 6.0); p("marker_guess", [0.35, 0.0, 0.056]); p("track", True); p("look_height", 0.26)
        g = lambda n: self.get_parameter(n).value
        self.marker_id, self.marker_size = int(g("marker_id")), float(g("marker_size"))
        self.cam_frame_override = str(g("camera_frame"))
        self.hover = float(g("hover_offset_z")); self.gain = float(g("gain")); self.v_max = float(g("v_max"))
        self.tol = float(g("tolerance")); self.tcp_offset = np.array(g("tcp_offset_xyz"), dtype=float)
        self.null_gain = float(g("null_gain")); self.dq_max = float(g("dq_max"))
        self.lost_timeout = float(g("lost_timeout_s")); self.dt = 1.0 / float(g("rate_hz"))

        self.kf = PositionKalman(static=True)
        self.last_seen = 0.0
        self.yaw4 = None              # filtered marker heading as exp(4j*psi): a square repeats every 90 degrees
        self.last_pred = time.monotonic()
        self.K = self.dist = None
        self.q = None
        self.T_dh_base = None          # calibrated transform from base_link to the DH base frame
        self.active = False
        self.bridge = CvBridge()
        self.tf_buffer = tf2_ros.Buffer()
        self.tf_listener = tf2_ros.TransformListener(self.tf_buffer, self)

        self.create_subscription(CameraInfo, str(g("camera_info_topic")), self._info_cb, SENSOR_QOS)
        self.create_subscription(Image, str(g("image_topic")), self._image_cb, SENSOR_QOS)
        self.create_subscription(JointState, "/joint_states", self._js_cb, SENSOR_QOS)
        self.pub = self.create_publisher(JointTrajectory, "/arm_controller/joint_trajectory", 10)
        self.status = self.create_publisher(String, "/marker_servo/status", 10)
        self.create_service(Trigger, "/marker_servo/start", self._start)
        self.create_service(Trigger, "/marker_servo/stop", self._stop)
        self.create_service(Trigger, "/marker_servo/look_down", self._look)
        self.sim_t = 0.0; self.last_cmd_t = -1.0
        self.create_timer(self.dt, self._tick)
        self.get_logger().info(f"marker servo ready: marker {self.marker_id}, {self.marker_size} m")

    # -- inputs -----------------------------------------------------------------------------------
    def _info_cb(self, msg):
        self.K = np.array(msg.k, dtype=float).reshape(3, 3)
        self.dist = np.array(msg.d, dtype=float)

    def _js_cb(self, msg):
        self.sim_t = msg.header.stamp.sec + msg.header.stamp.nanosec * 1e-9
        pos = dict(zip(msg.name, msg.position))
        if all(n in pos for n in kin.JOINT_NAMES):
            self.q = np.array([pos[n] for n in kin.JOINT_NAMES])

    def _image_cb(self, msg):
        if self.K is None:
            return
        frame = self.cam_frame_override or msg.header.frame_id
        try:
            tf = self.tf_buffer.lookup_transform(BASE, frame, rclpy.time.Time())
        except Exception:
            return
        img = self.bridge.imgmsg_to_cv2(msg, "bgr8")
        poses = detect_marker_poses(img, self.K, self.dist, self.marker_size)
        if self.marker_id not in poses:
            return
        if not bool(self.get_parameter("track").value):      # frozen estimate (e.g. while lifting the marked object)
            return
        rvec, tvec = poses[self.marker_id]
        T_base_cam = _tf_to_matrix(tf)
        p_base = (T_base_cam @ np.append(tvec, 1.0))[:3]
        x_axis = (T_base_cam[:3, :3] @ rvec_to_matrix(rvec))[:, 0]
        z4 = np.exp(4j * np.arctan2(x_axis[1], x_axis[0]))
        self.yaw4 = z4 if self.yaw4 is None else 0.8 * self.yaw4 + 0.2 * z4
        now = time.monotonic()
        self.kf.predict(now - self.last_pred); self.last_pred = now
        if self.kf.update(p_base):
            self.last_seen = now

    # -- control ----------------------------------------------------------------------------------
    def _start(self, req, res):
        self.active = True
        res.success, res.message = True, "started"
        return res

    def _stop(self, req, res):
        self.active = False
        res.success, res.message = True, "stopped"
        return res

    def _look(self, req, res):
        """Move to a look-down pose above `marker_guess` (base_link frame) at `look_height`, so the wrist camera sees the marker."""
        if self.q is None or (self.T_dh_base is None and not self._calibrate()):
            res.success, res.message = False, "no joint states or TF yet"; return res
        R, t = self.T_dh_base[:3, :3], self.T_dh_base[:3, 3]
        guess = np.array(self.get_parameter("marker_guess").value, dtype=float)
        target_dh = R.T @ (guess + np.array([0.0, 0.0, float(self.get_parameter("look_height").value)]) - t)
        q, ok = kin.look_down_q(target_dh, self.q)
        if not ok:
            res.success, res.message = False, "no look-down solution"; return res
        traj = JointTrajectory(joint_names=list(kin.JOINT_NAMES))
        pt = JointTrajectoryPoint(positions=[float(x) for x in q]); pt.time_from_start = Duration(sec=6)
        traj.points.append(pt); self.pub.publish(traj)
        res.success, res.message = True, "moving to the look-down pose"
        return res

    def _say(self, text):
        self.status.publish(String(data=text))

    def _calibrate(self):
        """Pin the DH base frame to base_link using the live flange pose from TF."""
        try:
            tf = self.tf_buffer.lookup_transform(BASE, "tool0", rclpy.time.Time())
        except Exception:
            return False
        self.T_dh_base = _tf_to_matrix(tf) @ np.linalg.inv(kin.fk(self.q))
        return True

    def _tick(self):
        if not self.active or self.q is None or not self.kf.initialised:
            return
        if self.sim_t - self.last_cmd_t < 0.8 * self.dt:      # nothing new in sim time (slow simulator): do not re-send
            return
        self.last_cmd_t = self.sim_t
        now = time.monotonic()
        if now - self.last_seen > self.lost_timeout:
            self._say("marker lost, holding")  # coasts on the filtered estimate until lost_timeout_s
            return
        if self.T_dh_base is None and not self._calibrate():
            return
        R, t = self.T_dh_base[:3, :3], self.T_dh_base[:3, 3]
        self.kf.predict(now - self.last_pred); self.last_pred = now
        target = self.kf.position + np.array([0.0, 0.0, float(self.get_parameter("hover_offset_z").value)])
        tcp = R @ kin.tcp_position(self.q, self.tcp_offset) + t
        err = target - tcp
        rot = np.zeros(3)                       # rotation (base_link) that would square the gripper up
        if self.get_parameter("hold_tilt").value:
            # tool axis vertical, and the finger closing axis (tool y) parallel to a marker edge
            Rt = R @ kin.fk(self.q)[:3, :3]
            rot = np.cross(Rt[:, 2], np.array([0.0, 0.0, -1.0]))
            if self.get_parameter("align_yaw").value and self.yaw4 is not None:
                psi = np.arctan2(Rt[1, 1], Rt[0, 1])
                rot[2] = np.angle(self.yaw4 * np.exp(-4j * psi)) / 4.0
        if np.linalg.norm(err) < self.tol and np.linalg.norm(rot) < 0.03:
            self._say("converged")
            return
        v = pbvs_twist(tcp, target, gain=self.gain, v_max=self.v_max)[:3]
        J = R @ kin.position_jacobian(self.q, self.tcp_offset)
        task = v
        if self.get_parameter("hold_tilt").value:
            J = np.vstack([J, R @ kin.pose_jacobian(self.q, self.tcp_offset)[3:]])
            task = np.concatenate([v, np.clip(2.0 * rot, -0.6, 0.6)])
        dq = dls_step(J, task, self.q, kin.LOWER, kin.UPPER, null_gain=self.null_gain, dq_max=self.dq_max)
        traj = JointTrajectory(joint_names=list(kin.JOINT_NAMES))
        pt = JointTrajectoryPoint(positions=(self.q + dq * 2 * self.dt).tolist())
        pt.time_from_start = Duration(sec=0, nanosec=int(2 * self.dt * 1e9))
        traj.points.append(pt)
        self.pub.publish(traj)
        if np.linalg.norm(rot) >= 0.03:
            self._say(f"aligning, {np.degrees(np.linalg.norm(rot)):.1f} deg off, {np.linalg.norm(err) * 1000:.1f} mm away")
        else:
            self._say(f"servoing, error {np.linalg.norm(err) * 1000:.1f} mm")


def main(args=None):
    rclpy.init(args=args)
    node = MarkerServoNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
