import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from benchmark_grippers import trials_ran  # noqa: E402


def test_only_not_ready_rows_means_zero_trials():
    assert trials_ran([dict(trial=0, notes="mtc not ready"), dict(trial=0, notes="sim not ready")]) == 0


def test_skipped_start_is_not_a_trial():
    assert trials_ran([dict(trial=1, notes="skipped: start not settled")]) == 0


def test_failed_and_successful_trials_count():
    rows = [dict(trial=1, notes=""), dict(trial=2, notes="FALSE SUCCESS"), dict(trial="3", notes=None)]
    assert trials_ran(rows) == 3


def test_blank_or_bad_trial_number_is_not_a_trial():
    assert trials_ran([dict(trial="", notes=""), dict(trial="x", notes=""), {}]) == 0
