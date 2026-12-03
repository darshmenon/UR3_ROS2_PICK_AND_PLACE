"""The C++ admittance must follow ur_force_control/admittance.py step for step.

    UR_ADMITTANCE_CLI=/path/to/admittance_cli PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest testing/test_admittance_cpp_equivalence.py
"""
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_force_control"))
from ur_force_control.admittance import Admittance  # noqa: E402

CLI = os.environ.get("UR_ADMITTANCE_CLI", "")
pytestmark = pytest.mark.skipif(not (CLI and Path(CLI).exists()), reason="set UR_ADMITTANCE_CLI")


def run_cpp(adm, steps):
    cfg = " ".join(repr(float(x)) for x in [*adm.mass, *adm.damping, *adm.stiffness, adm.max_speed, *adm.pos])
    lines = ["CFG " + cfg] + [" ".join(repr(float(x)) for x in [*f, *r, dt]) for f, r, dt in steps]
    out = subprocess.run([CLI], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True).stdout
    return out.strip().splitlines()


def run_py(adm, steps):
    res = []
    for f, r, dt in steps:
        try:
            res.append(adm.step(f, r, dt))
        except ValueError:
            res.append(None)
    return res


def compare(make, steps):
    py, cpp = run_py(make(), steps), run_cpp(make(), steps)
    assert len(py) == len(cpp)
    for a, b in zip(py, cpp):
        if a is None:
            assert b.startswith("ERR")
        else:
            np.testing.assert_allclose([float(x) for x in b.split()], a, rtol=0, atol=1e-12)


def make_default():
    a = Admittance()
    a.reset([0.1, -0.2, 0.3])
    return a


def test_random_trajectory_with_spring_and_clamp():
    rng = np.random.default_rng(0)

    def make():
        a = Admittance(mass=np.array([2.0, 3.0, 1.5]), damping=np.array([40.0, 60.0, 30.0]),
                       stiffness=np.array([0.0, 200.0, 500.0]), max_speed=0.02)
        a.reset([0.0, 0.1, 0.2])
        return a
    steps = [(rng.normal(0, 20, 3), rng.normal(0, 0.05, 3), 0.002) for _ in range(2000)]
    compare(make, steps)


def test_error_cases_and_zero_dt():
    f = np.array([1.0, 2.0, 3.0])
    z = np.zeros(3)
    steps = [(f, z, 0.01), (f, z, 0.0), (f, z, -0.1), (f, z, float("nan")), (np.array([np.nan, 0, 0]), z, 0.01),
             (f, z, 1.0), (f, z, 0.01)]
    compare(make_default, steps)
