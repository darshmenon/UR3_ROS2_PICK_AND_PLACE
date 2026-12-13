"""Cartesian admittance law and a spiral search path, for compliant insertion (peg in hole).

Pure numpy, no ROS. Unit-tested (testing/test_admittance.py); the law was run in Gazebo by the press test
(testing/press_ab.py) against a sprung plate, where it held 5 N at 20 kN/m with ideal timing but swung at 2 Hz under
15 ms of latency at the default gains. The step is explicit, so it needs damping * dt / mass below 1.

Admittance: the tool behaves like a mass-spring-damper driven by the measured wrench,

    M * a + D * v + K * (x - x_ref) = F_ext

`selection` makes it hybrid force/position: axes marked 1 comply to the wrench (and hold a force setpoint), axes
marked 0 ignore the wrench and follow x_ref.

So a contact force makes the target move away from the surface instead of fighting it. Advance one step with
`Admittance.step(force, x_ref, dt)` and send `pos` as the next Cartesian target.
"""
import math
from dataclasses import dataclass, field
from typing import Iterator, Tuple

import numpy as np


@dataclass
class Admittance:
    mass: np.ndarray = field(default_factory=lambda: np.full(3, 2.0))        # kg (virtual)
    damping: np.ndarray = field(default_factory=lambda: np.full(3, 60.0))    # N s/m
    stiffness: np.ndarray = field(default_factory=lambda: np.full(3, 0.0))   # N/m (0 = pure admittance)
    max_speed: float = 0.05                                                  # m/s clamp
    selection: np.ndarray = field(default_factory=lambda: np.ones(3))        # 1 = force axis, 0 = position axis (hybrid)
    pos: np.ndarray = field(default_factory=lambda: np.zeros(3))
    vel: np.ndarray = field(default_factory=lambda: np.zeros(3))

    def reset(self, pos):
        self.pos = np.asarray(pos, dtype=float).copy()
        self.vel = np.zeros(3)

    def step(self, force, x_ref, dt: float) -> np.ndarray:
        """One semi-implicit Euler step; returns the new compliant position."""
        force = np.asarray(force, dtype=float)
        if not (math.isfinite(dt) and dt >= 0.0):
            raise ValueError(f"dt must be a finite number of seconds, not negative, got {dt}")
        if dt == 0.0:                                  # two ticks on the same timestamp: no time passed
            return self.pos.copy()
        if not np.all(np.isfinite(force)):
            raise ValueError("force must be finite")
        if np.any(self.damping * dt / self.mass >= 1.0):
            raise ValueError("unstable: damping * dt / mass must be below 1 for the explicit velocity update")
        sel = (np.asarray(self.selection, dtype=float) > 0.5).astype(float)
        x_ref = np.asarray(x_ref, dtype=float)
        force = force * sel                            # position axes ignore the wrench
        acc = (force - self.damping * self.vel - self.stiffness * (self.pos - x_ref)) / self.mass
        self.vel = (self.vel + acc * dt) * sel          # position axes carry no velocity, so they cannot eat the speed budget
        speed = float(np.linalg.norm(self.vel))
        if speed > self.max_speed:
            self.vel *= self.max_speed / speed
        self.pos = self.pos + self.vel * dt
        self.pos = np.where(sel > 0.5, self.pos, x_ref)   # position axes track the reference exactly
        self.vel = self.vel * sel
        return self.pos.copy()


def net_force(force, setpoint, hold: bool) -> np.ndarray:
    """Force fed to the admittance: the measured force minus the setpoint, or exactly zero when holding.
    Holding must not subtract the setpoint: that would keep pushing at the setpoint while the wrench is stale or over the limit."""
    return np.zeros(3) if hold else np.asarray(force, dtype=float) - np.asarray(setpoint, dtype=float)


def rotvec_to_matrix(v):
    """Rodrigues: rotation matrix of a rotation vector (axis * angle)."""
    v = np.asarray(v, dtype=float)
    th = float(np.linalg.norm(v))
    K = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
    if th < 1e-9:
        return np.eye(3) + K
    K = K / th
    return np.eye(3) + math.sin(th) * K + (1 - math.cos(th)) * K @ K


@dataclass
class AdmittanceRot:
    """Rotational admittance: inertia * alpha + damping * omega + stiffness * theta = moment, theta a small rotation
    vector away from the reference orientation (base axes). Apply as R = rotvec_to_matrix(theta) @ R_ref."""
    inertia: np.ndarray = field(default_factory=lambda: np.full(3, 0.05))   # kg m^2 (virtual)
    damping: np.ndarray = field(default_factory=lambda: np.full(3, 3.0))    # N m s/rad
    stiffness: np.ndarray = field(default_factory=lambda: np.full(3, 0.0))  # N m/rad
    max_rate: float = 0.3                                                   # rad/s clamp
    max_angle: float = 0.35                                                 # rad, total rotation allowed
    theta: np.ndarray = field(default_factory=lambda: np.zeros(3))
    omega: np.ndarray = field(default_factory=lambda: np.zeros(3))

    def reset(self):
        self.theta, self.omega = np.zeros(3), np.zeros(3)

    def step(self, moment, dt: float) -> np.ndarray:
        moment = np.asarray(moment, dtype=float)
        if not (math.isfinite(dt) and dt >= 0.0) or not np.all(np.isfinite(moment)):
            raise ValueError("dt and moment must be finite, dt not negative")
        if dt == 0.0:
            return self.theta.copy()
        if np.any(self.damping * dt / self.inertia >= 1.0):
            raise ValueError("unstable: damping * dt / inertia must be below 1")
        self.omega = self.omega + (moment - self.damping * self.omega - self.stiffness * self.theta) / self.inertia * dt
        rate = float(np.linalg.norm(self.omega))
        if rate > self.max_rate:
            self.omega *= self.max_rate / rate
        self.theta = self.theta + self.omega * dt
        angle = float(np.linalg.norm(self.theta))
        if angle > self.max_angle:
            self.theta *= self.max_angle / angle
            self.omega[:] = 0.0
        return self.theta.copy()


def spiral(pitch: float = 0.0015, max_radius: float = 0.008, step: float = 0.0005) -> Iterator[Tuple[float, float]]:
    """Archimedean spiral offsets (x, y) from the nominal hole position, about `step` metres apart, `pitch` metres
    between turns, until `max_radius`. Use it to search for a hole when the peg tip rests on the surface."""
    theta = 0.0
    while True:
        r = pitch * theta / (2 * math.pi)
        if r > max_radius:
            return
        yield (r * math.cos(theta), r * math.sin(theta))
        theta += step / max(r, step)           # constant arc length between points


def hole_found(force_z: float, depth: float, f_thresh: float = 2.0, d_thresh: float = 0.003) -> bool:
    """The peg has dropped into the hole when the contact force vanishes while the tip is already `d_thresh` deeper
    than the surface."""
    return abs(force_z) < f_thresh and depth > d_thresh
