"""Score two cylinders picked one after the other, from true poses. No ROS, no sim.

Pass rule (fixed before any run, see overnight/ur3_two_pick_plan.md): after the second pick both objects are
within PLACE_TOL (20 mm) of their own spots and within REST_Z_TOL (1 cm) of start height. Per step we also record
picked / lifted / placed for the moved object and whether the other object was disturbed by more than
DISTURB_TOL (10 mm). Orientation is not read.

Poses are (x, y, z). `starts` and `after_first`/`after_second` map object name -> pose.
"""
import math

from object_success import judge

PLACE_TOL = 0.02
DISTURB_TOL = 0.01


def _ok(p):
    return p is not None and all(math.isfinite(v) for v in p)


def _xy(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def score_step(moved, other, before, after, target_xy, max_z, reported=False, ref=None):
    """One pick: `moved` is the object name that was picked, `other` the one that was not.
    `ref` (name -> pose) is the baseline for the moved object's start and rest height; default `before`, but
    score_run passes the run's true starts so a bump during pick 1 cannot move the baseline."""
    base = (ref or before)[moved]
    poses = [base, after[moved], before[other], after[other]]
    bad = [p for p in poses if not _ok(p)]
    pa, pb = (base if _ok(base) else None), (after[moved] if _ok(after[moved]) else None)
    j = judge(pa, pb, target_xy, PLACE_TOL, max_z=max_z, reported=reported)
    disturbed = _ok(before[other]) and _ok(after[other]) and _xy(before[other], after[other]) > DISTURB_TOL
    return dict(object=moved, success=j["success"], reason=j["reason"], false_success=j["false_success"],
                other_disturbed=bool(disturbed))


def score_run(starts, after_first, after_second, targets, max_z, order, reported=(False, False)):
    """Score a whole run. `order` = (first, second) object names, `targets` name -> (x, y),
    `max_z` = (first_max_z, second_max_z) peak heights seen during each pick.
    Returns dict(passed, steps, failing) where `failing` lists "step N: reason" strings."""
    a, b = order
    s1 = score_step(a, b, starts, after_first, targets[a], max_z[0], reported[0])
    s2 = score_step(b, a, after_first, after_second, targets[b], max_z[1], reported[1], ref=starts)
    # the first object must still be at its own spot after the second pick (a bump or a knock-over fails it)
    first_end = after_second[a]
    first_kept = (_ok(first_end) and _ok(starts[a]) and _xy(first_end, targets[a]) < PLACE_TOL
                  and abs(first_end[2] - starts[a][2]) < 0.01)
    # Pass rule: both objects at their own spots and at rest height. Disturbance is recorded per step, not a
    # separate failure. Only the first failing step is reported: later steps are cascades of it.
    failing = []
    if not s1["success"]:
        failing.append(f"step 1: {s1['reason']}")
    elif not first_kept and not s2["success"]:
        failing.append(f"step 2: {s2['reason']}")
    elif not first_kept:
        failing.append("step 2: first object no longer at its spot")
    elif not s2["success"]:
        failing.append(f"step 2: {s2['reason']}")
    return dict(passed=not failing, steps=[s1, s2], failing=failing)


def summarise(runs):
    """Passes out of N and a count of each failing reason."""
    reasons = {}
    for r in runs:
        for f in r["failing"]:
            reasons[f] = reasons.get(f, 0) + 1
    return dict(passes=sum(r["passed"] for r in runs), total=len(runs), reasons=reasons)
