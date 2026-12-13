"""Damped least-squares inverse kinematics with null-space secondary tasks.

Works on any arm given its task Jacobian J (m x n). When m < n (position-only task, or a 7-DoF arm) the
extra freedom is used for a secondary joint motion that does not disturb the task.
"""
import numpy as np


def damping_for(J: np.ndarray, lam_max: float = 0.1, sigma_min_threshold: float = 0.05) -> float:
    """Damping that grows as the smallest singular value falls below the threshold (near a singularity)."""
    s_min = float(np.linalg.svd(J, compute_uv=False)[-1])
    if s_min >= sigma_min_threshold:
        return 0.0
    return lam_max * (1.0 - (s_min / sigma_min_threshold) ** 2) ** 0.5


def dls_pinv(J: np.ndarray, damping: float) -> np.ndarray:
    return J.T @ np.linalg.inv(J @ J.T + (damping ** 2 + 1e-12) * np.eye(J.shape[0]))


def joint_limit_gradient(q, lower, upper) -> np.ndarray:
    """Velocity that pulls joints toward the middle of their range (gradient of a quadratic centring cost)."""
    q, lower, upper = (np.asarray(a, dtype=float) for a in (q, lower, upper))
    mid, span = (upper + lower) / 2.0, np.maximum(upper - lower, 1e-6)
    return -2.0 * (q - mid) / span ** 2


def dls_step(J, err, q=None, lower=None, upper=None, damping=None, null_gain=0.0, dq_max=1.0) -> np.ndarray:
    """Joint velocity that drives task error `err` to zero; with `null_gain` > 0 it also centres joints in the null space."""
    J = np.asarray(J, dtype=float)
    err = np.asarray(err, dtype=float)
    lam = damping_for(J) if damping is None else damping
    Jp = dls_pinv(J, lam)
    dq = Jp @ err
    if null_gain > 0.0 and q is not None and lower is not None and upper is not None:
        dq = dq + (np.eye(J.shape[1]) - Jp @ J) @ (null_gain * joint_limit_gradient(q, lower, upper))
    peak = float(np.max(np.abs(dq)))
    if peak > dq_max:
        dq *= dq_max / peak
    return dq
