"""Pre-grasp handover sequence: pure logic, no ROS."""
import pytest

from ur_dual_coordination.pregrasp import PreGraspConfig, PreGraspSequence


def run(seq, states=None, t_end=30.0, dt=0.05):
    t, log = 0.0, []
    while t <= t_end:
        step = seq.update(t, *(states(t, seq) if states else (None, None)))
        log.append((t, step))
        if step.done:
            break
        t += dt
    return log


def test_timed_sequence_order_and_commands():
    log = run(PreGraspSequence(PreGraspConfig(), 0.0))
    phases = []
    for _, s in log:
        if not phases or phases[-1] != s.phase:
            phases.append(s.phase)
    assert phases == ["receiver_open", "back_off", "approach", "arrive", "receiver_close", "giver_open", "retreat", "done"]
    cmds = [(s.phase, side, cmd) for _, s in log for side, cmd in s.commands.items()]
    assert cmds == [("receiver_open", "right", "open"), ("receiver_close", "right", "close"), ("giver_open", "left", "open")]


def test_separation_goes_out_in_and_out_again():
    log = run(PreGraspSequence(PreGraspConfig(), 0.0))
    ex = {p: [s.extra_separation for _, s in log if s.phase == p] for p in ("back_off", "approach", "retreat")}
    assert max(ex["back_off"]) <= 0.12 + 1e-9 and ex["back_off"][-1] > 0.1
    assert ex["approach"][0] > 0.1 and ex["approach"][-1] < 0.02
    assert ex["retreat"][-1] > 0.1
    assert log[-1][1].extra_separation == pytest.approx(0.12)


def test_object_is_with_giver_until_the_receiver_holds_it():
    log = run(PreGraspSequence(PreGraspConfig(receiver="right"), 0.0))
    carriers = {s.phase: s.carrier for _, s in log}
    assert carriers["approach"] == "left" and carriers["arrive"] == "left" and carriers["receiver_close"] == "left"
    assert carriers["giver_open"] == "right" and carriers["retreat"] == "right"


def test_receiver_left_swaps_roles():
    log = run(PreGraspSequence(PreGraspConfig(receiver="left"), 0.0))
    assert [(side, cmd) for _, s in log for side, cmd in s.commands.items()] == [("left", "open"), ("left", "close"), ("right", "open")]


def test_closing_on_nothing_aborts_and_never_opens_the_giver():
    def states(t, seq):
        return ("empty" if seq.phase == "receiver_close" else "open"), None
    log = run(PreGraspSequence(PreGraspConfig(), 0.0), states)
    assert log[-1][1].phase == "aborted" and "closed on nothing" in log[-1][1].reason
    assert all("left" not in s.commands for _, s in log)


def test_gated_sequence_waits_for_states():
    def states(t, seq):
        r = {"receiver_open": "open", "receiver_close": "holding"}.get(seq.phase, "open")
        return r, "open"
    assert run(PreGraspSequence(PreGraspConfig(), 0.0), states)[-1][1].phase == "done"


def test_receiver_that_never_opens_aborts():
    log = run(PreGraspSequence(PreGraspConfig(grip_timeout=2.0), 0.0), lambda t, s: ("holding", None))
    assert log[-1][1].phase == "aborted" and "not open" in log[-1][1].reason


def test_zero_pregrasp_skips_back_off():
    log = run(PreGraspSequence(PreGraspConfig(pregrasp_distance=0.0), 0.0))
    assert "back_off" not in {s.phase for _, s in log} and log[-1][1].phase == "done"


@pytest.mark.parametrize("bad", [dict(receiver="up"), dict(open_time=float("nan")), dict(approach_time=0.0), dict(pregrasp_distance=-0.1)])
def test_bad_config_refused(bad):
    with pytest.raises(ValueError):
        PreGraspSequence(PreGraspConfig(**bad), 0.0)
