"""Whole-body controller for two arms carrying one object (task-priority differential IK).

Joint velocities of all 12 joints are solved together, in strict priority order:

  1. keep the two hands at the relative pose they grasped the object with   (the object does not get squeezed/pulled)
     + keep the arms apart (a velocity-damper row for the closest pair of sampled arm points)
  2. move the object to its target pose                                     (the minimum-norm solution shares the
                                                                             motion between the two arms)
  3. stay near a comfortable posture                                         (in the null space of 1 and 2)

then joint limits are enforced by freezing the joints that would leave their range and re-solving.
"""
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np
import pinocchio as pin

from .kinematics import DualArm


@dataclass
class ControllerConfig:
    k_rel: float = 8.0          # gain on the relative-pose error (1/s)
    k_obj: float = 3.0          # gain on the object-pose error (1/s)
    k_post: float = 0.5         # gain pulling toward the posture, null space only
    damping: float = 0.01       # DLS damping (singularity robustness)
    max_joint_speed: float = 1.2   # rad/s
    safe_distance: float = 0.12    # arms try to stay at least this far apart (m)
    k_avoid: float = 6.0           # separation speed per metre of intrusion inside safe_distance (1/s)
    limit_margin: float = 0.05     # rad kept from the joint limits
    max_squeeze: float = 0.01      # m: largest preload (hands pushed toward each other along the grasp line)
    squeeze_rate: float = 0.005    # m/s: how fast the preload is applied or released
    max_target_jump: float = 0.3   # m: an object target further than this from the object is pulled back to this
    max_target_turn: float = 0.8   # rad: same for rotation
    comply_rate: float = 0.0       # 1/s: how fast the commanded relative pose yields toward the measured one (0 = rigid, off)
    comply_leak: float = 0.5       # 1/s: the yield decays back toward zero at this rate
    max_comply: float = 0.02       # m (rotation: 5x this in rad): largest yield of the relative pose


@dataclass
class State:
    q: np.ndarray
    obj_error: float = 0.0
    rel_error: float = 0.0
    min_distance: float = 0.0
    saturated: List[str] = field(default_factory=list)
    squeeze: float = 0.0            # m: preload being applied now
    axial_error: float = 0.0        # m: measured hand separation along the grasp line minus commanded (>0 pulling apart, <0 squeezed)
    target_clamped: bool = False    # the object target was too far away and was pulled back
    comply: float = 0.0             # m: size of the relative-pose yield (translation part) now applied


def _pinv(J: np.ndarray, damping: float) -> np.ndarray:
    return J.T @ np.linalg.inv(J @ J.T + damping ** 2 * np.eye(J.shape[0]))


