import os
import sys

import cv2
import numpy as np


def _marker_image(marker_id, size):
    d = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    if hasattr(cv2.aruco, "generateImageMarker"):        # OpenCV 4.7+; Humble's system OpenCV 4.5 only has drawMarker
        return cv2.aruco.generateImageMarker(d, marker_id, size)
    return cv2.aruco.drawMarker(d, marker_id, size)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ur_visual_servo"))
from ur_visual_servo.dls_ik import damping_for, dls_step  # noqa: E402
from ur_visual_servo.kalman import PositionKalman  # noqa: E402
from ur_visual_servo.marker_pose import consistent_sample, detect_marker_poses, reprojection_error, rvec_to_matrix, viewing_angle  # noqa: E402
from ur_visual_servo.pbvs import pbvs_twist, rotation_error  # noqa: E402

D, A = [0.1519, 0, 0, 0.11235, 0.08535, 0.0819], [0, -0.24365, -0.21325, 0, 0, 0]
AL = [np.pi / 2, 0, 0, np.pi / 2, -np.pi / 2, 0]
LO, HI = np.full(6, -2 * np.pi), np.full(6, 2 * np.pi)


def fk(q):
    T = np.eye(4)
    for i in range(6):
        c, s, ca, sa = np.cos(q[i]), np.sin(q[i]), np.cos(AL[i]), np.sin(AL[i])
        T = T @ np.array([[c, -s * ca, s * sa, A[i] * c], [s, c * ca, -c * sa, A[i] * s], [0, sa, ca, D[i]], [0, 0, 0, 1]])
    return T[:3, 3]


def jac(q, eps=1e-6):
    return np.column_stack([(fk(q + eps * e) - fk(q - eps * e)) / (2 * eps) for e in np.eye(6)])


def test_consistent_sample_rejects_a_flipped_marker_height():
    hist = []
    good = np.array([0.20, 0.10, 1.156])
    accepted = None
    for _ in range(4):
        accepted, hist = consistent_sample(hist, good + [0.001, 0.0, 0.0])
    assert accepted is not None and abs(accepted[2] - 1.156) < 0.01
    flipped, hist = consistent_sample(hist, good + [0.0, 0.0, -0.042])
    assert flipped is None
    again, hist = consistent_sample(hist, good)
    assert again is not None and abs(again[2] - 1.156) < 0.01


def test_consistent_sample_recovers_from_early_flipped_poses():
    hist, good = [], np.array([0.30, 0.20, 1.056])
    for _ in range(4):
        _, hist = consistent_sample(hist, good + [0.0, 0.0, 0.034])
    for _ in range(8):
        accepted, hist = consistent_sample(hist, good)
    assert accepted is not None and np.allclose(accepted, good)


def test_kalman_smooths_and_gates():
    rng = np.random.default_rng(0)
    kf, truth = PositionKalman(meas_std=0.01), np.array([0.3, 0.1, 0.2])
    raw, filt = [], []
    for k in range(200):
        z = truth + rng.normal(0, 0.01, 3)
        kf.predict(0.05)
        kf.update(z)
        if k > 50:
            raw.append(np.linalg.norm(z - truth)); filt.append(np.linalg.norm(kf.position - truth))
    assert np.mean(filt) < np.mean(raw)
    assert not kf.update(truth + [1.0, 0, 0])          # outlier rejected
    assert not kf.update([np.nan, 0, 0])


def test_kalman_tracks_velocity():
    kf = PositionKalman(meas_std=0.001)
    for k in range(100):
        kf.predict(0.05); kf.update([0.1 * 0.05 * k, 0, 0])
    assert abs(kf.velocity[0] - 0.1) < 0.02


def test_dls_reaches_position_target_with_nullspace():
    q = np.array([0.3, -1.2, 1.4, -1.0, -1.5, 0.2])
    target = fk(q) + np.array([0.03, -0.04, 0.02])
    for _ in range(200):
        dq = dls_step(jac(q), 0.5 * (target - fk(q)), q, LO, HI, null_gain=0.2)
        q = q + dq * 0.1
    assert np.linalg.norm(target - fk(q)) < 1e-3


