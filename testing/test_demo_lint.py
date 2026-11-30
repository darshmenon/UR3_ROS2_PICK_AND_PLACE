"""Offline tests for demo_lint.py using synthetic good and bad episodes. Run: python3 -m pytest testing/test_demo_lint.py"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(__file__))
import demo_lint as dl  # noqa: E402


def good(n=400, dt=0.05, seed=0):
    """Smooth 6-joint move with an object that travels 20 cm."""
    t = np.arange(n) * dt
    s = 0.5 * (1 - np.cos(np.pi * t / t[-1]))[:, None]
    q = s * np.linspace(0.5, 1.0, 6)[None, :]
    ot = np.array([t[0], t[-1]])
    obj = np.array([[ot[0], 0.3, 0.0, 1.0], [ot[1], 0.3, 0.2, 1.0]])
    action = np.vstack([q[1:], q[-1:]])
    return dl.Episode("good", q, t=t, action=action, obj=obj)


def codes(ep, **kw):
    return {c for c, _ in dl.lint(ep, **kw)[0]}


def test_good_is_clean():
    assert codes(good()) == set()


def test_nan_state_and_action():
    ep = good(); ep.state[10, 2] = np.nan
    assert codes(ep) == {"NAN"}
    ep = good(); ep.action[5, 0] = np.inf
    assert codes(ep) == {"NAN"}


def test_short_by_samples_and_by_time():
    ep = good(n=10)
    assert "SHORT" in codes(ep)
    ep = good(n=30, dt=0.01)
    assert "SHORT" in codes(ep)


def test_time_gap_and_order():
    ep = good(); ep.t[200:] += 1.0
    assert "TIME_GAP" in codes(ep)
    ep = good(); ep.t[100] = ep.t[99]
    assert "TIME_ORDER" in codes(ep)


def test_idle_whole_and_edge():
    ep = good(); ep.state[:] = ep.state[0]
    assert "IDLE" in codes(ep)
    ep = good()
    ep.state[:150] = ep.state[0]           # 7.5 s still at the start, then moves
    ep.state[150:] += 0.0
    assert "IDLE" in codes(ep, idle_frac=0.9)


def test_jerk_spike():
    ep = good(); ep.state[200, 1] += 0.3   # one-sample jump
    assert "JERK_SPIKE" in codes(ep)


def test_failed_object_and_done():
    ep = good(); ep.obj[1, 2] = 0.01
    assert "FAILED" in codes(ep)
    ep = dl.Episode("x", good().state, action=None, speed=np.ones((400, 6)), done=False)
    assert "FAILED" in codes(ep)
    ep.done = True
    assert "FAILED" not in codes(ep)


def test_action_mismatch_but_delta_reading_accepted():
    ep = good(); ep.action = ep.action + 0.5
    assert "ACTION_MISMATCH" in codes(ep)
    ep = good()
    ep.action = np.vstack([np.diff(ep.state, axis=0), np.zeros((1, 6))])
    assert "ACTION_MISMATCH" not in codes(ep)
    assert dl.lint(ep)[1]["action_reading"] == "delta"


def test_missing_fields_are_reported_skipped():
    ep = dl.Episode("bare", good().state)
    flags, _, skipped = dl.lint(ep)
    assert {"TIME_GAP", "IDLE", "FAILED", "ACTION_MISMATCH"} <= set(skipped)


def test_transition_split_and_cli(tmp_path):
    n = 60
    obs = np.zeros((2 * n, 23)); obs[:, :6] = np.linspace(0, 1, 2 * n)[:, None]; obs[:, 6:12] = 0.5
    act = np.zeros((2 * n, 7)); done = np.zeros(2 * n); done[n - 1] = 1       # second episode never ends
    np.savez(tmp_path / "t.npz", obs=obs, act=act, done=done, rew=done, next_obs=obs)
    eps = dl.load(str(tmp_path / "t.npz"))
    assert len(eps) == 2 and eps[0].done and not eps[1].done
    assert dl.main([str(tmp_path / "t.npz"), "--quiet"]) == 1


def test_mtc_npz_loader_and_exit_codes(tmp_path):
    g = good()
    names = np.array(["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint",
                      "wrist_3_joint", "finger_joint"])
    q = np.hstack([g.state, np.zeros((len(g.t), 1))])
    np.savez(tmp_path / "m.npz", t=g.t, joints=names, q=q, obj=g.obj)
    assert dl.main([str(tmp_path), "--quiet"]) == 0
    assert dl.main([str(tmp_path / "empty_dir_none")]) == 2


def test_nan_in_object_and_speed_flagged():
    ep = good(); ep.obj[1, 2] = np.nan
    assert codes(ep) == {"NAN"}
    ep = dl.Episode("x", good().state, speed=np.full((400, 6), np.nan))
    assert codes(ep) == {"NAN"}


def test_one_wrong_joint_is_caught():
    ep = good(); ep.action[:, 3] += 0.5
    assert "ACTION_MISMATCH" in codes(ep)


def test_unreadable_file_changes_exit_status(tmp_path):
    g = good()
    names = np.array(["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint",
                      "wrist_3_joint", "finger_joint"])
    np.savez(tmp_path / "m.npz", t=g.t, joints=names, q=np.hstack([g.state, np.zeros((400, 1))]), obj=g.obj)
    (tmp_path / "bad.npz").write_bytes(b"not a zip")
    assert dl.main([str(tmp_path), "--quiet"]) == 1


def test_advisory_flags_do_not_fail_exit_status(tmp_path):
    g = good(); g.state[:] = g.state[0]                 # fully idle: IDLE only
    names = np.array(["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint",
                      "wrist_3_joint", "finger_joint"])
    np.savez(tmp_path / "m.npz", t=g.t, joints=names, q=np.hstack([g.state, np.zeros((400, 1))]), obj=g.obj)
    assert "IDLE" in codes(g)
    assert dl.main([str(tmp_path), "--quiet"]) == 0


def test_text_file_gets_a_clear_unreadable_message(tmp_path):
    f = tmp_path / "notes.npz"
    f.write_text("t,joints\n")
    _, unreadable = dl.run([str(f)])
    assert unreadable and "not a numpy" in unreadable[0][1] and "pickled data" not in unreadable[0][1]
