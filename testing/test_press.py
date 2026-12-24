"""Offline tests for the press test (no ROS graph, no sim). The Pinocchio tests skip when it or xacro is missing."""
import shutil
import subprocess
import sys
from collections import deque
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "ur_force_control"))
sys.path.insert(0, str(REPO / "testing"))
import press_ab  # noqa: E402
from ur_force_control.press_core import (PressConfig, PressTrial, contact_stiffness, ik_step, metrics, static_stiffness,  # noqa: E402
                                         pinocchio_fk, rotation_error, summarize)

CFG = PressConfig()


def simulate(mode, cfg=CFG, ke=2e4, delay=2, dt=0.01):
    """The tool on a spring surface; the force reaches the controller `delay` ticks late."""
    trial = PressTrial(mode, cfg)
    pipe = deque([0.0] * delay)
    times, forces, zs, t = [], [], [], 0.0
    while True:
        z = trial.step(t, dt, pipe[0] if delay else (forces[-1] if forces else 0.0), 0.0)
        if z is None:
            return trial, times, forces, zs
        f = ke * max(0.0, cfg.surface_z - z)
        if delay:
            pipe.popleft()
            pipe.append(f)
        t += dt
        times.append(t)
        forces.append(f)
        zs.append(z)


def test_admittance_settles_at_target_force():
    trial, t, f, z = simulate("admittance")
    m = metrics(t, f, CFG)
    assert not trial.aborted and not trial.hit_depth_limit and m["passed"], m
    assert abs(m["steady_mean_n"] - 5.0) < 0.05


def test_free_space_speed_is_force_over_damping():
    trial = PressTrial("admittance", CFG)
    z = [trial.step(i * 0.01, 0.01, 0.0, 0.0) for i in range(100)]
    assert np.isclose((z[50] - z[99]) / (49 * 0.01), CFG.speed, rtol=1e-3)


def test_position_mode_stops_at_overshoot_and_exceeds_target_on_stiff_face():
    trial, t, f, z = simulate("position")
    assert np.isclose(min(z), CFG.surface_z - CFG.overshoot)
    m = metrics(t, f, CFG)
    assert np.isclose(m["steady_mean_n"], 2e4 * CFG.overshoot) and not m["passed"]


def test_admittance_depth_limit_without_contact():
    trial, t, f, z = simulate("admittance", ke=0.0)
    assert trial.hit_depth_limit and np.isclose(min(z), CFG.surface_z - CFG.max_depth)
    assert metrics(t, f, CFG)["invalid"] == "no contact"


@pytest.mark.parametrize("force,age,reason", [
    (0.0, 0.2, "no force measurement"), (float("nan"), 0.0, "no force measurement"), (61.0, 0.0, "force limit")])
def test_aborts(force, age, reason):
    trial = PressTrial("admittance", CFG)
    assert trial.step(0.0, 0.01, force, age) is None and trial.aborted == reason
    assert trial.step(0.01, 0.01, 0.0, 0.0) is None          # stays aborted
    assert not metrics([14.0] * 500, [5.0] * 500, CFG, aborted=trial.aborted)["passed"]


def test_long_tick_is_clamped():
    trial = PressTrial("position", CFG)
    z0 = trial.z
    assert np.isclose(z0 - trial.step(0.0, 5.0, 0.0, 0.0), CFG.speed * 0.02)


@pytest.mark.parametrize("kw", [dict(mass=2.0), dict(duration=5.0), dict(f_target=0.0)])
def test_bad_config_rejected(kw):
    with pytest.raises(ValueError):
        PressConfig(**kw).check()


def test_metrics_rules():
    t = np.linspace(0, 15, 1500)
    good = np.full(1500, 5.0)
    assert metrics(t, good, CFG)["passed"]
    spike = good.copy()
    spike[10] = 16.0
    assert not metrics(t, spike, CFG)["passed"]
    assert not metrics(t, good + 1.2, CFG)["passed"]
    assert not metrics(t, good + np.tile([-0.6, 0.6], 750), CFG)["passed"]
    assert "samples" in metrics(t[::100], good[::100], CFG)["invalid"]
    assert metrics([], [], CFG)["invalid"]


