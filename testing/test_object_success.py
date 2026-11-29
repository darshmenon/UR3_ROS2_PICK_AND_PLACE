"""Offline tests for testing/object_success.py (no ROS, no sim)."""
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from object_success import judge, still_successful  # noqa: E402

START = (0.35, 0.0, 1.095)
TARGET = (0.35, -0.20)
PLACED = (0.355, -0.196, 1.095)
LIFTED = 1.23


def run(after=PLACED, max_z=LIFTED, reported=True, before=START, tol=0.02):
    return judge(before, after, TARGET, tol, max_z=max_z, reported=reported)


def test_good_place_is_success():
    assert run() == dict(success=True, reason="", false_success=False)


def test_success_does_not_depend_on_what_was_reported():
    assert run(reported=False)["success"]


@pytest.mark.parametrize("kw,reason", [
    (dict(after=START, max_z=1.095), "object not moved"),                       # mesh run trial 35
    (dict(after=START, max_z=LIFTED), "object not moved"),                      # lifted and put back
    (dict(max_z=1.10), "object never lifted"),                                  # pushed to the target
    (dict(max_z=None), "object never lifted"),
    (dict(after=(0.35, -0.20, 1.070)), "object not resting at table height"),   # toppled
    (dict(after=(0.35, -0.20, 1.238)), "object not resting at table height"),   # still in the gripper
    (dict(after=(0.35, -0.12, 1.095)), "object outside the target tolerance"),
    (dict(after=(0.35, -0.20, math.nan)), "object not resting at table height"),
])
def test_reported_success_contradicted_by_the_object(kw, reason):
    assert run(**kw) == dict(success=False, reason=reason, false_success=True)
    assert run(**kw, reported=False)["false_success"] is False


def test_small_miss_fails_but_is_not_a_false_success():
    assert run(after=(0.35, -0.17, 1.095)) == dict(success=False, reason="object outside the target tolerance",
                                                   false_success=False)


def test_without_the_lift_requirement_height_still_counts():
    args = (START, PLACED, TARGET, 0.02)
    assert judge(*args, require_lift=False)["success"]
    held = judge(START, (0.355, -0.196, 1.238), TARGET, 0.02, require_lift=False)
    assert held["reason"] == "object not resting at table height"


@pytest.mark.parametrize("success,dz,expected", [
    (True, 0.000003, True), (True, -0.025, False), (True, 0.143, False), (True, math.nan, False), (False, 0.0, False)])
def test_rescoring_a_saved_row(success, dz, expected):
    assert still_successful(success, dz) is expected


def test_gripper_benchmark_uses_the_shared_judge():
    import benchmark_grippers
    assert benchmark_grippers.judge is judge


@pytest.mark.parametrize("kw", [dict(before=None), dict(after=None)])
def test_unreadable_pose_proves_nothing(kw):
    assert run(**kw) == dict(success=False, reason="no object pose", false_success=False)
