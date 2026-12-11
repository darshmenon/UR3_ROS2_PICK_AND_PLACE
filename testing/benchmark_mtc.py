#!/usr/bin/env python3
"""Pick-and-place benchmark through MoveIt Task Constructor (MTC), scored like benchmark_grippers.py.

Same grippers, objects, worlds, ground-truth scoring (true object pose from Gazebo, within --tol of
pick + (0, 0.20)), so the CSV can be put next to the MotionExecutor results:

    python3 testing/benchmark_mtc.py --grippers robotiq_2f_85 --objects cube_5cm --trials 3 --domain 91 \
        --output testing/benchmark_mtc.csv
    python3 testing/compare_pipelines.py testing/benchmark_grippers_final3.csv testing/benchmark_mtc.csv

Each trial resets the object, asks the MTC retry node (ur_bt_planner mtc_retry.launch.py) for ONE
attempt (--attempts) and waits for its SUCCESS/FAILURE status. MTC does its own perception and
grasp search, so there is no pick position to pass in. One cell per process, one sim at a time.
"""
import argparse
import csv
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import benchmark_grippers as bench  # noqa: E402
from object_success import judge  # noqa: E402
from doctor_run import score_trial, _score_traj  # noqa: E402
from trial_trace import TrialTrace  # noqa: E402

# moveit_config/config/initial_positions.yaml: pan, lift, elbow, wrist_1, wrist_2, wrist_3
START_POSE = [-0.1, -1.6315, 0.0, 1.8251, 0.0, 1.2844]
FIELDS = ["pipeline", "gripper", "object", "trial", "executed", "success", "error_xy_m", "error_z_m",
          "perception_error_xy_m", "cycle_time_s", "lifted_m", "err_dx_m", "err_dy_m", "notes", "finger_joint_max_rad", "tilt_deg", "doctor_code", "traj_codes"]


def launch_mtc(gripper, domain, attempts, startup, overrides=""):
    env = dict(os.environ, ROS_DOMAIN_ID=str(domain), GZ_VERSION="harmonic")
    extra = f" mtc_param_overrides:={overrides}" if overrides else ""
    cmd = ["bash", "-c",
           f"source /opt/ros/humble/setup.bash && source {bench.REPO}/install/setup.bash && "
           f"exec ros2 launch ur_bt_planner mtc_retry.launch.py gripper:={gripper} max_attempts:={attempts}{extra}"]
    log = open(bench.REPO / "logs" / f"bench_mtc_{gripper}.log", "w")
    proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    time.sleep(startup)
    return proc


def clear_scene(node, log):
    """Remove every world and attached object from move_group's planning scene; return their names."""
    from moveit_msgs.msg import AttachedCollisionObject, CollisionObject, PlanningScene
    from moveit_msgs.srv import ApplyPlanningScene, GetPlanningScene
    get = node.create_client(GetPlanningScene, "/get_planning_scene")
    apply_ = node.create_client(ApplyPlanningScene, "/apply_planning_scene")
    if not (get.wait_for_service(timeout_sec=10.0) and apply_.wait_for_service(timeout_sec=10.0)):
        log("planning scene services not available")
        return []
    req = GetPlanningScene.Request()
    req.components.components = 4 | 8      # WORLD_OBJECT_NAMES | WORLD_OBJECT_GEOMETRY
    req.components.components |= 2 ** 5    # ROBOT_STATE_ATTACHED_OBJECTS
    fut = get.call_async(req)
    end = time.time() + 10
    while not fut.done() and time.time() < end:
        time.sleep(0.05)
    if not fut.done():
        return []
    scene = fut.result().scene
    diff = PlanningScene()
    diff.is_diff = True
    names = []
    for co in scene.world.collision_objects:
        rm = CollisionObject()
        rm.id, rm.header.frame_id, rm.operation = co.id, co.header.frame_id, CollisionObject.REMOVE
        diff.world.collision_objects.append(rm)
        names.append(f"world:{co.id}")
    for ac in scene.robot_state.attached_collision_objects:
        rm = AttachedCollisionObject()
        rm.link_name, rm.object.id, rm.object.operation = ac.link_name, ac.object.id, CollisionObject.REMOVE
        diff.robot_state.attached_collision_objects.append(rm)
        diff.robot_state.is_diff = True
        names.append(f"attached:{ac.object.id}@{ac.link_name}")
    if names:
        areq = ApplyPlanningScene.Request()
        areq.scene = diff
        fut = apply_.call_async(areq)
        end = time.time() + 10
        while not fut.done() and time.time() < end:
            time.sleep(0.05)
    return names


