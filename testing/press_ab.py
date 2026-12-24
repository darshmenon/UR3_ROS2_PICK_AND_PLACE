#!/usr/bin/env python3
"""Press test in headless Gazebo: position-only against admittance, interleaved trials in one sim.

The peg tool starts above the flat top of the +x wall of the peg-in-hole fixture and presses straight down, commanded
through arm_controller (position interface, no controller switch). Force is the axial reading of the peg joint sensor.
Logic and metrics: ur_force_control/ur_force_control/press_core.py.

    python3 testing/press_ab.py --dry-run          # print the plan and the resource gate, start nothing
    python3 testing/press_ab.py --trials 10        # 10 per mode, rigid fixture
    python3 testing/press_ab.py --pad-stiffness 20000 --diagnostic    # one position trial: check the contact stiffness
    python3 testing/press_ab.py --pad-stiffness 20000 --trials 10

--pad-stiffness replaces the pressed wall with a thin plate on a vertical slide held by a spring-damper (Gazebo's
JointPositionController in force mode, run every physics step). The physics engine used here (bullet-featherstone)
ignored contact kp and did not apply a joint to the world other than a fixed one, hence the fixed base link.

Writes testing/_out/press_ab/<time>/: one CSV per trial (commands), one force CSV and one joints CSV (trajlens format) per trial, trials.csv, summary.json.
"""
import argparse
import csv
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "ur_force_control"))
from ur_force_control.press_core import (MODES, PressConfig, PressTrial, contact_stiffness, ik_step, metrics, static_stiffness,  # noqa
                                          pinocchio_fk, summarize)

JOINTS = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]
# tool down above the hole centre (same as scripts/record_peg_in_hole.py); IK moves it sideways onto the wall
SEED_Q = [0.0966, -1.4885, 1.9917, -2.0739, -1.5708, -1.4742]
PRESS_XY = (0.3005, 0.14)       # centre of the top face of wall_px: hole centre x 0.28 + 0.0205, 20 x 61 mm face
TOOL_DOWN = np.diag([1.0, -1.0, -1.0])
RATE = 100.0
WORLD = REPO / "ur_gazebo" / "worlds" / "peg_in_hole.world"
PAD_MASS = 0.2                  # kg, the sliding plate
PAD_THICKNESS = 0.005
PAD_WIDTH_X = 0.019             # 0.5 mm narrower per side than the wall it replaces, so it cannot rub the neighbours
STIFFNESS_TOL = 0.10            # the diagnostic trial must measure the intended stiffness within this fraction


def inertial(m, x, y, z):
    return (f"<inertial><mass>{m}</mass><inertia><ixx>{m * (y * y + z * z) / 12}</ixx><iyy>{m * (x * x + z * z) / 12}</iyy>"
            f"<izz>{m * (x * x + y * y) / 12}</izz><ixy>0</ixy><ixz>0</ixz><iyz>0</iyz></inertia></inertial>")


def compliant_world(text, stiffness, surface_z):
    """The peg world with the +x wall replaced by a sprung plate whose unloaded top face is at `surface_z`."""
    for tag in ("collision", "visual"):
        name = "wall_px_c" if tag == "collision" else "wall_px_v"
        text, n = re.subn(rf'\s*<{tag} name="{name}">.*?</{tag}>', "", text, flags=re.S)
        if n != 1:
            raise ValueError(f"expected one {name} in the world, found {n}")
    damping = 2.0 * math.sqrt(stiffness * PAD_MASS)            # critical for the plate alone
    sag = PAD_MASS * 9.81 / stiffness                          # target above zero so the plate rests at zero
    size = f"{PAD_WIDTH_X} 0.061 {PAD_THICKNESS}"
    pad = f"""    <model name="press_pad">
      <pose>{PRESS_XY[0]} {PRESS_XY[1]} {surface_z - PAD_THICKNESS / 2} 0 0 0</pose>
      <link name="base"><pose>0 0 -0.02 0 0 0</pose>{inertial(1.0, 0.01, 0.01, 0.01)}</link>
      <joint name="weld" type="fixed"><parent>world</parent><child>base</child></joint>
      <link name="plate">{inertial(PAD_MASS, PAD_WIDTH_X, 0.061, PAD_THICKNESS)}
        <collision name="c"><geometry><box><size>{size}</size></box></geometry>
          <surface><friction><ode><mu>0.5</mu><mu2>0.5</mu2></ode></friction></surface></collision>
        <visual name="v"><geometry><box><size>{size}</size></box></geometry>
          <material><ambient>0.8 0.5 0.2 1</ambient><diffuse>0.8 0.5 0.2 1</diffuse></material></visual></link>
      <joint name="slide" type="prismatic"><parent>base</parent><child>plate</child>
        <axis><xyz>0 0 1</xyz><limit><lower>-0.01</lower><upper>0.01</upper></limit></axis></joint>
      <plugin filename="gz-sim-joint-position-controller-system" name="gz::sim::systems::JointPositionController">
        <joint_name>slide</joint_name><p_gain>{stiffness}</p_gain><i_gain>0</i_gain><d_gain>{damping}</d_gain>
        <cmd_max>1000</cmd_max><cmd_min>-1000</cmd_min><initial_position>{sag}</initial_position></plugin>
    </model>
"""
    if text.count("  </world>") != 1:
        raise ValueError("cannot find the end of the world element")
    return text.replace("  </world>", pad + "  </world>")


