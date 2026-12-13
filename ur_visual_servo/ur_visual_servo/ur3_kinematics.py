"""UR3 forward kinematics (standard DH) and a numerical position Jacobian, with no ROS or Pinocchio dependency."""
import numpy as np

D = (0.1519, 0.0, 0.0, 0.11235, 0.08535, 0.0819)
A = (0.0, -0.24365, -0.21325, 0.0, 0.0, 0.0)
ALPHA = (np.pi / 2, 0.0, 0.0, np.pi / 2, -np.pi / 2, 0.0)
JOINT_NAMES = ("shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint",
               "wrist_1_joint", "wrist_2_joint", "wrist_3_joint")
LOWER = np.full(6, -2 * np.pi)
UPPER = np.full(6, 2 * np.pi)


def fk(q) -> np.ndarray:
    """4x4 pose of the flange in the DH base frame."""
    T = np.eye(4)
    for i in range(6):
        c, s = np.cos(q[i]), np.sin(q[i])
        ca, sa = np.cos(ALPHA[i]), np.sin(ALPHA[i])
        T = T @ np.array([[c, -s * ca, s * sa, A[i] * c],
                          [s, c * ca, -c * sa, A[i] * s],
                          [0, sa, ca, D[i]],
                          [0, 0, 0, 1.0]])
    return T


def tcp_position(q, tcp_offset=(0.0, 0.0, 0.0)) -> np.ndarray:
    T = fk(q)
    return T[:3, 3] + T[:3, :3] @ np.asarray(tcp_offset, dtype=float)


def position_jacobian(q, tcp_offset=(0.0, 0.0, 0.0), eps: float = 1e-6) -> np.ndarray:
    q = np.asarray(q, dtype=float)
    cols = [(tcp_position(q + eps * e, tcp_offset) - tcp_position(q - eps * e, tcp_offset)) / (2 * eps)
            for e in np.eye(6)]
    return np.column_stack(cols)


def pose_jacobian(q, tcp_offset=(0.0, 0.0, 0.0), eps: float = 1e-6) -> np.ndarray:
    """6 x 6 Jacobian [linear(3); angular(3)] of the TCP, in the DH base frame."""
    q = np.asarray(q, dtype=float)
    J = np.zeros((6, 6))
    J[:3] = position_jacobian(q, tcp_offset, eps)
    for i, e in enumerate(np.eye(6)):
        Rp, Rm = fk(q + eps * e)[:3, :3], fk(q - eps * e)[:3, :3]
        D = Rp @ Rm.T                                   # small rotation over 2*eps
        J[3:, i] = np.array([D[2, 1] - D[1, 2], D[0, 2] - D[2, 0], D[1, 0] - D[0, 1]]) / (2.0 * 2.0 * eps)
    return J


_SEEDS = ([0.0, -1.3, 1.8, -2.07, -1.5708, 0.0], [0.0, -1.0, 1.2, -1.8, -1.5708, 0.0])


def look_down_q(target_dh, q0, iters: int = 300, step: float = 0.5):
    """Try the given start first, then a few fixed seeds, and return the first converged solution."""
    best = None
    az = float(np.arctan2(target_dh[1], target_dh[0]))
    seeds = [q0]
    for dpan in (0.0, -0.35, 0.35, -0.7, 0.7, -1.2, 1.2):
        for shape in _SEEDS:
            seeds.append([az + dpan] + list(shape[1:]))
    for seed in seeds:
        q, ok = _look_down(target_dh, seed, iters, step)
        if ok:
            q0a = np.asarray(q0, dtype=float)
            q = q0a + (q - q0a + np.pi) % (2 * np.pi) - np.pi      # shortest rotation from the current pose
            return q, bool(np.all(q > LOWER) and np.all(q < UPPER))
        best = best if best is not None else q
    return best, False


def _look_down(target_dh, q0, iters: int, step: float):
    """Joint angles that put the flange at `target_dh` (DH base frame) with the tool axis pointing straight down.

    Newton iteration on position + tool-axis alignment. Returns (q, ok); ok is False if it did not converge
    or ended outside the joint limits.
    """
    target = np.asarray(target_dh, dtype=float)
    down = np.array([0.0, 0.0, -1.0])
    q = np.asarray(q0, dtype=float).copy()

    def err(q):
        T = fk(q)
        return np.concatenate([target - T[:3, 3], np.cross(T[:3, 2], down)])

    for _ in range(iters):
        e = err(q)
        if np.linalg.norm(e) < 1e-5:
            break
        J = np.column_stack([(err(q - 1e-6 * c) - err(q + 1e-6 * c)) / 2e-6 for c in np.eye(6)])
        q = q + step * np.linalg.lstsq(J, e, rcond=1e-3)[0]
    ok = bool(np.linalg.norm(err(q)) < 1e-3 and np.all(q > LOWER) and np.all(q < UPPER))
    return q, ok