class DemoRecorder:
    """Log joint states (and the object's true pose, 2 Hz) during one MTC run; saved as an .npz only for successes,
    so the files are demonstrations for imitation learning (obs = q, qd, object pose; action = next q)."""

    def __init__(self, node, out_dir, save_npz=True):
        from sensor_msgs.msg import JointState
        self.save_npz = save_npz
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.q, self.obj, self.on = [], [], False
        node.create_subscription(JointState, "/joint_states", self._js, 50)

    def _js(self, m):
        if self.on:
            self.q.append((time.time(), dict(zip(m.name, m.position))))

    def start(self):
        self.q, self.obj, self.on = [], [], True
        threading.Thread(target=self._poll, daemon=True).start()

    def _poll(self):
        while self.on:
            p = bench.object_pose()
            if p:
                self.obj.append((time.time(), *p[:3]))
            time.sleep(0.5)

    def save_csv(self, path):
        """t + the arm joints (no gripper joints) for trajlens; written for every trial, success or not."""
        self.on = False
        if len(self.q) < 20:
            return None
        order = ["shoulder_pan", "shoulder_lift", "elbow", "wrist_1", "wrist_2", "wrist_3"]
        names = sorted((n for n in self.q[0][1] if "finger" not in n and "knuckle" not in n),
                       key=lambda n: next((i for i, o in enumerate(order) if o in n), 99))
        t0 = self.q[0][0]
        with open(path, "w") as f:
            f.write("t," + ",".join(names) + "\n")
            for t, d in self.q:
                f.write(f"{t - t0:.4f}," + ",".join(f"{d.get(n, float('nan')):.6f}" for n in names) + "\n")
        return path

    def save(self, name, success):
        self.on = False
        if not success or len(self.q) < 20 or not self.save_npz:
            return
        import numpy as np
        names = sorted(self.q[0][1])
        np.savez_compressed(self.out / f"{name}.npz", t=np.array([t for t, _ in self.q]), joints=np.array(names),
                            q=np.array([[d.get(n, np.nan) for n in names] for _, d in self.q]),
                            obj=np.array(self.obj))
        print(f"[mtc] saved demo {name}: {len(self.q)} joint samples", flush=True)


def wait_controllers(domain, timeout=300.0, need=("arm_controller", "gripper_controller", "joint_state_broadcaster")):
    """Block until `ros2 control list_controllers` shows every controller in `need` as active (or time runs out)."""
    env = dict(os.environ, ROS_DOMAIN_ID=str(domain))
    end = time.time() + timeout
    while time.time() < end:
        try:
            out = subprocess.run(["bash", "-c", f"source /opt/ros/humble/setup.bash && source {bench.REPO}/install/setup.bash "
                                  "&& ros2 control list_controllers"], env=env, capture_output=True, text=True,
                                 timeout=30).stdout
        except subprocess.TimeoutExpired:
            out = ""
        out = re.sub(r"\x1b\[[0-9;]*m", "", out)      # list_controllers colours its output
        active = {ln.split()[0].split("[")[0] for ln in out.splitlines() if ln.split() and ln.split()[-1] == "active"}
        if all(n in active for n in need):
            print(f"[mtc] controllers active after {timeout - (end - time.time()):.0f}s", flush=True)
            return True
        time.sleep(5.0)
    print("[mtc] WARNING: controllers not active before the timeout", flush=True)
    return False


