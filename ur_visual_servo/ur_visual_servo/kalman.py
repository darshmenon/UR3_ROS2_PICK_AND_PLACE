"""Constant-velocity Kalman filter for a tracked 3D position (for example a marker seen by the camera).

Smooths noisy detections, predicts through short dropouts and rejects outliers with a Mahalanobis gate.
"""
import numpy as np


class PositionKalman:
    def __init__(self, process_accel: float = 0.5, meas_std: float = 0.005, gate: float = 4.0, static: bool = False):
        self.static = static                 # True: the target does not move; velocity is pinned to zero (random walk)
        self.q = process_accel ** 2          # white-noise acceleration variance
        self.r = meas_std ** 2
        self.gate = gate                     # Mahalanobis distance above which a measurement is rejected
        self.x = None                        # [pos(3), vel(3)]
        self.P = None

    @property
    def initialised(self) -> bool:
        return self.x is not None

    def reset(self, pos):
        self.x = np.concatenate([np.asarray(pos, dtype=float), np.zeros(3)])
        self.P = np.diag([self.r] * 3 + [1.0] * 3)

    def predict(self, dt: float):
        if self.x is None or dt <= 0.0:
            return
        if self.static:                      # coast on the last position instead of extrapolating a velocity
            self.P[:3, :3] += np.eye(3) * (self.q * dt * dt * 0.01)
            self.x[3:] = 0.0
            return
        F = np.eye(6)
        F[:3, 3:] = np.eye(3) * dt
        G = np.vstack([np.eye(3) * dt * dt / 2.0, np.eye(3) * dt])
        self.x = F @ self.x
        self.P = F @ self.P @ F.T + self.q * (G @ G.T)

    def update(self, meas) -> bool:
        """Fuse one position measurement. Returns False if it was rejected by the gate."""
        z = np.asarray(meas, dtype=float)
        if not np.all(np.isfinite(z)):
            return False
        if self.x is None:
            self.reset(z)
            return True
        H = np.hstack([np.eye(3), np.zeros((3, 3))])
        y = z - H @ self.x
        S = H @ self.P @ H.T + np.eye(3) * self.r
        if float(np.sqrt(y @ np.linalg.solve(S, y))) > self.gate:
            return False
        K = self.P @ H.T @ np.linalg.inv(S)
        self.x = self.x + K @ y
        self.P = (np.eye(6) - K @ H) @ self.P
        if self.static:
            self.x[3:] = 0.0
        return True

    @property
    def position(self):
        return None if self.x is None else self.x[:3].copy()

    @property
    def velocity(self):
        return None if self.x is None else self.x[3:].copy()
