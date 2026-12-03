"""The C++ PressTrial must follow press_core.PressTrial step for step.

    UR_PRESS_CLI=/path/to/press_trial_cli PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest testing/test_press_cpp_equivalence.py
"""
import dataclasses
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_force_control"))
from ur_force_control.press_core import PressConfig, PressTrial  # noqa: E402

CLI = os.environ.get("UR_PRESS_CLI", "")
pytestmark = pytest.mark.skipif(not (CLI and Path(CLI).exists()), reason="set UR_PRESS_CLI")
FIELDS = ["surface_z", "hover", "overshoot", "max_depth", "f_target", "mass", "damping", "abort_force",
          "stale_after", "duration", "window"]


def run_cpp(mode, cfg, steps):
    head = "CFG " + mode + " " + " ".join(repr(float(getattr(cfg, k))) for k in FIELDS)
    lines = [head] + [" ".join(repr(float(x)) for x in s) for s in steps]
    return subprocess.run([CLI], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True).stdout.splitlines()


def contact_force(z, face=1.135, k=20000.0):
    return max(0.0, (face - z) * k)


def simulate(mode, cfg, dt=0.002, force_fn=None, ticks=9000):
    """Drive the Python trial with a sprung face, recording the inputs so C++ can replay them."""
    trial, z, steps, py = PressTrial(mode, cfg), cfg.surface_z + cfg.hover, [], []
    for i in range(ticks):
        t = i * dt
        f = force_fn(i, z) if force_fn else contact_force(z)
        age = 0.0
        steps.append((t, dt, f, age))
        out = trial.step(t, dt, f, age)
        py.append(out)
        if out is not None:
            z = out
        else:
            break
    return trial, steps, py


def compare(mode, cfg, steps, py, trial):
    cpp = run_cpp(mode, cfg, steps)
    assert len(cpp) == len(py)
    for line, z in zip(cpp, py):
        if z is None:
            assert line.startswith("NONE")
        else:
            assert line.startswith("Z")
            np.testing.assert_allclose(float(line.split()[1]), z, rtol=0, atol=1e-12)
    return cpp


@pytest.mark.parametrize("mode", ["position", "admittance"])
def test_sprung_face_run(mode):
    cfg = PressConfig()
    trial, steps, py = simulate(mode, cfg)
    cpp = compare(mode, cfg, steps, py, trial)
    if mode == "admittance":
        assert any(l.endswith(" 1") for l in cpp) == trial.hit_depth_limit


def test_depth_limit_with_stiff_face():
    cfg = PressConfig()
    trial, steps, py = simulate("admittance", cfg, force_fn=lambda i, z: 0.0)  # never feels contact: hits the floor
    compare("admittance", cfg, steps, py, trial)
    assert trial.hit_depth_limit


@pytest.mark.parametrize("bad", [dict(force=float("nan")), dict(force=100.0)])
def test_aborts(bad):
    cfg = PressConfig()
    trial, steps, py = simulate("admittance", cfg, force_fn=lambda i, z: bad["force"] if i == 50 else 1.0)
    cpp = compare("admittance", cfg, steps, py, trial)
    assert cpp[-1].startswith("NONE ") and trial.aborted
    assert cpp[-1].split(" ", 1)[1] == trial.aborted


def test_config_rejection_matches():
    for kw in [dict(mass=-1.0), dict(damping=1e6), dict(duration=1.0)]:
        cfg = dataclasses.replace(PressConfig(), **kw)
        with pytest.raises(ValueError) as e:
            PressTrial("admittance", cfg)
        out = run_cpp("admittance", cfg, [])
        assert out == ["ERR " + str(e.value)]
