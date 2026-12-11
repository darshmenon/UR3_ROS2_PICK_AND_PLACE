"""Point cloud of one object on a table -> its shape -> where the hand(s) should grip it. Pure numpy, no ROS.

World frame, +z up. The cloud comes from a camera looking down, so only the top surface is assumed visible.

Grasp strategy (always from above):
  1. Refuse what cannot be held: wider than the gripper opens, or too flat for the fingers.
  2. Centre of mass is taken as the middle of the seen shape (right for uniform objects, wrong for e.g. a hammer).
  3. Length >= 21 cm: two hands, equally either side of the centre of mass so they share the weight, 16-24 cm apart.
     Shorter: one hand at the centre of mass, the arm on that side of the table.
  4. Fingers close across the narrow side; round objects can be closed from any side.
  5. Grip height: 3 cm below the top, but not below the middle of the object or the finger-tip floor.
"""
from dataclasses import dataclass
from typing import List

import numpy as np

from ur_perception.pose6d import _circle_rms, _min_area_rect

JAW_MAX = 0.075         # widest object the 2F-85 takes (85 mm opening)
PAD_FLOOR = 0.022       # lowest pad centre above the table before the finger tips touch it
TWO_HAND_MIN = 0.21     # shortest object with room for both hands
# Hands near the centre: a wide grip loads the UR3 wrist past its 12 Nm sim limit on a
# long-bar raise. 14–16 cm still shares weight and cuts the lever arm further.
SEP_MIN, SEP_MAX = 0.14, 0.16


@dataclass
class Shape:
    kind: str              # box, bar, cylinder, lying_cylinder, ball
    center: np.ndarray     # (x, y, z of the middle of the object)
    axis: np.ndarray       # horizontal unit vector along the long side
    length: float
    width: float
    height: float


@dataclass
class Grasp:
    arms: List[str]            # ["left", "right"] or one of them
    points: List[np.ndarray]   # pad-centre position per arm
    jaw: np.ndarray            # horizontal unit vector the fingers close along
    why: str = ""              # the choice in words


def segment(points: np.ndarray, table_z: float, bounds=((0.10, 0.60), (-0.25, 0.25)), margin=0.008, cell=0.015):
    """Points of the largest object above the table inside `bounds` (grid-based connected cluster)."""
    p = np.asarray(points, dtype=float)
    p = p[np.isfinite(p).all(1)]
    (x0, x1), (y0, y1) = bounds
    p = p[(p[:, 0] > x0) & (p[:, 0] < x1) & (p[:, 1] > y0) & (p[:, 1] < y1) & (p[:, 2] > table_z + margin)
          & (p[:, 2] < table_z + 0.25)]
    if not len(p):
        return p
    cells = {}
    for i, key in enumerate(map(tuple, np.floor(p[:, :2] / cell).astype(int))):
        cells.setdefault(key, []).append(i)
    best, seen = [], set()
    for start in cells:
        if start in seen:
            continue
        seen.add(start)
        stack, members = [start], []
        while stack:
            cx, cy = stack.pop()
            members += cells[(cx, cy)]
            for n in ((cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                if n in cells and n not in seen:
                    seen.add(n)
                    stack.append(n)
        if len(members) > len(best):
            best = members
    return p[best]


def classify(points: np.ndarray, table_z: float) -> Shape:
    if len(points) < 30:
        raise ValueError("no object seen on the table")
    top_z = float(np.percentile(points[:, 2], 99.5))
    height = top_z - table_z
    yaw, width, length, centre = _min_area_rect(points[:, :2])
    # _min_area_rect returns the yaw of the short side
    axis = np.array([-np.sin(yaw), np.cos(yaw)])
    across = np.array([np.cos(yaw), np.sin(yaw)])
    flat = float(np.mean(points[:, 2] > top_z - 0.004))     # share of the seen surface at the top: ~1 flat, ~0.5 round
    round_outline = (length / max(width, 1e-6) < 1.15
                     and _circle_rms(_outline(points[:, :2])) < 0.045 * length)
    if length / max(width, 1e-6) >= 1.3:
        kind = "lying_cylinder" if flat < 0.75 else "bar"
    elif round_outline:
        kind = "ball" if flat < 0.75 else "cylinder"
    else:
        kind = "box"
    return Shape(kind, np.array([centre[0], centre[1], table_z + height / 2]), np.array([axis[0], axis[1], 0.0]),
                 float(length), float(width), float(height))


def _outline(xy: np.ndarray) -> np.ndarray:
    """Farthest point from the middle in each of 36 directions."""
    d = xy - 0.5 * (xy.min(0) + xy.max(0))
    ang = ((np.arctan2(d[:, 1], d[:, 0]) + np.pi) / (2 * np.pi) * 36).astype(int) % 36
    r = np.linalg.norm(d, axis=1)
    return np.array([xy[ang == k][np.argmax(r[ang == k])] for k in np.unique(ang)])


def plan_grasp(shape: Shape, table_z: float) -> Grasp:
    """Two hands near the ends of a long object, one hand on a short one. ValueError if it cannot be held."""
    if shape.width > JAW_MAX:
        raise ValueError(f"{shape.kind} is {100 * shape.width:.1f} cm wide, the gripper opens to {100 * JAW_MAX:.1f} cm")
    if shape.height < 0.025:
        raise ValueError(f"{shape.kind} is only {100 * shape.height:.1f} cm tall, the fingers would hit the table")
    top = table_z + shape.height
    z = max(table_z + PAD_FLOOR, table_z + shape.height / 2, top - 0.03)
    jaw = np.array([shape.axis[1], -shape.axis[0], 0.0])
    if shape.kind in ("cylinder", "ball"):
        jaw = np.array([1.0, 0.0, 0.0])
    if jaw[0] < 0:
        jaw = -jaw
    mid = np.array([shape.center[0], shape.center[1], z])
    size = f"{shape.kind} {100 * shape.length:.0f} cm long, {100 * shape.width:.1f} cm across"
    across = "any side (round)" if shape.kind in ("cylinder", "ball") else "its narrow side"
    where = f"fingers close on {across}, {100 * (z - table_z):.1f} cm above the table"
    if shape.length >= TWO_HAND_MIN:
        # Prefer closer than length-0.07: leave more overhang so wrists see less moment.
        sep = float(np.clip(shape.length - 0.12, SEP_MIN, SEP_MAX))
        a = shape.axis if shape.axis[1] >= 0 else -shape.axis      # left arm takes the end with the larger y
        why = f"{size}: long enough for two hands, {100 * sep:.0f} cm apart around the centre of mass; {where}"
        return Grasp(["left", "right"], [mid + a * sep / 2, mid - a * sep / 2], jaw, why)
    arm = "left" if mid[1] >= 0 else "right"
    why = f"{size}: too short for two hands, the {arm} arm (its side of the table) grips at the centre of mass; {where}"
    return Grasp([arm], [mid], jaw, why)
