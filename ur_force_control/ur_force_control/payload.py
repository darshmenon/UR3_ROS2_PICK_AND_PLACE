"""Payload mass and centre of mass from a wrench measured at rest, and its compensation. Pure numpy, no ROS.

Convention: wrench = force and moment (about the tool origin, base-frame axes) the tool applies, as published by
external_wrench_estimator. Holding a payload still, the tool pushes up with m*g and a moment r_world x F, where
r_world = R @ r_tool is the centre of mass offset. Mass comes from the vertical force. The offset needs the tool at two
or more different orientations R (tool to base): the weight is always vertical in the base frame, so the offset along
it cannot be seen from one pose.
"""
import numpy as np

G = 9.81


def skew(v):
    return np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]], dtype=float)


class PayloadEstimator:
    def __init__(self, g=G):
        self.g = g
        self.samples = []                      # (force, moment, R)

    def add(self, wrench, R):
        w = np.asarray(wrench, dtype=float)
        if w.shape != (6,) or not np.all(np.isfinite(w)):
            raise ValueError("wrench must be 6 finite values")
        self.samples.append((w[:3].copy(), w[3:].copy(), np.asarray(R, dtype=float).reshape(3, 3).copy()))

    def solve(self, min_tilt_deg=20.0):
        """(mass kg, centre of mass in the tool frame m, whether the offset is fully determined)."""
        if not self.samples:
            raise ValueError("no samples")
        mass = float(np.mean([f[2] for f, _, _ in self.samples]) / self.g)
        A = np.vstack([skew(f) @ R for f, _, R in self.samples])
        b = np.concatenate([-m for _, m, _ in self.samples])
        r, _, rank, sv = np.linalg.lstsq(A, b, rcond=None)
        # the offset is only seen across orientations: the tool z axes must differ by min_tilt_deg in at least one pair
        zs = [R[:, 2] for _, _, R in self.samples]
        spread = max(np.degrees(np.arccos(np.clip(a @ c, -1, 1))) for a in zs for c in zs)
        return mass, r, bool(rank == 3 and spread >= min_tilt_deg)


def payload_wrench(mass, com_tool, R, g=G):
    """Force and moment the tool applies just to hold the payload still."""
    F = np.array([0.0, 0.0, mass * g])
    return np.r_[F, np.cross(np.asarray(R, dtype=float) @ np.asarray(com_tool, dtype=float), F)]


def compensate(wrench, mass, com_tool, R, g=G):
    """Measured wrench with the payload's own weight removed: what is left is contact."""
    return np.asarray(wrench, dtype=float) - payload_wrench(mass, com_tool, R, g)