def run_cell(args, g, name):
    os.environ["ROS_DOMAIN_ID"] = str(args.domain)
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from std_msgs.msg import String
    from std_srvs.srv import Trigger
    from ur_llm_planner.motion_executor import MotionExecutor

    obj = bench.OBJECTS[name]
    bench.OBJECT = obj["model"]
    bench.OBJECT_YAW = 0.0
    if args.respawn:
        # model SDF cut out of the world file, used to re-create the object at rest on every reset
        import re as _re
        txt = (bench.REPO / "ur_gazebo" / "worlds" / obj["world"]).read_text()
        mdl = _re.search(rf'<model name="{obj["model"]}">.*?</model>', txt, _re.S).group(0)
        sdf = bench.REPO / "testing" / "_out" / "respawn" / f"{obj['model']}_{Path(obj['world']).stem}.sdf"
        sdf.parent.mkdir(parents=True, exist_ok=True)
        sdf.write_text('<?xml version="1.0"?>\n<sdf version="1.9">' + mdl + "</sdf>")
        bench.RESPAWN_SDF = str(sdf)
    (bench.REPO / "logs").mkdir(exist_ok=True)
    rows = []
    rclpy.init()
    # Other sessions' sims push the load average past 20; the sim then runs far below real time and the first
    # gripper / MoveGroup goals time out. Wait for the machine to calm down before starting this sim.
    if args.max_load > 0:
        end = time.time() + 900.0
        while os.getloadavg()[0] > args.max_load and time.time() < end:
            print(f"[mtc] load {os.getloadavg()[0]:.1f} > {args.max_load:.1f}, waiting before the sim starts", flush=True)
            time.sleep(30.0)
    sim = bench.launch_sim(g, obj["world"], args.domain, args.settle)
    # A fixed sleep is too short when the machine is busy: wait until the controllers are really active.
    wait_controllers(args.domain, timeout=300.0)
    mtc = launch_mtc(g, args.domain, args.attempts, args.mtc_startup, args.mtc_overrides)
    node = Node("benchmark_mtc")
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    threading.Thread(target=executor.spin, daemon=True).start()
    status = {"text": ""}
    node.create_subscription(String, "/mtc_bt/status", lambda m: status.update(text=m.data), 10)
    # largest finger_joint angle seen during a trial = how far the gripper closed (graspdoc reads it to spot an empty grasp)
    fing = {"max": None}

    def _finger(m):
        if "finger_joint" in m.name:
            v = m.position[list(m.name).index("finger_joint")]
            fing["max"] = v if fing["max"] is None else max(fing["max"], v)
    from sensor_msgs.msg import JointState as _JS
    node.create_subscription(_JS, "/joint_states", _finger, 50)
    client = node.create_client(Trigger, "/mtc_bt/run")
    # In clutter MTC picks whichever detected object its heuristic likes, not the one being scored. get_planning_scene_server
    # takes the detected object nearest a fresh /vlm/target_pose, so tell it where the red cylinder is (true start pose).
    hint = {"xy": None}
    if args.hint_target is None:
        args.hint_target = name.startswith("clutter")
    if args.hint_target:
        from geometry_msgs.msg import PoseStamped
        hint_pub = node.create_publisher(PoseStamped, "/vlm/target_pose", 10)

        def _send_hint():
            if hint["xy"] is None:
                return
            m = PoseStamped()
            m.header.frame_id = "base_link"
            m.header.stamp = node.get_clock().now().to_msg()
            m.pose.position.x, m.pose.position.y, m.pose.position.z = hint["xy"][0], hint["xy"][1], 0.0
            m.pose.orientation.w = 1.0
            hint_pub.publish(m)
        node.create_timer(0.5, _send_hint)
    trace = None
    try:
        if not client.wait_for_service(timeout_sec=90.0):
            rows.append(dict(pipeline="mtc", gripper=g, object=name, trial=0, executed=False, success=False,
                             error_xy_m=float("nan"), error_z_m=float("nan"),
                             perception_error_xy_m=float("nan"), cycle_time_s=0.0,
                             lifted_m=float("nan"), err_dx_m=float("nan"), err_dy_m=float("nan"),
                             notes="mtc not ready"))
            return rows
        # MTC leaves the arm over the place spot, and it plans badly from there and from the "home" pose
        # (arm straight up, wrist camera next to the torso link). It works from the simulator's start pose,
        # so return to that before every trial, gripper open.
        mover = MotionExecutor(node)
        mover.set_gripper(g)
        # "controllers active" is not enough on a loaded machine: the first gripper goal can still time out and
        # the whole first trial is lost to a sim restart. Warm up until the gripper really answers.
        for warm in range(6):
            if mover.open_gripper():
                print(f"[mtc] gripper answered (warm-up {warm + 1})", flush=True)
                break
            print(f"[mtc] gripper not answering yet (warm-up {warm + 1}/6)", flush=True)
        recorder =bench.Recorder(node, args.record_topic, args.record_dir, args.record_period,
                                  args.record_frames, tail_s=args.record_tail) if args.record_dir else None
        demo = DemoRecorder(node, args.demo_dir or args.doctor_traj_dir, save_npz=bool(args.demo_dir)) \
            if (args.demo_dir or args.doctor_traj_dir) else None
        if args.trace_dir:
            trace = TrialTrace(args.trace_dir)
            trace.attach(node)
        # The object is spawned slightly above the table and drops on start-up: take the reference pose only once
        # z has stopped changing, otherwise it is the pre-drop height (never reached again after a reset).
        initial, last = bench.object_pose(), None
        for _ in range(30):
            time.sleep(1.0)
            initial = bench.object_pose()
            if initial and last and max(abs(a - b) for a, b in zip(initial[:3], last[:3])) < 0.0005:
                break
            last = initial
        print(f"[mtc] resting reference pose: {initial}", flush=True)
        if args.hint_target and initial:
            hint["xy"] = (initial[0], initial[1])
            print(f"[mtc] target hint -> /vlm/target_pose at {hint['xy']}", flush=True)
        for t in range(args.trial_start, args.trial_start + args.trials):
            if args.restart_mtc and t > args.trial_start:        # diagnostic: does state leak from one MTC run into the next?
                for sig in (signal.SIGINT, signal.SIGKILL):
                    try:
                        os.killpg(os.getpgid(mtc.pid), sig)
                        mtc.wait(timeout=20)
                        break
                    except (subprocess.TimeoutExpired, ProcessLookupError):
                        continue
                mtc = launch_mtc(g, args.domain, args.attempts, args.mtc_startup, args.mtc_overrides)
                client.wait_for_service(timeout_sec=60.0)
            if trace is not None:                # from here, so the move back to the start pose is traced too
                trace.start(f"mtc_{g}_{name}_t{t}")
            # Clear the old scene FIRST: leftover collision objects can block the move back, and an arm still
            # hovering over the place spot shows up in the point cloud as extra "objects".
            left = clear_scene(node, lambda m: print(f"[mtc] {m}", flush=True))
            print(f"[mtc] trial {t}: planning scene held before clearing: {left}", flush=True)
            mover.open_gripper()
            homed = False
            for _ in range(3):
                # the perception node re-adds support_surface/objects between tries; an arm resting on the
                # table then starts in collision (INVALID_MOTION_PLAN), so clear again before every attempt
                clear_scene(node, lambda m: print(f"[mtc] {m}", flush=True))
                homed = mover._move_to_joint_values("arm", START_POSE)
                if homed:
                    break
                time.sleep(1.0)
            print(f"[mtc] trial {t}: arm back at start pose: {homed}", flush=True)
            if not homed:
                # the arm/MoveGroup stopped answering: every later trial would just fail. End this process so the
                # parent can start a fresh sim and carry on from this trial.
                print(f"[mtc] trial {t}: arm hung, ending this sim (parent restarts it)", flush=True)
                break
            # A reset cylinder can wobble, tip and roll before the arm moves: wait until it is still and
            # upright (z back at its standing height) and re-reset if not, rather than plan on a lying object.
            before = None
            for _ in range(8):
                # no drop height: a cylinder released 5 mm above the table lands, rocks and tips over
                bench.reset_object(initial, lift=0.0)
                time.sleep(2.0)
                # set_pose does not clear velocity, and a cylinder can sit upright for a second or two and then
                # tip and roll off. Only call it settled once z AND xy stay at the start pose for 4 s straight.
                good = 0
                for _ in range(8):
                    before = bench.object_pose()
                    still = bool(before and initial and abs(before[2] - initial[2]) < 0.004
                                 and math.hypot(before[0] - initial[0], before[1] - initial[1]) < 0.005)
                    good = good + 1 if still else 0
                    if good >= 8 or (before and initial and before[2] < initial[2] - 0.01):
                        break
                    time.sleep(0.5)
                if good >= 8:
                    break
                print(f"[mtc] trial {t}: object not settled upright (z={before and before[2]}), re-resetting",
                      flush=True)
            if good < 8:
                # a toppled/rolling start is a harness problem, not an MTC failure: do not score it
                print(f"[mtc] {g}/{name} trial {t}: SKIPPED, object would not settle (pose {before})", flush=True)
                rows.append(dict(pipeline="mtc", gripper=g, object=name, trial=t, executed=False, success=False,
                                 error_xy_m=float("nan"), error_z_m=float("nan"),
                                 perception_error_xy_m=float("nan"), cycle_time_s=0.0, lifted_m=float("nan"),
                                 err_dx_m=float("nan"), err_dy_m=float("nan"), notes="skipped: start not settled"))
                continue
            status["text"] = ""
            if recorder is not None:
                recorder.start()
            if demo is not None:
                demo.start()
            t0 = time.time()
            fing["max"] = None
            with bench.LiftWatcher() as watcher:
                resp = None
                busy_until = time.time() + 300      # the previous trial's retry loop can still be running
                while True:
                    fut = client.call_async(Trigger.Request())
                    end = time.time() + 20
                    while not fut.done() and time.time() < end:
                        time.sleep(0.1)
                    resp = fut.result() if fut.done() else None
                    if resp is not None and not resp.success and "Already running" in resp.message \
                            and time.time() < busy_until:
                        time.sleep(5.0)
                        continue
                    break
                t0 = time.time()                    # the cycle time starts when MTC really starts
                notes = ""
                if resp is None or not resp.success:
                    notes = f"run not accepted: {getattr(resp, 'message', 'no reply')}"
                else:
                    end = time.time() + args.trial_timeout
                    while time.time() < end and not any(k in status["text"] for k in ("SUCCESS", "FAILURE", "stopped")):
                        time.sleep(1.0)
                    if not any(k in status["text"] for k in ("SUCCESS", "FAILURE", "stopped")):
                        notes = "timeout"
            cycle = time.time() - t0
            time.sleep(args.score_settle)   # let the object settle (a cylinder can tip well after the release)
            after = bench.object_pose()
            tilt = bench.object_tilt_deg()
            ex_xy = ex_z = err_dx = err_dy = tx = ty = float("nan")
            if before is not None and after is not None:
                place_xy = overlay_place_xy(args.mtc_overrides)
                tx = before[0] + (place_xy[0] - bench.PICK_XY[0])
                ty = before[1] + (place_xy[1] - bench.PICK_XY[1])
                err_dx, err_dy = after[0] - tx, after[1] - ty
                ex_xy = math.hypot(err_dx, err_dy)
                ex_z = after[2] - before[2]
            # success comes from the object's true pose, whatever MTC reported
            verdict = judge(before, after, (tx, ty), args.tol, max_z=watcher.max_z, reported="SUCCESS" in status["text"])
            success = verdict["success"]
            doctor_code = score_trial(before, after, (tx, ty), args.tol, max_z=watcher.max_z,
                                      reported="SUCCESS" in status["text"])["code"]
            if before is None or after is None:
                notes = (notes + "; " if notes else "") + "no gz pose"
            else:
                # a fail by a few mm vs. a toppled/rolled object: z back at standing height means still upright
                upright = abs(ex_z) < 0.01
                moved = math.hypot(after[0] - before[0], after[1] - before[1]) > 0.05
                notes = (notes + "; " if notes else "") + \
                    f"final xy={ex_xy * 1000:.0f}mm {'upright' if upright else 'TOPPLED'}" \
                    + (" near(<30mm)" if moved and ex_xy < 0.03 else "")
                if verdict["reason"]:
                    notes = (notes + "; " if notes else "") + verdict["reason"]
            lifted = (watcher.max_z - before[2]) if (before is not None and watcher.max_z is not None) \
                else float("nan")
            if verdict["false_success"]:
                notes = (notes + "; " if notes else "") + f"FALSE SUCCESS: MTC reported success, {verdict['reason']}"
            rows.append(dict(pipeline="mtc", gripper=g, object=name, trial=t,
                             executed="SUCCESS" in status["text"], success=success, error_xy_m=ex_xy,
                             error_z_m=ex_z, perception_error_xy_m=float("nan"), cycle_time_s=cycle,
                             lifted_m=lifted, err_dx_m=err_dx, err_dy_m=err_dy, notes=(notes + " | " if notes else "") + status["text"],
                             finger_joint_max_rad=fing["max"], tilt_deg=tilt, doctor_code=doctor_code))
            if recorder is not None:
                recorder.save(f"mtc_{g}_{name}_t{t}", success)
            traj_codes = ""
            if demo is not None:
                demo.save(f"mtc_{g}_{name}_t{t}_{int(time.time())}", success)
            if args.doctor_traj_dir:
                csv_path = demo.save_csv(Path(args.doctor_traj_dir) / f"mtc_{g}_{name}_t{t}.csv")
                if csv_path:
                    tr = _score_traj(Path(csv_path))
                    traj_codes = "missing" if tr.get("missing") else \
                        ",".join(sorted({f["code"] for f in tr["findings"] if str(f.get("level")).upper() in ("WARN", "ERROR")}))
                    rows[-1]["traj_codes"] = traj_codes
            if trace is not None:
                trace.save(success=success, notes=rows[-1]["notes"], cycle_time_s=cycle)
            print(f"[mtc] {g}/{name} trial {t}: success={success} xy={ex_xy * 1000:.0f}mm "
                  f"status={status['text']!r} {cycle:.0f}s", flush=True)
            bench.reset_object(initial, lift=0.0)
    finally:
        if trace is not None:
            trace.save(note="run ended during this trial")
        for p in (mtc,):
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGINT)
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(p.pid), signal.SIGKILL)   # only our own launch's process group
            except ProcessLookupError:
                pass
        bench.stop_sim(sim)
        executor.shutdown()
        node.destroy_node()
        rclpy.shutdown()
    return rows


