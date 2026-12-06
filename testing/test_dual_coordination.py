"""Offline tests (no sim) for the dual-arm whole-body controller in ur_dual_coordination.

    source install/setup.bash && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /usr/bin/python3 -m pytest testing/test_dual_coordination.py -q
"""
import subprocess
import sys
from pathlib import Path

import numpy as np
import pinocchio as pin
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "ur_dual_coordination"))

from ur_dual_coordination.controller import ControllerConfig, DualArmController, reach_poses  # noqa: E402
from ur_dual_coordination.kinematics import DualArm  # noqa: E402


@pytest.fixture(scope="module")
def dual():
    xml = subprocess.run(["xacro", str(REPO / "moveit_config/config/dual_ur.urdf.xacro"), "gripper:=robotiq_2f_85"],
                         capture_output=True, text=True, check=True).stdout
    return DualArm(xml)


def facing_poses(x=0.20, z=0.25, half_gap=0.06):
    """Left hand looks toward -y, right hand toward +y, both at the same x, z, half_gap either side of y = 0."""
    left = pin.SE3(np.column_stack([[1, 0, 0], np.cross([0, -1, 0], [1, 0, 0]), [0, -1, 0]]), np.array([x, half_gap, z]))
    right = pin.SE3(np.column_stack([[1, 0, 0], np.cross([0, 1, 0], [1, 0, 0]), [0, 1, 0]]), np.array([x, -half_gap, z]))
    return left, right


@pytest.fixture(scope="module")
def meeting_q(dual):
    q0 = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})
    left, right = facing_poses()
    q, el, er = reach_poses(dual, q0, left, right)
    assert el < 1e-3 and er < 1e-3, "the two hands could not both reach the meeting point"
    return q


def carry(dual, q0, delta_p, delta_yaw=0.0, config=None, T=4.0, dt=0.01):
    ctl = DualArmController(dual, config or ControllerConfig(max_joint_speed=5.0, damping=0.002))
    q = q0.copy()
    ctl.set_grasp(q)
    start = ctl.object_pose(q)
    goal_rot = pin.exp3(delta_yaw * np.array([0, 0, 1.0])) @ start.rotation
    goal_p = start.translation + np.asarray(delta_p)
    worst_hand = 0.0
    min_dist, limits = 9.0, set()
    for i in range(int(T / dt)):
        t = (i + 1) / int(T / dt)
        s = 10 * t ** 3 - 15 * t ** 4 + 6 * t ** 5
        target = pin.SE3(pin.exp3(s * delta_yaw * np.array([0, 0, 1.0])) @ start.rotation,
                         start.translation + s * np.asarray(delta_p))
        st = ctl.step(q, target, dt=dt)
        q = st.q
        dual.update(q)
        lMr = dual.placement(dual.tool["left"]).inverse() * dual.placement(dual.tool["right"])
        worst_hand = max(worst_hand, np.linalg.norm((ctl.lMr_des.inverse() * lMr).translation))
        min_dist = min(min_dist, st.min_distance)
        limits |= set(st.saturated)
    end = ctl.object_pose(q)
    pos_err = np.linalg.norm(end.translation - goal_p)
    rot_err = np.linalg.norm(pin.log3(goal_rot.T @ end.rotation))
    return pos_err, rot_err, worst_hand, min_dist, limits, q


def test_model_is_two_six_joint_arms(dual):
    assert dual.nv == 12 and len(dual.joint_names) == 12
    dual.update(np.zeros(12))
    left, right = dual.placement(dual.tool["left"]).translation, dual.placement(dual.tool["right"]).translation
    assert left[1] > 0 > right[1], "left arm is on +y, right arm on -y"


@pytest.mark.parametrize("delta_p, yaw", [([0, 0, 0.06], 0.0), ([0.06, 0, 0], 0.0), ([0, 0.06, 0], 0.0),
                                          ([0.04, 0.03, 0.04], np.radians(15))])
