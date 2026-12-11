import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import effort_diagnostic as ed  # noqa: E402


def test_fit_accel_recovers_constant_acceleration():
    t = np.linspace(100.0, 100.6, 40)
    q = np.stack([0.3 + 0.1 * (t - 100) + 0.5 * a * (t - 100) ** 2 for a in (2.0, -4.0)], axis=1)
    assert np.allclose(ed.fit_accel(t, q), [2.0, -4.0], atol=1e-6)


def test_fit_accel_too_short_is_nan():
    assert np.isnan(ed.fit_accel([0, 0.01, 0.02], np.zeros((3, 2)))).all()


def test_predict_accel_diagonal():
    M, g = np.diag([2.0, 4.0]), np.array([1.0, -2.0])
    assert np.allclose(ed.predict_accel((M, g), [1.0, 2.0]), [0.0, 1.0])


def test_verdict_labels():
    v = ed.verdict([2.0, -2.0, 0.5, 9.0, 0.1], [2.0, 2.0, 2.0, 2.0, 0.1])
    assert v == ["ok", "wrong sign", "weak", "strong", "small"]


PENDULUM = """<robot name="p"><link name="world"/>
<link name="arm"><inertial><origin xyz="0 0 -1"/><mass value="1"/><inertia ixx="0" iyy="0" izz="0" ixy="0" ixz="0" iyz="0"/></inertial></link>
<joint name="elbow_joint" type="revolute"><parent link="world"/><child link="arm"/><axis xyz="0 1 0"/>
<limit lower="-3" upper="3" effort="10" velocity="1"/></joint></robot>"""


def test_pendulum_gravity_matches_hand_calc():
    pin = pytest.importorskip("pinocchio")
    try:
        model = ed.build_model(PENDULUM)
    except Exception as e:      # noqa: BLE001
        pytest.skip(f"pinocchio not usable here: {e}")
    ed.JOINTS_SAVE = ed.JOINTS
    ed.JOINTS[:] = ["elbow_joint"]
    try:
        M, g, *_ = ed.model_terms(model, [np.pi / 2])    # horizontal: torque = m g l = 9.81
        assert abs(abs(g[0]) - 9.81) < 1e-6 and abs(M[0, 0] - 1.0) < 1e-6
        a = ed.predict_accel((M, g), [0.0])
        assert abs(abs(a[0]) - 9.81) < 1e-6
    finally:
        ed.JOINTS[:] = ed.JOINTS_SAVE