def overlay_place_xy(path):
    """Place target for scoring: the overlay's place_pose xy if it sets one, else the world's drop zone."""
    if path:
        try:
            import yaml
            with open(path) as f:
                pose = (yaml.safe_load(f) or {}).get("mtc_node", {}).get("ros__parameters", {}).get("place_pose")
            if pose and len(pose) >= 2:
                return (float(pose[0]), float(pose[1]))
        except Exception as exc:  # noqa: BLE001 - fall back to the default target, say so
            print(f"[mtc] could not read place_pose from {path}: {exc}; scoring against the default target")
    return bench.PLACE_XY


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--grippers", nargs="+", default=bench.DEFAULT_GRIPPERS)
    ap.add_argument("--objects", nargs="+", default=[o for o in bench.OBJECTS if o != "ball_6cm"], choices=list(bench.OBJECTS))
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--attempts", type=int, default=1, help="MTC attempts per trial (1 = no retries)")
    ap.add_argument("--tol", type=float, default=0.02)
    ap.add_argument("--domain", type=int, default=91)
    ap.add_argument("--score-settle", type=float, default=12.0,
                    help="seconds between the final MTC status and reading the object pose for scoring "
                         "(12 s so a post-release tip is scored as a topple, not a pass)")
    ap.add_argument("--settle", type=float, default=45.0, help="seconds after the sim launch")
    ap.add_argument("--max-load", type=float, default=8.0,
                    help="wait (up to 15 min) for the 1-minute load average to drop below this before each sim start; 0 disables")
    ap.add_argument("--mtc-startup", type=float, default=40.0, help="seconds after the MTC launch")
    ap.add_argument("--record-dir", default=None, help="save a labelled frame strip per trial here")
    ap.add_argument("--record-topic", default="/camera_head/color/image_raw")
    ap.add_argument("--record-period", type=float, default=0.5)
    ap.add_argument("--record-frames", type=int, default=24)
    ap.add_argument("--no-respawn", dest="respawn", action="store_false",
                    help="reset the object with set_pose (keeps its velocity) instead of re-creating it at rest")
    ap.add_argument("--hint-target", dest="hint_target", action="store_true", default=None,
                    help="publish the object's true xy on /vlm/target_pose so MTC picks it (default: on for clutter_* objects)")
    ap.add_argument("--no-hint-target", dest="hint_target", action="store_false")
    ap.add_argument("--record-tail", type=float, default=0.0, help="also save a strip of the last N seconds of each trial")
    ap.add_argument("--doctor-traj-dir", default=None,
                    help="write each trial's arm joint CSV here and score it with trajlens (traj_codes column)")
    ap.add_argument("--demo-dir", default=None, help="save joint-state demos of successful trials here (.npz)")
    ap.add_argument("--trace-dir", default=None,
                    help="save joint states, clock, controller reference and planned trajectory of every trial (.npz)")
    ap.add_argument("--restart-mtc", action="store_true", help="relaunch the MTC nodes before every trial after the first")
    ap.add_argument("--chunk", type=int, default=4,
                    help="trials per sim: a fresh sim every N trials (and after a hang), the sim degrades after ~5")
    ap.add_argument("--trial-start", type=int, default=1, help=argparse.SUPPRESS)
    ap.add_argument("--trial-timeout", type=float, default=420.0)
    ap.add_argument("--mtc-overrides", default="",
                    help="YAML applied after the gripper params file (later keys win)")
    ap.add_argument("--output", default=None)
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    out = Path(args.output or bench.REPO / "testing" / f"benchmark_mtc_{datetime.now():%Y%m%d_%H%M%S}.csv")
    if args.child:
        rows = run_cell(args, args.grippers[0], args.objects[0])
        with open(out, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        return 0

    all_rows = []
    for g in args.grippers:
        for name in args.objects:
            done, stalled = 0, 0
            while done < args.trials and stalled < 2:
                n = min(args.chunk, args.trials - done)
                tmp = out.with_suffix(f".{g}.{name}.tmp.csv")
                subprocess.run([sys.executable, str(Path(__file__).resolve()), "--child", "--grippers", g,
                                "--objects", name, "--trials", str(n), "--trial-start", str(done + 1),
                                "--attempts", str(args.attempts), "--score-settle", str(args.score_settle),
                                *(["--mtc-overrides", args.mtc_overrides] if args.mtc_overrides else []),
                                "--tol", str(args.tol), "--domain", str(args.domain), "--settle", str(args.settle),
                                "--mtc-startup", str(args.mtc_startup), "--trial-timeout", str(args.trial_timeout),
                                *(["--restart-mtc"] if args.restart_mtc else []),
                                *([] if args.respawn else ["--no-respawn"]),
                                *({None: [], True: ["--hint-target"], False: ["--no-hint-target"]}[args.hint_target]),
                                *(["--record-dir", args.record_dir, "--record-topic", args.record_topic,
                                   "--record-period", str(args.record_period), "--record-frames", str(args.record_frames),
                                   "--record-tail", str(args.record_tail)]
                                  if args.record_dir else []),
                                *(["--demo-dir", args.demo_dir] if args.demo_dir else []),
                                *(["--doctor-traj-dir", args.doctor_traj_dir] if args.doctor_traj_dir else []),
                                *(["--trace-dir", args.trace_dir] if args.trace_dir else []),
                                "--output", str(tmp)], check=False)
                got = []
                if tmp.exists():
                    got = bench.load_rows_from(list(csv.DictReader(open(tmp))))
                    tmp.unlink()
                trials = [int(r["trial"]) for r in got if r["trial"]]
                all_rows += got
                new_done = max(trials) if trials else done
                stalled = stalled + 1 if new_done <= done else 0     # a sim that cannot run even one trial: give up
                done = new_done
    if not all_rows:
        print("no results")
        return 1
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(all_rows)
    scored = [r for r in all_rows if r["trial"]]
    bench.summarise(scored, args.grippers, args.objects, tol_m=args.tol)
    codes = {}
    for r in scored:
        c = r.get("doctor_code") or "-"
        codes[c] = codes.get(c, 0) + 1
    print("doctor codes:", ", ".join(f"{k}={v}" for k, v in sorted(codes.items())))
    n_fs = sum(1 for r in all_rows if "FALSE SUCCESS" in str(r.get("notes", "")))
    if n_fs:
        print(f"\nFALSE SUCCESS trials (MTC reported success, the object pose disagrees): {n_fs} of {len(all_rows)}")
    print(f"\nWrote {out}  (score-settle={args.score_settle:.0f}s, tol={args.tol * 1000:.0f}mm)")
    if not bench.trials_ran(all_rows):
        print("NO TRIALS RAN: MTC or the sim never came up for any cell (see the notes column); exiting 1")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
