"""Receive-style handover: the giver holds the object, the receiver approaches from a pre-grasp pose and grasps it,
then the giver lets go and backs away. Pure Python, no ROS.

Starts with both hands on the object (`/dual/grasp`); the object is attached to the giver's hand until the receiver holds
it. Phases, in order:

  receiver_open   receiver's gripper told to open once; wait `open_time` s (and until its state is "open", if given)
  back_off        receiver's hand moves `pregrasp_distance` away from the object (object stays with the giver)
  approach        receiver's hand comes back to the grasp pose over `approach_time` s
  arrive          hands held still at the grasp pose for `arrive_time` s so the real arm catches up with the command
  receiver_close  receiver's gripper told to close once; wait until its state is "holding" (abort on "empty" or after
                  `grip_timeout` s without "holding"); at least `settle` s
  giver_open      object is attached to the receiver, giver's gripper told to open once; wait `open_time` s
  retreat         giver's hand backs away by `retreat_distance` over `retreat_time` s
  done / aborted

With no gripper states given every wait is purely timed. When the receiver already starts away from the object (real use),
set `pregrasp_distance` to 0 to skip the back-off.
"""
import math
from dataclasses import dataclass
from typing import Dict, Optional

from ur_dual_coordination.handover import min_jerk

PHASES = ("receiver_open", "back_off", "approach", "arrive", "receiver_close", "giver_open", "retreat", "done", "aborted")


@dataclass
class PreGraspConfig:
    receiver: str = "right"
    pregrasp_distance: float = 0.12
    back_off_time: float = 3.0
    approach_time: float = 3.0
    arrive_time: float = 1.0
    settle: float = 0.5
    open_time: float = 1.0
    retreat_distance: float = 0.12
    retreat_time: float = 3.0
    grip_timeout: float = 5.0

    def check(self):
        if self.receiver not in ("left", "right"):
            raise ValueError("receiver must be 'left' or 'right'")
        vals = (self.pregrasp_distance, self.back_off_time, self.approach_time, self.arrive_time, self.settle, self.open_time,
                self.retreat_distance, self.retreat_time, self.grip_timeout)
        if not all(math.isfinite(v) for v in vals):
            raise ValueError("pre-grasp times and distances must be finite numbers")
        if min(self.pregrasp_distance, self.arrive_time, self.settle, self.open_time) < 0:
            raise ValueError("pregrasp_distance, settle and open_time must be >= 0")
        if min(self.back_off_time, self.approach_time, self.retreat_distance, self.retreat_time, self.grip_timeout) <= 0:
            raise ValueError("move times, retreat_distance and grip_timeout must be > 0")

    @property
    def giver(self) -> str:
        return "left" if self.receiver == "right" else "right"


@dataclass
class PreGraspStep:
    phase: str
    commands: Dict[str, str]         # side -> "open" / "close", only on the update that issues it
    extra_separation: float          # m to add to the hands' held separation
    carrier: str                     # which hand the object is attached to
    done: bool
    reason: str = ""


class PreGraspSequence:
    def __init__(self, cfg: PreGraspConfig, t0: float):
        cfg.check()
        self.cfg, self.phase, self.t_phase = cfg, "receiver_open", t0
        self._sent, self._extra, self._reason = set(), 0.0, ""

    def _go(self, phase: str, t: float):
        self.phase, self.t_phase, self._sent = phase, t, set()

    def _once(self, key: str, side: str, command: str, cmds: Dict[str, str]):
        if key not in self._sent:
            self._sent.add(key)
            cmds[side] = command

    def update(self, t: float, receiver_state: Optional[str] = None, giver_state: Optional[str] = None) -> PreGraspStep:
        c, cmds = self.cfg, {}
        carrier = c.giver
        if self.phase == "receiver_open":
            self._once("open", c.receiver, "open", cmds)
            e = t - self.t_phase
            if e >= c.open_time:
                if receiver_state is None or receiver_state == "open":
                    self._go("back_off" if c.pregrasp_distance > 0 else "arrive", t)
                elif e >= c.open_time + c.grip_timeout:
                    self._reason = f"the receiver's gripper was '{receiver_state}', not open, after {c.grip_timeout:g} s"
                    self._go("aborted", t)
        if self.phase == "back_off":
            e = t - self.t_phase
            self._extra = c.pregrasp_distance * min_jerk(e / c.back_off_time)
            if e >= c.back_off_time:
                self._extra = c.pregrasp_distance
                self._go("approach", t)
        if self.phase == "approach":
            e = t - self.t_phase
            self._extra = c.pregrasp_distance * (1.0 - min_jerk(e / c.approach_time))
            if e >= c.approach_time:
                self._extra = 0.0
                self._go("arrive", t)
        if self.phase == "arrive":
            if t - self.t_phase >= c.arrive_time:
                self._go("receiver_close", t)
        if self.phase == "receiver_close":
            self._once("close", c.receiver, "close", cmds)
            e = t - self.t_phase
            if receiver_state == "empty":
                self._reason = "the receiver's gripper closed on nothing, so the giver was not opened"
                self._go("aborted", t)
            elif e >= c.settle:
                if receiver_state is None or receiver_state == "holding":
                    self._go("giver_open", t)
                elif e >= c.settle + c.grip_timeout:
                    self._reason = (f"the receiver's gripper was '{receiver_state}', not holding, after "
                                    f"{c.grip_timeout:g} s, so the giver was not opened")
                    self._go("aborted", t)
        if self.phase == "giver_open":
            carrier = c.receiver
            self._once("open", c.giver, "open", cmds)
            e = t - self.t_phase
            if e >= c.open_time:
                if giver_state is None or giver_state == "open":
                    self._go("retreat", t)
                elif e >= c.open_time + c.grip_timeout:
                    self._reason = f"the giver's gripper was '{giver_state}', not open, after {c.grip_timeout:g} s"
                    self._go("aborted", t)
        if self.phase == "retreat":
            carrier = c.receiver
            e = t - self.t_phase
            self._extra = c.retreat_distance * min_jerk(e / c.retreat_time)
            if e >= c.retreat_time:
                self._extra = c.retreat_distance
                self._go("done", t)
        if self.phase in ("done", "aborted"):
            carrier = c.receiver if self.phase == "done" else carrier
            return PreGraspStep(self.phase, cmds, self._extra, carrier, True, self._reason)
        return PreGraspStep(self.phase, cmds, self._extra, carrier, False)
