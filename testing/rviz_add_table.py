"""Add the Gazebo mount table (slab and four legs) to MoveIt's planning scene so RViz shows the arms standing on it.

Usage: rviz_add_table.py [--top 1.015] [--domain N] [--remove]
Needs a running move_group (the dual launch starts one). Display and MoveIt planning only: the dual whole-body controller
has its own checks and does not read the planning scene. Dimensions match ur_gazebo/models/mount_table (slab 1.5 x 0.8 x
0.03 m, legs radius 0.02 m at +-0.68, +-0.38); --top is the height of the slab's upper face (the dual launch's table_height).
"""
import argparse
import os
import time


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=float, default=1.015, help="height of the table top above the world origin (m)")
    ap.add_argument("--domain", type=int, default=None)
    ap.add_argument("--remove", action="store_true")
    ap.add_argument("--seconds", type=float, default=6.0, help="keep publishing this long (move_group may start late)")
    args = ap.parse_args()
    if args.domain is not None:
        os.environ["ROS_DOMAIN_ID"] = str(args.domain)

    import rclpy
    from geometry_msgs.msg import Pose
    from moveit_msgs.msg import CollisionObject, PlanningScene
    from shape_msgs.msg import SolidPrimitive

    rclpy.init()
    node = rclpy.create_node("rviz_add_table")
    pub = node.create_publisher(PlanningScene, "/planning_scene", 10)

    def pose(x, y, z):
        p = Pose()
        p.position.x, p.position.y, p.position.z = x, y, z
        p.orientation.w = 1.0
        return p

    slab = SolidPrimitive(type=SolidPrimitive.BOX, dimensions=[1.5, 0.8, 0.03])
    objs = []
    obj = CollisionObject()
    obj.id, obj.header.frame_id = "mount_table", "world"
    obj.primitives.append(slab)
    obj.primitive_poses.append(pose(0.0, 0.0, args.top - 0.015))
    leg_len = args.top - 0.03
    for sx in (-0.68, 0.68):
        for sy in (-0.38, 0.38):
            obj.primitives.append(SolidPrimitive(type=SolidPrimitive.CYLINDER, dimensions=[leg_len, 0.02]))
            obj.primitive_poses.append(pose(sx, sy, leg_len / 2))
    obj.operation = CollisionObject.REMOVE if args.remove else CollisionObject.ADD
    objs.append(obj)

    scene = PlanningScene()
    scene.is_diff = True
    scene.world.collision_objects = objs
    end = time.time() + args.seconds
    while time.time() < end:
        pub.publish(scene)
        time.sleep(0.5)
    print(("removed" if args.remove else "added"), "mount_table (top z = %.3f m)" % args.top)
    node.destroy_node()
    rclpy.shutdown()


if __name__ == "__main__":
    main()
