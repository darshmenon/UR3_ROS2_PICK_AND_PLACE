"""ArUco marker pose from a camera image (OpenCV)."""
import cv2
import numpy as np


def _square_corners(size: float) -> np.ndarray:
    h = size / 2.0
    return np.array([[-h, h, 0], [h, h, 0], [h, -h, 0], [-h, -h, 0]], dtype=np.float32)


def reprojection_error(obj, corners, rvec, tvec, camera_matrix, dist_coeffs) -> float:
    """RMS pixel distance between the detected corners and the pose's projection of the marker corners."""
    proj, _ = cv2.projectPoints(obj, rvec, tvec, camera_matrix, dist_coeffs)
    return float(np.sqrt(np.mean(np.sum((proj.reshape(4, 2) - np.asarray(corners).reshape(4, 2)) ** 2, axis=1))))


def viewing_angle(rvec, tvec) -> float:
    """Angle (rad) between the marker normal and the line of sight; near 90 deg the pose is ill conditioned."""
    normal = cv2.Rodrigues(np.asarray(rvec, dtype=float))[0][:, 2]
    ray = -np.asarray(tvec, dtype=float).flatten()
    ray = ray / max(float(np.linalg.norm(ray)), 1e-12)
    return float(np.arccos(np.clip(abs(float(normal @ ray)), 0.0, 1.0)))


def detect_marker_poses(image, camera_matrix, dist_coeffs, marker_size: float,
                        dictionary=cv2.aruco.DICT_4X4_50, max_reproj_px: float = 3.0,
                        max_view_angle: float = 1.22) -> dict:
    """Return {marker_id: (rvec, tvec)} of each marker in the camera frame (metres).

    Poses are dropped when the corner reprojection error exceeds max_reproj_px or the marker is seen more
    obliquely than max_view_angle (default about 70 deg); pass None to switch a check off.
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    aruco_dict = cv2.aruco.getPredefinedDictionary(dictionary)
    if hasattr(cv2.aruco, "ArucoDetector"):            # OpenCV 4.7+; Humble's system OpenCV 4.5 has the function API only
        corners, ids, _ = cv2.aruco.ArucoDetector(aruco_dict, cv2.aruco.DetectorParameters()).detectMarkers(gray)
    else:
        corners, ids, _ = cv2.aruco.detectMarkers(gray, aruco_dict, parameters=cv2.aruco.DetectorParameters_create())
    poses = {}
    if ids is None:
        return poses
    obj = _square_corners(marker_size)
    for c, i in zip(corners, ids.flatten()):
        ok, rvec, tvec = cv2.solvePnP(obj, c.reshape(4, 2), camera_matrix, dist_coeffs, flags=cv2.SOLVEPNP_IPPE_SQUARE)
        if not ok:
            continue
        if max_reproj_px is not None and reprojection_error(obj, c, rvec, tvec, camera_matrix, dist_coeffs) > max_reproj_px:
            continue
        if max_view_angle is not None and viewing_angle(rvec, tvec) > max_view_angle:
            continue
        poses[int(i)] = (rvec.flatten(), tvec.flatten())
    return poses


def rvec_to_matrix(rvec) -> np.ndarray:
    return cv2.Rodrigues(np.asarray(rvec, dtype=float))[0]
