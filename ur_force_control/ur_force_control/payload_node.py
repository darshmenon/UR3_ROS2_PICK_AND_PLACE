#!/usr/bin/env python3
"""Payload estimation and compensation node.

  in:  ~/wrench    WrenchStamped  (force the tool applies, base axes: /ft/estimated_wrench)
       ~/tip_pose  PoseStamped    (tool orientation: /cartesian_impedance_controller/tip_pose)
  out: ~/output    WrenchStamped  (wrench minus the payload's weight; remap into wrench_filter or admittance)
services (std_srvs/Trigger): ~/capture (store the current averaged wrench and pose; hold still, free of contact),
  ~/solve (estimate mass and centre of mass from the captures, and use them), ~/clear (forget captures and payload)
No output while a payload is set and the tip pose is older than pose_timeout_s (default 0.5).
params: mass, com (3 values, m, tool frame) to start with a known payload, g, average_s (capture window, default 1.0)
Capture at two or more different tool orientations (20 degrees or more apart) so the centre of mass is determined; with one
orientation only the mass is trusted and com is left unchanged. Frame, as for the admittance node: base-aligned axes.
"""
from collections import deque

import numpy as np
import rclpy
from geometry_msgs.msg import PoseStamped, WrenchStamped
from rclpy.node import Node
from std_srvs.srv import Trigger

from ur_force_control.admittance_node import quat_to_matrix
from ur_force_control.payload import G, PayloadEstimator, compensate


class PayloadNode(Node):
    def __init__(self):
        super().__init__("payload")
        p = self.declare_parameter
        self.g = float(p("g", G).value)
        self.mass = float(p("mass", 0.0).value)
        self.com = np.array(p("com", [0.0] * 3).value, dtype=float)
        self.window = float(p("average_s", 1.0).value)
        self.est = PayloadEstimator(self.g)
        self.recent = deque()                                    # (time s, wrench)
        self.R = None
        self.R_time = 0.0
        self.pose_timeout = float(p("pose_timeout_s", 0.5).value)
        self.pub = self.create_publisher(WrenchStamped, "~/output", 10)
        self.create_subscription(WrenchStamped, "~/wrench", self.on_wrench, 10)
        self.create_subscription(PoseStamped, "~/tip_pose", self.on_pose, 10)
        self.create_service(Trigger, "~/capture", self.capture)
        self.create_service(Trigger, "~/solve", self.solve)
        self.create_service(Trigger, "~/clear", self.clear)

    def now(self):
        return self.get_clock().now().nanoseconds * 1e-9

    def on_pose(self, m):
        o = m.pose.orientation
        self.R = quat_to_matrix(o.x, o.y, o.z, o.w)
        self.R_time = self.now()

    def pose_fresh(self):
        return self.R is not None and self.now() - self.R_time <= self.pose_timeout

    def on_wrench(self, m):
        w = np.array([m.wrench.force.x, m.wrench.force.y, m.wrench.force.z,
                      m.wrench.torque.x, m.wrench.torque.y, m.wrench.torque.z])
        t = self.now()
        self.recent.append((t, w))
        while self.recent and t - self.recent[0][0] > self.window:
            self.recent.popleft()
        if self.mass > 0 and not self.pose_fresh():
            # Publishing raw or wrongly rotated weight would move the arm; stay silent so consumers hold.
            self.get_logger().warn("no fresh tip pose, not publishing", throttle_duration_sec=2.0)
            return
        out = WrenchStamped()
        out.header = m.header
        c = compensate(w, self.mass, self.com, self.R, self.g) if self.mass > 0 else w
        out.wrench.force.x, out.wrench.force.y, out.wrench.force.z = map(float, c[:3])
        out.wrench.torque.x, out.wrench.torque.y, out.wrench.torque.z = map(float, c[3:])
        self.pub.publish(out)

    def capture(self, _req, res):
        if not self.pose_fresh() or len(self.recent) < 5:
            res.success, res.message = False, "need a tip pose and a few wrench samples first"
            return res
        w = np.mean([x for _, x in self.recent], axis=0)
        self.est.add(w, self.R)
        res.success, res.message = True, f"captured {len(self.est.samples)}: force {np.round(w[:3], 2)} moment {np.round(w[3:], 3)}"
        self.get_logger().info(res.message)
        return res

    def solve(self, _req, res):
        if not self.est.samples:
            res.success, res.message = False, "nothing captured"
            return res
        mass, com, ok = self.est.solve()
        self.mass = max(mass, 0.0)
        if ok:
            self.com = com
        res.success = True
        res.message = (f"mass {mass:.3f} kg, com {np.round(com, 3)} m" if ok else
                       f"mass {mass:.3f} kg; centre of mass NOT determined (capture at another orientation), kept {np.round(self.com, 3)}")
        self.get_logger().info(res.message)
        return res

    def clear(self, _req, res):
        self.est = PayloadEstimator(self.g)
        self.mass, self.com = 0.0, np.zeros(3)
        res.success, res.message = True, "cleared"
        return res


def main():
    rclpy.init()
    rclpy.spin(PayloadNode())


if __name__ == "__main__":
    main()
