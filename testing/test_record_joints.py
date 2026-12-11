import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import record_joints as rj  # noqa: E402


def _pos(v):
    return {j: v for j in rj.ARM}


def test_rows_start_at_zero_and_skip_bad():
    s = [(100.0, _pos(0.0)), (100.01, {"shoulder_pan_joint": 1.0}),   # missing joints
         (100.01, _pos(0.1)), (100.01, _pos(0.2)),                    # repeated stamp
         (100.02, _pos(0.3))]
    rows, skipped = rj.to_rows(s)
    assert [r[0] for r in rows] == [0.0, 0.01, 0.02] and skipped == 2


def test_csv_readable_by_trajlens(tmp_path):
    rows, _ = rj.to_rows([(float(i) * 0.01, _pos(i * 0.001)) for i in range(50)])
    p = tmp_path / "j.csv"
    rj.write_csv(str(p), rows)
    import doctor_run
    assert doctor_run.main(["score", "--traj", str(p), "--before", "0.3,0,0.05", "--after", "0.0,0.3,0.05",
                            "--target", "0,0.3", "--max-z", "0.2"]) in (0, 1)
    assert p.read_text().splitlines()[0].startswith("t,shoulder_pan_joint")
