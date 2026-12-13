"""Position-based visual servoing law: turn a pose error into a bounded Cartesian twist."""
import numpy as np


def rotation_error(R_cur: np.ndarray, R_des: np.ndarray) -> np.ndarray:
    """Axis-angle vector (base frame) rotating the current orientation onto the desired one."""
    R = R_des @ R_cur.T
    angle = np.arccos(np.clip((np.trace(R) - 1.0) / 2.0, -1.0, 1.0))
    if angle < 1e-9:
        return np.zeros(3)
    axis = np.array([R[2, 1] - R[1, 2], R[0, 2] - R[2, 0], R[1, 0] - R[0, 1]])
    n = np.linalg.norm(axis)
    if n < 1e-9:  # 180 degrees: pick the axis from the symmetric part
        axis = np.sqrt(np.maximum((np.diag(R) + 1.0) / 2.0, 0.0))
        return axis / max(np.linalg.norm(axis), 1e-9) * angle
    return axis / n * angle


def pbvs_twist(p_cur, p_des, R_cur=None, R_des=None, gain: float = 1.0, v_max: float = 0.1, w_max: float = 0.5):
    """Proportional twist [v(3), w(3)]; the rotation part is zero when no orientations are given."""
    v = gain * (np.asarray(p_des, dtype=float) - np.asarray(p_cur, dtype=float))
    nv = np.linalg.norm(v)
    if nv > v_max:
        v *= v_max / nv
    w = np.zeros(3)
    if R_cur is not None and R_des is not None:
        w = gain * rotation_error(R_cur, R_des)
        nw = np.linalg.norm(w)
        if nw > w_max:
            w *= w_max / nw
    return np.concatenate([v, w])