def test_summary_goal_needs_nine_of_ten():
    def row(mode, passed, invalid=""):
        return dict(mode=mode, passed=passed, invalid=invalid, peak_n=6.0, steady_mean_n=5.0, steady_std_n=0.1)
    rows = [row("admittance", True)] * 9 + [row("admittance", False, "force limit")]
    s = summarize(rows + [row("position", False)])
    assert s["admittance"]["goal_met"] and s["admittance"]["valid"] == 9
    assert not summarize(rows[1:] + [row("admittance", False)])["admittance"]["goal_met"]
    assert not summarize(rows[:9])["admittance"]["goal_met"]          # an unfinished run does not count


def test_contact_stiffness_fit_ignores_free_space_and_needs_points():
    d = np.linspace(-0.002, 0.002, 200)
    f = np.where(d > 0, 2e4 * d + 0.5, 0.0)
    k, n = contact_stiffness(d, f)
    assert n >= 15 and np.isclose(k, 2e4)
    assert contact_stiffness(d[:100], f[:100]) == (None, 0)


def test_static_stiffness_uses_only_the_settled_window():
    t = np.linspace(0, 15, 1500)
    d = np.where(t < 12.0, 0.0005 * t / 12.0, 0.0005)                 # still moving early, settled at 0.5 mm
    f = 2e4 * d
    k, n = static_stiffness(t, d, f)
    assert n >= 15 and np.isclose(k, 2e4)
    assert static_stiffness(t, np.zeros_like(t), f) == (None, 300)     # no penetration: no estimate
    assert static_stiffness(t[:10], d[:10], f[:10])[0] is None


def test_compliant_world_replaces_only_the_pressed_wall():
    import xml.etree.ElementTree as ET
    w = ET.fromstring(press_ab.compliant_world(press_ab.WORLD.read_text(), 20000.0, CFG.surface_z)).find("world")
    names = [c.get("name") for m in w.findall("model") if m.get("name") == "peg_fixture" for c in m.iter("collision")]
    assert "wall_px_c" not in names and {"wall_nx_c", "wall_py_c", "wall_ny_c", "hole_floor_c"} <= set(names)
    (pad,) = [m for m in w.findall("model") if m.get("name") == "press_pad"]
    z = float(pad.findtext("pose").split()[2])
    assert np.isclose(z + press_ab.PAD_THICKNESS / 2, CFG.surface_z)
    plugin = pad.find("plugin")
    assert float(plugin.findtext("p_gain")) == 20000.0
    assert np.isclose(float(plugin.findtext("initial_position")), 0.2 * 9.81 / 20000.0)
    with pytest.raises(ValueError):
        press_ab.compliant_world("<sdf><world></world></sdf>", 2e4, 1.135)


def cartesian_fk(q):
    """A 6-axis gantry: position = q[:3], small rotations = q[3:]."""
    x, y, z = q[3:]
    rx = np.array([[1, 0, 0], [0, np.cos(x), -np.sin(x)], [0, np.sin(x), np.cos(x)]])
    ry = np.array([[np.cos(y), 0, np.sin(y)], [0, 1, 0], [-np.sin(y), 0, np.cos(y)]])
    rz = np.array([[np.cos(z), -np.sin(z), 0], [np.sin(z), np.cos(z), 0], [0, 0, 1]])
    return q[:3].copy(), rz @ ry @ rx, np.eye(6)


def test_ik_step_reaches_pose_and_rejects_jumps():
    q = ik_step(cartesian_fk, np.zeros(6), [0.001, -0.002, 0.003], np.eye(3))
    assert np.allclose(q[:3], [0.001, -0.002, 0.003], atol=1e-5)
    assert ik_step(cartesian_fk, np.zeros(6), [0.5, 0, 0], np.eye(3)) is None
    assert np.allclose(rotation_error(np.eye(3), np.eye(3)), 0)


@pytest.fixture(scope="module")
def ur3_fk():
    pytest.importorskip("pinocchio")
    if not shutil.which("xacro"):
        pytest.skip("xacro not on PATH (source the workspace)")
    r = subprocess.run(["xacro", str(REPO / "moveit_config" / "config" / "ur.urdf.xacro"), "gripper:=peg",
                        "table_height:=1.015"],
                       capture_output=True, text=True)
    if r.returncode:
        pytest.skip("xacro failed: " + r.stderr[-200:])
    return pinocchio_fk(r.stdout, press_ab.JOINTS)


