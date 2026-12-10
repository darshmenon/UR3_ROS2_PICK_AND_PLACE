"""Bias removal, deadband and low-pass filter for a noisy wrench (current-based estimate or real F/T sensor).

Pure numpy, no ROS. Order per sample: subtract bias, low-pass, deadband. Deadband shrinks toward zero (no jump at the
edge), so a force just over the threshold gives a small output instead of a step.
"""
import math

import numpy as np


class WrenchConditioner:
    def __init__(self, cutoff_hz=5.0, deadband=(2.0,) * 3 + (0.1,) * 3):
        self.cutoff_hz = float(cutoff_hz)
        self.deadband = np.asarray(deadband, dtype=float)
        self.bias = np.zeros(6)
        self.state = None
        self._raw_lp = None

    def zero(self):
        """Take the latest raw sample as the new bias (call at rest, in free space)."""
        if self._raw_lp is not None:                   # low-passed raw, not one noisy sample
            self.bias = self._raw_lp.copy()
        self.state = None

    def step(self, raw, dt):
        raw = np.asarray(raw, dtype=float)
        if raw.shape != (6,) or not np.all(np.isfinite(raw)):
            raise ValueError("raw wrench must be 6 finite values")
        if not (math.isfinite(dt) and dt > 0.0):
            raise ValueError(f"dt must be positive, got {dt}")
        alpha = 1.0 - math.exp(-2.0 * math.pi * self.cutoff_hz * dt)   # first-order low-pass
        self._raw_lp = raw.copy() if self._raw_lp is None else self._raw_lp + alpha * (raw - self._raw_lp)
        x = raw - self.bias
        if self.state is None:
            self.state = x
        else:
            self.state = self.state + alpha * (x - self.state)
        return np.sign(self.state) * np.maximum(np.abs(self.state) - self.deadband, 0.0)
