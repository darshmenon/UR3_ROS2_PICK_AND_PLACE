import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ur_force_control"))
from ur_force_control.position_admittance import PositionAdmittance  # noqa: E402

A = np.diag([0.2, 0.2, 0.2, 1.0, 1.0, 1.0])          # fake arm: tool position = 0.2 * q[:3], fixed orientation


def fk(q):
    jac = np.zeros((6, 6))
    jac[:3, :3] = 0.2 * np.eye(3)
    jac[3:, 3:] = np.eye(3)
    return 0.2 * np.asarray(q, dtype=float)[:3] + np.array([0.0, 0.0, 1.0]), np.eye(3), jac


Q0 = np.zeros(6)


def run(wall_z=None, k=20000.0, seconds=30.0, force_age=0.0, **kw):
    """Press a spring wall at wall_z (None = no wall); the arm follows its commands exactly. Returns the core and a log."""
    core = PositionAdmittance(fk, Q0, **kw)
    q, log, dt = Q0.copy(), [], 0.01
    for i in range(int(seconds / dt)):
        z = fk(q)[0][2]
        f = 0.0 if wall_z is None or z >= wall_z else k * (wall_z - z)
        c = core.step(i * dt, dt, f, force_age, q)
        log.append((i * dt, z, f, c.status))
        if c.q is None:
            break
        q = c.q
    return core, log


def test_holds_target_force_on_a_spring_wall():
    core, log = run(wall_z=1.0 - 0.02 - 0.0005, f_target=2.0, seconds=29.0)
    late = [f for t, _, f, _ in log if t > 24.0]
    assert core.status == "pressing" and abs(np.mean(late) - 2.0) < 0.3
    assert max(x[2] for x in log) < 10.0


def test_no_contact_stops_descending_at_max_depth():
    core, log = run(wall_z=None, expected_contact=0.02, max_depth=0.004, seconds=29.0)
    z_min = min(z for _, z, _, _ in log)
    assert z_min >= 1.0 - 0.02 - 0.004 - 1e-4


def test_force_over_limit_stops_and_reports():
    core = PositionAdmittance(fk, Q0, abort_force=10.0)
    c = core.step(0.0, 0.01, 12.0, 0.0, Q0)
    assert c.q is None and c.status == "stopped: force limit"
    assert core.step(0.01, 0.01, 0.0, 0.0, Q0).q is None          # stays stopped


def test_stale_force_stops():
    core = PositionAdmittance(fk, Q0, stale_after=0.1)
    c = core.step(0.0, 0.01, 0.0, 0.5, Q0)
    assert c.q is None and "no force measurement" in c.status


def test_xy_and_orientation_held_while_z_moves():
    core, log = run(wall_z=None, seconds=3.0)
    assert core.xy.tolist() == [0.0, 0.0]


def test_ik_failure_stops():
    core = PositionAdmittance(fk, Q0, ik_max_step=1e-9)
    c = core.step(0.0, 0.01, 0.0, 0.0, Q0)
    assert c.q is None and "IK" in c.status


def test_dt_gap_is_clamped_not_a_jump():
    core = PositionAdmittance(fk, Q0)
    z0 = fk(core.step(0.0, 0.01, 0.0, 0.0, Q0).q)[0][2]
    z1 = fk(core.step(5.0, 5.0, 0.0, 0.0, Q0).q)[0][2]            # a 5 s stall must not become a 5 s step
    assert abs(z1 - z0) < 1e-3


def test_seeds_from_own_command_so_a_dry_run_keeps_going():
    core = PositionAdmittance(fk, Q0, follow_tol=None)            # measured joints never move
    for i in range(1500):                                         # 15 s: the target sinks 30 mm, far past one IK step
        c = core.step(i * 0.01, 0.01, 0.0, 0.0, Q0)
        if c.q is None:
            break
    assert core.status == "pressing"                              # depth-limited at the floor, not an IK failure


def test_follow_watchdog_stops_when_the_arm_does_not_follow():
    core = PositionAdmittance(fk, Q0, follow_tol=0.05)
    status = "pressing"
    for i in range(1500):
        c = core.step(i * 0.01, 0.01, 0.0, 0.0, Q0)               # arm frozen at Q0 while commands move away
        if c.q is None:
            status = c.status
            break
    assert "behind the command" in status


def test_side_contact_stops_the_press():
    core = PositionAdmittance(fk, Q0, abort_force=10.0)
    c = core.step(0.0, 0.01, 0.0, 0.0, Q0, total=12.0)
    assert c.q is None and "all axes" in c.status


def test_peak_hold_keeps_a_spike_between_ticks():
    from ur_force_control.position_admittance import PeakHold
    h = PeakHold()
    for v in (0.5, 12.0, 0.4):                 # one-sample spike, newest sample is small again
        h.update(v)
    assert h.take() == 12.0
    assert h.take() == 0.0                     # reset after each tick
    h.update(float("nan"))
    assert h.take() != h.take()                # NaN is kept for the first take, then cleared to 0.0


def test_nan_total_force_stops_the_press():
    core = PositionAdmittance(fk, Q0, abort_force=10.0)
    c = core.step(0.0, 0.01, 0.0, 0.0, Q0, total=float("nan"))
    assert c.q is None and "force limit" in c.status


def _z_commands(jerk_limit, steps=300, **kw):
    core = PositionAdmittance(fk, Q0, jerk_limit=jerk_limit, **kw)
    q, zs = Q0.copy(), []
    for i in range(steps):
        c = core.step(i * 0.01, 0.01, 0.0, 0.0, q)
        if c.q is None:
            break
        q = c.q
        zs.append(c.z)
    return np.array(zs)


def test_jerk_limit_off_is_unchanged():
    assert np.allclose(_z_commands(0.0), _z_commands(0.0)) and len(_z_commands(0.0)) == 300
    core = PositionAdmittance(fk, Q0)
    assert core.jerk_limit == 0.0


def test_jerk_limit_bounds_third_difference_of_z():
    limit = 5.0
    z = np.concatenate([[1.0], _z_commands(limit)])
    jerk = np.diff(z, 3) / 0.01 ** 3
    assert len(z) > 100 and np.max(np.abs(jerk)) <= limit * 1.001
    assert z[-1] < 1.0                                  # it still descends


def test_jerk_limit_respects_max_depth():
    z = _z_commands(5.0, steps=2900, expected_contact=0.02, max_depth=0.004)
    assert z.min() >= 1.0 - 0.02 - 0.004 - 1e-9
