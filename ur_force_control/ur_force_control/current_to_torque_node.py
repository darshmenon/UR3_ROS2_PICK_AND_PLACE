#!/usr/bin/env python3
"""Converts UR motor currents to joint torques so the wrench estimator can run on a real robot.

  in:  ~/currents   std_msgs/Float64MultiArray  actual joint currents [A], 6 values in joint order
                    (from RTDE `actual_current`, e.g. via a small bridge or the driver)
       /joint_states  sensor_msgs/JointState     used for position/velocity of the output message
  out: /joint_states_torque  JointState, same pos/vel, effort = torque_const * current  [Nm]
params: torque_const (6 values, Nm/A), joint_names

Torque constants are NOT published by UR. The defaults are rough, from published identification work
(roughly 10 to 13 Nm/A at the joint output incl. gearbox, smaller on the wrist), and must be calibrated: hold the arm
still in several poses, compare to the Pinocchio gravity torque g(q), and fit one gain per joint. Friction adds an
error of the order of 1 Nm that does not go away, so expect a few newtons of tool force error.
"""
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import JointState
from std_msgs.msg import Float64MultiArray

JOINTS = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint",
          "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]


class CurrentToTorque(Node):
    def __init__(self):
        super().__init__("current_to_torque")
        self.names = list(self.declare_parameter("joint_names", JOINTS).value)
        self.kt = list(self.declare_parameter("torque_const", [11.0, 11.0, 11.0, 7.0, 7.0, 7.0]).value)
        if len(self.names) != 6 or len(self.kt) != 6:
            raise ValueError("joint_names and torque_const need 6 entries")
        self.js = None
        self.pub = self.create_publisher(JointState, "/joint_states_torque", 10)
        self.create_subscription(JointState, "/joint_states", self.on_js, 10)
        self.create_subscription(Float64MultiArray, "~/currents", self.on_current, 10)

    def on_js(self, msg):
        self.js = msg

    def on_current(self, msg):
        if len(msg.data) != 6:
            self.get_logger().warn("currents must have 6 values", throttle_duration_sec=2.0)
            return
        out = JointState()
        out.header.stamp = self.get_clock().now().to_msg()
        out.name = self.names
        if self.js is not None:
            idx = {n: i for i, n in enumerate(self.js.name)}
            if all(n in idx for n in self.names):
                out.position = [self.js.position[idx[n]] for n in self.names]
                out.velocity = [self.js.velocity[idx[n]] for n in self.names] if self.js.velocity else []
        out.effort = [k * i for k, i in zip(self.kt, msg.data)]
        self.pub.publish(out)


def main():
    rclpy.init()
    rclpy.spin(CurrentToTorque())


if __name__ == "__main__":
    main()
