"""Press test (position only against admittance): z reference, damped least-squares IK, metrics. No ROS.

The tool presses straight down on a flat face. `force` is the size of the axial contact force in N (bias removed).

  position    : the commanded z ramps down at `speed` to `overshoot` below the face and stays there
  admittance  : M a + D v = F_contact - F_target on z (ur_force_control.admittance), so the commanded z moves
                down at F_target / D in free space and stops where the contact force equals F_target
"""
import math
from dataclasses import dataclass

import numpy as np

from ur_force_control.admittance import Admittance

MODES = ("position", "admittance", "hybrid")   # hybrid: admittance on z, position-controlled slide along y
MAX_DT = 0.02


@dataclass
class PressConfig:
    surface_z: float = 1.135       # top face pressed on, URDF root frame
    hover: float = 0.02            # start height above the face
    overshoot: float = 0.002       # position mode: commanded depth below the face
    max_depth: float = 0.006       # admittance mode: the command never goes lower than this below the face
    f_target: float = 5.0
    mass: float = 25.0             # virtual kg
    damping: float = 1000.0        # virtual N s/m: free-space speed = f_target / damping
    abort_force: float = 60.0      # any single sample above this ends the trial
    stale_after: float = 0.1       # s without a force sample ends the trial
    duration: float = 15.0         # s of sim time per trial
    window: float = 3.0            # s at the end of the trial used for the steady force
    slide: float = 0.02            # hybrid mode: m slid along y while pressing
    slide_start: float = 6.0       # hybrid mode: s when the slide begins, after contact has settled
    approach_accel: float = 0.0    # admittance mode: m/s^2 deceleration schedule near the face, 0 = off
    v_touch: float = 0.004         # admittance mode: m/s descent speed allowed at the face when the schedule is on
    contact_force: float = 0.0     # admittance mode: N that counts as contact, 0 = detection off
    contact_ticks: int = 3         # consecutive ticks above contact_force before contact is declared
    contact_freeze: float = 0.05   # s the descent is held at zero after contact
    contact_damp_gain: float = 3.0 # damping right after contact = gain * damping, decaying back
    contact_tau: float = 0.5       # s time constant of that decay
    rate_limit: float = 0.0        # admittance mode: N/s force rise above which descent is stopped, 0 = off
    passivity: bool = False        # admittance mode: time-domain passivity observer + damping controller on z
    passivity_max_damp: float = 5.0  # cap of the injected damping, as a multiple of `damping`

    @property
    def speed(self):
        return self.f_target / self.damping

    def check(self):
        if not min(self.mass, self.damping, self.f_target, self.hover) > 0:       # also false for NaN
            raise ValueError("mass, damping, f_target and hover must be positive")
        if self.contact_force > 0.0 and self.damping * max(self.contact_damp_gain, 1.0) * MAX_DT / self.mass >= 1.0:
            raise ValueError("unstable with the contact damping gain: gain * damping * max_dt / mass must be below 1")
        if self.damping * MAX_DT / self.mass >= 1.0:
            raise ValueError("unstable: damping * max_dt / mass must be below 1 for the explicit velocity update")
        if self.hover / self.speed + self.window >= self.duration:
            raise ValueError("duration too short to reach the face and fill the steady window")