class DualArmController:
    def __init__(self, dual: DualArm, config: Optional[ControllerConfig] = None):
        self.d = dual
        self.cfg = config or ControllerConfig()
        self.lMr_des: Optional[pin.SE3] = None     # relative pose of the right hand in the left hand's frame
        self.lMo: Optional[pin.SE3] = None         # object frame in the left hand's frame
        self.q_posture = np.zeros(dual.nv)
        self._receiver: Optional[str] = None
        self._base_lMr: Optional[pin.SE3] = None
        self._rMo: Optional[pin.SE3] = None
        self._base_lMo: Optional[pin.SE3] = None
        self._carrier: Optional[str] = None
        self._squeeze_goal = 0.0
        self._squeeze = 0.0
        self._comply = np.zeros(6)

    def set_squeeze(self, metres: float):
        """Preload the grasp: command the hands `metres` closer together along the line between them, so the object is
        pressed between the hands (internal force) instead of only held. Applied gradually (`squeeze_rate`) and clamped to
        `max_squeeze`; 0 removes it. The pads' compliance turns this small offset into a squeeze force."""
        if not np.isfinite(metres):
            raise ValueError("squeeze must be a finite number")
        self._squeeze_goal = float(min(max(metres, 0.0), self.cfg.max_squeeze))

    # -- grasp ---------------------------------------------------------------------------------------
    def set_grasp(self, q: np.ndarray, object_in_left: Optional[pin.SE3] = None):
        """Hold the object at the current configuration. The relative pose of the hands is frozen; the object
        frame defaults to the midpoint between the hands (orientation of the left hand)."""
        self.d.update(q)
        oMl, oMr = self.d.placement(self.d.tool["left"]), self.d.placement(self.d.tool["right"])
        self.lMr_des = oMl.inverse() * oMr
        if object_in_left is None:
            mid = 0.5 * self.lMr_des.translation
            object_in_left = pin.SE3(np.eye(3), mid)
        self.lMo = object_in_left
        self.q_posture = q.copy()
        self._comply = np.zeros(6)

    def begin_transfer(self, receiver: str):
        """Prepare a handover: from now `receiver` carries the object and `set_separation` can move the other hand away.
        Call after `set_grasp`, while both hands still hold the object."""
        if receiver not in ("left", "right"):
            raise ValueError("receiver must be 'left' or 'right'")
        if self.lMr_des is None:
            raise ValueError("call set_grasp first")
        self._receiver, self._base_lMr = receiver, pin.SE3(self.lMr_des)
        self._carrier = receiver
        # the object frame in the right hand's frame, so it can stay with the right hand when the left one moves away
        self._rMo = self.lMr_des.inverse() * self.lMo
        self._base_lMo = pin.SE3(self.lMo)

    def set_carrier(self, side: str):
        """Choose which hand the object is rigidly attached to while `set_separation` moves the hands apart: the hand
        that holds it (the giver before the receiver has grasped, the receiver afterwards). Switch only when the hands
        are at the grasp separation (extra = 0), where both attachments describe the same object pose."""
        if getattr(self, "_receiver", None) is None:
            raise ValueError("call begin_transfer first")
        if side not in ("left", "right"):
            raise ValueError("side must be 'left' or 'right'")
        self._carrier = side

    def set_separation(self, extra: float):
        """Hold the hands `extra` metres further apart than at the grasp, along the line between them (same relative
        orientation). The object stays rigidly with the receiver; the other hand moves away."""
        if getattr(self, "_receiver", None) is None:
            raise ValueError("call begin_transfer first")
        t = self._base_lMr.translation
        unit = t / max(float(np.linalg.norm(t)), 1e-9)
        self.lMr_des = pin.SE3(self._base_lMr.rotation, t + extra * unit)
        if self._carrier == "right":
            self.lMo = self.lMr_des * self._rMo
        else:
            self.lMo = self._base_lMo

    def relative_drift(self, q: np.ndarray) -> float:
        """Metres the hands are off the held relative pose at joint state `q` (use the measured joints)."""
        if self.lMr_des is None:
            raise ValueError("call set_grasp first")
        self.d.update(q)
        lMr = self.d.placement(self.d.tool["left"]).inverse() * self.d.placement(self.d.tool["right"])
        return float(np.linalg.norm((self.lMr_des.inverse() * lMr).translation))

    def object_pose(self, q: np.ndarray) -> pin.SE3:
        self.d.update(q)
        return self.d.placement(self.d.tool["left"]) * self.lMo

    # -- one control step ----------------------------------------------------------------------------
    def step(self, q: np.ndarray, obj_target: pin.SE3, obj_twist_ff: Optional[np.ndarray] = None,
             dt: float = 0.02, q_meas: Optional[np.ndarray] = None) -> State:
        c, d = self.cfg, self.d
        if not (np.all(np.isfinite(q)) and np.isfinite(dt) and dt > 0):
            raise ValueError("joint state and time step must be finite (dt > 0)")
        meas_lMr = None
        if q_meas is not None and c.comply_rate > 0:
            if not np.all(np.isfinite(q_meas)):
                raise ValueError("measured joint state must be finite")
            d.update(q_meas)
            meas_lMr = d.placement(d.tool["left"]).inverse() * d.placement(d.tool["right"])
        d.update(q)
        fl, fr = d.tool["left"], d.tool["right"]
        oMl, oMr = d.placement(fl), d.placement(fr)
        lMr = oMl.inverse() * oMr
        JL, JR = d.jacobian_local(q, fl), d.jacobian_local(q, fr)

        # task 1a: relative pose of the hands (twist of the right frame relative to the left one, in the right frame)
        self._squeeze += float(np.clip(self._squeeze_goal - self._squeeze, -c.squeeze_rate * dt, c.squeeze_rate * dt))
        t_des = self.lMr_des.translation
        axis = t_des / max(float(np.linalg.norm(t_des)), 1e-9)
        lMr_goal = pin.SE3(self.lMr_des.rotation, t_des - self._squeeze * axis)
        if meas_lMr is not None:
            # internal-force relief: where the real hands sit relative to each other is the best sensor of the squeeze or
            # pull the rigid object puts on them, so let the commanded relative pose follow it (slowly, bounded, leaky)
            e_meas = pin.log6(lMr_goal.inverse() * meas_lMr).vector
            self._comply += dt * (c.comply_rate * e_meas - c.comply_leak * self._comply)
            lim = np.array([c.max_comply] * 3 + [5 * c.max_comply] * 3)
            self._comply = np.clip(self._comply, -lim, lim)
        if np.any(self._comply):
            lMr_goal = lMr_goal * pin.exp6(pin.Motion(self._comply))
        axial_error = float(axis @ (lMr.translation - lMr_goal.translation))
        e_rel = pin.log6(lMr_goal.inverse() * lMr).vector
        J_rel = JR - lMr.inverse().action @ JL
        rows = [J_rel]
        targets = [-c.k_rel * e_rel]

        # task 1b: keep the arms apart. Inside safe_distance, require the closest pair to move apart at a speed
        # proportional to how far inside it is (a velocity-damper style row, in the top-priority task).
        dmin, pair = self._closest_pair(q)
        if dmin < c.safe_distance and pair is not None:
            (fa, pa), (fb, pb) = pair
            n = (pa - pb) / max(np.linalg.norm(pa - pb), 1e-6)        # points from the right arm's point to the left's
            J_d = n @ (d.jacobian_world_linear(q, fa) - d.jacobian_world_linear(q, fb))
            rows.append(J_d[None, :])
            targets.append(np.array([c.k_avoid * (c.safe_distance - dmin)]))
        J1 = np.vstack(rows)
        v1 = np.concatenate(targets)

        # task 2: the object frame follows its target
        oMo = oMl * self.lMo
        e_obj = pin.log6(obj_target.inverse() * oMo).vector
        obj_err_raw = float(np.linalg.norm(e_obj))
        clamped = False
        lin, ang = float(np.linalg.norm(e_obj[:3])), float(np.linalg.norm(e_obj[3:]))
        if lin > c.max_target_jump:
            e_obj[:3] *= c.max_target_jump / lin
            clamped = True
        if ang > c.max_target_turn:
            e_obj[3:] *= c.max_target_turn / ang
            clamped = True
        J_obj = self.lMo.inverse().action @ JL
        v_obj = -c.k_obj * e_obj
        if obj_twist_ff is not None:
            v_obj = v_obj + obj_twist_ff

        free = np.ones(d.nv, dtype=bool)
        dq = np.zeros(d.nv)
        saturated: List[str] = []
        for _ in range(4):
            dq = self._solve(J1[:, free], v1, J_obj[:, free], v_obj, (self.q_posture - q)[free] * c.k_post, free)
            if self._within_limits(q, dq, dt, free, saturated):
                break
        # joint speed limit: scale the whole vector so the motion direction is preserved
        peak = np.max(np.abs(dq))
        if peak > c.max_joint_speed:
            dq *= c.max_joint_speed / peak
        q_next = np.clip(q + dq * dt, d.lower + 1e-3, d.upper - 1e-3)
        return State(q=q_next, obj_error=obj_err_raw, rel_error=float(np.linalg.norm(e_rel)),
                     min_distance=dmin, saturated=saturated, squeeze=self._squeeze, axial_error=axial_error,
                     target_clamped=clamped, comply=float(np.linalg.norm(self._comply[:3])))

    # -- internals -----------------------------------------------------------------------------------
    def _solve(self, J1, v1, J2, v2, post, free):
        lam = self.cfg.damping
        P1 = _pinv(J1, lam)
        dq1 = P1 @ v1
        N1 = np.eye(J1.shape[1]) - P1 @ J1
        J2n = J2 @ N1
        dq2 = dq1 + _pinv(J2n, lam) @ (v2 - J2 @ dq1)
        # null space of both tasks for the posture term
        Jall = np.vstack([J1, J2])
        N12 = np.eye(Jall.shape[1]) - _pinv(Jall, lam) @ Jall
        dq = dq2 + N12 @ post
        full = np.zeros(self.d.nv)
        full[free] = dq
        return full

    def _within_limits(self, q, dq, dt, free, saturated) -> bool:
        c = self.cfg
        nxt = q + dq * dt
        lo, hi = self.d.lower + c.limit_margin, self.d.upper - c.limit_margin
        bad = (nxt < lo) | (nxt > hi)
        # only joints moving further out of range are frozen (a joint inside the margin may move back in)
        bad &= ((nxt < lo) & (dq < 0)) | ((nxt > hi) & (dq > 0))
        bad &= free
        if not bad.any():
            return True
        for i in np.where(bad)[0]:
            free[i] = False
            name = next((n for n, col in self.d.col.items() if col == i), str(i))
            if name not in saturated:
                saturated.append(name)
        return False

    def _closest_pair(self, q):
        d = self.d
        best, pair = np.inf, None
        for fa in d.guard["left"]:
            for fb in d.guard["right"]:
                pa, pb = d.data.oMf[fa].translation, d.data.oMf[fb].translation
                dist = float(np.linalg.norm(pa - pb))
                if dist < best:
                    best, pair = dist, ((fa, pa.copy()), (fb, pb.copy()))
        return best, pair


