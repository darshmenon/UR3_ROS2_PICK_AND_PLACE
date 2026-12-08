#!/usr/bin/env python3
"""Pick an object by label from the colour or YOLO detector, no VLM needed.

Publish a label (a colour such as "green", or a YOLO class such as "cup") on /target/select. The node finds the
matching entry in /detected_objects and publishes its pose on /vlm/target_pose, the same topic the VLM node uses.
The MTC planning-scene server then picks the point-cloud object nearest that pose (it must be within 3 cm of the
object's footprint edge and fresher than 60 s). The detector only chooses WHICH object; the collision shape,
size and grasp come from the point cloud.

    ros2 run ur_perception label_target_node
    ros2 topic pub --once /target/select std_msgs/String "{data: green}"
"""
import rclpy
from geometry_msgs.msg import PoseStamped
from rclpy.node import Node
from std_msgs.msg import String

from ur_interfaces.msg import DetectedObjectArray


class LabelTarget(Node):
    def __init__(self):
        super().__init__("label_target")
        self.declare_parameter("rate_hz", 2.0)
        self.declare_parameter("min_confidence", 0.5)
        self.declare_parameter("max_size", 0.10)  # ignore big blobs such as the table, which a colour mask reports as an object
        self._label = ""
        self._latest = None
        self._pub = self.create_publisher(PoseStamped, "/vlm/target_pose", 1)
        self.create_subscription(String, "/target/select", self._on_select, 10)
        self.create_subscription(DetectedObjectArray, "/detected_objects", self._on_objects, 10)
        self.create_timer(1.0 / float(self.get_parameter("rate_hz").value), self._publish)
        self.get_logger().info("label_target ready: publish a label on /target/select")

    def _on_select(self, msg):
        self._label = msg.data.strip().lower()
        self.get_logger().info(f"target label set to '{self._label}'")

    def _on_objects(self, msg):
        self._latest = msg

    def _publish(self):
        if not self._label or self._latest is None:
            return
        floor = float(self.get_parameter("min_confidence").value)
        big = float(self.get_parameter("max_size").value)
        matches = [o for o in self._latest.objects
                   if o.label.lower() == self._label and o.confidence >= floor
                   and max(o.dimensions.x, o.dimensions.y) <= big]
        if not matches:
            self.get_logger().warn(f"no '{self._label}' in /detected_objects", throttle_duration_sec=5.0)
            return
        best = max(matches, key=lambda o: o.confidence)
        pose = PoseStamped()
        pose.header = self._latest.header
        pose.header.stamp = self.get_clock().now().to_msg()
        pose.pose.position.x = best.position.x
        pose.pose.position.y = best.position.y
        pose.pose.position.z = best.position.z
        pose.pose.orientation.w = 1.0
        self._pub.publish(pose)


def main(args=None):
    rclpy.init(args=args)
    node = LabelTarget()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    node.destroy_node()
    rclpy.shutdown()


if __name__ == "__main__":
    main()
