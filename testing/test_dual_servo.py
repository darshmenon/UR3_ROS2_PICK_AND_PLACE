import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ur_visual_servo"))
from ur_visual_servo import ur3_kinematics as kin  # noqa: E402
from ur_visual_servo.dual_servo import (ArmModel, ArmServo, DualServo, arrival_scales,  # noqa: E402
                                        distance_scale, grip_reason)

Q0 = np.array([0.0, -1.2, 1.6, -1.9, -1.57, 0.0])
BASES = {"left": np.array([0.0, 0.3, 0.0]), "right": np.array([0.0, -0.3, 0.0])}


def model(side):
    b = BASES[side]
    return ArmModel(lambda q: kin.tcp_position(q) + b, lambda q: kin.position_jacobian(q), kin.LOWER, kin.UPPER)


def make(**kw):
    arms = [ArmServo(model(s), hover=(0, 0, 0.0)) for s in ("left", "right")]
    return DualServo(*arms, **kw)


def run(ds, ql, qr, dt=0.05, steps=600):
    t_done = [None, None]
    for i in range(steps):
        dql, dqr, info = ds.step(ql, qr, dt)
        ql, qr = ql + dql * dt, qr + dqr * dt
        for k, (a, q) in enumerate(zip(ds.arms, (ql, qr))):
            if t_done[k] is None and a.done(q):
                t_done[k] = i * dt
        if ds.done(ql, qr):
            break
    return ql, qr, t_done


def targets(ql, qr, dl, dr):
    return kin.tcp_position(ql) + BASES["left"] + dl, kin.tcp_position(qr) + BASES["right"] + dr


def test_arrival_scales():
    s = arrival_scales([1.0, 4.0])
    assert s[1] == 1.0 and abs(s[0] - 0.25) < 1e-9
    assert np.all(arrival_scales([0.0, 0.0]) == 1.0)
    assert arrival_scales([0.001, 10.0])[0] == 0.1


def test_distance_scale():
    assert distance_scale(0.2, 0.1, 0.12, 0.05) == 1.0
    assert distance_scale(0.08, 0.09, 0.12, 0.05) == 1.0
    assert distance_scale(0.04, 0.03, 0.12, 0.05) == 0.0
    assert 0.0 < distance_scale(0.085, 0.08, 0.12, 0.05) < 1.0


def test_both_arms_converge_and_arrive_together():
    ds = make(sync=True)
    tl, tr = targets(Q0, Q0, np.array([0.0, 0.0, -0.02]), np.array([0.0, 0.0, -0.10]))
    ds.observe("left", tl); ds.observe("right", tr)
    ql, qr, t = run(ds, Q0.copy(), Q0.copy())
    assert ds.done(ql, qr)
    assert abs(t[0] - t[1]) < 1.0


def test_sync_reduces_arrival_spread():
    tl, tr = targets(Q0, Q0, np.array([0.0, 0.0, -0.02]), np.array([0.0, 0.0, -0.12]))
    spread = {}
    for sync in (False, True):
        ds = make(sync=sync)
        ds.observe("left", tl); ds.observe("right", tr)
        _, _, t = run(ds, Q0.copy(), Q0.copy())
        assert None not in t
        spread[sync] = abs(t[0] - t[1])
    assert spread[True] < spread[False]


def test_distance_guard_holds_arms_when_too_close():
    # fake metric: arms get closer as the left shoulder pan grows; the left target pulls pan upward
    md = lambda ql, qr: 0.3 - ql[0]
    ql = Q0.copy(); ql[0] = 0.25  # distance 0.05 = stop distance
    tl = kin.tcp_position(Q0) + BASES["left"]
    for thr, expect_held in ((0.2, True), (0.04, False)):
        ds = make(min_distance=md, distance_threshold=thr, distance_stop=0.05 if thr > 0.05 else 0.01)
        ds.observe("left", tl + np.array([0.0, -0.1, 0.0]))
        ds.observe("right", kin.tcp_position(Q0) + BASES["right"] + np.array([0.0, 0.0, -0.05]))
        # use a target in the direction of increasing pan: rotate target about the base z
        ds.arms[0].kf.reset(kin.tcp_position(np.r_[0.6, Q0[1:]]) + BASES["left"])
        dql, dqr, info = ds.step(ql, Q0.copy(), 0.05)
        assert (info["guard"] == 0.0) == expect_held
        assert (not dql.any() and not dqr.any()) == expect_held