def reach_poses(dual: DualArm, q0: np.ndarray, target_left: pin.SE3, target_right: pin.SE3,
                iterations: int = 400, gain: float = 2.0, damping: float = 0.02, dt: float = 0.05,
                q_ref: Optional[np.ndarray] = None, posture_gain: float = 0.5):
    """Drive both tool frames to given world poses (plain damped least squares); returns (q, left_err, right_err).

    Used to find a pose where the hands hold an object between them, before the cooperative controller takes over.
    With q_ref the joints are also pulled towards that posture in the null space, which keeps wrists from winding up.
    """
    q = q0.copy()
    for _ in range(iterations):
        dual.update(q)
        fl, fr = dual.tool["left"], dual.tool["right"]
        eL = pin.log6(target_left.inverse() * dual.placement(fl)).vector
        eR = pin.log6(target_right.inverse() * dual.placement(fr)).vector
        J = np.vstack([dual.jacobian_local(q, fl), dual.jacobian_local(q, fr)])
        Jp = _pinv(J, damping)
        dq = Jp @ (-gain * np.concatenate([eL, eR]))
        if q_ref is not None:
            dq = dq + (np.eye(len(q)) - Jp @ J) @ (posture_gain * (q_ref - q))
        q = np.clip(q + np.clip(dq, -1.5, 1.5) * dt, dual.lower + 0.02, dual.upper - 0.02)
    dual.update(q)
    eL = pin.log6(target_left.inverse() * dual.placement(dual.tool["left"])).vector
    eR = pin.log6(target_right.inverse() * dual.placement(dual.tool["right"])).vector
    return q, float(np.linalg.norm(eL)), float(np.linalg.norm(eR))