def gate():
    """Reasons not to start a sim now (empty list: go)."""
    mem = dict(line.split(":", 1) for line in open("/proc/meminfo"))
    mb = {k: int(v.split()[0]) / 1024 for k, v in mem.items()}
    why = []
    if mb["MemAvailable"] < 3000:
        why.append(f"MemAvailable {mb['MemAvailable']:.0f} MB < 3000")
    if mb["SwapFree"] < 1500:
        why.append(f"swap free {mb['SwapFree']:.0f} MB < 1500")
    if os.getloadavg()[0] > 8:
        why.append(f"load {os.getloadavg()[0]:.1f} > 8")
    if shutil.disk_usage(REPO).free / 1e9 < 6:
        why.append("free disk < 6 GB")
    if subprocess.run(["pgrep", "-f", r"gz sim|ruby .*gz|gzserver|ign gazebo"], capture_output=True).returncode == 0:
        why.append("another Gazebo is running")
    return why


def hover_pose(fk, cfg):
    """Joint angles with the tool down, `cfg.hover` above the press point."""
    q = np.array(SEED_Q)
    start, _, _ = fk(q)
    if np.linalg.norm(start - [0.28, 0.14, cfg.surface_z + 0.03]) > 0.01:
        raise RuntimeError(f"seed pose is at {start}, not above the fixture: wrong URDF or table height")
    goal = np.array([*PRESS_XY, cfg.surface_z + cfg.hover])
    for a in np.linspace(0.0, 1.0, 200)[1:]:
        q = ik_step(fk, q, start + a * (goal - start), TOOL_DOWN, iters=10, max_step=0.2)
        if q is None:
            raise RuntimeError("no IK solution for the hover pose")
    return q


