#!/usr/bin/env python3
"""ROS 2 node: whole-body coordination of the two UR3 arms carrying one object.

    ros2 launch ur_dual_coordination dual_coordination.launch.py

Bring both hands to the object (e.g. with the dual MTC pipeline or the joint controllers), then:

    ros2 service call /dual/grasp   std_srvs/srv/Trigger {}      # freeze the hands' relative pose = hold the object
    ros2 topic pub --once /dual/object_target geometry_msgs/msg/PoseStamped \
        "{header: {frame_id: world}, pose: {position: {x: 0.2, y: 0.0, z: 0.35}, orientation: {w: 1.0}}}"
    ros2 service call /dual/release std_srvs/srv/Trigger {}      # stop commanding

Every 20 ms it solves all 12 joints together (see controller.py) and streams a short joint trajectory to
/left_arm_controller and /right_arm_controller. Status is on /dual/status.
"""
import math
import threading
from typing import Dict, Optional

import numpy as np
import pinocchio as pin
import rclpy
from builtin_interfaces.msg import Duration
from geometry_msgs.msg import PoseStamped
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from control_msgs.action import GripperCommand
from sensor_msgs.msg import JointState
from std_msgs.msg import Bool, String
try:
    from ros_gz_interfaces.msg import Contacts
except ImportError:          # the Gazebo contact bridge is optional
    Contacts = None
from std_srvs.srv import Trigger
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

from ur_dual_coordination.controller import ControllerConfig, DualArmController
from ur_dual_coordination.handover import HandoverConfig, HandoverSequence, gripper_state_with_contact
from ur_dual_coordination.pregrasp import PreGraspConfig, PreGraspSequence, PreGraspStep
from ur_dual_coordination.grip_monitor import GripMonitor, GripMonitorConfig
from ur_dual_coordination.kinematics import ARM_JOINTS, GUARD_LINKS, DualArm


