"""The C++ dual-arm controller must follow the Python one step for step.

Build the runner first (g++ with Pinocchio, see ur_dual_coordination/cpp) and point UR_DUAL_CLI at it:

    UR_DUAL_CLI=/path/to/dual_core_cli PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /usr/bin/python3 -m pytest testing/test_dual_cpp_equivalence.py
"""
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pinocchio as pin
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "ur_dual_coordination"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_dual_coordination import dual_on_table, facing_poses  # noqa: E402,F401
from ur_dual_coordination.controller import ControllerConfig, DualArmController, reach_poses  # noqa: E402

CLI = os.environ.get("UR_DUAL_CLI", "")
pytestmark = pytest.mark.skipif(not (CLI and Path(CLI).exists()), reason="set UR_DUAL_CLI to the built dual_core_cli")


def meeting(dual, half_gap=0.12):
    q0 = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})
    left, right = facing_poses(z=0.25 + 1.135, half_gap=half_gap)
    q, el, er = reach_poses(dual, q0, left, right)
    assert el < 1e-3 and er < 1e-3
    return q


def run_cpp(tmp_path, xml, dual, q, cfg, script):
    urdf = tmp_path / "dual.urdf"
    urdf.write_text(xml)
    lines = [f"URDF {urdf}", f"CFG max_joint_speed {cfg.max_joint_speed!r}", f"CFG damping {cfg.damping!r}"]
    lines += [f"QN {n} {q[c]!r}" for n, c in dual.col.items()] + ["GRASP"] + script
    sc = tmp_path / "scenario.txt"
    sc.write_text("\n".join(lines) + "\n")
    out = subprocess.run([CLI, str(sc)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    rows = []
    for ln in out.stdout.splitlines():
        head, _, sat = ln.partition("|")
        v = [float(x) for x in head.split()[1:]]
        rows.append((np.array(v[:dual.nv]), v[dual.nv:], sat.split()))
    return rows


@pytest.mark.parametrize("receiver", [None, "right", "left"])
def test_cpp_controller_matches_python(dual_on_table, tmp_path, receiver):
    dual = dual_on_table
    xml = subprocess.run(["xacro", str(REPO / "moveit_config/config/dual_ur.urdf.xacro"), "gripper:=robotiq_2f_85",
                          "table_height:=1.135"], capture_output=True, text=True, check=True).stdout
    q = meeting(dual)
    cfg = ControllerConfig(max_joint_speed=5.0, damping=0.002)
    ctl = DualArmController(dual, cfg)
    ctl.set_grasp(q)
    start = ctl.object_pose(q)
    goal = start.translation + np.array([0.04, 0.03, 0.04])
    script, expected, qq = [], [], q.copy()
    if receiver:
        ctl.begin_transfer(receiver)
        script.append(f"TRANSFER {receiver}")
    n = 150
    for i in range(n):
        s = (i + 1) / n
        t = 10 * s ** 3 - 15 * s ** 4 + 6 * s ** 5
        if receiver:
            ctl.set_separation(0.10 * t)
            script.append(f"SEP {0.10 * t!r}")
        pos = start.translation + t * (goal - start.translation)
        quat = pin.Quaternion(start.rotation)
        script.append("STEP " + " ".join(repr(float(x)) for x in (*pos, quat.w, quat.x, quat.y, quat.z)) + " 0.01")
        st = ctl.step(qq, pin.SE3(start.rotation, pos), dt=0.01)
        qq = st.q
        expected.append((st.q, [st.obj_error, st.rel_error, st.min_distance], st.saturated))
    got = run_cpp(tmp_path, xml, dual, q, cfg, script)
    assert len(got) == len(expected)
    for i, ((qe, ee, se), (qg, eg, sg)) in enumerate(zip(expected, got)):
        assert np.max(np.abs(qe - qg)) < 1e-6, f"step {i}: joints differ by {np.max(np.abs(qe - qg)):.2e}"
        assert np.allclose(ee, eg, atol=1e-6), f"step {i}: errors {ee} vs {eg}"
        assert list(se) == list(sg), f"step {i}: saturated {se} vs {sg}"