class Rig:
    """ROS side: force samples, joint states, joint commands on sim time."""

    def __init__(self):
        import rclpy
        from geometry_msgs.msg import WrenchStamped
        from rclpy.parameter import Parameter
        from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
        from sensor_msgs.msg import JointState
        from std_msgs.msg import String
        from trajectory_msgs.msg import JointTrajectory

        self.rclpy = rclpy
        self.node = rclpy.create_node("press_ab", parameter_overrides=[Parameter("use_sim_time", value=True)])
        self.ft, self.q, self.urdf = [], None, None
        self.node.create_subscription(WrenchStamped, "/peg_ft", self.on_ft, 500)
        self.node.create_subscription(JointState, "/joint_states", self.on_js, qos_profile_sensor_data)
        self.node.create_subscription(String, "/robot_description", lambda m: setattr(self, "urdf", m.data),
                                      QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.pub = self.node.create_publisher(JointTrajectory, "/arm_controller/joint_trajectory", 10)

    def on_ft(self, m):
        self.ft.append((m.header.stamp.sec + m.header.stamp.nanosec * 1e-9, m.wrench.force.z))

    def on_js(self, m):
        pos = dict(zip(m.name, m.position))
        if all(j in pos for j in JOINTS):
            self.q = np.array([pos[j] for j in JOINTS])

    def now(self):
        return self.node.get_clock().now().nanoseconds * 1e-9

    def spin_until(self, done, wall_timeout):
        end = time.time() + wall_timeout
        while not done():
            if time.time() > end:
                raise RuntimeError("timed out waiting for the sim")
            self.rclpy.spin_once(self.node, timeout_sec=0.002)

    def sleep(self, sim_seconds):
        t = self.now() + sim_seconds
        self.spin_until(lambda: self.now() >= t, wall_timeout=sim_seconds * 20 + 30)

    def send(self, q, seconds):
        from builtin_interfaces.msg import Duration
        from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint
        point = JointTrajectoryPoint(positions=[float(v) for v in q],
                                     time_from_start=Duration(sec=int(seconds), nanosec=int(seconds % 1 * 1e9)))
        self.pub.publish(JointTrajectory(joint_names=JOINTS, points=[point]))

    def go(self, q, seconds):
        self.send(q, seconds)
        self.sleep(seconds + 1.0)
        worst = float(np.max(np.abs(self.q - q)))
        if worst > 0.01:
            raise RuntimeError(f"arm {worst:.3f} rad from the hover pose")


class Realism:
    """Optional non-ideal variant: delay on force feedback and on commands, sensor noise (seeded)."""

    def __init__(self, latency_s=0.0, force_noise_n=0.0, joint_noise_rad=0.0, seed=0):
        self.latency, self.force_noise, self.joint_noise = latency_s, force_noise_n, joint_noise_rad
        self.rng = np.random.default_rng(seed)

    @property
    def active(self):
        return bool(self.latency or self.force_noise or self.joint_noise)


def run_trial(rig, fk, hover_q, mode, cfg, command_time, real=None):
    """Returns (command rows, force times, forces, abort reason, depth limit hit)."""
    rig.go(hover_q, 3.0)
    rig.ft.clear()
    rig.sleep(1.0)                                    # free-space bias: the peg weight
    if len(rig.ft) < 50:
        raise RuntimeError(f"only {len(rig.ft)} force samples in 1 s: is /peg_ft bridged?")
    bias = float(np.mean([f for _, f in rig.ft]))
    trial = PressTrial(mode, cfg)
    pos, _, _ = fk(hover_q)
    q = hover_q.copy()
    rig.ft.clear()
    t0 = last = rig.now()
    newest, force, used, commands, abort = t0, 0.0, 0, [], ""
    rig.joint_log = []                                # measured joints per control tick, written as joints_NN_mode.csv for trajlens
    pending = deque()
    while True:
        rig.spin_until(lambda: rig.now() - last >= 1.0 / RATE, wall_timeout=10.0)
        now = rig.now()
        avail = len(rig.ft)
        if real is not None and real.latency:         # the controller only sees samples older than the latency
            while avail > used and rig.ft[avail - 1][0] > now - real.latency:
                avail -= 1
        noise = (lambda n: real.rng.normal(0.0, real.force_noise, n)) if real is not None and real.force_noise \
            else (lambda n: np.zeros(n))
        fresh = list(np.abs(np.array([f - bias for _, f in rig.ft[used:avail]]) + noise(avail - used)))
        if avail > used:
            used = avail
        if fresh:
            newest, force = rig.ft[used - 1][0], float(np.mean(fresh))   # sensor stamp: a backlog counts as stale
            if max(fresh) > cfg.abort_force:          # a single raw sample over the limit counts, not only the mean
                force = max(fresh)
        z = trial.step(now - t0, now - last, force, now - newest)
        last = now
        if z is None:
            abort = trial.aborted
            break
        y_cmd = pos[1] + trial.y_offset(now - t0)
        new = ik_step(fk, q, [pos[0], y_cmd, z], TOOL_DOWN)
        if new is None:
            abort = "IK failed"
            break
        q = new
        pending.append((now + (real.latency if real is not None else 0.0), q.copy()))
        while pending and pending[0][0] <= now:       # commands reach the controller after the latency
            rig.send(pending.popleft()[1], command_time)
        qm = rig.q + (real.rng.normal(0.0, real.joint_noise, 6) if real is not None and real.joint_noise else 0.0)
        commands.append((now - t0, z, force, fk(qm)[0][2], y_cmd - pos[1], fk(qm)[0][1] - pos[1]))
        rig.joint_log.append([now - t0] + [float(v) for v in rig.q])
    rig.send(hover_q, 2.0)                            # leave the face at once, also after an abort
    rig.sleep(2.5)
    times = [t - t0 for t, _ in rig.ft[:used]]
    forces = [abs(f - bias) for _, f in rig.ft[:used]]
    return commands, times, forces, abort, trial.hit_depth_limit


def write_csv(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def start(cmd, env, log):
    src = f"source /opt/ros/humble/setup.bash && source {REPO}/install/setup.bash && exec {cmd}"
    return subprocess.Popen(["bash", "-c", src], env=env, stdout=open(log, "w"), stderr=subprocess.STDOUT,
                            preexec_fn=os.setsid)


def stop(proc):
    """Stop one of our own launches: SIGINT, then SIGKILL whatever is left of its process group (orphaned gz)."""
    try:
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=10)     # short: a supervisor may SIGKILL us 30 s after SIGTERM
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=20)
    except ProcessLookupError:
        pass


