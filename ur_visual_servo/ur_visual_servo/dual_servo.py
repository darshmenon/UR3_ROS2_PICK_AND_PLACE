"""Decentralised dual-arm marker servoing.

Each arm runs its own loop (Kalman-filtered marker -> PBVS law -> damped least-squares step with null-space
joint centring). A light layer on top scales both joint velocities so the arms reach their hover targets together,
and optionally slows them when the inter-arm distance falls below a threshold.
"""
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

from ur_visual_servo.dls_ik import damping_for, dls_step
from ur_visual_servo.kalman import PositionKalman
from ur_visual_servo.pbvs import pbvs_twist


@dataclass
class ArmModel:
    """What a servo loop needs from an arm; positions and Jacobian are expressed in the shared world frame."""
    tcp: Callable[[np.ndarray], np.ndarray]
    jacobian: Callable[[np.ndarray], np.ndarray]
    lower: np.ndarray
    upper: np.ndarray
    # optional orientation hold: rot_error(q) -> 3-vector (rotation taking the tool to its desired attitude, shared
    # frame) and jacobian6(q) -> 6xN [linear; angular] in the same frame. Without them only position is servoed.
    rot_error: Optional[Callable[[np.ndarray], np.ndarray]] = None
    jacobian6: Optional[Callable[[np.ndarray], np.ndarray]] = None


class ArmServo:
    def __init__(self, model: ArmModel, hover=(0.0, 0.0, 0.10), gain=1.5, v_max=0.08, null_gain=0.3,
                 dq_max=0.6, tolerance=0.004, kalman: Optional[PositionKalman] = None,
                 rot_gain=0.3, w_max=0.15, rot_damping=0.03):
        self.m, self.hover = model, np.asarray(hover, dtype=float)
        self.gain, self.v_max, self.null_gain, self.dq_max, self.tol = gain, v_max, null_gain, dq_max, tolerance
        self.kf = kalman or PositionKalman(static=True)   # servo targets (markers on a fixed object) do not move
        self.rot_gain, self.w_max, self.rot_damping = rot_gain, w_max, rot_damping
        self.lifting = False
        self.lift_goal = None
        self.rejects, self.reset_after = 0, 10

    def observe(self, marker_world) -> bool:
        """Fuse a measurement. After `reset_after` rejections in a row the target is taken to have moved: start over there."""
        if self.kf.update(marker_world):
            self.rejects = 0
            return True
        self.rejects += 1
        if self.rejects < self.reset_after or not np.all(np.isfinite(marker_world)):
            return False
        self.kf.reset(marker_world)
        self.rejects = 0
        return True

    def predict(self, dt: float):
        self.kf.predict(dt)

    @property
    def target(self):
        if self.lift_goal is not None:
            return self.lift_goal
        return None if not self.kf.initialised else self.kf.position + self.hover

    def error(self, q) -> Optional[np.ndarray]:
        t = self.target
        return None if t is None else t - self.m.tcp(q)

    def done(self, q) -> bool:
        e = self.error(q)
        return e is not None and float(np.linalg.norm(e)) < self.tol

    def eta(self, q) -> float:
        """Rough time to reach the target at the speed limit."""
        e = self.error(q)
        return 0.0 if e is None else float(np.linalg.norm(e)) / self.v_max

    def step(self, q, speed_scale: float = 1.0) -> np.ndarray:
        """Joint velocity for this arm; zero when the target is unknown or reached."""
        q = np.asarray(q, dtype=float)
        if self.target is None or self.done(q):
            return np.zeros_like(q)
        v = pbvs_twist(self.m.tcp(q), self.target, gain=self.gain, v_max=self.v_max)[:3]
        if self.lifting:
            # Rise straight up. Correcting XY while the pads hold pulls the bar out of the grasp.
            v = np.array([0.0, 0.0, float(v[2])])
        # A high hover that also holds tool attitude settles ~30 mm short: the 6D solve
        # cannot take the last position step at that pose. Track position only until the
        # target drops toward the object, then hold attitude for the grasp.
        # Hold attitude near the object and while lifting, so the pads stay flat on the bar.
        # A high hover that also holds tool attitude settles short of the target, so that phase is position only.
        hold = (self.m.rot_error is not None and self.m.jacobian6 is not None
                and (self.lifting or float(self.hover[2]) <= 0.10))
        if hold:
            w = self.rot_gain * self.m.rot_error(q)     # gentle: a soft hold, position stays the main task
            nw = float(np.linalg.norm(w))
            if nw > self.w_max:
                w *= self.w_max / nw
            J6 = self.m.jacobian6(q)
            dq = dls_step(J6, np.concatenate([v, w]), damping=max(damping_for(J6), self.rot_damping), dq_max=self.dq_max)
            if self.lifting:
                dq = dq * 0.18
            return dq * speed_scale
        dq = dls_step(self.m.jacobian(q), v, q, self.m.lower, self.m.upper,
                      null_gain=self.null_gain, dq_max=self.dq_max)
        if self.lifting:
            dq = dq * 0.18
        return dq * speed_scale