class PressTrial:
    """One trial. Call step(t, dt, force, force_age) every tick; it returns the commanded z, or None once finished."""

    def __init__(self, mode, cfg):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        cfg.check()
        self.mode, self.cfg = mode, cfg
        self.z = cfg.surface_z + cfg.hover
        self.aborted = ""
        self.hit_depth_limit = False
        self.adm = Admittance(mass=np.full(3, cfg.mass), damping=np.full(3, cfg.damping), stiffness=np.zeros(3),
                              max_speed=cfg.speed)
        self.adm.reset([0.0, 0.0, self.z])
        self._above, self._t_contact, self._prev_force = 0, None, 0.0
        self._rate = 0.0
        self._energy = 0.0

    def _passivity_control(self, force, dt):
        """Hannaford-Ryu style observer on the contact port: W = sum(F * downward speed * dt) is the energy pushed into the
        environment. A passive environment keeps W >= 0; W < 0 means the loop produced energy (delay, stiff contact), so
        a damper removes exactly that much on the z velocity, capped at passivity_max_damp * damping."""
        c = self.cfg
        v = -float(self.adm.vel[2])
        self._energy += max(force, 0.0) * v * dt
        if self._energy < 0.0 and abs(v) > 1e-6:
            alpha = min(-self._energy / (dt * v * v), c.passivity_max_damp * c.damping)
            self.adm.vel[2] = self.adm.vel[2] / (1.0 + alpha * dt / c.mass)
            v2 = -float(self.adm.vel[2])
            self._energy += alpha * v2 * v2 * dt

    def _contact_update(self, t, dt, force):
        """Opt-in contact handling; returns True while the descent must be held. Also sets the damping."""
        c = self.cfg
        hold = False
        if c.rate_limit > 0.0 and dt > 0.0:
            raw = (force - self._prev_force) / dt
            self._rate += 0.3 * (raw - self._rate)                  # light low-pass on the force rise
            hold = self._rate > c.rate_limit
        self._prev_force = force
        if c.contact_force > 0.0:
            self._above = self._above + 1 if force > c.contact_force else 0
            if self._t_contact is None and self._above >= c.contact_ticks:
                self._t_contact = t
            if self._t_contact is not None:
                since = t - self._t_contact
                hold = hold or since < c.contact_freeze
                if force < 0.5 * c.contact_force and since > c.contact_freeze:
                    self._t_contact, self._above = None, 0          # contact lost: re-arm
                gain = 1.0 + (c.contact_damp_gain - 1.0) * math.exp(-since / c.contact_tau)
            else:
                gain = 1.0
            self.adm.damping[:] = c.damping * gain
        return hold

    def y_offset(self, t):
        """Position-axis reference of the hybrid mode: a ramp along y from slide_start to the end of the trial."""
        c = self.cfg
        if self.mode != "hybrid":
            return 0.0
        return c.slide * min(max((t - c.slide_start) / (c.duration - c.slide_start), 0.0), 1.0)

    def step(self, t, dt, force, force_age):
        """`force`: mean contact force since the last tick; `force_age`: seconds since the newest sample."""
        c = self.cfg
        if self.aborted or t >= c.duration:
            return None
        if not math.isfinite(force) or force_age > c.stale_after:
            self.aborted = "no force measurement"
        elif force > c.abort_force:
            self.aborted = "force limit"
        if self.aborted:
            return None
        dt = min(max(dt, 0.0), MAX_DT)
        if self.mode == "position":
            self.z = max(c.surface_z - c.overshoot, self.z - c.speed * dt)
            return self.z
        z_prev = float(self.adm.pos[2])
        hold = self._contact_update(t, dt, force)
        pos = self.adm.step([0.0, 0.0, force - c.f_target], self.adm.pos, dt)
        if c.approach_accel > 0.0 and dt > 0.0:
            # descent speed allowed at height d above the face: sqrt(2 a d) + v_touch
            vmax = math.sqrt(2.0 * c.approach_accel * max(z_prev - c.surface_z, 0.0)) + c.v_touch
            if self.adm.vel[2] < -vmax:
                self.adm.vel[2] = -vmax
                self.adm.pos[2] = z_prev - vmax * dt
                pos = self.adm.pos
        if c.passivity and dt > 0.0:
            self._passivity_control(force, dt)
        if hold and self.adm.vel[2] < 0.0:
            self.adm.vel[2] = 0.0
            self.adm.pos[2] = z_prev
            pos = self.adm.pos
        floor = c.surface_z - c.max_depth
        if pos[2] <= floor:
            self.hit_depth_limit = True
            self.adm.pos[2], self.adm.vel[2] = floor, max(self.adm.vel[2], 0.0)
        self.z = float(self.adm.pos[2])
        return self.z


def min_damping(stiffness, loop_period, delay, arm_damping=0.0):
    """Smallest virtual damping (N s/m) that keeps the haptics bound K < (B + b) / (T + t_d); stiffness in N/m, times in s."""
    if min(stiffness, loop_period, delay) < 0:
        raise ValueError("stiffness, loop_period and delay must not be negative")
    return max(stiffness * (loop_period + delay) - arm_damping, 0.0)


def metrics(times, forces, cfg, aborted="", min_samples=100):
    """Judge one trial from every raw force sample. A trial with too little data or no contact never passes."""
    t = np.asarray(times, dtype=float)
    f = np.asarray(forces, dtype=float)
    late = f[(t >= cfg.duration - cfg.window) & (t <= cfg.duration)]
    peak = float(f.max()) if f.size else float("nan")
    mean = float(late.mean()) if late.size else float("nan")
    std = float(late.std()) if late.size else float("nan")
    invalid = ""
    if aborted:
        invalid = aborted
    elif late.size < min_samples:
        invalid = f"only {late.size} force samples in the steady window"
    elif peak < 0.5:
        invalid = "no contact"
    passed = not invalid and peak < 15.0 and abs(mean - cfg.f_target) <= 1.0 and std < 0.5
    return dict(peak_n=peak, steady_mean_n=mean, steady_std_n=std, samples=int(f.size), window_samples=int(late.size),
                passed=bool(passed), invalid=invalid)


