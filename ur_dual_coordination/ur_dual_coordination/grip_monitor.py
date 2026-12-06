"""Closed-loop grip supervision while two hands carry one object. Pure Python, no ROS.

Watches each hand's finger joint (and, when available, fingertip contact) and the measured hand-to-hand drift:

  - a finger that creeps further closed than it was right after the grasp means the object is slipping out of that
    hand: slow the motion down and tighten that hand once or twice (`tighten`);
  - hands drifting apart from the held relative pose also slow the motion;
  - a finger creeping far, a finger fully closed, or contact missing for a while means the object is lost: `lost` is
    set (and stays set) so the coordinator can stop moving.

`GripMonitor.update` returns a `Decision`; the coordinator applies `speed_scale` to its command rate, re-sends the close
goal for each side in `tighten` with more effort, and freezes when `lost` is not empty.
"""
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class GripMonitorConfig:
    baseline_time: float = 1.0      # s after the grasp over which the finger baseline is averaged
    creep_warn: float = 0.05        # rad of extra closing beyond the baseline that counts as slipping
    creep_lost: float = 0.30        # rad of extra closing at which the object counts as lost
    closed_above: float = 1.2       # finger position at or above which the hand is closed on nothing (RG2 range is 0 to 1.3)
    drift_warn: float = 0.015       # m of hand-to-hand drift where the motion starts to slow
    drift_stop: float = 0.05        # m of hand-to-hand drift where it is slowest
    min_speed: float = 0.1          # lowest speed scale
    max_tighten: int = 2            # tighten commands per hand
    contact_timeout: float = 0.5    # s without contact on a hand that is supposed to hold = lost (only with contact data)

    def check(self):
        vals = (self.baseline_time, self.creep_warn, self.creep_lost, self.closed_above, self.drift_warn,
                self.drift_stop, self.min_speed, self.contact_timeout)
        if not all(math.isfinite(v) for v in vals):
            raise ValueError("grip monitor settings must be finite numbers")
        if self.baseline_time < 0 or self.contact_timeout < 0 or self.max_tighten < 0:
            raise ValueError("baseline_time, contact_timeout and max_tighten must be >= 0")
        if not (0 < self.creep_warn < self.creep_lost) or not (0 < self.drift_warn < self.drift_stop):
            raise ValueError("need 0 < warn < limit for both creep and drift")
        if not (0 < self.min_speed <= 1):
            raise ValueError("min_speed must be in (0, 1]")


@dataclass
class Decision:
    speed_scale: float = 1.0
    tighten: List[str] = field(default_factory=list)       # sides whose grip should be re-commanded harder now
    lost: str = ""                                         # non-empty: why the object counts as lost
    note: str = ""                                         # short status text for the log


class GripMonitor:
    def __init__(self, cfg: GripMonitorConfig, t0: float, sides=("left", "right")):
        cfg.check()
        self.cfg, self.t0, self.sides = cfg, t0, tuple(sides)
        self._samples: Dict[str, List[float]] = {s: [] for s in self.sides}
        self._base: Dict[str, float] = {}
        self._tightened = {s: 0 for s in self.sides}
        self._no_contact_since: Dict[str, Optional[float]] = {s: None for s in self.sides}
        self._lost = ""

    def baseline(self, side: str) -> Optional[float]:
        return self._base.get(side)

    def _ramp(self, x: float, lo: float, hi: float) -> float:
        """1 at x <= lo, min_speed at x >= hi, linear in between."""
        f = min(max((x - lo) / (hi - lo), 0.0), 1.0)
        return 1.0 - f * (1.0 - self.cfg.min_speed)

    def update(self, t: float, fingers: Dict[str, float], drift: Optional[float] = None,
               contact: Optional[Dict[str, Optional[bool]]] = None) -> Decision:
        c = self.cfg
        if self._lost:
            return Decision(c.min_speed, [], self._lost, "lost")
        speed, tighten, notes = 1.0, [], []
        for side in self.sides:
            pos = fingers.get(side)
            if pos is None or not math.isfinite(pos):
                continue
            if side not in self._base:
                self._samples[side].append(pos)
                if t - self.t0 >= c.baseline_time:
                    self._base[side] = sum(self._samples[side]) / len(self._samples[side])
                continue
            creep = pos - self._base[side]
            if pos >= c.closed_above:
                self._lost = f"the {side} hand is fully closed (finger {pos:.2f}) on nothing"
            elif creep > c.creep_lost:
                self._lost = f"the {side} finger crept {creep:.2f} rad past its hold: the object slipped out"
            elif creep > c.creep_warn:
                speed = min(speed, self._ramp(creep, c.creep_warn, c.creep_lost))
                notes.append(f"{side} slipping {creep:.2f} rad")
                if self._tightened[side] < c.max_tighten:
                    self._tightened[side] += 1
                    tighten.append(side)
            has = None if contact is None else contact.get(side)
            if has is False:
                if self._no_contact_since[side] is None:
                    self._no_contact_since[side] = t
                elif t - self._no_contact_since[side] >= c.contact_timeout and not self._lost:
                    self._lost = f"the {side} fingertips report no contact"
            elif has is True:
                self._no_contact_since[side] = None
        if drift is not None and math.isfinite(drift) and drift > c.drift_warn:
            speed = min(speed, self._ramp(drift, c.drift_warn, c.drift_stop))
            notes.append(f"hands {drift * 1000:.0f} mm off")
        if self._lost:
            return Decision(c.min_speed, [], self._lost, "lost")
        return Decision(speed, tighten, "", ", ".join(notes))
