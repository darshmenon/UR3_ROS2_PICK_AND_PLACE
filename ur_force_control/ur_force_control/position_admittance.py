"""Press with admittance on z through the position interface: no controller switch, no effort command.

Pure Python core (no ROS) of position_admittance_node. It wraps press_core.PressTrial, the logic that held 5 N in 10 of 10
Gazebo trials on a 20 kN/m plate, and turns its z command into joint targets with damped least squares IK at a fixed x, y
and tool orientation. Guards, in the order they act:
  stale or missing force   -> stop, never press blind
  force above abort_force  -> stop (a single raw sample counts)
  z below max_depth        -> admittance stops descending (no contact found within the allowed travel)
  IK failure or a jump     -> stop
  arm not following        -> stop (live only: the measured joints stay more than follow_tol from the last command)
IK is seeded from the previous command, as in the Gazebo press test, so a dry run (arm not moving) keeps working.
After any stop the caller holds or retreats; this class only reports `status`.
"""
from dataclasses import dataclass

import numpy as np

from ur_force_control.press_core import PressConfig, PressTrial, ik_step


@dataclass
class Command:
    q: np.ndarray            # joint targets to send, or None when finished
    status: str              # "pressing", "done", or "stopped: <reason>"
    z: float = 0.0


class PeakHold:
    """Largest value seen since the last take(). The wrench arrives faster than the control tick, so checking only the
    newest sample would let a one-sample spike between two ticks pass the force limit unseen."""

    def __init__(self):
        self.peak = 0.0

    def update(self, v):
        v = float(v)
        if v > self.peak or v != v:          # a NaN is kept so the limit check can reject it
            self.peak = v

    def take(self):
        v, self.peak = self.peak, 0.0
        return v


class PositionAdmittance:
    def __init__(self, fk, q0, f_target=2.0, abort_force=10.0, expected_contact=0.02, max_depth=0.004,
                 mass=50.0, damping=1000.0, duration=30.0, stale_after=0.1, ik_max_step=0.02, follow_tol=0.05,
                 jerk_limit=0.0, approach_accel=0.0, v_touch=0.004, contact_force=0.0, rate_limit=0.0):
        self.fk, self.ik_max_step, self.follow_tol = fk, ik_max_step, follow_tol     # follow_tol None: dry run
        p0, self.rot, _ = fk(np.asarray(q0, dtype=float))
        self.xy = np.asarray(p0[:2], dtype=float).copy()
        # surface_z is where contact is expected; the command never goes lower than max_depth below it
        self.cfg = PressConfig(surface_z=float(p0[2]) - expected_contact, hover=expected_contact, max_depth=max_depth,
                               f_target=f_target, mass=mass, damping=damping, abort_force=abort_force,
                               stale_after=stale_after, duration=duration,
                               approach_accel=float(approach_accel), v_touch=float(v_touch),
                               contact_force=float(contact_force), rate_limit=float(rate_limit))
        self.trial = PressTrial("admittance", self.cfg)
        self.q0 = np.asarray(q0, dtype=float).copy()
        self.q_cmd = self.q0.copy()
        # opt-in jerk limit (m/s^3) on the z command, 0 = off; the limited z follows the admittance z with bounded jerk
        self.jerk_limit = float(jerk_limit)
        self._z, self._v, self._a = float(p0[2]), 0.0, 0.0
        self.status = "pressing"

    def step(self, t, dt, force, force_age, q, total=None) -> Command:
        """`force`: magnitude of the contact force minus its free-space bias, N; `q`: measured joints;
        `total`: magnitude of the whole force vector change, so a side contact also stops the press."""
        if self.status != "pressing":
            return Command(None, self.status)
        if self.follow_tol is not None:
            lag = float(np.max(np.abs(np.asarray(q, dtype=float) - self.q_cmd)))
            if lag > self.follow_tol:
                self.status = f"stopped: arm {lag:.3f} rad behind the command"
                return Command(None, self.status)
        if total is not None and not float(total) <= self.cfg.abort_force:       # also true for NaN
            self.status = "stopped: force limit (all axes)"
            return Command(None, self.status)
        z = self.trial.step(t, dt, float(force), float(force_age))
        if z is None:
            self.status = f"stopped: {self.trial.aborted}" if self.trial.aborted else "done"
            return Command(None, self.status)
        if self.jerk_limit > 0.0 and dt > 0.0:
            z = self._limit_jerk(z, dt)
        new = ik_step(self.fk, self.q_cmd, [self.xy[0], self.xy[1], z], self.rot, max_step=self.ik_max_step)
        if new is None:
            self.status = "stopped: IK failed or joint step too large"
            return Command(None, self.status)
        self.q_cmd = new
        return Command(new, "pressing", z)

    def _limit_jerk(self, z, dt):
        """Move toward z with the acceleration change per step capped at jerk_limit * dt."""
        a_want = ((z - self._z) / dt - self._v) / dt
        da = self.jerk_limit * dt
        self._a += min(max(a_want - self._a, -da), da)
        self._v += self._a * dt
        self._z = max(self._z + self._v * dt, self.cfg.surface_z - self.cfg.max_depth)     # never below the depth limit
        return self._z
