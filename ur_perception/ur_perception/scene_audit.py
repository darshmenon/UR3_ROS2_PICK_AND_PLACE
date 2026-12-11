"""Planning-scene audit: flag collision objects that cannot be real.

Pure functions (no ROS) so they can be unit tested. Robot links are approximated as
capsules: the segment between consecutive link frame origins, widened by a radius.

Warnings:
  overlaps_robot   a world object's bounding sphere touches a robot capsule (phantom cluster
                   made from the arm's own points, e.g. box_0 / box_1)
  duplicate        the same id is both a world object and attached to the robot
  below_table      object centre is lower than the table plane minus a tolerance
"""
from __future__ import annotations

import math

import numpy as np


def seg_point_distance(a, b, p) -> float:
    a, b, p = (np.asarray(v, float) for v in (a, b, p))
    ab = b - a
    n = float(ab @ ab)
    t = 0.0 if n < 1e-12 else min(1.0, max(0.0, float((p - a) @ ab) / n))
    return float(np.linalg.norm(p - (a + t * ab)))


def compose(parent, child):
    """Compose two poses given as (position xyz, quaternion xyzw): parent * child."""
    (pp, pq), (cp, cq) = parent, child
    pp, cp = np.asarray(pp, float), np.asarray(cp, float)
    (x1, y1, z1, w1), (x2, y2, z2, w2) = (_unit(pq), _unit(cq))
    u = np.array([x1, y1, z1])
    pos = pp + cp + 2 * np.cross(u, np.cross(u, cp) + w1 * cp)
    quat = (w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2)
    return pos, quat


def _unit(q):
    """Normalise a quaternion; an all-zero one (unset message field) means identity."""
    q = np.asarray(q, float)
    n = float(np.linalg.norm(q))
    return (0.0, 0.0, 0.0, 1.0) if n < 1e-9 else tuple(q / n)


def bounding_radius(shape_type: str, dims) -> float:
    """Half-diagonal of the primitive. shape_type: box (x,y,z), cylinder (h,r), sphere (r)."""
    if shape_type == "box":
        return 0.5 * math.sqrt(sum(d * d for d in dims))
    if shape_type == "cylinder":
        return math.hypot(dims[0] / 2, dims[1])
    if shape_type == "sphere":
        return float(dims[0])
    return 0.0


def audit(world, attached_ids, link_points, link_radius=0.05, table_z=None, table_tol=0.02):
    """world: list of dicts {id, centre(x,y,z), shape, dims}. link_points: ordered robot frame
    origins (a chain). Returns a list of (code, id, message)."""
    out = []
    ids = [o["id"] for o in world]
    for o in world:
        r = bounding_radius(o["shape"], o["dims"])
        for a, b in zip(link_points[:-1], link_points[1:]):
            d = seg_point_distance(a, b, o["centre"])
            if d < link_radius + r * 0.5:  # half the bounding radius: tolerate edge touching
                out.append(("overlaps_robot", o["id"], f"{d * 1000:.0f} mm from a robot link"))
                break
        if table_z is not None and o["centre"][2] < table_z - table_tol and not o.get("is_support"):
            out.append(("below_table", o["id"], f"centre z {o['centre'][2]:.3f} < table {table_z:.3f}"))
    for i in set(ids) & set(attached_ids):
        out.append(("duplicate", i, "present as world object and attached object"))
    return out
