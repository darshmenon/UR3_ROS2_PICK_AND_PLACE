"""Offline tests for two_pick_run.py sequencing with a fake backend. Run: python3 -m pytest testing/test_two_pick_run.py"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import two_pick_run as tr  # noqa: E402

ORDER = ("red_cylinder", "yellow_cylinder")
START = {"red_cylinder": (0.35, 0.0, 1.0), "yellow_cylinder": (0.27, 0.06, 1.0)}
TGT = tr.DEFAULT_TARGETS


class Fake:
    settle_s = 0.0

    def __init__(self, knock_first=False, home_ok=True, statuses=("SUCCESS", "SUCCESS"), miss_second=False):
        self.p = dict(START)
        self.knock_first, self.home_ok, self.statuses, self.miss_second = knock_first, home_ok, list(statuses), miss_second
        self.log, self.step = [], 0

    def reset(self, starts):
        self.p = dict(starts); self.log.append("reset")

    def home(self):
        self.log.append("home"); return self.home_ok

    def poses(self, names):
        return {n: self.p[n] for n in names}

    def hint(self, pose):
        self.log.append(("hint", pose))

    def set_place(self, xy):
        self.log.append(("place", xy))

    def watch_start(self, name):
        self.cur = name

    def watch_stop(self):
        return 1.1

    def run_mtc(self, timeout):
        s = self.statuses[self.step]; self.step += 1
        if s == "run not accepted":
            return s
        x, y = TGT[self.cur]
        self.p[self.cur] = (x + (0.05 if self.miss_second and self.step == 2 else 0.0), y, 1.0)
        if self.knock_first and self.step == 2:
            self.p[ORDER[0]] = (0.30, -0.10, 1.0)
        return s


def test_clean_sequence_passes_and_order_of_calls():
    f = Fake()
    r = tr.run_once(f, ORDER, TGT, START)
    assert r["passed"] and not r["aborted"]
    assert f.log[0] == "reset" and f.log[1] == "home"
    assert [e[1] for e in f.log if isinstance(e, tuple) and e[0] == "place"] == [TGT[n] for n in ORDER]


def test_hints_follow_each_object_in_order():
    f = Fake()
    tr.run_once(f, ORDER, TGT, START)
    hints = [e[1] for e in f.log if isinstance(e, tuple) and e[0] == "hint"]
    assert hints == [START[ORDER[0]], START[ORDER[1]]]


def test_knocked_first_fails():
    r = tr.run_once(Fake(knock_first=True), ORDER, TGT, START)
    assert not r["passed"] and "step 2: first object no longer at its spot" in r["failing"]


def test_second_miss_fails():
    r = tr.run_once(Fake(miss_second=True), ORDER, TGT, START)
    assert r["failing"] == ["step 2: object outside the target tolerance"]


def test_home_failure_aborts_before_any_pick():
    f = Fake(home_ok=False)
    r = tr.run_once(f, ORDER, TGT, START)
    assert r["aborted"] and f.step == 0 and not r["passed"]


def test_run_not_accepted_aborts():
    r = tr.run_once(Fake(statuses=("run not accepted", "SUCCESS")), ORDER, TGT, START)
    assert r["aborted"] and r["failing"] == ["step 1: run not accepted"]


def test_targets_too_close_or_missing_refused():
    with pytest.raises(ValueError):
        tr.check_targets({"red_cylinder": (0.2, -0.2), "yellow_cylinder": (0.2, -0.25)}, ORDER)
    with pytest.raises(ValueError):
        tr.check_targets({"red_cylinder": (0.2, -0.2)}, ORDER)


def test_run_many_summary():
    out, s = tr.run_many(Fake(), 1, ORDER, TGT, START)
    assert s["passes"] == 1 and s["total"] == 1


def test_target_near_start_refused():
    with pytest.raises(ValueError):
        tr.check_targets({"red_cylinder": (0.33, 0.0), "yellow_cylinder": (0.2, -0.3)}, ORDER, START)