def on_sigterm(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)     # let the cleanup finish
    raise SystemExit(143)


def check_args(args, cfg):
    """A message for the first unusable setting, or None. Run before anything is launched."""
    for name in ("f_target", "mass", "damping", "command_time", "pad_stiffness", "latency_ms", "force_noise_n",
                 "joint_noise_rad"):
        v = getattr(args, name)
        if not math.isfinite(v):
            return f"--{name.replace('_', '-')} must be a finite number, got {v}"
    if args.trials < 1:
        return "--trials must be at least 1"
    for name in ("pad_stiffness", "latency_ms", "force_noise_n", "joint_noise_rad"):
        if getattr(args, name) < 0:
            return f"--{name.replace('_', '-')} must not be negative"
    if args.command_time <= 0:
        return "--command-time must be positive"
    try:
        cfg.check()
    except ValueError as e:
        return str(e)
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trials", type=int, default=10, help="trials per mode")
    ap.add_argument("--modes", nargs="+", default=["position", "admittance"], choices=MODES)
    ap.add_argument("--f-target", type=float, default=PressConfig.f_target)
    ap.add_argument("--mass", type=float, default=PressConfig.mass)
    ap.add_argument("--damping", type=float, default=PressConfig.damping)
    ap.add_argument("--duration", type=float, default=PressConfig.duration,
                    help="seconds of sim time per trial; raise it when damping is high (free-space speed = f_target / damping)")
    ap.add_argument("--command-time", type=float, default=0.02, help="time_from_start of each streamed joint command")
    ap.add_argument("--domain", type=int, default=79)
    ap.add_argument("--out", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pad-stiffness", type=float, default=0.0, help="N/m of the sprung plate; 0 keeps the rigid wall")
    ap.add_argument("--latency-ms", type=float, default=0.0, help="delay on force feedback and on commands (variant)")
    ap.add_argument("--force-noise-n", type=float, default=0.0, help="gaussian force sensor noise, N (variant)")
    ap.add_argument("--joint-noise-rad", type=float, default=0.0,
                    help="gaussian noise on the logged joint-state tool height (not used by the controller)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--diagnostic", action="store_true",
                    help="one position trial; exit 0 only if the measured contact stiffness matches --pad-stiffness")
    args = ap.parse_args()
    cfg = PressConfig(f_target=args.f_target, mass=args.mass, damping=args.damping, duration=args.duration)
    bad = check_args(args, cfg)
    if bad:
        ap.error(bad)
    if args.diagnostic:
        if args.pad_stiffness <= 0:
            ap.error("--diagnostic needs --pad-stiffness")
        args.trials, args.modes = 1, ["position"]
    order = [(i, m) for i in range(1, args.trials + 1) for m in args.modes]
    real = Realism(args.latency_ms / 1000.0, args.force_noise_n, args.joint_noise_rad, args.seed)
    setup = dict(latency_ms=args.latency_ms, force_noise_n=args.force_noise_n, joint_noise_rad=args.joint_noise_rad,
                 seed=args.seed, label="simulation, randomized" if real.active else "simulation, ideal timing",
                 fixture="sprung plate" if args.pad_stiffness > 0 else "rigid wall",
                 intended_stiffness_n_per_m=args.pad_stiffness or None)
    why = gate()
    if args.dry_run:
        print(json.dumps(dict(config=asdict(cfg), setup=setup, trials=len(order), order=[m for _, m in order[:4]],
                              approach_mm_s=cfg.speed * 1000, gate=why or "ok"), indent=2))
        return 0
    if why:
        print("not starting:", "; ".join(why))
        return 2
    out = Path(args.out or REPO / "testing" / "_out" / "press_ab" / f"{datetime.now():%Y%m%d_%H%M%S}")
    out.mkdir(parents=True, exist_ok=True)
    world = "peg_in_hole.world"
    if args.pad_stiffness > 0:
        world = str((out / "press_pad.world").resolve())
        Path(world).write_text(compliant_world(WORLD.read_text(), args.pad_stiffness, cfg.surface_z))
    env = dict(os.environ, ROS_DOMAIN_ID=str(args.domain), GZ_VERSION="harmonic", GZ_PARTITION=f"press_{os.getpid()}")
    os.environ.update(ROS_DOMAIN_ID=str(args.domain))
    import rclpy
    procs, rows = [], []
    signal.signal(signal.SIGTERM, on_sigterm)
    try:
        procs.append(start(f"ros2 launch ur_gazebo ur.gazebo.launch.py gripper:=peg world_file:={world} "
                           "use_gazebo_gui:=false use_rviz:=false use_move_group:=false", env, out / "sim.log"))
        procs.append(start("ros2 run ros_gz_bridge parameter_bridge "
                           "'/peg_ft@geometry_msgs/msg/WrenchStamped[gz.msgs.Wrench'", env, out / "bridge.log"))
        rclpy.init()
        signal.signal(signal.SIGTERM, on_sigterm)     # rclpy.init installs its own handler
        rig = Rig()
        rig.spin_until(lambda: rig.urdf and rig.q is not None and rig.ft and rig.pub.get_subscription_count() > 0,
                       wall_timeout=300.0)
        fk = pinocchio_fk(rig.urdf, JOINTS)
        hover_q = hover_pose(fk, cfg)
        for attempt in range(3):                      # the controller topic appears shortly before it is active
            try:
                rig.go(hover_q, 8.0)
                break
            except RuntimeError:
                if attempt == 2:
                    raise
        for i, mode in order:
            if os.statvfs(REPO).f_bavail * os.statvfs(REPO).f_frsize < 6e9:
                print("free disk below 6 GB, stopping")
                break
            commands, times, forces, abort, limited = run_trial(rig, fk, hover_q, mode, cfg, args.command_time, real)
            write_csv(out / f"trial_{i:02d}_{mode}.csv", ["t", "z_cmd", "force_n", "z_measured", "y_cmd", "y_measured"], commands)
            write_csv(out / f"force_{i:02d}_{mode}.csv", ["t", "force_n"], zip(times, forces))
            write_csv(out / f"joints_{i:02d}_{mode}.csv", ["t"] + JOINTS, rig.joint_log)
            m = metrics(times, forces, cfg, aborted=abort)
            if args.diagnostic:
                depths = [cfg.surface_z - c[3] for c in commands]
                ramp, ramp_n = contact_stiffness(depths, [c[2] for c in commands])
                k, n = static_stiffness([c[0] for c in commands], depths, [c[2] for c in commands])
                error = None if k is None else k / args.pad_stiffness - 1.0
                setup.update(measured_stiffness_n_per_m=k, fit_points=n, relative_error=error,
                             ramp_fit_stiffness_n_per_m=ramp, ramp_fit_points=ramp_n,
                             stiffness_ok=error is not None and abs(error) <= STIFFNESS_TOL)
                print(f"diagnostic: static stiffness {k} N/m from {n} points (ramp fit {ramp} N/m, info only), "
                      f"intended {args.pad_stiffness}, ok={setup['stiffness_ok']}", flush=True)
            rows.append(dict(trial=i, mode=mode, depth_limit=limited, load=os.getloadavg()[0],
                             ticks=len(commands), **m))      # 1500 at most; about 1350 against a fake plant
            write_csv(out / "trials.csv", list(rows[0]), [list(r.values()) for r in rows])
            print(f"trial {i} {mode}: peak {m['peak_n']:.1f} N, steady {m['steady_mean_n']:.2f} +/- "
                  f"{m['steady_std_n']:.2f} N, passed={m['passed']} {m['invalid']}", flush=True)
    finally:
        summary = dict(setup=setup, config=asdict(cfg), command_time=args.command_time, planned=len(order), done=len(rows),
                       modes=summarize(rows))
        (out / "summary.json").write_text(json.dumps(summary, indent=2))
        if rclpy.ok():
            rclpy.shutdown()
        for p in reversed(procs):
            stop(p)
    print(json.dumps(summary["modes"], indent=2))
    print("results:", out)
    if args.diagnostic and not setup.get("stiffness_ok"):
        return 3
    return 0 if len(rows) == len(order) else 1


if __name__ == "__main__":
    sys.exit(main())