def grip_reason(finger: dict, open_below: float, empty_above: float) -> Optional[str]:
    """None when every finger is holding something, otherwise why the lift should not start."""
    missing = [s for s, v in finger.items() if v is None]
    if missing:
        return "finger joint state missing for " + ", ".join(missing)
    empty = [s for s, v in finger.items() if v >= empty_above]
    if empty:
        return "closed on nothing: " + ", ".join(f"{s} finger {finger[s]:.2f}" for s in empty)
    opened = [s for s, v in finger.items() if v <= open_below]
    if opened:
        return "still open: " + ", ".join(f"{s} finger {finger[s]:.2f}" for s in opened)
    return None


def arrival_scales(etas, min_scale: float = 0.1):
    """Per-arm speed scales in (0, 1] that stretch every arm's remaining time to match the slowest one."""
    etas = np.asarray(etas, dtype=float)
    peak = float(etas.max())
    if peak < 1e-9:
        return np.ones_like(etas)
    return np.clip(etas / peak, min_scale, 1.0)


def distance_scale(d_now: float, d_next: float, threshold: float, stop: float) -> float:
    """1 when clear or opening; ramps to 0 at `stop` while the arms are closer than `threshold` and approaching."""
    if d_now >= threshold or d_next >= d_now:
        return 1.0
    return float(np.clip((d_now - stop) / max(threshold - stop, 1e-9), 0.0, 1.0))


class DualServo:
    """Two independent ArmServo loops plus time-of-arrival synchronisation and an optional distance guard.

    min_distance(q_left, q_right) -> metres is any callable (e.g. DualArm.min_arm_distance on stacked joints).
    """

    def __init__(self, left: ArmServo, right: ArmServo, min_distance: Optional[Callable] = None,
                 distance_threshold: float = 0.12, distance_stop: float = 0.05, sync: bool = True,
                 min_scale: float = 0.1):
        self.arms = (left, right)
        self.min_distance, self.d_thr, self.d_stop = min_distance, distance_threshold, distance_stop
        self.sync, self.min_scale = sync, min_scale

    def observe(self, side: str, marker_world) -> bool:
        return self.arms[0 if side == "left" else 1].observe(marker_world)

    def done(self, ql, qr) -> bool:
        return self.arms[0].done(ql) and self.arms[1].done(qr)

    def step(self, ql, qr, dt: float):
        """Returns (dq_left, dq_right, info) where info holds the scales applied."""
        ql, qr = np.asarray(ql, dtype=float), np.asarray(qr, dtype=float)
        for a in self.arms:
            a.predict(dt)
        active = [a.target is not None and not a.done(q) for a, q in zip(self.arms, (ql, qr))]
        scales = np.ones(2)
        if self.sync and all(active):
            scales = arrival_scales([a.eta(q) for a, q in zip(self.arms, (ql, qr))], self.min_scale)
        dql, dqr = (a.step(q, s) for a, q, s in zip(self.arms, (ql, qr), scales))
        if all(getattr(a, "lifting", False) for a in self.arms):
            z_left = float(self.arms[0].m.tcp(ql)[2])
            z_right = float(self.arms[1].m.tcp(qr)[2])
            if z_left > z_right + 0.006:
                dql = dql * 0.15
            elif z_right > z_left + 0.006:
                dqr = dqr * 0.15
        guard, dist = 1.0, None
        if self.min_distance is not None:
            dist = float(self.min_distance(ql, qr))
            guard = distance_scale(dist, float(self.min_distance(ql + dql * dt, qr + dqr * dt)),
                                   self.d_thr, self.d_stop)
            dql, dqr = dql * guard, dqr * guard
        return dql, dqr, {"scales": scales, "guard": guard, "distance": dist}
