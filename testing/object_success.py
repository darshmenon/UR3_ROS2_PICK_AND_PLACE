"""Judge a pick-and-place trial from the object's true pose, whatever the pipeline reported. No ROS, no sim.

Poses are (x, y, z) of the object in the world. The place surface is assumed to be at the same height as the pick
surface, so an object resting there is back at its start height; a toppled, stacked or still-held object is not.
Orientation is not read: a cube lying on another face has the same height and passes.
"""
import math

MOVED_MIN = 0.05        # m of horizontal travel before the object counts as moved
LIFT_MIN = 0.03         # m above the start height at some time: carried, not pushed or rolled
REST_Z_TOL = 0.01       # m from the start height at the end
GROSS_MISS = 0.05       # m from the target: a reported success this far off is a false success, not an imprecise one


def still_successful(success, error_z_m):
    """Apply the resting-height rule to a saved result row (success flag and end height minus start height)."""
    return bool(success) and abs(error_z_m) < REST_Z_TOL


def judge(before, after, target_xy, tol, max_z=None, reported=False, require_lift=True):
    """Return dict(success, reason, false_success).

    require_lift=False skips the lift check (callers that did not require it to begin with).
    reason is "" on success, else one of "no object pose", "object not moved", "object never lifted",
    "object not resting at table height", "object outside the target tolerance".
    false_success: `reported` is True and the object shows the task was not done (any reason except a miss smaller
    than GROSS_MISS; an unreadable pose proves nothing, so it is not a false success either).
    """
    if before is None or after is None:
        return dict(success=False, reason="no object pose", false_success=False)
    moved = math.hypot(after[0] - before[0], after[1] - before[1]) > MOVED_MIN
    miss = math.hypot(after[0] - target_xy[0], after[1] - target_xy[1])
    if not moved:
        reason = "object not moved"
    elif require_lift and (max_z is None or not max_z - before[2] > LIFT_MIN):
        reason = "object never lifted"
    elif not abs(after[2] - before[2]) < REST_Z_TOL:
        reason = "object not resting at table height"
    elif not miss < tol:
        reason = "object outside the target tolerance"
    else:
        reason = ""
    imprecise = reason == "object outside the target tolerance" and miss < GROSS_MISS
    return dict(success=not reason, reason=reason, false_success=bool(reported and reason and not imprecise))
