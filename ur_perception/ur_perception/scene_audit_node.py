#!/usr/bin/env python3
"""Log planning-scene audit warnings (see scene_audit.py) from /monitored_planning_scene.

Not run live yet: written from the message definitions, check topic and frame names in the sim.
"""
import rclpy
from rclpy.node import Node
from rclpy.time import Time
from moveit_msgs.msg import PlanningScene
from tf2_ros import Buffer, TransformListener

from ur_perception.scene_audit import audit

SHAPES = {1: "box", 2: "sphere", 3: "cylinder"}  # SolidPrimitive BOX, SPHERE, CYLINDER


class SceneAuditNode(Node):
    def __init__(self):
        super().__init__("scene_audit_node")
        self.declare_parameter("world_frame", "world")
        self.declare_parameter("link_frames", ["base_link", "shoulder_link", "upper_arm_link",
                                               "forearm_link", "wrist_1_link", "wrist_2_link",
                                               "wrist_3_link", "tool0"])
        self.declare_parameter("link_radius", 0.05)
        self.declare_parameter("table_z", float("nan"))
        self.declare_parameter("period", 2.0)
        self.buf = Buffer()
        self.tfl = TransformListener(self.buf, self)
        self.scene = None
        self.last = set()
        self.create_subscription(PlanningScene, "/monitored_planning_scene", self._on_scene, 1)
        self.create_timer(self.get_parameter("period").value, self._tick)

    def _on_scene(self, msg):
        self.scene = msg

    def _points(self):
        wf = self.get_parameter("world_frame").value
        pts = []
        for f in self.get_parameter("link_frames").value:
            try:
                t = self.buf.lookup_transform(wf, f, Time()).transform.translation
                pts.append((t.x, t.y, t.z))
            except Exception:
                return None
        return pts

    def _tick(self):
        if self.scene is None:
            return
        pts = self._points()
        if not pts:
            return
        world = []
        for co in self.scene.world.collision_objects:
            if not co.primitives:
                continue
            p, pose = co.primitives[0], co.pose
            world.append(dict(id=co.id, centre=(pose.position.x, pose.position.y, pose.position.z),
                              shape=SHAPES.get(p.type, "box"), dims=list(p.dimensions)))
        attached = [a.object.id for a in self.scene.robot_state.attached_collision_objects]
        tz = self.get_parameter("table_z").value
        res = audit(world, attached, pts, self.get_parameter("link_radius").value,
                    None if tz != tz else tz)
        now = {(c, i) for c, i, _ in res}
        for c, i, m in res:
            if (c, i) not in self.last:
                self.get_logger().warn(f"[scene-audit] {c}: {i} ({m})")
        self.last = now


def main():
    rclpy.init()
    rclpy.spin(SceneAuditNode())


if __name__ == "__main__":
    main()
