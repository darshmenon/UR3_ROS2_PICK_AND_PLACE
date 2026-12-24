#!/usr/bin/env python3
"""Admittance press on the position interface (joint trajectory controller). DRY RUN BY DEFAULT: it publishes nothing.

  in:  ~/wrench          WrenchStamped   F/T sensor; the free-space reading is removed as a bias at start
       /joint_states, /robot_description
  out: ~/command         JointTrajectory (remap to /arm_controller/joint_trajectory; on a real UR the scaled one)
       ~/status          String          pressing, done, or stopped: <reason>
params: dry_run (true: compute and log only), tip_frame, joints, f_target (2 N), abort_force (10 N), expected_contact
(m below the start pose where contact is expected), max_depth (m allowed past that), mass, damping, duration, follow_tol
(rad the measured joints may lag the last command before it stops, live only), jerk_limit (m/s^3 cap on the z command, 0 = off), approach_accel (m/s^2, 0 = off) and v_touch (m/s)
for the approach-speed schedule,
command_time (time_from_start of each streamed point), rate_hz, bias_s (free-space seconds averaged for the bias)
The force is the magnitude of the change from the bias, as in the Gazebo press test, so a wrong sensor sign cannot make it
press harder; the abort force and the depth limit bound the rest. After done or a stop it sends the start pose once.
The abort force is also checked on the whole force vector, so a side contact stops the press.
Run in Gazebo (testing/position_admittance_sim.py) before the all-axes check was added; never on hardware.
"""
import numpy as np
import rclpy
from builtin_interfaces.msg import Duration
from geometry_msgs.msg import WrenchStamped
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import JointState
from std_msgs.msg import String
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

from ur_force_control.position_admittance import PeakHold, PositionAdmittance
from ur_force_control.press_core import pinocchio_fk

JOINTS = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]


class PositionAdmittanceNode(Node):
    def __init__(self):
        super().__init__("position_admittance")
        p = self.declare_parameter
        self.dry = bool(p("dry_run", True).value)
        self.tip = str(p("tip_frame", "tool0").value)
        self.joints = list(p("joints", JOINTS).value)
        self.kw = dict(f_target=float(p("f_target", 2.0).value), abort_force=float(p("abort_force", 10.0).value),
                       expected_contact=float(p("expected_contact", 0.02).value), max_depth=float(p("max_depth", 0.004).value),
                       mass=float(p("mass", 50.0).value), damping=float(p("damping", 1000.0).value),
                       duration=float(p("duration", 30.0).value))
        self.cmd_time = float(p("command_time", 0.05).value)
        self.follow_tol = float(p("follow_tol", 0.05).value)
        self.kw["jerk_limit"] = float(p("jerk_limit", 0.0).value)       # m/s^3 on the z command, 0 = off
        self.kw["approach_accel"] = float(p("approach_accel", 0.0).value)   # m/s^2 approach schedule near the face, 0 = off
        self.kw["contact_force"] = float(p("contact_force", 0.0).value)   # N that counts as contact (freeze + damping ramp), 0 = off
        self.kw["rate_limit"] = float(p("rate_limit", 0.0).value)       # N/s force rise that stops the descent, 0 = off
        self.kw["v_touch"] = float(p("v_touch", 0.004).value)           # m/s allowed at the face when the schedule is on
        self.dt = 1.0 / float(p("rate_hz", 100.0).value)
        self.bias_s = float(p("bias_s", 1.0).value)
        self.urdf, self.q, self.core, self.bias_samples = None, None, None, []
        self.total = 0.0
        self.total_peak = PeakHold()
        self.tripped_at = 0.0
        self.bias, self.force, self.force_stamp, self.t0, self.last, self.sent_retreat = None, 0.0, None, None, None, False
        self.pub = self.create_publisher(JointTrajectory, "~/command", 10)
        self.status_pub = self.create_publisher(String, "~/status", 10)
        self.create_subscription(JointState, "/joint_states", self.on_js, 50)
        self.create_subscription(WrenchStamped, "~/wrench", self.on_wrench, 50)
        self.create_subscription(String, "/robot_description", lambda m: setattr(self, "urdf", m.data),
                                 QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                                            reliability=ReliabilityPolicy.RELIABLE))
        self.create_timer(self.dt, self.tick)
        self.get_logger().warn("DRY RUN: nothing is published to the arm" if self.dry else "LIVE: streaming joint commands")

    def on_js(self, m):
        d = dict(zip(m.name, m.position))
        if all(j in d for j in self.joints):
            self.q = np.array([d[j] for j in self.joints])

    def on_wrench(self, m):
        f = np.array([m.wrench.force.x, m.wrench.force.y, m.wrench.force.z])
        self.force_stamp = self.get_clock().now()
        if self.bias is None:
            self.bias_samples.append(f)
        else:
            self.force = float(abs(f[2] - self.bias[2]))
            self.total = float(np.linalg.norm(f - self.bias))
            self.total_peak.update(self.total)

    def now(self):
        return self.get_clock().now().nanoseconds * 1e-9

    def tick_total(self, peak):
        """Largest all-axes force since the last tick; kept so the stop message names the value that tripped it."""
        self.tripped_at = max(peak, self.total)
        return self.tripped_at

    def say(self, text):
        self.status_pub.publish(String(data=text))

    def send(self, q, secs):
        if self.dry:
            return
        tr = JointTrajectory(joint_names=self.joints)
        tr.points = [JointTrajectoryPoint(positions=[float(x) for x in q],
                                          time_from_start=Duration(sec=int(secs), nanosec=int((secs % 1) * 1e9)))]
        self.pub.publish(tr)

    def tick(self):
        if self.q is None or self.urdf is None or self.force_stamp is None:
            return
        if self.core is None:
            if self.t0 is None:
                self.t0 = self.now()
            if self.now() - self.t0 < self.bias_s:
                return                                    # free-space averaging, the arm must be still and unloaded
            if len(self.bias_samples) < 20:
                self.get_logger().error("fewer than 20 wrench samples in the bias window, not starting",
                                        throttle_duration_sec=2.0)
                return
            self.bias = np.mean(self.bias_samples, axis=0)
            fk = pinocchio_fk(self.urdf, self.joints, tip=self.tip)
            self.core = PositionAdmittance(fk, self.q, follow_tol=None if self.dry else self.follow_tol, **self.kw)
            self.t0 = self.last = self.now()
            self.get_logger().info(f"start: bias z {self.bias[2]:.3f} N, f_target {self.kw['f_target']} N, "
                                   f"abort {self.kw['abort_force']} N, speed {self.core.cfg.speed * 1000:.1f} mm/s")
            return
        now = self.now()
        age = (self.get_clock().now() - self.force_stamp).nanoseconds * 1e-9
        c = self.core.step(now - self.t0, now - self.last, self.force, age, self.q, total=self.tick_total(self.total_peak.take()))
        self.last = now
        self.say(c.status)
        if c.q is not None:
            self.send(c.q, self.cmd_time)
            return
        if not self.sent_retreat:
            self.sent_retreat = True
            self.get_logger().warn(f"{c.status} (z {self.force:.2f} N, all axes peak {self.tripped_at:.2f} N): retreating to the start pose" + (" (dry run, not sent)" if self.dry else ""))
            self.send(self.core.q0, 3.0)


def main():
    rclpy.init()
    node = PositionAdmittanceNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