def test_nullspace_does_not_move_tool():
    q = np.array([0.3, -1.2, 1.4, -1.0, -1.5, 0.2])
    dq = dls_step(jac(q), np.zeros(3), q, np.full(6, -1.0), np.full(6, 1.0), null_gain=1.0)
    assert np.linalg.norm(dq) > 0
    assert np.linalg.norm(jac(q) @ dq) < 1e-6


def test_damping_rises_at_singularity():
    # first three joints only: straight elbow (arm stretched out) is singular, a bent elbow is not
    assert damping_for(jac(np.array([0, -1.2, 1.4, 0, 0, 0.0]))[:, :3]) == 0.0
    assert damping_for(jac(np.array([0, 0, 0, 0, 0, 0.0]))[:, :3]) > 0.0
    assert damping_for(np.eye(3) * 1e-3) > 0.09


def test_pbvs_and_rotation_error():
    v = pbvs_twist([0, 0, 0], [1, 0, 0], v_max=0.1)
    assert abs(np.linalg.norm(v[:3]) - 0.1) < 1e-9 and np.all(v[3:] == 0)
    Rz = cv2.Rodrigues(np.array([0, 0, 0.5]))[0]
    assert np.allclose(rotation_error(np.eye(3), Rz), [0, 0, 0.5], atol=1e-6)
    assert np.allclose(rotation_error(np.eye(3), np.eye(3)), 0)
    Rpi = cv2.Rodrigues(np.array([0, 0, np.pi]))[0]
    assert abs(np.linalg.norm(rotation_error(np.eye(3), Rpi)) - np.pi) < 1e-3


def test_aruco_pose_roundtrip():
    K = np.array([[600.0, 0, 320], [0, 600, 240], [0, 0, 1]])
    marker = _marker_image(7, 200)
    size = 0.1
    img = np.full((480, 640), 255, np.uint8)
    # fronto-parallel at 1.0 m: 600 px/m * 0.1 m = 60 px for the marker, plus a 12 px white quiet zone each side
    small = cv2.resize(cv2.copyMakeBorder(marker, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255), (84, 84))
    img[198:282, 278:362] = small
    poses = detect_marker_poses(img, K, np.zeros(5), size)
    assert 7 in poses
    rvec, tvec = poses[7]
    assert abs(tvec[2] - 1.0) < 0.05 and abs(tvec[0]) < 0.02 and abs(tvec[1]) < 0.02
    assert rvec_to_matrix(rvec).shape == (3, 3)


def test_pose_gating_helpers():
    K = np.array([[600.0, 0, 320], [0, 600, 240], [0, 0, 1]])
    obj = np.array([[-.05, .05, 0], [.05, .05, 0], [.05, -.05, 0], [-.05, -.05, 0]], np.float32)
    rvec, tvec = np.zeros(3), np.array([0.0, 0.0, 1.0])
    corners, _ = cv2.projectPoints(obj, rvec, tvec, K, np.zeros(5))
    assert reprojection_error(obj, corners, rvec, tvec, K, np.zeros(5)) < 1e-6
    assert reprojection_error(obj, corners + 5.0, rvec, tvec, K, np.zeros(5)) > 3.0
    assert viewing_angle(rvec, tvec) < 1e-6
    assert abs(viewing_angle(np.array([0.0, np.deg2rad(80), 0.0]), tvec) - np.deg2rad(80)) < 1e-6


def test_oblique_marker_is_dropped():
    K = np.array([[600.0, 0, 320], [0, 600, 240], [0, 0, 1]])
    marker = _marker_image(7, 200)
    img = np.full((480, 640), 255, np.uint8)
    small = cv2.resize(cv2.copyMakeBorder(marker, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255), (84, 84))
    img[198:282, 278:362] = small
    assert 7 in detect_marker_poses(img, K, np.zeros(5), 0.1)
    assert 7 not in detect_marker_poses(img, K, np.zeros(5), 0.1, max_view_angle=0.0)   # any tilt exceeds a zero limit


