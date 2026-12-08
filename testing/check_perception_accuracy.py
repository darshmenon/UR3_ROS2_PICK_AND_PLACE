#!/usr/bin/env python3
"""
Accuracy check for the point cloud -> collision object pipeline.

Calls /get_planning_scene_ur, then compares every fitted collision object
(shape, position, size) against the ground truth you give it and prints
per-axis errors. Run it with the sim up. Ground truth is in the service's
output frame (target_frame, base_link by default), not the Gazebo world frame.

Cylinder (colored_cylinder.world: r=0.025, length=0.08):
    python3 testing/check_perception_accuracy.py --shape cylinder \
        --gt 0.35 0.0 0.04 --gt-dims 0.08 0.025

Box:
    python3 testing/check_perception_accuracy.py --shape box \
        --gt 0.35 0.0 0.04 --gt-dims 0.04 0.04 0.08

Cylinder dims are [height, radius] (SolidPrimitive order), box dims [x, y, z], sphere [radius].
The fitted shape type is checked against --gt-shape (the real shape), so a ball fitted as a
cylinder fails:
    python3 testing/check_perception_accuracy.py --shape sphere --gt-shape sphere \
        --gt 0.35 0.0 0.07 --gt-dims 0.03
Use --repeat N to see variance across RANSAC runs.
"""

from __future__ import annotations

import argparse
import math
import statistics
import sys
import time

import rclpy
from rclpy.node import Node
from shape_msgs.msg import SolidPrimitive
from ur_interfaces.srv import GetPlanningScene

SERVICE = "/get_planning_scene_ur"
TYPE_NAMES = {SolidPrimitive.BOX: "box", SolidPrimitive.CYLINDER: "cylinder",
              SolidPrimitive.SPHERE: "sphere"}


def call(node, client, shape, dims, timeout):
    req = GetPlanningScene.Request()
    req.target_shape = shape
    req.target_dimensions = dims
    fut = client.call_async(req)
    end = time.time() + timeout
    while time.time() < end and rclpy.ok():
        rclpy.spin_once(node, timeout_sec=0.2)
        if fut.done():
            return fut.result()
    return None


def pick_target(resp, shape):
    """Return (obj, primitive, pose) for the reported target, else None."""
    for obj in resp.scene_world.collision_objects:
        if obj.id == resp.target_object_id and obj.primitives:
            return obj, obj.primitives[0], obj.primitive_poses[0]
    return None


def evaluate(resp, args):
    """Return dict of errors for one run, or None if no target was found."""
    hit = pick_target(resp, args.shape)
    if hit is None:
        return None
    obj, prim, pose = hit
    gt = args.gt
    dx, dy, dz = (pose.position.x - gt[0], pose.position.y - gt[1],
                  pose.position.z - gt[2])
    out = {
        "id": obj.id,
        "type": TYPE_NAMES.get(prim.type, str(prim.type)),
        "pos_err_mm": 1000 * math.sqrt(dx * dx + dy * dy + dz * dz),
        "dx_mm": 1000 * dx, "dy_mm": 1000 * dy, "dz_mm": 1000 * dz,
        "dims": list(prim.dimensions),
        "dim_err_mm": None,
        # Compared with the TRUE shape, not the shape asked for in the request, so a ball fitted as a
        # cylinder fails even though "cylinder" was requested.
        "shape_ok": TYPE_NAMES.get(prim.type) == (args.gt_shape or args.shape),
    }
    if args.gt_dims and len(args.gt_dims) == len(prim.dimensions):
        out["dim_err_mm"] = [1000 * (a - b)
                             for a, b in zip(prim.dimensions, args.gt_dims)]
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--shape", default="cylinder", choices=["cylinder", "box", "sphere"],
                   help="target_shape sent to the service")
    p.add_argument("--gt-shape", default=None, choices=["cylinder", "box", "sphere"],
                   help="true shape of the object (default: same as --shape)")
    p.add_argument("--dims", type=float, nargs="*", default=None,
                   help="dims sent to the service (default: --gt-dims)")
    p.add_argument("--gt", type=float, nargs=3, required=True,
                   metavar=("X", "Y", "Z"), help="true object centre")
    p.add_argument("--gt-dims", type=float, nargs="*", default=None,
                   help="true dims: cylinder [height radius], box [x y z]")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--pos-tol-mm", type=float, default=10.0)
    p.add_argument("--dim-tol-mm", type=float, default=10.0)
    args = p.parse_args()

    rclpy.init()
    node = Node("perception_accuracy_check")
    client = node.create_client(GetPlanningScene, SERVICE)
    try:
        if not client.wait_for_service(timeout_sec=args.timeout):
            print(f"FAILED: {SERVICE} not available")
            return 2
        dims = args.dims if args.dims is not None else (args.gt_dims or [])
        results, misses = [], 0
        for i in range(args.repeat):
            resp = call(node, client, args.shape, dims, args.timeout)
            r = evaluate(resp, args) if resp and resp.success else None
            if r is None:
                misses += 1
                print(f"run {i + 1}: no target found")
                continue
            results.append(r)
            de = r["dim_err_mm"]
            print(f"run {i + 1}: {r['id']} type={r['type']} "
                  f"pos_err={r['pos_err_mm']:.1f}mm "
                  f"(dx={r['dx_mm']:+.1f} dy={r['dy_mm']:+.1f} dz={r['dz_mm']:+.1f}) "
                  f"dims={[round(d, 4) for d in r['dims']]} "
                  f"dim_err_mm={[round(d, 1) for d in de] if de else 'n/a'}")

        if not results:
            print("RESULT: FAIL, no run produced a target")
            return 3

        pos = [r["pos_err_mm"] for r in results]
        print(f"\nfound {len(results)}/{args.repeat} runs, "
              f"mean pos err {statistics.mean(pos):.1f}mm, max {max(pos):.1f}mm")
        shape_ok = all(r["shape_ok"] for r in results)
        dim_ok = all(r["dim_err_mm"] is None or
                     max(abs(e) for e in r["dim_err_mm"]) <= args.dim_tol_mm
                     for r in results)
        pos_ok = max(pos) <= args.pos_tol_mm
        print(f"shape type correct: {shape_ok}")
        print(f"position within {args.pos_tol_mm:.0f}mm: {pos_ok}")
        print(f"dimensions within {args.dim_tol_mm:.0f}mm: {dim_ok}")
        ok = shape_ok and pos_ok and dim_ok and misses == 0
        print("RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    sys.exit(main())
