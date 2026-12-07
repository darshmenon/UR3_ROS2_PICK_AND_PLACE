"""Offline tests for ur_dual_coordination.shape_grasp on synthetic top-view clouds (no ROS, no sim)."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "ur_dual_coordination"), str(ROOT / "ur_perception")]
from ur_dual_coordination.shape_grasp import classify, plan_grasp, segment  # noqa: E402

TABLE = 1.055


def grid(a, b, step=0.003):
    x, y = np.meshgrid(np.arange(-a / 2, a / 2 + 1e-9, step), np.arange(-b / 2, b / 2 + 1e-9, step))
    return np.c_[x.ravel(), y.ravel()]


def place(xy, z, yaw=0.0, at=(0.25, 0.0)):
    c, s = np.cos(yaw), np.sin(yaw)
    return np.c_[xy @ np.array([[c, s], [-s, c]]) + at, TABLE + z]


def box(w, length, h, **kw):
    xy = grid(w, length)
    return place(xy, np.full(len(xy), h), **kw)


def lying_cylinder(r, length, **kw):
    xy = grid(2 * r, length)
    return place(xy, r + np.sqrt(np.clip(r * r - xy[:, 0] ** 2, 0, None)), **kw)


def disc(r, h, **kw):
    xy = grid(2 * r, 2 * r)
    xy = xy[np.linalg.norm(xy, axis=1) <= r]
    return place(xy, np.full(len(xy), h), **kw)


def ball(r, **kw):
    xy = grid(2 * r, 2 * r)
    xy = xy[np.linalg.norm(xy, axis=1) <= r]
    return place(xy, r + np.sqrt(np.clip(r * r - (xy ** 2).sum(1), 0, None)), **kw)


@pytest.mark.parametrize("cloud, kind, hands", [
    (box(0.05, 0.32, 0.06), "bar", 2),
    (lying_cylinder(0.028, 0.30), "lying_cylinder", 2),
    (box(0.05, 0.05, 0.05), "box", 1),
    (disc(0.025, 0.10), "cylinder", 1),
    (ball(0.03), "ball", 1),
    (box(0.04, 0.12, 0.05), "bar", 1),
])
def test_shape_and_hand_count(cloud, kind, hands):
    shape = classify(segment(cloud, TABLE), TABLE)
    assert shape.kind == kind
    assert len(plan_grasp(shape, TABLE).arms) == hands


def test_two_hands_follow_a_turned_object():
    yaw = 0.4
    shape = classify(box(0.05, 0.30, 0.06, yaw=yaw, at=(0.27, 0.02)), TABLE)
    g = plan_grasp(shape, TABLE)
    left, right = g.points
    d = (left - right) / np.linalg.norm(left - right)
    assert left[1] > right[1]
    assert abs(np.dot(d[:2], [-np.sin(yaw), np.cos(yaw)])) > 0.99
    assert abs(np.dot(g.jaw, d)) < 0.05
    assert np.allclose((left + right)[:2] / 2, [0.27, 0.02], atol=0.005)


def test_refuses_what_the_gripper_cannot_hold():
    with pytest.raises(ValueError, match="wide"):
        plan_grasp(classify(box(0.10, 0.30, 0.06), TABLE), TABLE)
    with pytest.raises(ValueError, match="tall"):
        plan_grasp(classify(box(0.05, 0.30, 0.012), TABLE), TABLE)
    with pytest.raises(ValueError, match="no object"):
        classify(segment(np.empty((0, 3)), TABLE), TABLE)


def test_segment_keeps_the_largest_object():
    cloud = np.vstack([box(0.05, 0.30, 0.06, at=(0.22, 0.0)), box(0.03, 0.03, 0.03, at=(0.45, 0.1))])
    assert segment(cloud, TABLE)[:, 0].max() < 0.3
