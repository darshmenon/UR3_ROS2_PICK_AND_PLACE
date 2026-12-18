import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ur_force_control"))
from ur_force_control.controller_handoff import Handoff  # noqa: E402


class Fake:
    def __init__(self, drift_per_read=0.0, switch_ok=True, hold_ok=True):
        self.t, self.q, self.calls = 0.0, {"j1": 1.0, "j2": -1.5}, []
        self.drift, self.switch_ok, self.hold_ok = drift_per_read, switch_ok, hold_ok
        self.switched = False

    def switch(self, act, deact):
        self.calls.append(("switch", tuple(act), tuple(deact)))
        self.switched = self.switch_ok
        return self.switch_ok

    def read(self):
        if self.switched:
            self.q = {k: v + self.drift for k, v in self.q.items()}
        return dict(self.q)

    def hold(self):
        self.calls.append(("hold",))
        return self.hold_ok

    def sleep(self, dt):
        self.t += dt

    def clock(self):
        return self.t

    def handoff(self, **kw):
        return Handoff(self.switch, self.read, self.hold, sleep=self.sleep, clock=self.clock, **kw)


def test_to_effort_ok_switches_once_then_holds():
    f = Fake()
    r = f.handoff().to_effort()
    assert r.ok and r.drift_rad == 0.0 and r.samples > 5
    assert f.calls[0] == ("switch", ("cartesian_impedance_controller",),
                          ("arm_controller", "forward_command_controller_effort"))
    assert f.calls[1] == ("hold",) and len(f.calls) == 2


def test_to_position_does_not_call_hold():
    f = Fake()
    r = f.handoff().to_position()
    assert r.ok and ("hold",) not in f.calls
    assert f.calls[0][1] == ("arm_controller",)


def test_drift_after_switch_fails():
    f = Fake(drift_per_read=0.01)
    r = f.handoff(drift_tol=0.02).to_effort()
    assert not r.ok and "moved" in r.reason and r.joint in ("j1", "j2")


def test_refused_switch_fails_without_hold():
    f = Fake(switch_ok=False)
    r = f.handoff().to_effort()
    assert not r.ok and "refused" in r.reason and ("hold",) not in f.calls


def test_hold_failure_fails():
    f = Fake(hold_ok=False)
    r = f.handoff().to_effort()
    assert not r.ok and "hold_current_pose" in r.reason


def test_no_joint_state_fails():
    f = Fake()
    f.read = lambda: {}
    r = Handoff(f.switch, f.read, f.hold, sleep=f.sleep, clock=f.clock).to_effort()
    assert not r.ok and "no joint state" in r.reason and not f.calls


def test_hold_before_switch_orders_calls():
    f = Fake()
    r = f.handoff(hold_before_switch=True).to_effort()
    assert r.ok and [c[0] for c in f.calls] == ["hold", "switch"]


def test_hold_before_switch_failure_never_switches():
    f = Fake(hold_ok=False)
    r = f.handoff(hold_before_switch=True).to_effort()
    assert not r.ok and "before the switch" in r.reason and not any(c[0] == "switch" for c in f.calls)


def test_hold_before_switch_does_not_apply_to_position():
    f = Fake()
    r = f.handoff(hold_before_switch=True).to_position()
    assert r.ok and ("hold",) not in f.calls


def test_slow_switch_fails():
    f = Fake()
    orig = f.switch
    f.switch = lambda a, d: (f.sleep(0.8), orig(a, d))[1]
    r = f.handoff(switch_timeout_s=0.5).to_effort()
    assert not r.ok and "took" in r.reason
    assert f.handoff(switch_timeout_s=1.0).to_effort().ok


def test_abort_check_stops_during_settle_and_names_reason():
    f = Fake()
    reads = {"n": 0}
    orig = f.read
    f.read = lambda: (reads.update(n=reads["n"] + 1), orig())[1]
    r = f.handoff(abort_check=lambda: "force 62 N over the 60 N limit" if reads["n"] > 3 else None).to_effort()
    assert not r.ok and r.reason.startswith("abort_check: force 62") and r.samples <= 5


def test_abort_check_before_hold_skips_the_hold():
    f = Fake()
    r = f.handoff(abort_check=lambda: "e-stop").to_effort()
    assert not r.ok and "e-stop" in r.reason and ("hold",) not in f.calls


def test_on_fail_called_once_with_result_and_errors_do_not_hide_it():
    f = Fake(switch_ok=False)
    seen = []
    r = f.handoff(on_fail=seen.append).to_effort()
    assert not r.ok and seen == [r] and "on_fail called" in r.steps

    def boom(_):
        raise RuntimeError("brake failed")
    r2 = Fake(drift_per_read=0.05).handoff(on_fail=boom).to_effort()
    assert not r2.ok and "moved" in r2.reason and any("raised RuntimeError" in s for s in r2.steps)


def test_on_fail_not_called_on_success():
    f = Fake()
    seen = []
    assert f.handoff(on_fail=seen.append).to_effort().ok and not seen


def test_lost_joint_state_fails_instead_of_reading_as_no_drift():
    f = Fake()
    reads = iter([{"j1": 1.0}])
    r = Handoff(f.switch, lambda: next(reads, {}), f.hold, sleep=f.sleep, clock=f.clock).to_effort()
    assert not r.ok and "joint state lost" in r.reason