def test_object_reaches_target_and_hands_stay_rigid(dual, meeting_q, delta_p, yaw):
    pos_err, rot_err, worst_hand, min_dist, limits, _ = carry(dual, meeting_q, delta_p, yaw)
    assert pos_err < 0.003, f"object {1000 * pos_err:.1f} mm from its target"
    assert rot_err < np.radians(1.0)
    assert worst_hand < 0.001, f"hands drifted {1000 * worst_hand:.2f} mm apart: the object would be squeezed or dropped"
    assert min_dist >= 0.10, "arms came too close to each other"
    assert not limits, f"joint limits hit: {limits}"


def test_unreachable_target_stays_inside_joint_limits(dual, meeting_q):
    _, _, worst_hand, _, _, q = carry(dual, meeting_q, [0.0, 0.0, 1.5], T=2.0)
    assert np.all(np.isfinite(q))
    assert np.all(q >= dual.lower) and np.all(q <= dual.upper)


def test_arms_pushed_apart_when_too_close(dual, meeting_q):
    """Hands 4 cm apart (a small object): the avoidance row must not let the closest points get any closer."""
    left, right = facing_poses(half_gap=0.02)
    q0 = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})
    q, el, er = reach_poses(dual, q0, left, right)
    assert el < 1e-3 and er < 1e-3
    start = dual.min_arm_distance(q)
    *_, min_dist, _, _ = carry(dual, q, [0.0, 0.0, 0.05], T=2.0)
    assert min_dist > start - 0.01


def test_object_reaches_targets_with_a_lagging_arm(dual, meeting_q):
    """The real arm trails its command (controller lag). Model it as a first-order lag and run the same logic as
    the node (integrate our own command, resync only if the arm lags more than 0.35 rad): every move must still
    land within 1 mm, including the faster return to the start that stalled 29 mm short in the simulator."""
    ctl = DualArmController(dual, ControllerConfig(max_joint_speed=1.0))
    q = meeting_q.copy()
    ctl.set_grasp(q)
    q_cmd, dt, tau = q.copy(), 0.02, 0.4
    start_p = ctl.object_pose(q).translation.copy()
    cur = start_p.copy()
    for move in ([0, 0, 0.06], [0.06, 0, 0], [0, 0.06, 0], "back"):
        goal = start_p if move == "back" else cur + np.array(move)
        start = ctl.object_pose(q)
        dur = max(1.5, np.linalg.norm(goal - start.translation) / 0.05)
        t = 0.0
        while t < dur + 6.0:
            s = min(1.0, t / dur)
            s = 10 * s ** 3 - 15 * s ** 4 + 6 * s ** 5
            target = pin.SE3(start.rotation, start.translation + s * (goal - start.translation))
            if np.max(np.abs(q_cmd - q)) > 0.35:
                q_cmd = q.copy()
            q_cmd = ctl.step(q_cmd, target, dt=dt).q
            q = q + (q_cmd - q) * (1 - np.exp(-dt / tau))
            t += dt
        cur = ctl.object_pose(q).translation
        assert np.linalg.norm(cur - goal) < 0.001, f"{move}: {1000 * np.linalg.norm(cur - goal):.1f} mm from the goal"


HANDOVER_TARGET = np.array([0.15, 0.0, 1.215])     # the coordinator's default handover_x, 0.0, handover_z (table at 1.135)


@pytest.fixture(scope="module")
def dual_on_table():
    xml = subprocess.run(["xacro", str(REPO / "moveit_config/config/dual_ur.urdf.xacro"), "gripper:=robotiq_2f_85",
                          "table_height:=1.135"], capture_output=True, text=True, check=True).stdout
    return DualArm(xml)


