import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_results import audit_rows  # noqa: E402


def row(trial, success="True", executed="True", dz="0.0", lifted="0.1"):
    return dict(gripper="g", object="o", trial=str(trial), success=success, executed=executed,
                error_z_m=dz, lifted_m=lifted)


def test_clean_success_is_confirmed():
    groups, problems = audit_rows([row(1)])
    assert groups[("g", "o")]["confirmed"] == 1 and not problems


def test_failure_rows_are_never_problems():
    _, problems = audit_rows([row(1, success="False", dz="0.2", lifted="0.0")])
    assert not problems


def test_resting_height_never_lifted_and_no_execution_are_caught():
    rows = [row(1, dz="-0.025"), row(2, lifted="0.0"), row(3, executed="False"), row(4, dz="nan")]
    groups, problems = audit_rows(rows)
    g = groups[("g", "o")]
    assert g["stored"] == 4 and g["contradicted"] == 4 and g["confirmed"] == 0
    assert len(problems) == 4


def test_file_without_lifted_column_skips_the_lift_rule():
    r = row(1)
    del r["lifted_m"]
    groups, problems = audit_rows([r])
    assert groups[("g", "o")]["confirmed"] == 1 and not problems


def test_duplicate_trial_numbers_are_reported():
    _, problems = audit_rows([row(1), row(1)])
    assert any("appears 2 times" in p for p in problems)
