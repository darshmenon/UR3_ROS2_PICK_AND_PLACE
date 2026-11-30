"""Two cylinders picked one after the other with MTC, scored from true poses (simulation only).

NOT YET RUN IN GAZEBO. The sequencing below is tested offline with a fake backend (test_two_pick_run.py); the
Gazebo/ROS backend is written but unvalidated. Run it only through a gate that allows one simulation at a time and checks memory and disk first.

Pass rule (fixed before any run, in two_pick.py and overnight/ur3_two_pick_plan.md): after the second pick both
cylinders are within 20 mm of their own spots and within 1 cm of start height; the second pick must not disturb the
first by more than 10 mm. Same starts for every run; report passes out of N with each failing step.

Per run: reset both cylinders -> home arm -> for each object in `order`: send the target hint, set the place spot,
call /mtc_bt/run, wait, settle, read both poses. The first object is NOT removed from the scene between picks
(the planning scene keeps it as an obstacle); the scene is cleared only before the run, as in benchmark_mtc.py.

Open assumption to check on the first gated run: that changing the mtc_node `place_pose` parameter between runs
takes effect (the log line "[two_pick] place_pose set" only shows it was set, not that MTC used it). The scorer
would show it as a miss of the wrong spot.
"""
import argparse
import json
import math
import subprocess
import sys
import time

from two_pick import score_run, summarise

OBJECTS = ("red_cylinder", "yellow_cylinder")
MIN_SPOT_SEPARATION = 0.08       # m, the two place spots must be at least this far apart
DEFAULT_TARGETS = {"red_cylinder": (0.20, -0.20), "yellow_cylinder": (0.20, -0.30)}
START_JITTER = 0.0               # fixed starts: the plan says the same 10 starts for every variant


def check_targets(targets, order, starts=None):
    """Refuse a configuration the pass rule cannot judge (spots too close or not for both objects)."""
    for n in order:
        if n not in targets:
            raise ValueError(f"no place spot for {n}")
    if starts:
        for n in order:
            if math.hypot(targets[n][0] - starts[n][0], targets[n][1] - starts[n][1]) <= 0.05:
                raise ValueError(f"place spot for {n} within 5 cm of its start: the scorer needs more than 5 cm of travel")
    a, b = (targets[n] for n in order)
    if math.hypot(a[0] - b[0], a[1] - b[1]) < MIN_SPOT_SEPARATION:
        raise ValueError("place spots closer than 8 cm")


def run_once(backend, order, targets, starts, status_timeout=300.0):
    """One two-pick run. Returns the score_run dict plus raw statuses and `aborted` (set if a step could not start)."""
    backend.reset(starts)
    if not backend.home():
        return dict(passed=False, steps=[], failing=["setup: arm did not reach the start pose"], statuses=[],
                    aborted=True)
    poses = backend.poses(order)
    start_poses = dict(poses)
    snaps, max_z, statuses = [], [], []
    for name in order:
        backend.hint(start_poses[name] if not snaps else snaps[-1][name])
        backend.set_place(targets[name])
        backend.watch_start(name)
        status = backend.run_mtc(status_timeout)
        max_z.append(backend.watch_stop())
        statuses.append(status)
        time.sleep(backend.settle_s)
        snaps.append(backend.poses(order))
        if status == "run not accepted":
            return dict(passed=False, steps=[], failing=[f"step {len(snaps)}: run not accepted"], statuses=statuses,
                        aborted=True)
    res = score_run(start_poses, snaps[0], snaps[1], targets, tuple(max_z), order,
                    reported=tuple("SUCCESS" in s for s in statuses))
    res.update(statuses=statuses, aborted=False)
    return res


def run_many(backend, runs, order, targets, starts):
    check_targets(targets, order, starts)
    out = []
    for i in range(runs):
        r = run_once(backend, order, targets, starts)
        print(f"[two_pick] run {i}: passed={r['passed']} failing={r['failing']} status={r['statuses']}", flush=True)
        out.append(r)
    return out, summarise(out)


class GzMtcBackend:
    """Gazebo + MTC backend. Unvalidated: written against benchmark_mtc.py's helpers, never run."""
    settle_s = 4.0

    def __init__(self, world="default"):
        import benchmark_grippers as bench
        self.bench = bench
        self.world = world
        bench.WORLD = world
        bench.POSE_TOPIC = f"/world/{world}/pose/info"
        self._watch = None

    def _pose_of(self, name):
        self.bench.OBJECT = name
        return self.bench.object_pose()

    def poses(self, names):
        return {n: self._pose_of(n) for n in names}

    def reset(self, starts):
        for n, p in starts.items():
            self.bench.OBJECT = n
            self.bench.reset_object(p, lift=0.0)

    def home(self):
        raise NotImplementedError("wire to MotionExecutor + clear_scene exactly as benchmark_mtc.py does")

    def hint(self, pose):
        raise NotImplementedError("publish PoseStamped on /vlm/target_pose as benchmark_mtc.py does")

    def set_place(self, xy):
        r = subprocess.run(["ros2", "param", "set", "/mtc_node", "place_pose", json.dumps([xy[0], xy[1], 0.0])],
                           capture_output=True, text=True, timeout=20)
        print(f"[two_pick] place_pose set rc={r.returncode} {r.stdout.strip()}", flush=True)

    def watch_start(self, name):
        self.bench.OBJECT = name
        self._watch = self.bench.LiftWatcher()
        self._watch.__enter__()

    def watch_stop(self):
        self._watch.__exit__(None, None, None)
        return self._watch.max_z

    def run_mtc(self, timeout):
        raise NotImplementedError("call /mtc_bt/run and wait on /mtc_bt/status as benchmark_mtc.py does")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--order", nargs=2, default=list(OBJECTS))
    ap.add_argument("--world", default="default")
    ap.add_argument("--json", help="write the per-run results here")
    a = ap.parse_args()
    backend = GzMtcBackend(a.world)
    starts = backend.poses(OBJECTS)
    out, s = run_many(backend, a.runs, tuple(a.order), DEFAULT_TARGETS, starts)
    print(f"[two_pick] simulation: {s['passes']}/{s['total']} passed; failing steps: {s['reasons']}")
    if a.json:
        json.dump(dict(summary=s, runs=out), open(a.json, "w"), indent=1, default=str)
    return 0 if s["passes"] else 1


if __name__ == "__main__":
    sys.exit(main())