def handover_carry(dual, half_gap):
    q0 = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})
    left, right = facing_poses(z=0.25 + 1.135, half_gap=half_gap)
    q, el, er = reach_poses(dual, q0, left, right)
    assert el < 1e-3 and er < 1e-3, "the two hands could not both reach the meeting point"
    ctl = DualArmController(dual, ControllerConfig(max_joint_speed=5.0, damping=0.002))
    ctl.set_grasp(q)
    start = ctl.object_pose(q)
    for i in range(1000):
        s = min(1.0, (i + 1) / 600)
        t = 10 * s ** 3 - 15 * s ** 4 + 6 * s ** 5
        q = ctl.step(q, pin.SE3(start.rotation, start.translation + t * (HANDOVER_TARGET - start.translation)), dt=0.01).q
    dual.update(q)
    drift = np.linalg.norm((ctl.lMr_des.inverse() * (dual.placement(dual.tool["left"]).inverse()
                                                    * dual.placement(dual.tool["right"]))).translation)
    return np.linalg.norm(ctl.object_pose(q).translation - HANDOVER_TARGET), drift


@pytest.mark.parametrize("half_gap", [0.06, 0.08, 0.10, 0.12])
def test_default_handover_target_is_reached_with_rigid_hands(dual_on_table, half_gap):
    err, drift = handover_carry(dual_on_table, half_gap)
    assert err < 0.003 and drift < 0.001, f"{1000 * err:.1f} mm from the handover point, hands drifted {1000 * drift:.1f} mm"


@pytest.mark.parametrize("half_gap", [0.02, 0.03, 0.04])
@pytest.mark.xfail(strict=True, reason="model limit: with the two tool0 frames closer than about 0.12 m (the safe_distance "
                                       "rule counts the hands themselves) the controller pushes the hands apart by 17 to "
                                       "34 mm. tool0 is the flange, so this is not an object width and two real grippers "
                                       "cannot sit that close anyway; kept only to document the behaviour")
def test_narrow_hand_gap_keeps_hands_rigid(dual_on_table, half_gap):
    err, drift = handover_carry(dual_on_table, half_gap)
    assert drift < 0.001


@pytest.mark.parametrize("receiver", ["left", "right"])
def test_transfer_moves_the_giver_away_while_the_object_stays_put(dual_on_table, receiver):
    dual = dual_on_table
    q0 = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})
    left, right = facing_poses(z=0.25 + 1.135, half_gap=0.12)
    q, el, er = reach_poses(dual, q0, left, right)
    assert el < 1e-3 and er < 1e-3
    ctl = DualArmController(dual, ControllerConfig(max_joint_speed=5.0, damping=0.002))
    ctl.set_grasp(q)
    ctl.begin_transfer(receiver)
    base_gap = np.linalg.norm(ctl.lMr_des.translation)
    start = ctl.object_pose(q)
    for i in range(600):
        s = (i + 1) / 600
        ctl.set_separation(0.10 * (10 * s ** 3 - 15 * s ** 4 + 6 * s ** 5))
        st = ctl.step(q, start, dt=0.01)
        q = st.q
    dual.update(q)
    gap = np.linalg.norm((dual.placement(dual.tool["left"]).inverse() * dual.placement(dual.tool["right"])).translation)
    obj_err = np.linalg.norm(ctl.object_pose(q).translation - start.translation)
    assert abs(gap - (base_gap + 0.10)) < 0.002, f"hands {1000 * (gap - base_gap):.1f} mm further apart, wanted 100"
    assert obj_err < 0.003, f"object moved {1000 * obj_err:.1f} mm"
    assert not st.saturated, f"joint limits hit: {st.saturated}"


def test_set_separation_needs_begin_transfer(dual_on_table):
    ctl = DualArmController(dual_on_table)
    with pytest.raises(ValueError):
        ctl.set_separation(0.1)
    with pytest.raises(ValueError):
        ctl.begin_transfer("right")        # no grasp yet


