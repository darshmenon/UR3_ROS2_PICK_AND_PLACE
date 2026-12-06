import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_dual_coordination"))
from ur_dual_coordination.grip_monitor import GripMonitor, GripMonitorConfig  # noqa: E402


def settled(cfg=None, base=0.40):
    m = GripMonitor(cfg or GripMonitorConfig(), 0.0)
    for t in (0.0, 0.5, 1.0):
        m.update(t, {"left": base, "right": base})
    return m


def test_no_decision_while_the_baseline_is_being_taken():
    m = GripMonitor(GripMonitorConfig(), 0.0)
    d = m.update(0.2, {"left": 0.4, "right": 0.9})
    assert d.speed_scale == 1.0 and not d.tighten and not d.lost and m.baseline("left") is None


def test_steady_grip_changes_nothing():
    m = settled()
    d = m.update(2.0, {"left": 0.41, "right": 0.40}, drift=0.002)
    assert d.speed_scale == 1.0 and not d.tighten and not d.lost and m.baseline("left") == pytest.approx(0.40)


def test_creep_slows_the_motion_and_tightens_that_hand_a_limited_number_of_times():
    m = settled()
    first = m.update(2.0, {"left": 0.52, "right": 0.40})
    assert 0.1 < first.speed_scale < 1.0 and first.tighten == ["left"] and "left" in first.note
    second = m.update(2.1, {"left": 0.53, "right": 0.40})
    third = m.update(2.2, {"left": 0.54, "right": 0.40})
    assert second.tighten == ["left"] and third.tighten == []


def test_big_creep_means_the_object_is_lost_and_stays_lost():
    m = settled()
    d = m.update(2.0, {"left": 0.75, "right": 0.40})
    assert "left" in d.lost and d.speed_scale == pytest.approx(0.1)
    assert m.update(3.0, {"left": 0.40, "right": 0.40}).lost == d.lost


def test_fully_closed_finger_is_lost_even_without_creep_history():
    m = settled(base=1.0)
    assert "right" in m.update(2.0, {"left": 1.0, "right": 1.3}).lost


def test_hand_drift_slows_the_motion_without_calling_it_lost():
    m = settled()
    mid = m.update(2.0, {"left": 0.4, "right": 0.4}, drift=0.03)
    far = m.update(2.1, {"left": 0.4, "right": 0.4}, drift=0.2)
    assert 0.1 < mid.speed_scale < 1.0 and far.speed_scale == pytest.approx(0.1) and not far.lost


def test_missing_contact_for_too_long_is_lost_and_contact_resets_it():
    m = settled()
    m.update(2.0, {"left": 0.4, "right": 0.4}, contact={"left": False, "right": True})
    assert not m.update(2.3, {"left": 0.4, "right": 0.4}, contact={"left": True, "right": True}).lost
    m.update(3.0, {"left": 0.4, "right": 0.4}, contact={"left": False, "right": True})
    assert "left" in m.update(3.6, {"left": 0.4, "right": 0.4}, contact={"left": False, "right": True}).lost
    assert not settled().update(2.0, {"left": 0.4, "right": 0.4}, contact=None).lost


@pytest.mark.parametrize("bad", [dict(creep_warn=0.0), dict(creep_warn=0.4, creep_lost=0.3), dict(drift_warn=0.05, drift_stop=0.02),
                                 dict(min_speed=0.0), dict(min_speed=2.0), dict(baseline_time=float("nan")), dict(max_tighten=-1)])
def test_bad_settings_are_refused(bad):
    with pytest.raises(ValueError):
        GripMonitor(GripMonitorConfig(**bad), 0.0)


def test_missing_or_nan_finger_readings_are_ignored():
    m = settled()
    d = m.update(2.0, {"left": float("nan")}, drift=float("nan"))
    assert d.speed_scale == 1.0 and not d.lost