def test_ur3_kinematics_module_matches_and_jacobian_valid():
    from ur_visual_servo import ur3_kinematics as k
    q = np.array([0.3, -1.2, 1.4, -1.0, -1.5, 0.2])
    assert np.allclose(k.fk(q)[:3, 3], fk(q), atol=1e-9)
    off = (0.0, 0.0, 0.145)
    J = k.position_jacobian(q, off)
    dq = 1e-5 * np.array([1.0, -2.0, 1.0, 0.0, 2.0, 0.0])
    assert np.allclose(k.tcp_position(q + dq, off) - k.tcp_position(q, off), J @ dq, atol=1e-9)


def test_look_down_solution():
    from ur_visual_servo import ur3_kinematics as k
    target = np.array([-0.30, 0.10, 0.45])
    q, ok = k.look_down_q(target, np.array([0.0, -1.3, 1.8, -2.07, -1.5708, 0.0]))
    assert ok
    T = k.fk(q)
    assert np.allclose(T[:3, 3], target, atol=1e-3) and T[2, 2] < -0.999


def test_orientation_hold_keeps_tool_attitude():
    from ur_visual_servo import ur3_kinematics as k
    from ur_visual_servo.dual_servo import ArmModel, ArmServo
    q = np.array([0.3, -1.2, 1.4, -1.0, -1.5, 0.2])
    R0 = k.fk(q)[:3, :3]
    J = k.pose_jacobian(q, (0, 0, 0.145))
    dq = 1e-5 * np.array([1.0, -2.0, 1.0, 0.5, 2.0, 1.0])
    w = (k.fk(q + dq)[:3, :3] @ R0.T)                       # angular velocity from the Jacobian vs finite rotation
    assert np.allclose([w[2, 1] - w[1, 2], w[0, 2] - w[2, 0], w[1, 0] - w[0, 1]], 2 * (J[3:] @ dq), atol=1e-9)
    m = ArmModel(tcp=lambda q: k.tcp_position(q, (0, 0, 0.145)), jacobian=lambda q: k.position_jacobian(q, (0, 0, 0.145)),
                 lower=k.LOWER, upper=k.UPPER, rot_error=lambda q: rotation_error(k.fk(q)[:3, :3], R0),
                 jacobian6=lambda q: k.pose_jacobian(q, (0, 0, 0.145)))
    arm = ArmServo(m, hover=(0, 0, 0), tolerance=1e-3)
    arm.observe(k.tcp_position(q, (0, 0, 0.145)) + [0.05, -0.03, 0.04])
    for _ in range(400):
        q = q + arm.step(q) * 0.05
    assert np.linalg.norm(k.tcp_position(q, (0, 0, 0.145)) - arm.target) < 2e-3
    assert np.linalg.norm(rotation_error(k.fk(q)[:3, :3], R0)) < 0.02


def test_static_kalman_does_not_drift_when_blind():
    for static, expect_drift in ((False, True), (True, False)):
        kf = PositionKalman(meas_std=0.002, static=static)
        for k in range(20):
            kf.predict(0.05); kf.update([0.2 + 0.002 * (k % 2), 0.0, 0.1])     # slightly noisy measurements
        kf.update([0.2, 0.0, 0.1])
        kf.x[3:] = [0.02, 0.0, 0.0] if not static else kf.x[3:]                # a spurious velocity from a bad detection
        p0 = kf.position.copy()
        for _ in range(400):                                                    # 20 s without any measurement
            kf.predict(0.05)
        drift = float(np.linalg.norm(kf.position - p0))
        assert (drift > 0.1) == expect_drift
        if static:
            assert np.allclose(kf.velocity, 0.0)


