"""Arm-to-arm handover: the receiver holds, the giver opens, then the giver backs away. Pure Python, no ROS.

Both hands already grip the object (`/dual/grasp`). Phases, in order:

  receiver_hold  at least `settle` s with both grippers closed; if the receiver's gripper state is given, wait until it
                 reports "holding" (fingers stopped short of fully closed, so something is between them); abort if it
                 reports "empty" (fully closed on nothing) or is not holding after `grip_timeout` more seconds. The
                 giver is never opened in that case.
  giver_open     the giver's gripper is told to open once; at least `open_time` s, and until its state is "open" when the
                 states are given (abort after `grip_timeout` s)
  (the receiver is watched in giver_open and retreat too: "empty" or "open" there aborts, the object is lost)
  retreat        the hands move apart by `retreat_distance` over `retreat_time` s (minimum-jerk), giver moving away
  done / aborted

Without gripper states (None) every phase is purely timed. `gripper_state` turns a finger joint reading into a state.
`HandoverSequence.update` returns what to do; the coordinator sends the gripper command and passes `extra_separation` to
`DualArmController.set_separation`.
"""
import math
from dataclasses import dataclass
from typing import Optional

PHASES = ("receiver_hold", "giver_open", "retreat", "done", "aborted")


def min_jerk(s: float) -> float:
    s = min(max(s, 0.0), 1.0)
    return 10 * s ** 3 - 15 * s ** 4 + 6 * s ** 5


def gripper_state(position: float, velocity: float = 0.0, open_below: float = 0.05, empty_above: float = 0.75,
                  still: float = 0.02) -> str:
    """"moving", "open", "empty" (fully closed, nothing between the fingers) or "holding", from the finger joint
    reading (0 = open, about 0.8 = fully closed on a Robotiq 2F-85)."""
    if not (math.isfinite(position) and math.isfinite(velocity)):
        return "moving"
    if abs(velocity) > still:
        return "moving"
    if position < open_below:
        return "open"
    if position >= empty_above:
        return "empty"
    return "holding"


def gripper_state_with_contact(position: float, velocity: float, contact: Optional[bool], **kw) -> str:
    """`gripper_state`, but when a fingertip contact reading is available (True/False; None = no sensor) it decides
    between "holding" and "empty" for a stopped, not-open gripper: contact means holding, no contact means empty."""
    base = gripper_state(position, velocity, **kw)
    if contact is None or base in ("moving", "open"):
        return base
    return "holding" if contact else "empty"


@dataclass
class HandoverConfig:
    receiver: str = "right"          # which arm keeps the object: "left" or "right"
    settle: float = 0.5              # s before the giver opens
    open_time: float = 1.0           # s allowed for the giver's gripper to open
    retreat_distance: float = 0.12   # m the hands move apart
    retreat_time: float = 3.0        # s for that move
    grip_timeout: float = 5.0        # s to wait for a gripper state before aborting (only with gripper states)

    def check(self):
        if self.receiver not in ("left", "right"):
            raise ValueError("receiver must be 'left' or 'right'")
        vals = (self.settle, self.open_time, self.retreat_distance, self.retreat_time, self.grip_timeout)
        if not all(math.isfinite(v) for v in vals):
            raise ValueError("handover times and distance must be finite numbers")
        if min(self.settle, self.open_time) < 0 or min(self.retreat_distance, self.retreat_time, self.grip_timeout) <= 0:
            raise ValueError("settle and open_time must be >= 0; retreat_distance, retreat_time and grip_timeout must be > 0")

    @property
    def giver(self) -> str:
        return "left" if self.receiver == "right" else "right"


@dataclass
class Step:
    phase: str
    giver_command: Optional[str]     # "open" exactly once, on the first update inside giver_open; otherwise None
    extra_separation: float          # m to add to the hands' held separation
    done: bool                       # True for "done" and for "aborted"
    reason: str = ""                 # why it aborted


class HandoverSequence:
    def __init__(self, cfg: HandoverConfig, t0: float):
        cfg.check()
        self.cfg, self.phase, self.t_phase = cfg, "receiver_hold", t0
        self._opened, self._extra, self._reason = False, 0.0, ""

    def _go(self, phase: str, t: float):
        self.phase, self.t_phase = phase, t

    def update(self, t: float, receiver_state: Optional[str] = None, giver_state: Optional[str] = None) -> Step:
        c, e = self.cfg, t - self.t_phase
        cmd = None
        if self.phase == "receiver_hold":
            if receiver_state == "empty":
                self._reason = "the receiver's gripper closed on nothing, so the giver was not opened"
                self._go("aborted", t)
            elif e >= c.settle:
                if receiver_state is None or receiver_state == "holding":
                    self._go("giver_open", t)
                elif receiver_state == "open":
                    self._reason = "the receiver's gripper is open, so the giver was not opened"
                    self._go("aborted", t)
                elif e >= c.settle + c.grip_timeout:
                    self._reason = (f"the receiver's gripper was '{receiver_state}', not holding, after "
                                    f"{c.grip_timeout:g} s, so the giver was not opened")
                    self._go("aborted", t)
        if self.phase in ("giver_open", "retreat") and receiver_state in ("empty", "open"):
            self._reason = f"the receiver's gripper reported '{receiver_state}' during {self.phase}: the object was lost"
            self._go("aborted", t)
        if self.phase == "giver_open":
            if not self._opened:
                self._opened, cmd = True, "open"
            e = t - self.t_phase
            if e >= c.open_time:
                if giver_state is None or giver_state == "open":
                    self._go("retreat", t)
                elif e >= c.open_time + c.grip_timeout:
                    self._reason = f"the giver's gripper was '{giver_state}', not open, after {c.grip_timeout:g} s"
                    self._go("aborted", t)
        if self.phase == "retreat":
            e = t - self.t_phase
            self._extra = c.retreat_distance * min_jerk(e / c.retreat_time)
            if e >= c.retreat_time:
                self._extra = c.retreat_distance
                self._go("done", t)
        if self.phase == "aborted":
            return Step("aborted", cmd, self._extra, True, self._reason)
        return Step(self.phase, cmd, self._extra, self.phase == "done")
