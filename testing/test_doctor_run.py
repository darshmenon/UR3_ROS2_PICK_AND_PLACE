"""Offline tests for testing/doctor_run.py (no ROS, no sim)."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doctor_run as dr  # noqa: E402

START = (0.35, 0.0, 1.095)
TARGET = (0.35, -0.20)
PLACED = (0.355, -0.196, 1.095)
LIFTED = 1.23


def test_score_good_place_json(tmp_path, capsys):
    code = dr.main([
        "score",
        "--before", "0.35,0.0,1.095",
        "--after", "0.355,-0.196,1.095",
        "--target", "0.35,-0.20",
        "--max-z", "1.23",
        "--reported",
        "--tol", "0.02",
        "--json", "-",
    ])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["place"]["success"] is True
    assert report["place"]["false_success"] is False
    assert any(f["code"] == "PLACE_OK" for f in report["findings"])


def test_score_false_success(capsys):
    code = dr.main([
        "score",
        "--before", "0.35,0.0,1.095",
        "--after", "0.35,0.0,1.095",
        "--target", "0.35,-0.20",
        "--max-z", "1.095",
        "--reported",
        "--json", "-",
    ])
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert report["place"]["false_success"] is True
    assert any(f["code"] == "FALSE_SUCCESS" for f in report["findings"])


def test_score_from_trial_json(tmp_path, capsys):
    p = tmp_path / "trial.json"
    p.write_text(json.dumps(dict(
        before=START, after=PLACED, target=TARGET, max_z=LIFTED, reported=True, tol=0.02,
    )))
    assert dr.main(["score", "--trial-json", str(p), "--json", "-"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["place"]["success"] is True


def test_score_tip_after_place(capsys):
    code = dr.main([
        "score",
        "--before", "0.35,0.0,1.095",
        "--after", "0.35,-0.20,1.070",
        "--target", "0.35,-0.20",
        "--max-z", "1.23",
        "--reported",
        "--json", "-",
    ])
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["place"]["reason"] == "object not resting at table height"
    assert any(f["code"] == "FALSE_SUCCESS" for f in report["findings"])


def test_reason_codes_cover_object_success():
    for reason in (
        "object not moved",
        "object never lifted",
        "object not resting at table height",
        "object outside the target tolerance",
        "no object pose",
    ):
        assert reason in dr.REASON_CODE


def test_traj_missing_is_warn_not_error(monkeypatch, capsys):
    monkeypatch.setattr(dr, "_score_traj", lambda path: dict(
        ok=False, missing=True, findings=[], raw=""))
    code = dr.main([
        "score",
        "--before", "0.35,0.0,1.095",
        "--after", "0.355,-0.196,1.095",
        "--target", "0.35,-0.20",
        "--max-z", "1.23",
        "--traj", "/tmp/does_not_matter.csv",
        "--json", "-",
    ])
    assert code == 0  # place still ok; missing tool is WARN
    report = json.loads(capsys.readouterr().out)
    assert any(f["code"] == "TRAJLENS_MISSING" for f in report["findings"])


def test_jammed_force_fails(monkeypatch, capsys):
    monkeypatch.setattr(dr, "_score_force", lambda path: dict(
        ok=True, missing=False, verdict="JAMMED",
        findings=[dict(level="ERROR", code="FORCE_JAMMED", msg="forcetrace verdict JAMMED",
                       hint="")],
        parsed={"verdict": "JAMMED"}, raw=""))
    code = dr.main([
        "score",
        "--before", "0.35,0.0,1.095",
        "--after", "0.355,-0.196,1.095",
        "--target", "0.35,-0.20",
        "--max-z", "1.23",
        "--force", "/tmp/force.csv",
        "--json", "-",
    ])
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert any(f["code"] == "FORCE_JAMMED" for f in report["findings"])


@pytest.mark.parametrize("tool", ["armdoc"])
def test_ready_missing_tool(monkeypatch, tool):
    monkeypatch.setattr(dr, "_find_bin", lambda name: None)
    assert dr.main(["ready", "--seconds", "1"]) == 2


def test_batch_runs_graspdoc_or_skips(tmp_path, capsys):
    import doctor_run
    csv = tmp_path / "b.csv"
    csv.write_text("gripper,object,trial,executed,success,error_xy_m,error_z_m,lifted_m,err_dx_m,err_dy_m\n"
                   "g,o,1,True,True,0.01,0.0,0.1,0.01,0.0\n")
    rc = doctor_run.main(["batch", str(csv)])
    assert rc in (0, 2)   # 2 = graspdoc not installed on this machine
