"""Unit tests for ur_force_control.wrench_conditioner (no ROS needed)."""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ur_force_control"))
from ur_force_control.wrench_conditioner import WrenchConditioner  # noqa: E402


def test_deadband_blocks_small_force():
    c = WrenchConditioner(cutoff_hz=50.0, deadband=(2.0,) * 3 + (0.1,) * 3)
    out = c.step([1.0, -1.5, 0, 0, 0, 0], 0.01)
    assert np.allclose(out, 0.0)


def test_deadband_shrinks_without_jump():
    c = WrenchConditioner(cutoff_hz=1000.0, deadband=(2.0,) * 3 + (0.1,) * 3)
    out = c.step([5.0, 0, 0, 0, 0, 0], 0.01)
    assert out[0] == pytest.approx(3.0, abs=0.01)


def test_zero_removes_bias():
    c = WrenchConditioner(cutoff_hz=1000.0, deadband=(0.0,) * 6)
    c.step([4.0, 0, 0, 0, 0, 0], 0.01)
    c.zero()
    out = c.step([4.0, 0, 0, 0, 0, 0], 0.01)
    assert np.allclose(out, 0.0)


def test_lowpass_attenuates_noise():
    rng = np.random.default_rng(0)
    c = WrenchConditioner(cutoff_hz=2.0, deadband=(0.0,) * 6)
    raw = rng.normal(0, 3.0, size=(2000, 6))
    out = np.array([c.step(r, 0.005) for r in raw])
    assert out[200:].std() < 0.5 * raw[200:].std()


def test_rejects_bad_input():
    c = WrenchConditioner()
    with pytest.raises(ValueError):
        c.step([float("nan")] * 6, 0.01)
    with pytest.raises(ValueError):
        c.step([0.0] * 6, 0.0)
    with pytest.raises(ValueError):
        c.step([0.0] * 5, 0.01)