def contact_stiffness(depths, forces, lo=5.0, hi=35.0, min_points=15):
    """Least-squares slope of force [N] over penetration [m] for forces in [lo, hi]: (N/m, points), or (None, points)."""
    d = np.asarray(depths, dtype=float)
    f = np.asarray(forces, dtype=float)
    use = (f >= lo) & (f <= hi) & np.isfinite(d)
    n = int(use.sum())
    if n < min_points or np.ptp(d[use]) <= 0:
        return None, n
    return float(np.polyfit(d[use], f[use], 1)[0]), n


def static_stiffness(times, depths, forces, window=3.0):
    """Force over penetration [N/m] averaged over the last `window` seconds, where nothing moves: (N/m, points).

    The ramp fit above also sees the tool stopping and the plate settling, which bends the slope; this ratio does not.
    Depth is measured from the unloaded top face, so a contact-zero error of 0.1 mm on 2 mm is 5 %.
    """
    t = np.asarray(times, dtype=float)
    d = np.asarray(depths, dtype=float)
    f = np.asarray(forces, dtype=float)
    use = (t >= t[-1] - window) & np.isfinite(d) & np.isfinite(f)
    if use.sum() < 15 or d[use].mean() <= 1e-4:
        return None, int(use.sum())
    return float(f[use].mean() / d[use].mean()), int(use.sum())


def summarize(rows):
    """Per mode: counts and medians. Admittance meets the goal with at least 9 passes in 10 completed trials."""
    out = {}
    for mode in MODES:
        r = [x for x in rows if x["mode"] == mode]
        if not r:
            continue
        ok = [x for x in r if not x["invalid"]]

        def med(key):
            return float(np.median([x[key] for x in ok])) if ok else float("nan")
        out[mode] = dict(trials=len(r), valid=len(ok), passed=sum(x["passed"] for x in r), median_peak_n=med("peak_n"),
                         median_steady_mean_n=med("steady_mean_n"), median_steady_std_n=med("steady_std_n"),
                         invalid_reasons=sorted({x["invalid"] for x in r if x["invalid"]}))
    if "admittance" in out:
        a = out["admittance"]
        a["goal_met"] = a["trials"] >= 10 and a["passed"] >= math.ceil(0.9 * a["trials"])
    return out


def rotation_error(target, current):
    """Small-angle rotation vector (world frame) taking `current` to `target`."""
    r = target @ current.T
    return 0.5 * np.array([r[2, 1] - r[1, 2], r[0, 2] - r[2, 0], r[1, 0] - r[0, 1]])


def ik_step(fk, q, pos, rot, iters=3, damping=0.01, max_step=0.02, tol=1e-3):
    """Damped least-squares IK from `q` toward a tool pose.

    `fk(q)` returns (position, rotation matrix, 6xN world-aligned Jacobian). Returns the new joints, or None when the
    result is still more than `tol` from the pose or any joint would move more than `max_step` rad in this call.
    """
    start = np.asarray(q, dtype=float)
    new = start.copy()
    for _ in range(iters):
        p, r, jac = fk(new)
        err = np.concatenate([np.asarray(pos) - p, rotation_error(rot, r)])
        new = new + jac.T @ np.linalg.solve(jac @ jac.T + damping ** 2 * np.eye(6), err)
    p, r, _ = fk(new)
    left = np.linalg.norm(np.concatenate([np.asarray(pos) - p, rotation_error(rot, r)]))
    if not np.isfinite(left) or left > tol or np.max(np.abs(new - start)) > max_step:
        return None
    return new


def pinocchio_fk(urdf_xml, joints, tip="peg_tip"):
    """fk(q) for ik_step from a URDF string, q ordered like `joints`; other joints stay neutral."""
    import pinocchio

    model = pinocchio.buildModelFromXML(urdf_xml)
    data = model.createData()
    if not model.existFrame(tip):
        raise ValueError(f"frame {tip!r} not in the URDF")
    frame = model.getFrameId(tip)
    ids = []
    for name in joints:
        if not model.existJointName(name):
            raise ValueError(f"joint {name!r} not in the URDF")
        ids.append(model.getJointId(name))
    iq = [model.joints[i].idx_q for i in ids]
    iv = [model.joints[i].idx_v for i in ids]

    def fk(q):
        full = pinocchio.neutral(model)
        full[iq] = q
        pinocchio.computeJointJacobians(model, data, full)
        pinocchio.updateFramePlacements(model, data)
        jac = pinocchio.getFrameJacobian(model, data, frame, pinocchio.ReferenceFrame.LOCAL_WORLD_ALIGNED)
        pose = data.oMf[frame]
        return pose.translation.copy(), pose.rotation.copy(), np.asarray(jac)[:, iv]

    return fk
