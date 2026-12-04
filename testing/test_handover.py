import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_dual_coordination"))
from ur_dual_coordination.handover import HandoverConfig, HandoverSequence  # noqa: E402


def run(cfg, dt=0.05, T=8.0):
    seq, out, t = HandoverSequence(cfg, 10.0), [], 0.0
    while t <= T:
        out.append((t, seq.update(10.0 + t)))
        t += dt
    return out


def test_phases_come_in_order_and_finish():
    phases = [s.phase for _, s in run(HandoverConfig())]
    assert phases[0] == "receiver_hold" and phases[-1] == "done"
    order = list(dict.fromkeys(phases))
    assert order == ["receiver_hold", "giver_open", "retreat", "done"]


def test_giver_is_told_to_open_exactly_once_and_not_before_settle():
    cfg = HandoverConfig(settle=0.5)
    opens = [(t, s) for t, s in run(cfg) if s.giver_command == "open"]
    assert len(opens) == 1 and opens[0][0] >= 0.5 - 1e-9 and opens[0][1].phase == "giver_open"


def test_separation_stays_zero_until_retreat_then_rises_to_the_distance_without_going_back():
    cfg = HandoverConfig(retreat_distance=0.12)
    steps = run(cfg)
    extras = [s.extra_separation for _, s in steps]
    assert all(s.extra_separation == 0.0 for _, s in steps if s.phase in ("receiver_hold", "giver_open"))
    assert all(b >= a - 1e-12 for a, b in zip(extras, extras[1:]))
    assert extras[-1] == pytest.approx(0.12) and steps[-1][1].done


def test_giver_is_the_other_arm():
    assert HandoverConfig(receiver="right").giver == "left" and HandoverConfig(receiver="left").giver == "right"


@pytest.mark.parametrize("bad", [dict(receiver="up"), dict(retreat_distance=0.0), dict(retreat_time=-1.0),
                                 dict(settle=-0.1), dict(open_time=float("nan"))])
def test_bad_settings_are_refused(bad):
    with pytest.raises(ValueError):
        HandoverSequence(HandoverConfig(**bad), 0.0)


from ur_dual_coordination.handover import gripper_state  # noqa: E402


@pytest.mark.parametrize("pos, vel, expected", [(0.0, 0.0, "open"), (0.3, 0.0, "holding"), (0.8, 0.0, "empty"),
                                                (0.3, 0.5, "moving"), (float("nan"), 0.0, "moving")])
def test_gripper_state(pos, vel, expected):
    assert gripper_state(pos, vel) == expected


def drive(cfg, receiver, giver, T=20.0, dt=0.05):
    seq, t, last = HandoverSequence(cfg, 0.0), 0.0, None
    cmds = []
    while t <= T:
        last = seq.update(t, receiver(t), giver(t))
        if last.giver_command:
            cmds.append(t)
        if last.done:
            break
        t += dt
    return last, cmds


def test_giver_waits_until_receiver_is_holding():
    cfg = HandoverConfig(settle=0.5)
    last, cmds = drive(cfg, lambda t: "moving" if t < 2.0 else "holding", lambda t: "open")
    assert last.phase == "done" and len(cmds) == 1 and cmds[0] >= 2.0 - 1e-9


def test_empty_receiver_gripper_aborts_and_never_opens_the_giver():
    last, cmds = drive(HandoverConfig(), lambda t: "empty", lambda t: "holding")
    assert last.phase == "aborted" and last.done and not cmds and "nothing" in last.reason and last.extra_separation == 0.0


def test_receiver_never_holding_times_out_without_opening():
    last, cmds = drive(HandoverConfig(grip_timeout=2.0), lambda t: "moving", lambda t: "holding")
    assert last.phase == "aborted" and not cmds


def test_giver_that_never_opens_aborts_before_retreating():
    last, cmds = drive(HandoverConfig(grip_timeout=2.0), lambda t: "holding", lambda t: "holding")
    assert last.phase == "aborted" and len(cmds) == 1 and last.extra_separation == 0.0 and "not open" in last.reason


def test_retreat_waits_for_the_giver_to_report_open():
    cfg = HandoverConfig(open_time=1.0)
    seq = HandoverSequence(cfg, 0.0)
    phases = [seq.update(t, "holding", "open" if t >= 3.0 else "moving").phase for t in (0.0, 0.6, 1.0, 2.0, 2.9, 3.05)]
    assert phases[-2] == "giver_open" and phases[-1] == "retreat"


def test_receiver_open_aborts_without_opening_the_giver():
    last, cmds = drive(HandoverConfig(), lambda t: "open", lambda t: "holding")
    assert last.phase == "aborted" and not cmds and "open" in last.reason and last.extra_separation == 0.0


@pytest.mark.parametrize("lost", ["empty", "open"])
def test_receiver_losing_the_object_during_retreat_aborts(lost):
    cfg = HandoverConfig()
    last, cmds = drive(cfg, lambda t: "holding" if t < 2.0 else lost, lambda t: "open")
    assert last.phase == "aborted" and last.done and "lost" in last.reason and last.extra_separation < cfg.retreat_distance


def test_receiver_losing_the_object_while_giver_opens_aborts_before_retreat():
    last, cmds = drive(HandoverConfig(), lambda t: "holding" if t < 0.6 else "empty", lambda t: "holding")
    assert last.phase == "aborted" and last.extra_separation == 0.0


from ur_dual_coordination.handover import gripper_state_with_contact  # noqa: E402


@pytest.mark.parametrize("pos, vel, contact, expected", [
    (0.8, 0.0, True, "holding"), (0.8, 0.0, False, "empty"), (0.8, 0.0, None, "empty"),
    (0.3, 0.0, False, "empty"), (0.3, 0.0, True, "holding"),
    (0.0, 0.0, True, "open"), (0.5, 0.5, True, "moving")])
def test_contact_decides_holding_vs_empty(pos, vel, contact, expected):
    assert gripper_state_with_contact(pos, vel, contact) == expected
