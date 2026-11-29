"""Offline tests for two_pick.py. Run: python3 -m pytest testing/test_two_pick.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import two_pick as tp  # noqa: E402

START = {"red": (0.35, 0.0, 1.0), "yel": (0.27, 0.06, 1.0)}
TGT = {"red": (0.20, -0.15), "yel": (0.20, -0.25)}


def run(a1, a2, **kw):
    return tp.score_run(START, a1, a2, TGT, kw.get("max_z", (1.1, 1.1)), ("red", "yel"))


def good_poses():
    first = {"red": (0.20, -0.15, 1.0), "yel": START["yel"]}
    second = {"red": (0.20, -0.15, 1.0), "yel": (0.20, -0.25, 1.0)}
    return first, second


def test_clean_run_passes():
    r = run(*good_poses())
    assert r["passed"] and r["failing"] == []


def test_first_pick_not_moved():
    first, second = good_poses()
    first["red"] = START["red"]
    r = run(first, second)
    assert not r["passed"] and r["failing"][0] == "step 1: object not moved"


def test_second_pick_knocks_first():
    first, second = good_poses()
    second["red"] = (0.20, -0.10, 1.0)             # 5 cm off its spot
    r = run(first, second)
    assert not r["passed"] and "step 2: first object no longer at its spot" in r["failing"]


def test_first_toppled_by_second():
    first, second = good_poses()
    second["red"] = (0.20, -0.15, 1.03)
    assert not run(first, second)["passed"]


def test_second_outside_tolerance():
    first, second = good_poses()
    second["yel"] = (0.20, -0.30, 1.0)
    r = run(first, second)
    assert r["failing"] == ["step 2: object outside the target tolerance"]


def test_never_lifted_fails():
    r = run(*good_poses(), max_z=(1.0, 1.1))
    assert r["failing"] == ["step 1: object never lifted"]


def test_summary_counts():
    ok = run(*good_poses())
    first, second = good_poses(); first["red"] = START["red"]
    bad = run(first, second)
    s = tp.summarise([ok, ok, bad])
    assert s["passes"] == 2 and s["total"] == 3 and s["reasons"] == {"step 1: object not moved": 1}


def test_pick1_bump_does_not_hide_second_object_height_baseline():
    first, second = good_poses()
    first["yel"] = (0.27, 0.06, 1.0)
    second["yel"] = (0.20, -0.25, 1.02)             # 2 cm high vs the true start, not vs after_first
    first["yel"] = (0.27, 0.06, 1.02)               # pick 1 lifted it 2 cm
    r = run(first, second)
    assert r["failing"] == ["step 2: object not resting at table height"]


def test_only_first_failing_step_reported():
    first, second = good_poses()
    first["red"] = START["red"]
    second["red"] = START["red"]
    assert run(first, second)["failing"] == ["step 1: object not moved"]


def test_nan_pose_is_not_a_pass():
    first, second = good_poses()
    second["yel"] = (float("nan"), -0.25, 1.0)
    assert not run(first, second)["passed"]
