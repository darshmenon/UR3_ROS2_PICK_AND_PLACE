"""Hand the arm between position control and effort control without a jump.

Pure Python, no ROS: the caller passes the controller-manager switch, a joint reader and the
`hold_current_pose` call. `testing/effort_diagnostic.py` shows the ROS wiring (SwitchController, BEST_EFFORT).

Sequence for either direction:
  1. read the joints (reference pose),
  2. switch controllers in ONE call (a repeated deactivate list replaces the earlier one),
  3. effort side only: call hold_current_pose so the target is the pose the arm is at now,
  4. watch the joints for `settle_s`; fail if any joint moved more than `drift_tol` rad from the reference.
On a failed check it returns ok=False and does not switch back by itself; the caller decides.

Opt-in guards for hardware (all off by default, so simulation behaviour is unchanged):
  hold_before_switch  call hold_current_pose before the switch, so the effort controller never starts on a stale target;
  switch_timeout_s    fail if the switch call takes longer than this (the call cannot be interrupted, only judged);
  abort_check         called after the switch and on every sample; return a reason string (a force or torque limit, an
                      e-stop flag) to fail at once;
  on_fail             called once with the failed result, for the caller's safe stop (hold, brake, switch back).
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
                 clock: Callable[[], float] = time.monotonic,
                 hold_before_switch: bool = False, switch_timeout_s: Optional[float] = None,
                 abort_check: Optional[Callable[[], Optional[str]]] = None,
                 on_fail: Optional[Callable[["HandoffResult"], None]] = None):
        self.switch, self.read_joints, self.hold_pose = switch, read_joints, hold_pose
        self.position_controller, self.effort_controller = position_controller, effort_controller
        self.other_effort = tuple(other_effort)
        self.drift_tol, self.settle_s, self.period_s = drift_tol, settle_s, period_s
        self.sleep, self.clock = sleep, clock
        self.hold_before_switch, self.switch_timeout_s = hold_before_switch, switch_timeout_s
        self.abort_check, self.on_fail = abort_check, on_fail

    def to_effort(self) -> HandoffResult:
        return self._go(activate=[self.effort_controller],
                        deactivate=[self.position_controller, *self.other_effort], hold=True, label="effort")

    def to_position(self) -> HandoffResult:
        return self._go(activate=[self.position_controller],
                        deactivate=[self.effort_controller, *self.other_effort], hold=False, label="position")

    def _go(self, activate, deactivate, hold, label) -> HandoffResult:
        res = self._run(activate, deactivate, hold, label)
        if not res.ok and self.on_fail is not None:
            try:
                self.on_fail(res)
                res.steps.append("on_fail called")
            except Exception as e:                    # the original failure stays the result
                res.steps.append(f"on_fail raised {type(e).__name__}: {e}")
        return res

    def _abort_reason(self) -> str:
        return (self.abort_check() or "") if self.abort_check is not None else ""

    def _run(self, activate, deactivate, hold, label) -> HandoffResult:
        res = HandoffResult(ok=False)
        ref = self.read_joints()
        if not ref:
            res.reason = "no joint state before the switch"
            return res
        res.steps.append("read reference pose")
        if hold and self.hold_before_switch:
            if self.hold_pose is None or not self.hold_pose():
                res.reason = "hold_current_pose failed before the switch"
                return res
            res.steps.append("held current pose before the switch")
        t_switch = self.clock()
        switched = self.switch(list(activate), list(deactivate))
        took = self.clock() - t_switch
        if not switched:
            res.reason = f"switch to {label} was refused by the controller manager"
            return res
        res.steps.append(f"switched to {label}")
        if self.switch_timeout_s is not None and took > self.switch_timeout_s:
            res.reason = f"switch to {label} took {took:.2f} s (limit {self.switch_timeout_s})"
            return res
        why = self._abort_reason()
        if why:
            res.reason = f"abort_check: {why}"
            return res
        if hold and not self.hold_before_switch:
            if self.hold_pose is None or not self.hold_pose():
                res.reason = "hold_current_pose failed; the effort target may be stale"
                return res
            res.steps.append("held current pose")
        end = self.clock() + self.settle_s
        while True:
            now = self.read_joints()
            res.samples += 1
            missing = [n for n in ref if n not in (now or {})]
            if missing:
                res.reason = f"joint state lost during the check: {missing[0]}"
                return res
            for name, q0 in ref.items():
                if name in now and abs(now[name] - q0) > res.drift_rad:
                    res.drift_rad, res.joint = abs(now[name] - q0), name
            why = self._abort_reason()
            if why:
                res.reason = f"abort_check: {why}"
                return res
            if self.clock() >= end:
                break
            self.sleep(self.period_s)
        if res.drift_rad > self.drift_tol:
            res.reason = f"{res.joint} moved {res.drift_rad:.3f} rad after the switch (limit {self.drift_tol})"
            return res
        res.ok = True
        res.steps.append("pose held")
        return res
