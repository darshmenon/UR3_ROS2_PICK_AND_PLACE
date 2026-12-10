#!/usr/bin/env python3
"""Conditions a wrench (bias, low-pass, deadband) between a raw source and the admittance node.

  in:  ~/input   geometry_msgs/WrenchStamped  (remap to /ft/estimated_wrench or the real sensor topic)
  out: ~/output  geometry_msgs/WrenchStamped
  srv: ~/zero    std_srvs/Trigger  (take the current raw reading as bias, arm must be in free space)
params: cutoff_hz (5.0), deadband_force (2.0 N), deadband_torque (0.1 Nm)
"""
import rclpy
from geometry_msgs.msg import WrenchStamped
from rclpy.node import Node
from std_srvs.srv import Trigger

from ur_force_control.wrench_conditioner import WrenchConditioner


class WrenchFilterNode(Node):
    def __init__(self):
        super().__init__("wrench_filter")
        f = self.declare_parameter("deadband_force", 2.0).value
        t = self.declare_parameter("deadband_torque", 0.1).value
        self.cond = WrenchConditioner(self.declare_parameter("cutoff_hz", 5.0).value, (f,) * 3 + (t,) * 3)
        self.last = None
        self.pub = self.create_publisher(WrenchStamped, "~/output", 10)
        self.create_subscription(WrenchStamped, "~/input", self.on_wrench, 10)
        self.create_service(Trigger, "~/zero", self.on_zero)

    def on_wrench(self, msg):
        stamp = msg.header.stamp.sec + msg.header.stamp.nanosec * 1e-9
        dt = 0.0 if self.last is None else stamp - self.last
        self.last = stamp
        w = msg.wrench
        raw = [w.force.x, w.force.y, w.force.z, w.torque.x, w.torque.y, w.torque.z]
        if dt <= 0.0:
            dt = 1e-3                                  # first sample or repeated stamp
        try:
            out = self.cond.step(raw, dt)
        except ValueError as e:
            self.get_logger().warn(str(e), throttle_duration_sec=2.0)
            return
        o = WrenchStamped()
        o.header = msg.header
        o.wrench.force.x, o.wrench.force.y, o.wrench.force.z = map(float, out[:3])
        o.wrench.torque.x, o.wrench.torque.y, o.wrench.torque.z = map(float, out[3:])
        self.pub.publish(o)

    def on_zero(self, _req, res):
        self.cond.zero()
        res.success, res.message = True, "bias set from latest raw wrench"
        return res


def main():
    rclpy.init()
    rclpy.spin(WrenchFilterNode())


if __name__ == "__main__":
    main()
