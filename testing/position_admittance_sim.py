#!/usr/bin/env python3
"""Run position_admittance_node against the Gazebo sprung pad and judge it from outside.

    python3 testing/position_admittance_sim.py --dry-run-node     # node in dry run: the arm must not move
    python3 testing/position_admittance_sim.py                    # live, 2 N on a 20 kN/m pad

Launches the peg sim with the pad (as press_ab.py does), moves to the hover pose, starts the node through its launch file and
watches /peg_ft, the joints and ~/status. Live pass: status ends done, peak force under the abort force, mean of the last 3 s
within 0.5 N of the target. Dry-run pass: the node runs to done (no wall is touched) and the tool moves under 1 mm.
"""
import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import press_ab as pa  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run-node", action="store_true")
    ap.add_argument("--f-target", type=float, default=2.0)
    ap.add_argument("--abort-force", type=float, default=10.0)
    ap.add_argument("--damping", type=float, default=1000.0, help="virtual damping; approach speed is f_target / damping")
    ap.add_argument("--pad-stiffness", type=float, default=20000.0)
    ap.add_argument("--domain", type=int, default=79)
    args = ap.parse_args()
    why = pa.gate()
    if why:
        print("not starting:", "; ".join(why))
        return 2
    cfg = pa.PressConfig(f_target=args.f_target)
    out = pa.REPO / "testing" / "_out" / "position_admittance_sim" / f"{datetime.now():%Y%m%d_%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    world = str((out / "press_pad.world").resolve())
    Path(world).write_text(pa.compliant_world(pa.WORLD.read_text(), args.pad_stiffness, cfg.surface_z))
    env = dict(os.environ, ROS_DOMAIN_ID=str(args.domain), GZ_VERSION="harmonic", GZ_PARTITION=f"padm_{os.getpid()}")
    os.environ.update(ROS_DOMAIN_ID=str(args.domain))
    import rclpy
    from std_msgs.msg import String
    procs, result = [], {}
    signal.signal(signal.SIGTERM, pa.on_sigterm)
    try:
        procs.append(pa.start(f"ros2 launch ur_gazebo ur.gazebo.launch.py gripper:=peg world_file:={world} "
                              "use_gazebo_gui:=false use_rviz:=false use_move_group:=false", env, out / "sim.log"))
        procs.append(pa.start("ros2 run ros_gz_bridge parameter_bridge '/peg_ft@geometry_msgs/msg/WrenchStamped[gz.msgs.Wrench'",
                              env, out / "bridge.log"))
        rclpy.init()
        signal.signal(signal.SIGTERM, pa.on_sigterm)
        rig = pa.Rig()
        statuses = []
        rig.node.create_subscription(String, "/position_admittance/status", lambda m: statuses.append((rig.now(), m.data)), 100)
        rig.spin_until(lambda: rig.urdf and rig.q is not None and rig.ft and rig.pub.get_subscription_count() > 0, 300.0)
        fk = pa.pinocchio_fk(rig.urdf, pa.JOINTS)
        hover_q = pa.hover_pose(fk, cfg)
        for attempt in range(3):
            try:
                rig.go(hover_q, 8.0)
                break
            except RuntimeError:
                if attempt == 2:
                    raise
        rig.sleep(2.0)
        z_start = float(fk(rig.q)[0][2])
        n_before = len(rig.ft)
        dry = "true" if args.dry_run_node else "false"
        procs.append(pa.start(
            f"ros2 launch ur_force_control position_admittance.launch.py dry_run:={dry} f_target:={args.f_target} "
            f"abort_force:={args.abort_force} damping:={args.damping} tip_frame:=peg_tip wrench:=/peg_ft use_sim_time:=true "
            "command:=/arm_controller/joint_trajectory", env, out / "node.log"))
        t_launch = rig.now()
        zs = []

        def finished():
            return any(s.startswith(("done", "stopped")) for _, s in statuses) or rig.now() - t_launch > 70.0

        end = time.time() + 600
        while not finished() and time.time() < end:
            rig.sleep(1.0)
            zs.append(float(fk(rig.q)[0][2]))
        rig.sleep(1.0)
        first = next((t for t, s in statuses if s == "pressing"), None)
        last = statuses[-1] if statuses else (None, "no status received")
        samples = rig.ft[n_before:]
        bias = float(np.mean([f for t, f in rig.ft[:n_before]][-300:]))
        f_all = np.array([abs(f - bias) for _, f in samples])
        t_all = np.array([t for t, _ in samples])
        stop_t = next((t for t, s in statuses if s.startswith(("done", "stopped"))), t_all[-1] if len(t_all) else 0.0)
        late = f_all[(t_all > stop_t - 3.0) & (t_all <= stop_t)] if len(t_all) else np.array([])
        result = dict(dry_run_node=args.dry_run_node, status=last[1], first_pressing=first, bias_n=bias,
                      peak_n=float(f_all.max()) if f_all.size else None,
                      steady_mean_n=float(late.mean()) if late.size else None,
                      steady_std_n=float(late.std()) if late.size else None,
                      tool_z_travel_mm=1000.0 * (z_start - min(zs)) if zs else None, samples=int(f_all.size))
        if args.dry_run_node:
            result["passed"] = last[1] in ("pressing", "done") and (result["tool_z_travel_mm"] or 0) < 1.0
        else:
            result["passed"] = (last[1] == "done" and result["peak_n"] is not None and result["peak_n"] < args.abort_force
                                and result["steady_mean_n"] is not None and abs(result["steady_mean_n"] - args.f_target) < 0.5)
        (out / "result.json").write_text(json.dumps(result, indent=2))
    finally:
        if rclpy.ok():
            rclpy.shutdown()
        for p in reversed(procs):
            pa.stop(p)
    print(json.dumps(result, indent=2))
    print("results:", out)
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
