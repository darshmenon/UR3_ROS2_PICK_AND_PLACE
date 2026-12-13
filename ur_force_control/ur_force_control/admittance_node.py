#!/usr/bin/env python3
"""Admittance controller node: wrench in, compliant Cartesian target out, for cartesian_impedance_controller.

  in:  ~/wrench  WrenchStamped  (conditioned wrench, base-frame axes; see wrench_sign)
       ~/tip_pose  PoseStamped  (cartesian_impedance_controller/tip_pose, used to start from the current pose)
       ~/reference PoseStamped  (optional, the pose to spring back to; default = pose at start)
  out: ~/target_pose  PoseStamped  (remap to /cartesian_impedance_controller/target_pose)
params: selection (3 values, 1 = force-controlled axis, 0 = position-controlled axis; default all 1), mass, damping, stiffness (3 values each), max_speed, rate_hz, wrench_sign (-1: input is the force the tool applies, as published by external_wrench_estimator;
+1: input is the force the environment applies, as a real F/T sensor reports it), force_setpoint (3 values, N, environment
force to hold, e.g. [0, 0, 5] to press with 5 N), force_limit_n (freezes motion above it), wrench_timeout_s (holds if the wrench goes stale)
Orientation is held at the reference unless rotational:=true: then the moment of the wrench (rot_inertia, rot_damping, rot_stiffness,
rot_max_rate, rot_max_angle, moment_setpoint, same wrench_sign) turns it, up to rot_max_angle from the reference. The law is in admittance.py.
"""
import copy

import numpy as np
import rclpy
from geometry_msgs.msg import PoseStamped, WrenchStamped
from rclpy.node import Node

from ur_force_control.admittance import Admittance, AdmittanceRot, net_force, rotvec_to_matrix


def quat_to_matrix(x, y, z, w):
    n = x * x + y * y + z * z + w * w
    x, y, z, w = (c / np.sqrt(n) for c in (x, y, z, w))
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def matrix_to_quat(R):
    t = np.trace(R)
    if t > 0:
        s = 2 * np.sqrt(t + 1)
        q = [(R[2, 1] - R[1, 2]) / s, (R[0, 2] - R[2, 0]) / s, (R[1, 0] - R[0, 1]) / s, s / 4]
    else:
        i = int(np.argmax(np.diag(R)))
        j, k = (i + 1) % 3, (i + 2) % 3
        s = 2 * np.sqrt(1 + R[i, i] - R[j, j] - R[k, k])
        q = [0.0] * 4
        q[i], q[j], q[k], q[3] = s / 4, (R[j, i] + R[i, j]) / s, (R[k, i] + R[i, k]) / s, (R[k, j] - R[j, k]) / s
    return np.array(q) / np.linalg.norm(q)


class AdmittanceNode(Node):
    def __init__(self):
        super().__init__("admittance")
        p = self.declare_parameter
        self.adm = Admittance(
            mass=np.array(p("mass", [2.0] * 3).value, dtype=float),
            damping=np.array(p("damping", [150.0] * 3).value, dtype=float),
            stiffness=np.array(p("stiffness", [0.0] * 3).value, dtype=float),
            max_speed=float(p("max_speed", 0.02).value),
            selection=np.array(p("selection", [1.0] * 3).value, dtype=float))
        self.rotational = bool(p("rotational", False).value)
        self.rot = AdmittanceRot(
            inertia=np.array(p("rot_inertia", [0.05] * 3).value, dtype=float),
            damping=np.array(p("rot_damping", [3.0] * 3).value, dtype=float),
            stiffness=np.array(p("rot_stiffness", [0.0] * 3).value, dtype=float),
            max_rate=float(p("rot_max_rate", 0.3).value), max_angle=float(p("rot_max_angle", 0.35).value))
        self.moment_setpoint = np.array(p("moment_setpoint", [0.0] * 3).value, dtype=float)
        self.moment = np.zeros(3)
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
        t = m.wrench.torque
        self.moment = self.sign * np.array([t.x, t.y, t.z])
        self.last_wrench = self.get_clock().now()

    def on_tip(self, m):
        if not self.started:                            # the first tip pose starts the loop; it is the reference unless one was given
            if self.ref_pose is None:
                self.set_ref(m)
            self.adm.reset([m.pose.position.x, m.pose.position.y, m.pose.position.z])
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
            hold = True
        elif np.linalg.norm(self.force) > self.limit:
            self.get_logger().warn("force limit exceeded, holding position", throttle_duration_sec=1.0)
            hold = True
        else:
            hold = False
        if hold:
            self.adm.vel[:] = 0.0
            self.rot.omega[:] = 0.0
            self.moment = np.zeros(3)
        try:
            pos = self.adm.step(net_force(self.force, self.setpoint, hold), self.ref, self.dt)
        except ValueError as e:      # unstable gains for this rate: keep the last target instead of killing the node
            self.get_logger().error(f"admittance step rejected: {e}", throttle_duration_sec=2.0)
            return
        out = PoseStamped()
        out.header = copy.deepcopy(self.ref_pose.header)
        out.header.stamp = self.get_clock().now().to_msg()
        out.pose.orientation = copy.deepcopy(self.ref_pose.pose.orientation)   # not shared: the rotational branch writes into it
        if self.rotational:
            o = self.ref_pose.pose.orientation
            theta = self.rot.step(self.moment - self.moment_setpoint, self.dt)
            q = matrix_to_quat(rotvec_to_matrix(theta) @ quat_to_matrix(o.x, o.y, o.z, o.w))
            out.pose.orientation.x, out.pose.orientation.y, out.pose.orientation.z, out.pose.orientation.w = map(float, q)
        out.pose.position.x, out.pose.position.y, out.pose.position.z = map(float, pos)
        self.pub.publish(out)


def main():
    rclpy.init()
    rclpy.spin(AdmittanceNode())


if __name__ == "__main__":
    main()
