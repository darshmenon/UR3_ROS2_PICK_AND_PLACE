import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import summarize_press_runs as s


def write(d, **kw):
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps(kw))


def test_finds_nested_results_and_medians(tmp_path):
    write(tmp_path / "a", peak_n=6.0, steady_mean_n=2.0, steady_std_n=0.001, passed=True)
    write(tmp_path / "b", peak_n=8.0, steady_mean_n=2.1, steady_std_n=0.003, passed=True)
    write(tmp_path / "c", peak_n=None, steady_mean_n=None, steady_std_n=None, passed=False)
    rows = [s.load(f) for f in s.find_results([tmp_path])]
    agg = s.summarize(rows)
    assert agg["runs"] == 3 and agg["passed"] == 2
    assert agg["peak_n"] == 7.0 and abs(agg["steady_mean_n"] - 2.05) < 1e-9


def test_unreadable_and_empty(tmp_path, capsys):
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "result.json").write_text("{not json")
    assert s.main([str(tmp_path)]) == 1
    assert "unreadable" in capsys.readouterr().out
    assert s.summarize([])["peak_n"] is None
