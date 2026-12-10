#!/usr/bin/env python3
"""Admittance controller node: wrench in, compliant Cartesian target out, for cartesian_impedance_controller.

  in:  ~/wrench  WrenchStamped  (conditioned wrench, base-frame axes; see wrench_sign)
       ~/tip_pose  PoseStamped  (cartesian_impedance_controller/tip_pose, used to start from the current pose)
       ~/reference PoseStamped  (optional, the pose to spring back to; default = pose at start)
  out: ~/target_pose  PoseStamped  (remap to /cartesian_impedance_controller/target_pose)
params: mass, damping, stiffness (3 values each), max_speed, rate_hz, wrench_sign (-1: input is the force the tool applies, as published by external_wrench_estimator;
+1: input is the force the environment applies, as a real F/T sensor reports it), force_setpoint (3 values, N, environment
force to hold, e.g. [0, 0, 5] to press with 5 N), force_limit_n (freezes motion above it), wrench_timeout_s (holds if the wrench goes stale)
Orientation is held at the reference; only position is admitted. The law is in admittance.py.
"""
import numpy as np
import rclpy
from geometry_msgs.msg import PoseStamped, WrenchStamped
from rclpy.node import Node

from ur_force_control.admittance import Admittance


class AdmittanceNode(Node):
    def __init__(self):
        super().__init__("admittance")
        p = self.declare_parameter
        self.adm = Admittance(
            mass=np.array(p("mass", [2.0] * 3).value, dtype=float),
            damping=np.array(p("damping", [150.0] * 3).value, dtype=float),
            stiffness=np.array(p("stiffness", [0.0] * 3).value, dtype=float),
            max_speed=float(p("max_speed", 0.02).value))
        rate = float(p("rate_hz", 200.0).value)
        self.dt = 1.0 / rate
        self.limit = float(p("force_limit_n", 30.0).value)
        self.sign = float(p("wrench_sign", -1.0).value)
        self.setpoint = np.array(p("force_setpoint", [0.0] * 3).value, dtype=float)
        self.force = np.zeros(3)
        self.last_wrench = None
        self.timeout = float(p("wrench_timeout_s", 0.5).value)
        self.ref = None
        self.ref_pose = None
        self.started = False
        self.pub = self.create_publisher(PoseStamped, "~/target_pose", 10)
        self.create_subscription(WrenchStamped, "~/wrench", self.on_wrench, 10)
        self.create_subscription(PoseStamped, "~/tip_pose", self.on_tip, 10)
        self.create_subscription(PoseStamped, "~/reference", self.on_ref, 10)
        self.create_timer(self.dt, self.tick)

    def on_wrench(self, m):
        f = m.wrench.force
        self.force = self.sign * np.array([f.x, f.y, f.z])
        self.last_wrench = self.get_clock().now()

    def on_tip(self, m):
        if self.ref_pose is None:                       # latch the first pose as the reference
            self.set_ref(m)
            self.adm.reset(self.ref)
            self.started = True

    def on_ref(self, m):
        self.set_ref(m)

    def set_ref(self, m):
        self.ref_pose = m
        self.ref = np.array([m.pose.position.x, m.pose.position.y, m.pose.position.z])

    def tick(self):
        if not self.started:
            return
        if self.last_wrench is None or (self.get_clock().now() - self.last_wrench).nanoseconds * 1e-9 > self.timeout:
            self.get_logger().warn("no fresh wrench, holding position", throttle_duration_sec=2.0)
            force = np.zeros(3)
            self.adm.vel[:] = 0.0
        elif np.linalg.norm(self.force) > self.limit:
            self.get_logger().warn("force limit exceeded, holding position", throttle_duration_sec=1.0)
            force = np.zeros(3)
            self.adm.vel[:] = 0.0
        else:
            force = self.force
        pos = self.adm.step(force - self.setpoint, self.ref, self.dt)
        out = PoseStamped()
        out.header = self.ref_pose.header
        out.header.stamp = self.get_clock().now().to_msg()
        out.pose.orientation = self.ref_pose.pose.orientation
        out.pose.position.x, out.pose.position.y, out.pose.position.z = map(float, pos)
        self.pub.publish(out)


def main():
    rclpy.init()
    rclpy.spin(AdmittanceNode())


if __name__ == "__main__":
    main()