def test_lift_goal_overrides_the_marker_target():
    arm = ArmServo(model("left"), hover=(0, 0, 0.0))
    arm.observe(kin.tcp_position(Q0) + BASES["left"] + np.array([0.05, 0.0, 0.0]))
    goal = kin.tcp_position(Q0) + BASES["left"] + np.array([0.0, 0.0, 0.08])
    arm.lift_goal = goal
    assert np.allclose(arm.target, goal)
    arm.lift_goal = None
    assert arm.target[0] > goal[0]


def test_lift_step_does_not_chase_a_sideways_offset():
    arm = ArmServo(model("left"), hover=(0, 0, 0.0))
    start = kin.tcp_position(Q0) + BASES["left"]
    arm.lifting = True
    arm.lift_goal = start + np.array([0.04, -0.03, 0.08])
    dq = arm.step(Q0)
    moved = kin.tcp_position(Q0 + dq * 0.05) + BASES["left"] - start
    assert moved[2] > 0.0
    assert abs(moved[0]) < 0.4 * abs(moved[2])
    assert abs(moved[1]) < 0.4 * abs(moved[2])


def test_unseen_marker_gives_zero_motion():
    ds = make()
    dql, dqr, _ = ds.step(Q0, Q0, 0.05)
    assert not dql.any() and not dqr.any()


def test_single_arm_target_moves_only_that_arm():
    ds = make()
    ds.observe("left", kin.tcp_position(Q0) + BASES["left"] + np.array([0.0, 0.0, -0.05]))
    dql, dqr, _ = ds.step(Q0, Q0, 0.05)
    assert dql.any() and not dqr.any()


def test_stacked_arm_distance_matches_model():
    import subprocess
    from pathlib import Path
    pytest = __import__("pytest")
    pytest.importorskip("pinocchio")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ur_dual_coordination"))
    from ur_dual_coordination.kinematics import DualArm
    from ur_visual_servo.arm_clearance import stacked_distance
    xml = subprocess.run(["xacro", str(Path(__file__).resolve().parents[1] / "moveit_config/config/dual_ur.urdf.xacro"),
                          "gripper:=robotiq_2f_85"], capture_output=True, text=True).stdout
    if not xml:
        pytest.skip("xacro not available")
    dual = DualArm(xml)
    ql = np.array([0.3, -1.2, 1.4, -1.0, -1.5, 0.2]); qr = np.array([-0.3, -1.2, 1.4, -1.0, -1.5, -0.2])
    q = np.zeros(dual.nv); q[dual.left_cols] = ql; q[dual.right_cols] = qr
    assert abs(stacked_distance(dual)(ql, qr) - dual.min_arm_distance(q)) < 1e-12
    assert stacked_distance(dual)(ql, qr) > 0.0


def test_a_moved_marker_is_followed_after_repeated_rejections():
    arm = ArmServo(None)
    old, new = np.array([0.3, 0.2, 1.0]), np.array([0.34, 0.2, 1.0])
    for _ in range(50):
        assert arm.observe(old)
    results = [arm.observe(new) for _ in range(arm.reset_after)]
    assert results == [False] * (arm.reset_after - 1) + [True]
    assert np.allclose(arm.kf.position, new)


def test_grip_reason_gates_the_lift():
    assert grip_reason({"left": 0.4, "right": 0.5}, 0.08, 0.72) is None
    assert "missing" in grip_reason({"left": 0.4, "right": None}, 0.08, 0.72)
    assert "closed on nothing" in grip_reason({"left": 0.8, "right": 0.5}, 0.08, 0.72)
    assert "still open" in grip_reason({"left": 0.4, "right": 0.02}, 0.08, 0.72)