def test_ur3_seed_pose_is_tool_down_over_the_fixture(ur3_fk):
    p, r, _ = ur3_fk(np.array(press_ab.SEED_Q))
    assert np.linalg.norm(p[:2] - [0.28, 0.14]) < 0.01 and p[2] > 1.135
    assert np.linalg.norm(rotation_error(press_ab.TOOL_DOWN, r)) < 0.01


def test_ur3_full_stroke_is_smooth(ur3_fk):
    q = press_ab.hover_pose(ur3_fk, CFG)
    p, r, _ = ur3_fk(q)
    assert np.allclose(p, [*press_ab.PRESS_XY, CFG.surface_z + CFG.hover], atol=1e-3)
    for z in np.arange(p[2], CFG.surface_z - CFG.max_depth, -CFG.speed * 0.02):   # the largest step a tick allows
        new = ik_step(ur3_fk, q, [p[0], p[1], z], press_ab.TOOL_DOWN)
        assert new is not None, z
        q = new
        assert abs(ur3_fk(q)[0][2] - z) < 2e-4


def _fd_jacobian(fk, q, h=1e-6):
    """Central-difference Jacobian of the tool pose: position rows by difference, rotation rows from R(q+h) R(q-h)^T."""
    cols = []
    for i in range(len(q)):
        up, dn = np.array(q, dtype=float), np.array(q, dtype=float)
        up[i] += h
        dn[i] -= h
        (pu, ru, _), (pd, rd, _) = fk(up), fk(dn)
        d = ru @ rd.T                                     # world-frame rotation over 2h
        w = 0.5 * np.array([d[2, 1] - d[1, 2], d[0, 2] - d[2, 0], d[1, 0] - d[0, 1]])
        cols.append(np.concatenate([(pu - pd) / (2 * h), w / (2 * h)]))
    return np.array(cols).T


def test_ur3_jacobian_matches_finite_differences(ur3_fk):
    rng = np.random.default_rng(0)
    for _ in range(8):
        q = np.array(press_ab.SEED_Q) + rng.uniform(-0.6, 0.6, 6)
        analytic = ur3_fk(q)[2]
        assert analytic.shape == (6, 6)
        assert np.allclose(analytic, _fd_jacobian(ur3_fk, q), atol=1e-5), np.abs(analytic - _fd_jacobian(ur3_fk, q)).max()


def test_ur3_ik_stays_finite_near_a_singularity(ur3_fk):
    q = np.array(press_ab.SEED_Q, dtype=float)
    q[4] = 1e-3                                          # wrist_2 near zero: wrist singularity
    q[2] = 1e-3                                          # elbow near straight: arm singularity
    jac = ur3_fk(q)[2]
    assert np.linalg.svd(jac, compute_uv=False).min() < 0.05    # really near-singular
    p, r, _ = ur3_fk(q)
    out = ik_step(ur3_fk, q, p + [0.0, 0.0, 0.001], r)
    assert out is None or (np.all(np.isfinite(out)) and np.max(np.abs(out - q)) <= 0.02)
    # the damped step itself must be finite whatever the verdict
    err = np.concatenate([[0.0, 0.0, 0.001], np.zeros(3)])
    step = jac.T @ np.linalg.solve(jac @ jac.T + 0.01 ** 2 * np.eye(6), err)
    assert np.all(np.isfinite(step))


@pytest.mark.parametrize("flag,value", [("f_target", 0.0), ("mass", 0.0), ("damping", float("nan")), ("trials", 0),
                                        ("latency_ms", -5.0), ("force_noise_n", -1.0), ("pad_stiffness", -5.0),
                                        ("pad_stiffness", float("nan")), ("command_time", 0.0)])
def test_check_args_rejects_unusable_settings_before_launching(flag, value):
    import argparse
    args = argparse.Namespace(trials=10, f_target=5.0, mass=25.0, damping=1000.0, command_time=0.02, pad_stiffness=0.0,
                              latency_ms=0.0, force_noise_n=0.0, joint_noise_rad=0.0)
    assert press_ab.check_args(args, CFG) is None
    setattr(args, flag, value)
    cfg = PressConfig(f_target=args.f_target, mass=args.mass, damping=args.damping)
    assert press_ab.check_args(args, cfg), (flag, value)


