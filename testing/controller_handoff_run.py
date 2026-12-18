#!/usr/bin/python3
"""Switch the arm between position and effort control using controller_handoff.Handoff.

  /usr/bin/python3 testing/controller_handoff_run.py to_effort
  /usr/bin/python3 testing/controller_handoff_run.py to_position

Prints the handoff result. Does not start the simulator.
"""
import sys
import time
from pathlib import Path

import rclpy
from controller_manager_msgs.srv import SwitchController
from rclpy.node import Node
from sensor_msgs.msg import JointState
from std_srvs.srv import Trigger

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ur_force_control"))
from ur_force_control.controller_handoff import Handoff  # noqa: E402


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("to_effort", "to_position"):
        print("usage: controller_handoff_run.py to_effort|to_position", file=sys.stderr)
        return 2
    rclpy.init()
    node = Node("controller_handoff_run")
    joints = {}

    def on_js(msg):
        joints.update(zip(msg.name, msg.position))

    node.create_subscription(JointState, "/joint_states", on_js, 10)
    switch_cli = node.create_client(SwitchController, "/controller_manager/switch_controller")
    hold_cli = node.create_client(Trigger, "/cartesian_impedance_controller/hold_current_pose")

    def spin(sec):
        end = time.time() + sec
        while time.time() < end:
            rclpy.spin_once(node, timeout_sec=0.02)

    def read_joints():
        joints.clear()                    # only fresh messages count, never the last one before the topic stopped
        end = time.time() + 0.5
        while not joints and time.time() < end:
            rclpy.spin_once(node, timeout_sec=0.02)
        names = [n for n in joints if n.endswith("_joint") and "finger" not in n and "knuckle" not in n]
        return {n: joints[n] for n in names}

    def switch(activate, deactivate):
        if not switch_cli.wait_for_service(timeout_sec=10):
            return False
        req = SwitchController.Request()
        req.activate_controllers = list(activate)
        req.deactivate_controllers = list(deactivate)
        req.strictness = SwitchController.Request.BEST_EFFORT
        fut = switch_cli.call_async(req)
        end = time.time() + 15
        while not fut.done() and time.time() < end:
            rclpy.spin_once(node, timeout_sec=0.02)
        return bool(fut.done() and fut.result() and fut.result().ok)

    def hold():
        if not hold_cli.wait_for_service(timeout_sec=5):
            return False
        fut = hold_cli.call_async(Trigger.Request())
        end = time.time() + 5
        while not fut.done() and time.time() < end:
            rclpy.spin_once(node, timeout_sec=0.02)
        return bool(fut.done() and fut.result() and fut.result().success)

    spin(1.0)
    handoff = Handoff(switch, read_joints, hold)
    result = handoff.to_effort() if sys.argv[1] == "to_effort" else handoff.to_position()
    print(("OK" if result.ok else "FAIL"), result.reason or "pose held",
          f"drift {result.drift_rad:.4f} rad", result.joint, " ".join(result.steps))
    node.destroy_node()
    rclpy.shutdown()
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
