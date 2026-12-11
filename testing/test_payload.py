"""Offline tests for payload estimation and rotational admittance (no ROS, no sim)."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_force_control"))
from ur_force_control.admittance import AdmittanceRot, rotvec_to_matrix  # noqa: E402
from ur_force_control.payload import PayloadEstimator, compensate, payload_wrench  # noqa: E402

POSES = [np.eye(3), rotvec_to_matrix([0.6, 0.0, 0.2]), rotvec_to_matrix([-0.2, 0.7, 0.5])]


@pytest.mark.parametrize("mass,com", [(0.05, (0, 0, 0.05)), (0.8, (0.01, -0.02, 0.06)), (1.5, (0.04, 0.03, -0.02))])
def test_estimate_recovers_mass_and_centre(mass, com):
    est = PayloadEstimator()
    for R in POSES:
        est.add(payload_wrench(mass, com, R), R)
    m, r, ok = est.solve()
    assert ok and abs(m - mass) < 1e-9 and np.allclose(r, com, atol=1e-9)


def test_single_pose_says_offset_not_determined():
    est = PayloadEstimator()
    est.add(payload_wrench(0.5, (0.01, 0.02, 0.05), np.eye(3)), np.eye(3))
    est.add(payload_wrench(0.5, (0.01, 0.02, 0.05), np.eye(3)), np.eye(3))
    assert not est.solve()[2]


def test_estimate_with_noise():
    rng = np.random.default_rng(0)
    est = PayloadEstimator()
    for R in POSES * 10:
        est.add(payload_wrench(0.3, (0.0, 0.0, 0.07), R) + rng.normal(0, 0.05, 6), R)
    m, r, ok = est.solve()
    assert ok and abs(m - 0.3) < 0.02 and np.allclose(r, (0, 0, 0.07), atol=0.01)


def test_compensation_leaves_only_contact():
    R = POSES[1]
    contact = np.array([1.0, -2.0, 3.0, 0.1, 0.0, -0.2])
    held = contact + payload_wrench(0.8, (0.01, -0.02, 0.06), R)
    assert np.allclose(compensate(held, 0.8, (0.01, -0.02, 0.06), R), contact)


def test_bad_wrench_rejected():
    with pytest.raises(ValueError):
        PayloadEstimator().add([np.nan] * 6, np.eye(3))


def test_rotational_admittance_turns_with_moment_and_stops():
    a = AdmittanceRot()
    for _ in range(1000):
        a.step([0, 0.2, 0], 0.002)
    assert a.theta[1] > 0.05 and abs(a.theta[0]) < 1e-9 and np.linalg.norm(a.omega) <= a.max_rate + 1e-9


def test_rotational_admittance_no_moment_stays_and_spring_returns():
    a = AdmittanceRot()
    assert np.allclose(a.step([0, 0, 0], 0.002), 0)
    b = AdmittanceRot(stiffness=np.full(3, 5.0))
    b.theta = np.array([0.1, 0, 0])
    for _ in range(4000):
        b.step([0, 0, 0], 0.002)
    assert np.linalg.norm(b.theta) < 0.01


def test_rotational_admittance_angle_limit_and_stability_check():
    a = AdmittanceRot(max_angle=0.1)
    for _ in range(5000):
        a.step([5, 0, 0], 0.002)
    assert np.linalg.norm(a.theta) <= 0.1 + 1e-9
    with pytest.raises(ValueError):
        AdmittanceRot(inertia=np.full(3, 0.001)).step([0, 0, 1], 0.002)


def test_rotvec_matrix_is_a_rotation():
    R = rotvec_to_matrix([0.3, -0.4, 0.5])
    assert np.allclose(R @ R.T, np.eye(3)) and abs(np.linalg.det(R) - 1) < 1e-9
