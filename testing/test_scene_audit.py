import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ur_perception"))
from ur_perception.scene_audit import audit, bounding_radius, compose, seg_point_distance  # noqa: E402

ARM = [(0, 0, 0), (0, 0, 0.15), (0.2, 0, 0.3), (0.4, 0, 0.3)]


def box(i, c, s=(0.04, 0.04, 0.04), **k):
    return dict(id=i, centre=c, shape="box", dims=s, **k)


def test_segment_distance():
    assert abs(seg_point_distance((0, 0, 0), (1, 0, 0), (0.5, 0.3, 0)) - 0.3) < 1e-9
    assert abs(seg_point_distance((0, 0, 0), (1, 0, 0), (2, 0, 0)) - 1.0) < 1e-9


def test_bounding_radius():
    assert abs(bounding_radius("sphere", [0.03]) - 0.03) < 1e-12
    assert abs(bounding_radius("box", [0.2, 0, 0]) - 0.1) < 1e-12


def test_phantom_on_arm_flagged():
    w = [box("box_0", (0.2, 0.0, 0.3)), box("real", (0.35, 0.3, 0.05))]
    codes = [(c, i) for c, i, _ in audit(w, [], ARM)]
    assert ("overlaps_robot", "box_0") in codes and all(i != "real" for _, i in codes)


def test_duplicate_and_below_table():
    w = [box("obj", (0.35, 0.3, 0.05)), box("sunk", (0.5, 0.3, 0.0))]
    codes = {(c, i) for c, i, _ in audit(w, ["obj"], ARM, table_z=0.05)}
    assert codes == {("duplicate", "obj"), ("below_table", "sunk")}


def test_support_box_not_below_table():
    w = [box("table", (0.5, 0.3, 0.0), is_support=True)]
    assert audit(w, [], ARM, table_z=0.05) == []


def test_compose_rotates_child():
    s = 0.5 ** 0.5
    pos, quat = compose(((1, 0, 0), (0, 0, s, s)), ((0.2, 0, 0), (0, 0, 0, 0)))
    assert all(abs(a - b) < 1e-9 for a, b in zip(pos, (1, 0.2, 0)))
    assert all(abs(a - b) < 1e-9 for a, b in zip(quat, (0, 0, s, s)))
