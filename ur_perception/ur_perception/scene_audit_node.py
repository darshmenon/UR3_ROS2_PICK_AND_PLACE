#!/usr/bin/env python3
"""Log planning-scene audit warnings (see scene_audit.py) from /get_planning_scene.

The service gives the full scene; /monitored_planning_scene carries partial diffs.
"""
import rclpy
from rclpy.node import Node
from rclpy.time import Time
from moveit_msgs.msg import PlanningSceneComponents
from moveit_msgs.srv import GetPlanningScene
from tf2_ros import Buffer, TransformListener

from ur_perception.scene_audit import audit, compose

SHAPES = {1: "box", 2: "sphere", 3: "cylinder"}  # SolidPrimitive BOX, SPHERE, CYLINDER


def _pose(p, q):
    return (p.x, p.y, p.z), (q.x, q.y, q.z, q.w)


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
        self.pending = None
        self.last = set()
        self.cli = self.create_client(GetPlanningScene, "/get_planning_scene")
        self.create_timer(self.get_parameter("period").value, self._tick)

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
        if not self.cli.service_is_ready() or (self.pending and not self.pending.done()):
            return
        req = GetPlanningScene.Request()
        req.components.components = (PlanningSceneComponents.WORLD_OBJECT_GEOMETRY
                                     | PlanningSceneComponents.ROBOT_STATE_ATTACHED_OBJECTS)
        self.pending = self.cli.call_async(req)
        self.pending.add_done_callback(lambda f: self._check(f.result().scene))

    def _frame_pose(self, frame):
        """Pose of a frame in world_frame, or None if TF does not have it."""
        wf = self.get_parameter("world_frame").value
        if not frame or frame == wf:
            return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)
        try:
            t = self.buf.lookup_transform(wf, frame, Time()).transform
        except Exception:
            return None
        return _pose(t.translation, t.rotation)

    def _check(self, scene):
        pts = self._points()
        if not pts:
            return
        world = []
        for co in scene.world.collision_objects:
            base = self._frame_pose(co.header.frame_id)
            if base is None:
                self.get_logger().warn(f"[scene-audit] no TF for {co.header.frame_id}, skipping {co.id}")
                continue
            base = compose(base, _pose(co.pose.position, co.pose.orientation))
            for prim, pose in zip(co.primitives, co.primitive_poses):
                centre, _ = compose(base, _pose(pose.position, pose.orientation))
                world.append(dict(id=co.id, centre=tuple(centre),
                                  shape=SHAPES.get(prim.type, "box"), dims=list(prim.dimensions)))
        attached = [a.object.id for a in scene.robot_state.attached_collision_objects]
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