def test_hybrid_slides_y_while_z_holds_force():
    cfg = PressConfig()
    h, a = PressTrial("hybrid", cfg), PressTrial("admittance", cfg)
    assert h.y_offset(0.0) == 0.0 and h.y_offset(cfg.slide_start) == 0.0       # no slide before slide_start
    assert h.y_offset(cfg.duration) == pytest.approx(cfg.slide)                # full slide at the end
    assert h.y_offset(cfg.duration + 5) == pytest.approx(cfg.slide)            # clamped past the end
    mid = h.y_offset((cfg.slide_start + cfg.duration) / 2)
    assert 0.0 < mid < cfg.slide
    assert a.y_offset(cfg.duration) == 0.0 and PressTrial("position", cfg).y_offset(cfg.duration) == 0.0
    for t in np.arange(0.0, 2.0, 0.01):                                        # same z law as plain admittance
        assert h.step(t, 0.01, 3.0, 0.0) == pytest.approx(a.step(t, 0.01, 3.0, 0.0))


def test_approach_schedule_off_is_unchanged_and_on_never_exceeds_limit():
    base = PressConfig(damping=200.0, mass=25.0, f_target=5.0, duration=30.0)
    sched = PressConfig(damping=200.0, mass=25.0, f_target=5.0, duration=30.0, approach_accel=0.05, v_touch=0.004)
    _, _, f0, z0 = simulate("admittance", base)
    _, _, f1, z1 = simulate("admittance", sched)
    assert PressConfig().approach_accel == 0.0
    dz = np.abs(np.diff(z1)) / 0.01
    height = np.array(z1[:-1]) - sched.surface_z
    limit = np.sqrt(2 * sched.approach_accel * np.maximum(height + 0.0005, 0)) + sched.v_touch + 1e-6
    assert np.all(dz <= limit + 1e-3)
    assert max(f1) <= max(f0) + 1e-6


def test_contact_detection_and_rate_limit_off_by_default_and_never_raise_peak():
    base = PressConfig(damping=200.0, mass=25.0, f_target=5.0, duration=30.0)
    assert base.contact_force == 0.0 and base.rate_limit == 0.0
    _, _, f0, _ = simulate("admittance", base)
    on = PressConfig(damping=200.0, mass=25.0, f_target=5.0, duration=30.0, contact_force=0.5, rate_limit=200.0)
    trial, _, f1, z1 = simulate("admittance", on)
    assert not trial.aborted
    assert max(f1) <= max(f0) + 1e-6
    assert np.mean(f1[-300:]) == pytest.approx(on.f_target, abs=0.5)


def test_contact_damping_gain_is_checked_for_stability():
    with pytest.raises(ValueError):
        PressConfig(damping=1000.0, mass=50.0, contact_force=0.5, contact_damp_gain=3.0).check()


def test_min_damping_matches_the_stiffness_bound():
    from ur_force_control.press_core import min_damping
    assert min_damping(2e4, 0.01, 0.02) == pytest.approx(600.0)
    assert min_damping(5e4, 0.01, 0.02, arm_damping=100.0) == pytest.approx(1400.0)
    assert min_damping(10.0, 0.01, 0.0, arm_damping=1e6) == 0.0
    with pytest.raises(ValueError):
        min_damping(-1.0, 0.01, 0.0)


def test_passivity_observer_off_by_default_and_settles_on_the_target_with_the_schedule():
    assert PressConfig().passivity is False
    kw = dict(damping=200.0, mass=25.0, f_target=5.0, duration=40.0, approach_accel=0.05, v_touch=0.004)
    trial, _, forces, zs = simulate("admittance", PressConfig(passivity=True, **kw), ke=2e5, delay=6)
    plain, _, f_plain, _ = simulate("admittance", PressConfig(**kw), ke=2e5, delay=6)
    assert not trial.aborted and not plain.aborted
    assert all(np.isfinite(zs))
    assert abs(np.mean(forces[-200:]) - 5.0) <= abs(np.mean(f_plain[-200:]) - 5.0) + 1e-6


def test_approach_schedule_cuts_the_first_contact_peak_on_a_stiff_wall():
    base = PressConfig(damping=200.0, mass=25.0, f_target=5.0, duration=40.0)
    sched = PressConfig(damping=200.0, mass=25.0, f_target=5.0, duration=40.0, approach_accel=0.05, v_touch=0.004)
    _, _, f0, _ = simulate("admittance", base, ke=5e4, delay=2)
    _, _, f1, _ = simulate("admittance", sched, ke=5e4, delay=2)
    assert max(f1) < 0.5 * max(f0)
