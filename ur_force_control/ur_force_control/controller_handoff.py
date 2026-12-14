"""Hand the arm between position control and effort control without a jump.

Pure Python, no ROS: the caller passes the controller-manager switch, a joint reader and the
`hold_current_pose` call. `testing/effort_diagnostic.py` shows the ROS wiring (SwitchController, BEST_EFFORT).

Sequence for either direction:
  1. read the joints (reference pose),
  2. switch controllers in ONE call (a repeated deactivate list replaces the earlier one),
  3. effort side only: call hold_current_pose so the target is the pose the arm is at now,
  4. watch the joints for `settle_s`; fail if any joint moved more than `drift_tol` rad from the reference.
On a failed check it returns ok=False and does not switch back by itself; the caller decides.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence


@dataclass
class HandoffResult:
    ok: bool
    reason: str = ""
    drift_rad: float = 0.0
    joint: str = ""
    samples: int = 0
    steps: list = field(default_factory=list)


class Handoff:
    def __init__(self, switch: Callable[[Sequence[str], Sequence[str]], bool],
                 read_joints: Callable[[], dict],
                 hold_pose: Optional[Callable[[], bool]] = None,
                 position_controller: str = "arm_controller",
                 effort_controller: str = "cartesian_impedance_controller",
                 other_effort: Sequence[str] = ("forward_command_controller_effort",),
                 drift_tol: float = 0.02, settle_s: float = 1.0, period_s: float = 0.05,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.switch, self.read_joints, self.hold_pose = switch, read_joints, hold_pose
        self.position_controller, self.effort_controller = position_controller, effort_controller
        self.other_effort = tuple(other_effort)
        self.drift_tol, self.settle_s, self.period_s = drift_tol, settle_s, period_s
        self.sleep, self.clock = sleep, clock

    def to_effort(self) -> HandoffResult:
        return self._go(activate=[self.effort_controller],
                        deactivate=[self.position_controller, *self.other_effort], hold=True, label="effort")

    def to_position(self) -> HandoffResult:
        return self._go(activate=[self.position_controller],
                        deactivate=[self.effort_controller, *self.other_effort], hold=False, label="position")

    def _go(self, activate, deactivate, hold, label) -> HandoffResult:
        res = HandoffResult(ok=False)
        ref = self.read_joints()
        if not ref:
            res.reason = "no joint state before the switch"
            return res
        res.steps.append("read reference pose")
        if not self.switch(list(activate), list(deactivate)):
            res.reason = f"switch to {label} was refused by the controller manager"
            return res
        res.steps.append(f"switched to {label}")
        if hold:
            if self.hold_pose is None or not self.hold_pose():
                res.reason = "hold_current_pose failed; the effort target may be stale"
                return res
            res.steps.append("held current pose")
        end = self.clock() + self.settle_s
        while True:
            now = self.read_joints()
            res.samples += 1
            for name, q0 in ref.items():
                if name in now and abs(now[name] - q0) > res.drift_rad:
                    res.drift_rad, res.joint = abs(now[name] - q0), name
            if self.clock() >= end:
                break
            self.sleep(self.period_s)
        if res.drift_rad > self.drift_tol:
            res.reason = f"{res.joint} moved {res.drift_rad:.3f} rad after the switch (limit {self.drift_tol})"
            return res
        res.ok = True
        res.steps.append("pose held")
        return res