def test_high_hover_reaches_the_marker_with_orientation_hold_enabled():
    """The dual hover sits ~0.18 m above the marker. Holding attitude there stalls short of the target."""
    from ur_visual_servo import ur3_kinematics as k
    from ur_visual_servo.dual_servo import ArmModel, ArmServo
    R = np.diag([-1.0, -1.0, 1.0]); t = np.array([0.0, 0.45, 1.015]); off = (0, 0, 0.145)
    Rb = np.block([[R, np.zeros((3, 3))], [np.zeros((3, 3)), R]])
    q = np.array([-1.361, -0.885, -0.022, -0.599, -1.562, 1.776])
    heading = 1.5708
    x = np.array([np.cos(heading), np.sin(heading), 0.0]); z = np.array([0.0, 0.0, -1.0])
    R_des = np.column_stack([x, np.cross(z, x), z])
    m = ArmModel(tcp=lambda q: R @ k.tcp_position(q, off) + t, jacobian=lambda q: R @ k.position_jacobian(q, off),
                 lower=k.LOWER, upper=k.UPPER, rot_error=lambda q: rotation_error(R @ k.fk(q)[:3, :3], R_des),
                 jacobian6=lambda q: Rb @ k.pose_jacobian(q, off))
    arm = ArmServo(m, hover=(0, 0, 0.18))
    arm.observe(np.array([0.20, 0.10, 1.156]))
    for _ in range(400):
        q = q + arm.step(q) * 0.05
    assert np.linalg.norm(arm.error(q)) < 0.008


def test_lift_holds_the_grasped_attitude():
    """A position-only lift tilts the tool. Holding the grasp attitude keeps the pads flat while the TCP rises."""
    from ur_visual_servo import ur3_kinematics as k
    from ur_visual_servo.dual_servo import ArmModel, ArmServo
    R = np.diag([-1.0, -1.0, 1.0]); t = np.array([0.0, 0.45, 1.015]); off = (0, 0, 0.145)
    Rb = np.block([[R, np.zeros((3, 3))], [np.zeros((3, 3)), R]])
    q, ok = k.look_down_q(R.T @ (np.array([0.20, 0.10, 1.28]) - t), np.array([-0.1, -1.63, 0, 1.82, 0, 1.28]))
    assert ok
    R0 = R @ k.fk(q)[:3, :3]
    m = ArmModel(tcp=lambda q: R @ k.tcp_position(q, off) + t, jacobian=lambda q: R @ k.position_jacobian(q, off),
                 lower=k.LOWER, upper=k.UPPER, rot_error=lambda q: rotation_error(R @ k.fk(q)[:3, :3], R0),
                 jacobian6=lambda q: Rb @ k.pose_jacobian(q, off))
    arm = ArmServo(m, hover=(0, 0, -0.02))
    start = m.tcp(q).copy()
    arm.lifting = True
    arm.lift_goal = start + np.array([0.0, 0.0, 0.08])
    tilt = 0.0
    for _ in range(800):
        q = q + arm.step(q) * 0.05
        tilt = max(tilt, float(np.linalg.norm(rotation_error(R @ k.fk(q)[:3, :3], R0))))
        if arm.done(q):
            break
    end = m.tcp(q)
    assert end[2] - start[2] > 0.07
    assert np.linalg.norm(end[:2] - start[:2]) < 0.003
    assert tilt < 0.05


def test_descent_with_orientation_hold_stays_vertical():
    from ur_visual_servo import ur3_kinematics as k
    from ur_visual_servo.dual_servo import ArmModel, ArmServo
    R = np.diag([-1.0, -1.0, 1.0]); t = np.array([0.0, 0.45, 1.015]); off = (0, 0, 0.145)   # left arm of the dual model
    Rb = np.block([[R, np.zeros((3, 3))], [np.zeros((3, 3)), R]])
    q, ok = k.look_down_q(R.T @ (np.array([0.20, 0.10, 1.417]) - t), np.array([-0.1, -1.63, 0, 1.82, 0, 1.28]))
    assert ok
    R_des = R @ k.fk(q)[:3, :3]
    m = ArmModel(tcp=lambda q: R @ k.tcp_position(q, off) + t, jacobian=lambda q: R @ k.position_jacobian(q, off),
                 lower=k.LOWER, upper=k.UPPER, rot_error=lambda q: rotation_error(R @ k.fk(q)[:3, :3], R_des),
                 jacobian6=lambda q: Rb @ k.pose_jacobian(q, off))
    arm = ArmServo(m, hover=(0, 0, -0.075))
    arm.observe(np.array([0.20, 0.10, 1.157]))
    for _ in range(1200):
        q = q + arm.step(q) * 0.05
    tilt = np.degrees(np.arccos(np.clip(-(R @ k.fk(q)[:3, :3])[2, 2], -1, 1)))
    assert np.linalg.norm(arm.error(q)) < 6e-3 and tilt < 2.0