@pytest.mark.parametrize("receiver", ["left", "right"])
def test_pregrasp_cycle_receiver_goes_out_and_back_object_stays_with_giver(dual_on_table, receiver):
    """Object attached to the giver: the receiver backs off 10 cm and returns to the grasp pose; the object never moves,
    then the carrier switches to the receiver and the giver retreats with the object still in place."""
    dual = dual_on_table
    q0 = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})
    left, right = facing_poses(z=0.25 + 1.135, half_gap=0.12)
    q, el, er = reach_poses(dual, q0, left, right)
    assert el < 1e-3 and er < 1e-3
    ctl = DualArmController(dual, ControllerConfig(max_joint_speed=5.0, damping=0.002))
    ctl.set_grasp(q)
    ctl.begin_transfer(receiver)
    giver = "left" if receiver == "right" else "right"
    ctl.set_carrier(giver)
    start = ctl.object_pose(q)
    base_gap = np.linalg.norm(ctl.lMr_des.translation)

    def gap_of(qq):
        dual.update(qq)
        return np.linalg.norm((dual.placement(dual.tool["left"]).inverse() * dual.placement(dual.tool["right"])).translation)

    def move(qq, a, b, n=500):
        for i in range(n):
            s = (i + 1) / n
            ctl.set_separation(a + (b - a) * (10 * s ** 3 - 15 * s ** 4 + 6 * s ** 5))
            qq = ctl.step(qq, start, dt=0.01).q
        return qq

    q = move(q, 0.0, 0.10)
    assert abs(gap_of(q) - base_gap - 0.10) < 0.003
    q = move(q, 0.10, 0.0)
    assert abs(gap_of(q) - base_gap) < 0.003
    ctl.set_carrier(receiver)
    q = move(q, 0.0, 0.10)
    assert abs(gap_of(q) - base_gap - 0.10) < 0.003
    obj_err = np.linalg.norm(ctl.object_pose(q).translation - start.translation)
    assert obj_err < 0.004, f"object moved {1000 * obj_err:.1f} mm"


def settle(ctl, q, target, n=300, dt=0.01):
    st = None
    for _ in range(n):
        st = ctl.step(q, target, dt=dt)
        q = st.q
    return q, st


def test_squeeze_pulls_the_hands_together_along_the_grasp_line_and_releases(dual, meeting_q):
    ctl = DualArmController(dual, ControllerConfig(max_joint_speed=5.0, damping=0.002, max_squeeze=0.01, squeeze_rate=0.05, safe_distance=0.05))
    ctl.set_grasp(meeting_q)
    target = ctl.object_pose(meeting_q)
    gap0 = float(np.linalg.norm(ctl.lMr_des.translation))

    def gap(q):
        dual.update(q)
        return float(np.linalg.norm((dual.placement(dual.tool["left"]).inverse() * dual.placement(dual.tool["right"])).translation))

    ctl.set_squeeze(0.02)                      # asked for more than max_squeeze: clamped to 1 cm
    q, st = settle(ctl, meeting_q, target)
    assert st.squeeze == pytest.approx(0.01) and gap(q) == pytest.approx(gap0 - 0.01, abs=1e-3)
    assert abs(st.axial_error) < 1e-3
    ctl.set_squeeze(0.0)
    q, st = settle(ctl, q, target)
    assert st.squeeze == pytest.approx(0.0) and gap(q) == pytest.approx(gap0, abs=1e-3)


def test_squeeze_is_applied_gradually_and_bad_values_refused(dual, meeting_q):
    ctl = DualArmController(dual, ControllerConfig(squeeze_rate=0.005))
    ctl.set_grasp(meeting_q)
    ctl.set_squeeze(0.01)
    st = ctl.step(meeting_q, ctl.object_pose(meeting_q), dt=0.1)
    assert st.squeeze == pytest.approx(0.0005)
    with pytest.raises(ValueError):
        ctl.set_squeeze(float("nan"))


def test_far_object_target_is_pulled_back_and_flagged(dual, meeting_q):
    ctl = DualArmController(dual, ControllerConfig(max_target_jump=0.1))
    ctl.set_grasp(meeting_q)
    here = ctl.object_pose(meeting_q)
    far = pin.SE3(here.rotation, here.translation + np.array([0.0, 0.0, 0.5]))
    st = ctl.step(meeting_q, far, dt=0.01)
    assert st.target_clamped and st.obj_error == pytest.approx(0.5, abs=1e-3)
    assert not ctl.step(meeting_q, here, dt=0.01).target_clamped


