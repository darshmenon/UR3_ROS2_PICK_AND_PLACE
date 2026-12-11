import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_report as mr  # noqa: E402


def test_wilson_known_values():
    lo, hi = mr.wilson(12, 20)
    assert abs(lo - 0.387) < 0.005 and abs(hi - 0.781) < 0.005


def test_wilson_edges():
    assert mr.wilson(0, 0) == (0.0, 1.0)
    lo, hi = mr.wilson(10, 10)
    assert hi == 1.0 and 0.69 < lo < 0.73
    assert mr.wilson(0, 10)[0] == 0.0


def test_ci_string():
    assert mr.ci(12, 20) == "39-78%"