def min_jerk(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return 10 * t ** 3 - 15 * t ** 4 + 6 * t ** 5


class DualCoordinator(Node):
    def __init__(self):
        super().__init__("dual_coordinator")
        self.declare_parameter("rate_hz", 50.0)
        # 0 = scale time_from_start with joint lag (floor 0.05 s). A fixed 0.02 s used to override that
        # floor and reintroduced the ~29 mm return shortfall; dual_sim_test uses 0.3 when forcing fixed.
        self.declare_parameter("command_horizon", 0.0)
        self.declare_parameter("max_object_speed", 0.05)      # m/s along the object path
        self.declare_parameter("min_move_time", 1.5)          # s
        self.declare_parameter("arm_joints", list(ARM_JOINTS))  # joint-name suffixes of one arm, in order (other arms: set these)
        self.declare_parameter("tool_frame", "tool0")           # tool link suffix for the hands
        self.declare_parameter("guard_links", list(GUARD_LINKS))  # link suffixes sampled for the arm-to-arm distance check
        self.declare_parameter("comply_rate", 0.0)             # 1/s: let the commanded hand-to-hand pose yield toward the measured one (0 = rigid)
        self.declare_parameter("max_comply", 0.02)             # m: largest yield
        self.declare_parameter("grip_monitor", False)          # closed loop: slow down, tighten or stop when a finger creeps or the hands drift
        self.declare_parameter("tighten_effort_factor", 1.5)   # effort multiplier when a slipping hand is tightened
        self.declare_parameter("grasp_squeeze", 0.0)          # m: preload pressing the hands together once holding (0 = off, capped at 1 cm)
        self.declare_parameter("max_joint_speed", 1.0)        # rad/s
        self.declare_parameter("joint_state_timeout", 0.5)    # s: stop commanding if joint states go stale
        self.declare_parameter("lag_slow_start", 0.15)        # rad: above this joint lag the command is slowed, reaching 5% speed at resync_threshold (0 = off)
        self.declare_parameter("resync_threshold", 0.35)      # rad: resync the command to the measured joints if the arm lags this far
        self.declare_parameter("left_topic", "/left_arm_controller/joint_trajectory")
        self.declare_parameter("right_topic", "/right_arm_controller/joint_trajectory")
        self.declare_parameter("handover_x", 0.15)
        self.declare_parameter("handover_z", 1.215)
        self.declare_parameter("gripper_close", 0.8)
        self.declare_parameter("gripper_open", 0.0)
        self.declare_parameter("gripper_effort", 40.0)            # N, max effort sent with every gripper command
        self.declare_parameter("transfer_receiver", "right")      # arm that keeps the object in /dual/transfer
        self.declare_parameter("transfer_settle", 0.5)            # s both grippers stay closed before the giver opens
        self.declare_parameter("transfer_open_time", 1.0)         # s allowed for the giver's gripper to open
        self.declare_parameter("transfer_retreat_distance", 0.12) # m the giver backs away
        self.declare_parameter("transfer_retreat_time", 3.0)      # s for that move
        self.declare_parameter("transfer_use_gripper_state", False)  # gate on the finger joints; off: this bar reads 0.80 (closed) while held, so "holding" and "empty" cannot be told apart
        self.declare_parameter("gripper_open_below", 0.05)        # finger joint below this (and still) = "open"
        self.declare_parameter("gripper_empty_above", 0.75)       # at or above this (and still) = "empty"; set above gripper_close to never report empty
        self.declare_parameter("gripper_still", 0.02)             # rad/s: faster than this = "moving"
        self.declare_parameter("contact_object", "carry_bar")     # substring of the collision name that counts as "the object" for /dual/contact/* sensors
        self.declare_parameter("contact_timeout", 0.5)            # s: a /dual/<side>/fingertip_contact reading older than this is ignored
        self.declare_parameter("transfer_style", "release")       # "release": both hold, giver lets go; "pregrasp": receiver approaches and grasps first
        self.declare_parameter("transfer_pregrasp_distance", 0.12)  # m the receiver backs off before approaching (pregrasp style)
        self.declare_parameter("transfer_approach_time", 3.0)     # s for each of the back-off and approach moves (pregrasp style)
        self.declare_parameter("transfer_arrive_time", 1.0)       # s the hands hold still at the grasp pose before the receiver closes (pregrasp style)
        self.declare_parameter("transfer_grip_timeout", 5.0)      # s to wait for a gripper state before aborting

        self._lock = threading.Lock()
        self.dual: Optional[DualArm] = None
        self.ctl: Optional[DualArmController] = None
        self.q: Optional[np.ndarray] = None
        self._q_stamp = 0.0
        self.q_cmd: Optional[np.ndarray] = None     # what we last commanded (integrated, not re-read from the sim)
        self._mode = "idle"                  # idle | holding
        self._path = None                    # (start SE3, goal SE3, t0, duration)
        self._held_pose = None               # object pose captured at /dual/grasp, for /dual/return
        self._monitor: Optional[GripMonitor] = None
        self._lost = ""
        self._transfer: Optional[HandoverSequence] = None   # running /dual/transfer, if any
        self._fingers: Dict[str, tuple] = {}  # side -> (finger_joint position, velocity) from /joint_states
        self._contacts: Dict[str, tuple] = {}  # side -> (touching, stamp) from /dual/<side>/fingertip_contact (optional sensor)
        self._touch_stamp: Dict[str, float] = {}   # side -> last time a bridged Gazebo contact touched the object
        self._sensor_seen: Dict[str, bool] = {}    # side -> a bridged Contacts message has arrived (the sensor exists)
        self._transfer_phase = ""            # last phase of /dual/transfer ("done" is kept until the next one), for /dual/status

        latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                             reliability=ReliabilityPolicy.RELIABLE)
        self.create_subscription(String, "/robot_description", self._on_description, latched)
        self.create_subscription(JointState, "/joint_states", self._on_joint_state, 20)
        self.create_subscription(PoseStamped, "/dual/object_target", self._on_target, 10)
        if Contacts is not None:
            for side in ("left", "right"):
                for finger in (1, 2):
                    for idx in (0, 1, 2):
                        self.create_subscription(Contacts, f"/dual/contact/{side}_f{finger}_c{idx}",
                                                 lambda m, side=side: self._on_gz_contacts(side, m), 10)
        for side in ("left", "right"):
            self.create_subscription(Bool, f"/dual/{side}/fingertip_contact",
                                     lambda m, side=side: self._on_contact(side, bool(m.data)), 10)
        self.create_service(Trigger, "/dual/grasp", self._grasp)
        self.create_service(Trigger, "/dual/release", self._release)
        self.create_service(Trigger, "/dual/handover", self._handover)
        self.create_service(Trigger, "/dual/return", self._return_to_start)
        self.create_service(Trigger, "/dual/transfer", self._start_transfer)
        self._left_grip = ActionClient(self, GripperCommand, "/left_gripper_controller/gripper_cmd")
        self._right_grip = ActionClient(self, GripperCommand, "/right_gripper_controller/gripper_cmd")
        self._left_pub = self.create_publisher(JointTrajectory, self.get_parameter("left_topic").value, 10)
        self._right_pub = self.create_publisher(JointTrajectory, self.get_parameter("right_topic").value, 10)
        self._status_pub = self.create_publisher(String, "/dual/status", 10)
        self.create_timer(1.0 / self.get_parameter("rate_hz").value, self._tick)
        self.get_logger().info("DualCoordinator waiting for /robot_description and /joint_states")

    # -- inputs ----------------------------------------------------------------------------------------
    def _on_description(self, msg: String):
        if self.dual is not None:
            return
        try:
            self.dual = DualArm(msg.data, tool_frame=str(self.get_parameter("tool_frame").value),
                                arm_joints=list(self.get_parameter("arm_joints").value),
                                guard_links=list(self.get_parameter("guard_links").value))
            cfg = ControllerConfig(max_joint_speed=self.get_parameter("max_joint_speed").value,
                                   comply_rate=float(self.get_parameter("comply_rate").value),
                                   max_comply=float(self.get_parameter("max_comply").value))
            self.ctl = DualArmController(self.dual, cfg)
            self.get_logger().info(f"Dual-arm model loaded ({self.dual.nv} joints)")
        except Exception as e:            # noqa: BLE001
            self.get_logger().error(f"could not build the dual-arm model from /robot_description: {e}")

    def _on_joint_state(self, msg: JointState):
        if self.dual is None:
            return
        with self._lock:
            if self.q is None:
                self.q = np.zeros(self.dual.nv)
            for i, (name, pos) in enumerate(zip(msg.name, msg.position)):
                col = self.dual.col.get(name)
                if col is not None:
                    self.q[col] = pos
                for side in ("left", "right"):
                    if name == f"{side}_finger_joint":
                        vel = msg.velocity[i] if i < len(msg.velocity) else 0.0
                        self._fingers[side] = (float(pos), float(vel))
            self._q_stamp = self.get_clock().now().nanoseconds * 1e-9

    def _on_contact(self, side: str, touching: bool):
        with self._lock:
            self._contacts[side] = (touching, self.get_clock().now().nanoseconds * 1e-9)

    def _on_gz_contacts(self, side: str, msg):
        key = str(self.get_parameter("contact_object").value)
        touching = any(key in c.collision1.name or key in c.collision2.name for c in msg.contacts)
        now = self.get_clock().now().nanoseconds * 1e-9
        with self._lock:
            self._sensor_seen[side] = True
            if touching:
                self._touch_stamp[side] = now

    def _on_target(self, msg: PoseStamped):
        if self._mode != "holding" or self.q is None:
            self.get_logger().warn("ignoring /dual/object_target: call /dual/grasp first")
            return
        p = msg.pose
        goal = pin.SE3(pin.Quaternion(p.orientation.w, p.orientation.x, p.orientation.y, p.orientation.z).matrix(),
                       np.array([p.position.x, p.position.y, p.position.z]))
        self._set_object_goal(goal)

    def _set_object_goal(self, goal: pin.SE3):
        with self._lock:
            start = self.ctl.object_pose(self.q)
        dist = float(np.linalg.norm(goal.translation - start.translation))
        ang = float(np.linalg.norm(pin.log3(start.rotation.T @ goal.rotation)))
        dur = max(self.get_parameter("min_move_time").value,
                  dist / self.get_parameter("max_object_speed").value, ang / 0.4)
        self._path = (start, goal, self.get_clock().now().nanoseconds * 1e-9, dur)
        self.get_logger().info(f"moving the object {dist * 100:.1f} cm / {math.degrees(ang):.0f} deg in {dur:.1f} s")

    def _grasp(self, request, response):
        if self.q is None or self.ctl is None:
            response.success, response.message = False, "no joint states / robot model yet"
            return response
        with self._lock:
            self.ctl.set_grasp(self.q.copy())
            self.ctl.set_squeeze(max(float(self.get_parameter("grasp_squeeze").value), 0.0))
            obj = self.ctl.object_pose(self.q)
        self.q_cmd = self.q.copy()
        self._held_pose = obj
        self._mode, self._path = "holding", (obj, obj, 0.0, 1.0)
        self._close_grippers()
        self._lost = ""
        self._monitor = (GripMonitor(GripMonitorConfig(), self.get_clock().now().nanoseconds * 1e-9)
                         if self.get_parameter("grip_monitor").value else None)
        self.get_logger().info("grasp: holding, hands frozen" + (", grip monitor on" if self._monitor else ""))
        response.success = True
        response.message = f"holding: grippers closing, hands frozen; object at {obj.translation.round(3).tolist()}"
        return response

    def _handover(self, request, response):
        if self._mode != "holding":
            response.success, response.message = False, "call /dual/grasp first"
            return response
        msg = PoseStamped()
        msg.header.frame_id = "world"
        msg.pose.position.x = float(self.get_parameter("handover_x").value)
        msg.pose.position.z = float(self.get_parameter("handover_z").value)
        msg.pose.orientation.w = 1.0
        self._on_target(msg)
        response.success = True
        response.message = "moving the held object to the midline handover"
        return response

    def _return_to_start(self, request, response):
        if self._mode != "holding" or self._held_pose is None:
            response.success, response.message = False, "call /dual/grasp first"
            return response
        self._set_object_goal(self._held_pose)
        response.success = True
        response.message = "returning the held object to the grasp pose"
        return response

    def _start_transfer(self, request, response):
        if self._mode != "holding" or self.ctl is None:
            response.success, response.message = False, "call /dual/grasp first"
            return response
        if self._transfer is not None:
            response.success, response.message = False, "a transfer is already running"
            return response
        try:
            cfg = HandoverConfig(receiver=str(self.get_parameter("transfer_receiver").value),
                                 settle=float(self.get_parameter("transfer_settle").value),
                                 open_time=float(self.get_parameter("transfer_open_time").value),
                                 retreat_distance=float(self.get_parameter("transfer_retreat_distance").value),
                                 retreat_time=float(self.get_parameter("transfer_retreat_time").value),
                                 grip_timeout=float(self.get_parameter("transfer_grip_timeout").value))
            now = self.get_clock().now().nanoseconds * 1e-9
            style = str(self.get_parameter("transfer_style").value)
            if style == "pregrasp":
                cfg = PreGraspConfig(receiver=cfg.receiver, settle=cfg.settle, open_time=cfg.open_time,
                                     retreat_distance=cfg.retreat_distance, retreat_time=cfg.retreat_time,
                                     grip_timeout=cfg.grip_timeout,
                                     pregrasp_distance=float(self.get_parameter("transfer_pregrasp_distance").value),
                                     back_off_time=float(self.get_parameter("transfer_approach_time").value),
                                     approach_time=float(self.get_parameter("transfer_approach_time").value),
                                     arrive_time=float(self.get_parameter("transfer_arrive_time").value))
                seq = PreGraspSequence(cfg, now)
            elif style == "release":
                seq = HandoverSequence(cfg, now)
            else:
                raise ValueError(f"transfer_style must be 'release' or 'pregrasp', not {style!r}")
            with self._lock:
                self.ctl.begin_transfer(cfg.receiver)
                if style == "pregrasp":
                    self.ctl.set_carrier(cfg.giver)
        except ValueError as e:
            response.success, response.message = False, f"cannot start the transfer: {e}"
            return response
        self._transfer = seq
        self._transfer_phase = "starting"
        response.success = True
        response.message = f"transfer started ({style}): {cfg.receiver} keeps the object, {cfg.giver} opens and backs away"
        return response

    def _run_transfer(self, now: float):
        seq = self._transfer
        states = {}
        if self.get_parameter("transfer_use_gripper_state").value:
            with self._lock:
                kw = dict(open_below=float(self.get_parameter("gripper_open_below").value),
                          empty_above=float(self.get_parameter("gripper_empty_above").value),
                          still=float(self.get_parameter("gripper_still").value))
                timeout = float(self.get_parameter("contact_timeout").value)

                def contact(side):
                    if self._sensor_seen.get(side):      # Gazebo sensor: no recent touch means no contact
                        return now - self._touch_stamp.get(side, -1e9) <= timeout
                    reading = self._contacts.get(side)
                    return reading[0] if reading and now - reading[1] <= timeout else None
                states = {side: gripper_state_with_contact(*self._fingers[side], contact(side), **kw)
                          for side in ("left", "right") if side in self._fingers}
        step = seq.update(now, states.get(seq.cfg.receiver), states.get(seq.cfg.giver))
        self._transfer_phase = step.phase
        if isinstance(step, PreGraspStep):
            for side, command in step.commands.items():
                key = "gripper_open" if command == "open" else "gripper_close"
                self._set_gripper(side, float(self.get_parameter(key).value))
        elif step.giver_command == "open":
            self._set_gripper(seq.cfg.giver, float(self.get_parameter("gripper_open").value))
        with self._lock:
            if isinstance(step, PreGraspStep):
                self.ctl.set_carrier(step.carrier)
            self.ctl.set_separation(step.extra_separation)
        if step.done and step.phase == "aborted":
            self._transfer = None
            self.get_logger().warn(f"transfer aborted: {step.reason}")
            self._status(f"transfer aborted: {step.reason} (fingers {self._finger_text()})")
        elif step.done:
            self._transfer = None
            self._status(f"transfer done: {seq.cfg.receiver} holds the object, {seq.cfg.giver} is "
                         f"{seq.cfg.retreat_distance * 100:.0f} cm further away")
        return step

    def _finger_text(self) -> str:
        with self._lock:
            return " ".join(f"{side} {pos:.3f}@{vel:+.3f}" for side, (pos, vel) in sorted(self._fingers.items())) or "none"

    def _set_gripper(self, side: str, position: float):
        client = self._left_grip if side == "left" else self._right_grip
        if not client.server_is_ready():
            self.get_logger().warn(f"{side} gripper action server not ready: cannot move it to {position}")
            return
        goal = GripperCommand.Goal()
        goal.command.position = position
        goal.command.max_effort = float(self.get_parameter("gripper_effort").value)
        client.send_goal_async(goal)

    def _close_grippers(self):
        position = float(self.get_parameter("gripper_close").value)
        for client in (self._left_grip, self._right_grip):
            if not client.server_is_ready():
                continue
            goal = GripperCommand.Goal()
            goal.command.position = position
            goal.command.max_effort = float(self.get_parameter("gripper_effort").value)
            client.send_goal_async(goal)

    def _tighten(self, side: str):
        client = self._left_grip if side == "left" else self._right_grip
        if not client.server_is_ready():
            return
        goal = GripperCommand.Goal()
        goal.command.position = float(self.get_parameter("gripper_close").value)
        goal.command.max_effort = float(self.get_parameter("gripper_effort").value) * float(self.get_parameter("tighten_effort_factor").value)
        client.send_goal_async(goal)
        self.get_logger().warn(f"grip monitor: tightening the {side} hand")

    def _release(self, request, response):
        self._mode, self._path, self._transfer = "idle", None, None
        if self.ctl is not None:
            self.ctl.set_squeeze(0.0)
        self._monitor, self._lost = None, ""
        response.success, response.message = True, "released"
        return response

    # -- control loop ----------------------------------------------------------------------------------
    def _tick(self):
        if self._mode != "holding" or self.ctl is None or self.q is None or self._path is None:
            return
        now = self.get_clock().now().nanoseconds * 1e-9
        if now - self._q_stamp > self.get_parameter("joint_state_timeout").value:
            self._status("joint states are stale: not commanding")
            return
        dt = 1.0 / self.get_parameter("rate_hz").value
        if self._transfer is not None:
            self._run_transfer(now)
        start, goal, t0, dur = self._path
        s = min_jerk((now - t0) / dur) if t0 > 0 else 1.0
        target = pin.SE3(start.rotation @ pin.exp3(s * pin.log3(start.rotation.T @ goal.rotation)),
                         start.translation + s * (goal.translation - start.translation))
        with self._lock:
            q_meas = self.q.copy()
        if not np.all(np.isfinite(q_meas)):
            self._status("joint states contain NaN or inf: not commanding")
            return
        # Integrate our own command instead of restarting from the measured joints every tick: each step is only
        # a few milliradians, which the arm controller does not follow (the object stalled ~3 cm short). The measured
        # joints are only a safety check: if the arm lags the command by more than resync_threshold, resync to it.
        resynced = False
        if self.q_cmd is None or float(np.max(np.abs(self.q_cmd - q_meas))) > self.get_parameter("resync_threshold").value:
            self.q_cmd = q_meas
            resynced = True
        lag = {}
        for side in ("left", "right"):
            per = {j: float(self.q_cmd[self.dual.col[f"{side}_{j}"]] - q_meas[self.dual.col[f"{side}_{j}"]]) for j in self.dual.arm_joints}
            worst = max(per, key=lambda j: abs(per[j]))
            lag[side] = (abs(per[worst]), worst, per)
        if self._lost:
            self._status(f"object lost, holding still: {self._lost}")
            return
        monitor_speed = 1.0
        if self._monitor is not None:
            with self._lock:
                fingers = {side: pv[0] for side, pv in self._fingers.items()}
            dec = self._monitor.update(now, fingers, self.ctl.relative_drift(q_meas))
            monitor_speed = dec.speed_scale
            for side in dec.tighten:
                self._tighten(side)
            if dec.lost:
                self._lost = dec.lost
                self.get_logger().error(f"grip monitor: object lost, stopping: {dec.lost}")
                return
            if dec.note:
                self.get_logger().info(f"grip monitor: {dec.note}, speed x{dec.speed_scale:.2f}", throttle_duration_sec=1.0)
        # slow the command as the arms fall behind, so it never reaches the resync snap-back (which breaks the rigid hold)
        slow0, thr = float(self.get_parameter("lag_slow_start").value), float(self.get_parameter("resync_threshold").value)
        worst = float(np.max(np.abs(self.q_cmd - q_meas)))
        speed = 1.0 if slow0 <= 0 or thr <= slow0 else float(np.clip(1.0 - (worst - slow0) / (thr - slow0), 0.05, 1.0))
        st = self.ctl.step(self.q_cmd, target, dt=dt * speed * monitor_speed, q_meas=q_meas)
        self.q_cmd = st.q
        self._publish(st.q, dt)
        meas_err = float(np.linalg.norm(pin.log6(target.inverse() * self.ctl.object_pose(q_meas)).vector[:3]))
        self._status(f"object {meas_err * 1000:.1f} mm from target (measured), hand-to-hand {st.rel_error * 1000:.2f} mm, "
                     f"arm distance {st.min_distance * 100:.0f} cm" + (f", limits: {st.saturated}" if st.saturated else "")
                     + (f", squeeze {st.squeeze * 1000:.1f} mm (axial {st.axial_error * 1000:+.1f} mm)" if st.squeeze else "")
                     + (", TARGET CLAMPED" if st.target_clamped else "")
                     + (f", comply {st.comply * 1000:.1f} mm" if st.comply else "")
                     + (f", lag left {lag['left'][0]:.3f} ({lag['left'][1]}) right {lag['right'][0]:.3f} ({lag['right'][1]}) rad"
                        f"{' RESYNC' if resynced else ''}, right joints "
                        + " ".join(f"{v:+.2f}" for v in lag['right'][2].values()))
                     + f", fingers {self._finger_text()}")

    def _publish(self, q_cmd: np.ndarray, dt: float):
        for side, pub in (("left", self._left_pub), ("right", self._right_pub)):
            msg = JointTrajectory()
            # name each joint explicitly and read its position by name: the model's column order need not match
            # the order of any list of names (indexing a name list with a column number sent the wrong names)
            msg.joint_names = [f"{side}_{j}" for j in self.dual.arm_joints]
            pt = JointTrajectoryPoint()
            pt.positions = [float(q_cmd[self.dual.col[n]]) for n in msg.joint_names]
            # A 2.5-tick horizon gets replaced before the arm arrives, so a return
            # stalls about 30 mm short. Give the controller long enough to cover
            # the joint error it still has.
            delta = 0.0
            if self.q is not None:
                delta = float(np.max(np.abs(q_cmd - self.q)))
            horizon = max(2.5 * dt, 1.3 * delta / self.get_parameter("max_joint_speed").value, 0.05)
            fixed = float(self.get_parameter("command_horizon").value)
            if fixed > 0.0:
                horizon = fixed
            ns = int(horizon * 1e9)
            pt.time_from_start = Duration(sec=ns // 10 ** 9, nanosec=ns % 10 ** 9)
            msg.points = [pt]
            pub.publish(msg)

    def _status(self, text: str):
        self.get_logger().info(text, throttle_duration_sec=2.0)
        phase = f" transfer={self._transfer_phase}" if self._transfer_phase else ""
        self._status_pub.publish(String(data=f"[{self._mode}{phase}] {text}"))


def main(args=None):
    rclpy.init(args=args)
    node = DualCoordinator()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    node.destroy_node()
    rclpy.shutdown()


if __name__ == "__main__":
    main()