def test_step_refuses_non_finite_joint_state_or_bad_time_step(dual, meeting_q):
    ctl = DualArmController(dual)
    ctl.set_grasp(meeting_q)
    target = ctl.object_pose(meeting_q)
    bad = meeting_q.copy()
    bad[0] = float("nan")
    with pytest.raises(ValueError):
        ctl.step(bad, target, dt=0.01)
    for dt in (0.0, -0.01, float("nan")):
        with pytest.raises(ValueError):
            ctl.step(meeting_q, target, dt=dt)


def test_arm_joints_tool_frame_and_guard_links_are_configurable(dual):
    xml = subprocess.run(["xacro", str(REPO / "moveit_config/config/dual_ur.urdf.xacro"), "gripper:=robotiq_2f_85"],
                         capture_output=True, text=True, check=True).stdout
    custom = DualArm(xml, tool_frame="wrist_3_link", guard_links=("forearm_link", "wrist_3_link"))
    assert custom.nv == dual.nv and custom.arm_joints == dual.arm_joints
    assert custom.tool["left"] != dual.tool["left"] and len(custom.guard["left"]) == 2
    with pytest.raises(ValueError):
        DualArm(xml, guard_links=())
    with pytest.raises(Exception):                         # a joint that does not exist in the robot is refused
        DualArm(xml, arm_joints=("shoulder_pan_joint", "no_such_joint"))


def _meas_with_right_pushed_out(dual, q, metres):
    """Joint state whose hands are `metres` further apart than at q (the real arms lagging unevenly)."""
    L, R = dual.placement(dual.tool["left"]), dual.placement(dual.tool["right"])
    ctl = DualArmController(dual)
    q2, _, _ = reach_poses(dual, q, L, pin.SE3(R.rotation, R.translation + metres * (R.translation - L.translation) /
                                                    np.linalg.norm(R.translation - L.translation)))
    return q2


def test_compliance_is_off_by_default_and_follows_the_measured_hands_when_on(dual, meeting_q):
    off = DualArmController(dual, ControllerConfig())
    off.set_grasp(meeting_q)
    target = off.object_pose(meeting_q)
    meas = _meas_with_right_pushed_out(dual, meeting_q, 0.01)
    for _ in range(100):
        st = off.step(meeting_q, target, dt=0.01, q_meas=meas)
    assert st.comply == 0.0

    on = DualArmController(dual, ControllerConfig(comply_rate=2.0, max_comply=0.02))
    on.set_grasp(meeting_q)
    for _ in range(100):
        st = on.step(meeting_q, target, dt=0.01, q_meas=meas)
    assert 0.002 < st.comply <= 0.02 + 1e-9                # yields toward the 10 mm the real hands are apart, bounded


def test_compliance_is_bounded_and_resets_on_a_new_grasp(dual, meeting_q):
    ctl = DualArmController(dual, ControllerConfig(comply_rate=50.0, comply_leak=0.0, max_comply=0.005))
    ctl.set_grasp(meeting_q)
    target = ctl.object_pose(meeting_q)
    meas = _meas_with_right_pushed_out(dual, meeting_q, 0.03)
    for _ in range(200):
        st = ctl.step(meeting_q, target, dt=0.01, q_meas=meas)
    assert st.comply <= 0.005 + 1e-9 and st.comply > 0.004
    ctl.set_grasp(meeting_q)
    assert ctl.step(meeting_q, target, dt=0.01).comply == 0.0
    bad = meas.copy()
    bad[0] = float("nan")
    with pytest.raises(ValueError):
        ctl.step(meeting_q, target, dt=0.01, q_meas=bad)


def test_relative_drift_is_zero_at_the_grasp_and_grows_with_a_pushed_out_hand(dual, meeting_q):
    ctl = DualArmController(dual)
    with pytest.raises(ValueError):
        ctl.relative_drift(meeting_q)
    ctl.set_grasp(meeting_q)
    assert ctl.relative_drift(meeting_q) == pytest.approx(0.0, abs=1e-9)
    moved = _meas_with_right_pushed_out(dual, meeting_q, 0.02)
    assert ctl.relative_drift(moved) == pytest.approx(0.02, abs=2e-3)
