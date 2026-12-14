#!/usr/bin/env python3
"""Does Gazebo's effort interface behave like the Pinocchio model says? (open item from TODO.md)

    /usr/bin/python3 testing/effort_diagnostic.py            # needs pinocchio; run with the system python3
    /usr/bin/python3 testing/effort_diagnostic.py --phases zero plus_g minus_g

Launches the single-arm sim headless (domain 91, one sim at a time), then for each phase switches the arm from
arm_controller to forward_command_controller_effort, streams a constant open-loop torque for ~0.15 s of sim time, switches
back and returns the arm to its start pose. No impedance controller is involved, so the result separates the physics from
the controller:

    zero     tau = 0           free fall. Observed joint acceleration should equal Pinocchio's M^-1 (-g).
    plus_g   tau = +g(q)       the arm should hover. Large acceleration means g is wrong or the sign is.
    minus_g  tau = -g(q)       the arm should accelerate at about 2x the free-fall value.
    step     tau = g(q)+3 Nm   on the elbow: acceleration should equal M^-1 * [0, 0, 3, 0, 0, 0].

Per phase it prints, per joint: observed acceleration (quadratic fit of q over the window), predicted acceleration, their
ratio, and the mean /joint_states effort against the commanded torque (does the readback track the command at all).
Reading the output:
    ratio ~1 on zero and step  -> effort commands reach the joints with the right scale and sign; the model is fine.
    ratio ~1 on zero, off on step -> torque scale or joint axis sign is off for the commanded joint.
    plus_g still falls, minus_g falls at ~2x -> the gravity sign in the controller is wrong, not the physics.
    readback ~0 or constant while the command changes -> /joint_states effort is not the applied torque (known issue).
Raw samples go to testing/_out/effort_diag_<time>.csv.

Not run yet (written 2026-12-11 without launching the sim); first live run may need topic or controller name fixes.
"""
import argparse
import csv
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

JOINTS = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]
STEP_NM = 0.5
STEP_JOINT = 2


def fit_accel(t, q):
    """Quadratic fit q = c0 + c1 t + c2 t^2 over one window. Returns the acceleration 2*c2 (rad/s^2) per joint.
    t: (n,), q: (n, j). Needs at least 4 samples spread over some time."""
    t = np.asarray(t, float)
    q = np.asarray(q, float)
    if len(t) < 4 or t[-1] - t[0] < 0.1:
        return np.full(q.shape[1], np.nan)
    tt = t - t[0]
    A = np.stack([np.ones_like(tt), tt, tt * tt], axis=1)
    coef, *_ = np.linalg.lstsq(A, q, rcond=None)
    return 2.0 * coef[2]


def predict_accel(model_terms, tau):
    """model_terms = (M, g) at the start pose, zero velocity. qdd = M^-1 (tau - g)."""
    M, g = model_terms
    return np.linalg.solve(M, np.asarray(tau, float) - g)


def build_model(urdf_xml):
    """Reduced Pinocchio model with only the six arm joints free (gripper joints locked at zero, mass kept)."""
    import pinocchio as pin
    full = pin.buildModelFromXML(urdf_xml)
    lock = [i for i, n in enumerate(full.names) if i > 0 and n not in JOINTS]
    red = pin.buildReducedModel(full, lock, pin.neutral(full)) if lock else full
    return red


def model_terms(model, q_arm):
    import pinocchio as pin
    data = model.createData()
    q = pin.neutral(model)
    for name, val in zip(JOINTS, q_arm):
        q[model.joints[model.getJointId(name)].idx_q] = val
    z = np.zeros(model.nv)
    g_full = pin.rnea(model, data, q, z, z)
    M_full = pin.crba(model, data, q)
    M_full = np.triu(M_full) + np.triu(M_full, 1).T
    idx = [model.joints[model.getJointId(n)].idx_v for n in JOINTS]
    return M_full[np.ix_(idx, idx)], g_full[idx], M_full, g_full, idx


def verdict(obs, pred, floor=0.5):
    """One word per joint: ok / weak / wrong sign / small (prediction below the floor, not judged)."""
    out = []
    for o, p in zip(obs, pred):
        if abs(p) < floor or np.isnan(o):
            out.append("small")
            continue
        r = o / p
        out.append("ok" if 0.7 <= r <= 1.4 else ("wrong sign" if r < 0 else "weak" if r < 0.7 else "strong"))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--phases", nargs="+", default=["zero", "plus_g", "minus_g", "step"],
                    choices=["zero", "plus_g", "minus_g", "step"])
    ap.add_argument("--gripper", default="onrobot_rg2")
    ap.add_argument("--domain", type=int, default=91)
    ap.add_argument("--settle", type=float, default=70.0, help="seconds to wait after launching the sim")
    ap.add_argument("--window", type=float, default=0.15, help="sim seconds of open-loop torque per phase (UR3 links are light: zero torque predicts ~47 rad/s^2 on the elbow, so keep this short)")
    ap.add_argument("--csv", default=None)
    args = ap.parse_args()

    import benchmark_grippers as bench
    env = dict(os.environ, ROS_DOMAIN_ID=str(args.domain), GZ_VERSION="harmonic")
    src = f"source /opt/ros/humble/setup.bash && source {REPO}/install/setup.bash && "
    procs = []

    def run(cmd, t=60):
        return subprocess.run(["bash", "-c", src + cmd], env=env, capture_output=True, text=True, timeout=t)

    bench.stop_sim([])
    rows = []
    try:
        (REPO / "logs").mkdir(exist_ok=True)
        procs.append(subprocess.Popen(
            ["bash", "-c", src + "exec ros2 launch ur_gazebo ur.gazebo.launch.py world_file:=colored_blocks.world "
             f"use_gazebo_gui:=false use_rviz:=false gripper:={args.gripper}"],
            env=env, stdout=open(REPO / "logs" / "effort_diag_sim.log", "w"), stderr=subprocess.STDOUT,
            preexec_fn=os.setsid))
        time.sleep(args.settle)
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                txt = run("ros2 control list_controllers", 30).stdout
            except subprocess.TimeoutExpired:
                continue
            if "forward_command_controller_effort" in txt and "arm_controller" in txt:
                break
            time.sleep(2)
        else:
            raise RuntimeError("controllers never appeared; see logs/effort_diag_sim.log")

        os.environ["ROS_DOMAIN_ID"] = str(args.domain)
        import rclpy
        from rclpy.node import Node
        from rclpy.duration import Duration
        from rclpy.qos import QoSProfile, DurabilityPolicy, ReliabilityPolicy
        from sensor_msgs.msg import JointState
        from std_msgs.msg import Float64MultiArray, String
        from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint
        from controller_manager_msgs.srv import SwitchController

        rclpy.init()
        n = Node("effort_diagnostic", parameter_overrides=[])
        n.set_parameters([rclpy.parameter.Parameter("use_sim_time", rclpy.Parameter.Type.BOOL, False)])
        state = {"stamp": 0.0, "q": {}, "e": {}}
        buf = []

        def on_js(m):
            state["stamp"] = m.header.stamp.sec + m.header.stamp.nanosec * 1e-9
            q = dict(zip(m.name, m.position))
            e = dict(zip(m.name, m.effort)) if m.effort else {}
            state["q"], state["e"] = q, e
            buf.append((state["stamp"], [q.get(j, np.nan) for j in JOINTS], [e.get(j, np.nan) for j in JOINTS]))

        urdf = {}
        n.create_subscription(JointState, "/joint_states", on_js, 50)
        n.create_subscription(String, "/robot_description", lambda m: urdf.update(x=m.data),
                              QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                                         reliability=ReliabilityPolicy.RELIABLE))
        from control_msgs.msg import JointTrajectoryControllerState
        jtc = {}
        n.create_subscription(JointTrajectoryControllerState, "/arm_controller/controller_state",
                              lambda m: jtc.update(ref=list(m.reference.positions), out=list(m.output.positions or m.output.velocities)), 10)
        cmd_pub = n.create_publisher(Float64MultiArray, "/forward_command_controller_effort/commands", 10)
        traj_pub = n.create_publisher(JointTrajectory, "/arm_controller/joint_trajectory", 10)
        sw = n.create_client(SwitchController, "/controller_manager/switch_controller")

        def spin(sec):
            end = time.time() + sec
            while time.time() < end:
                rclpy.spin_once(n, timeout_sec=0.02)

        end = time.time() + 30
        while not urdf and time.time() < end:
            spin(0.2)
        if not urdf:
            raise RuntimeError("no /robot_description received")
        model = build_model(urdf["x"])
        if not sw.wait_for_service(timeout_sec=20):
            raise RuntimeError("switch_controller service missing")

        def switch(on, off, msg=None):
            req = SwitchController.Request()
            req.activate_controllers, req.deactivate_controllers = [on], [off]
            req.strictness = SwitchController.Request.BEST_EFFORT
            fut = sw.call_async(req)
            end = time.time() + 15
            while not fut.done() and time.time() < end:
                if msg is not None:                    # keep the torque command flowing so the controller never sees zero
                    cmd_pub.publish(msg)
                rclpy.spin_once(n, timeout_sec=0.005)
            return fut.done() and fut.result().ok

        def q_now():
            for _ in range(20):                # joint_states can lag the sim start: never hand NaN to the model
                spin(0.3)
                q = np.array([state["q"].get(j, np.nan) for j in JOINTS])
                if np.all(np.isfinite(q)):
                    return q
            raise RuntimeError("no finite /joint_states after 6 s")

        q_home = q_now()
        print(f"home pose {np.round(q_home, 3).tolist()}")
        print(f"{'phase':8s} {'joint':20s} {'obs':>8s} {'pred':>8s} {'ratio':>6s} {'verdict':>10s} {'cmd Nm':>8s} {'effort Nm':>9s}")
        for ph in args.phases:
            q0 = q_now()
            M, g, *_ = model_terms(model, q0)
            tau = {"zero": np.zeros(6), "plus_g": g, "minus_g": -g, "step": g + np.eye(6)[STEP_JOINT] * STEP_NM}[ph]
            msg = Float64MultiArray(data=[float(x) for x in tau])
            if not switch("forward_command_controller_effort", "arm_controller", msg):
                print(f"{ph}: switch to effort failed")
                continue
            buf.clear()
            t_end = time.time() + 20          # wall guard; the window itself is in sim time
            t_on = None
            while time.time() < t_end:
                cmd_pub.publish(msg)
                rclpy.spin_once(n, timeout_sec=0.005)
                if buf and t_on is None:
                    t_on = buf[0][0]
                if t_on is not None and state["stamp"] - t_on >= args.window:
                    break
            back_ok = switch("arm_controller", "forward_command_controller_effort")
            if not back_ok:
                print(f"   {ph}: switch back to arm_controller failed")
            data = [b for b in buf if t_on is not None and b[0] >= t_on]
            t = np.array([b[0] for b in data])
            qs = np.array([b[1] for b in data])
            es = np.array([b[2] for b in data])
            obs = fit_accel(t, qs)
            if len(qs):
                print(f"   {ph}: moved {np.round(np.abs(qs[0] - q0), 3).tolist()} rad before the window; "
                      f"start speed {np.round((qs[min(5, len(qs) - 1)] - qs[0]) / max(t[min(5, len(t) - 1)] - t[0], 1e-6), 2).tolist()} rad/s")
            pred = predict_accel((M, g), tau)
            v = verdict(obs, pred)
            for j, name in enumerate(JOINTS):
                ratio = obs[j] / pred[j] if abs(pred[j]) > 1e-6 else float("nan")
                eff = float(np.nanmean(es[:, j])) if len(es) else float("nan")
                print(f"{ph:8s} {name:20s} {obs[j]:8.2f} {pred[j]:8.2f} {ratio:6.2f} {v[j]:>10s} {tau[j]:8.2f} {eff:9.2f}")
                rows.append([ph, name, obs[j], pred[j], ratio, v[j], tau[j], eff, len(t)])
            # return home
            if os.environ.get("EFF_FINE"):      # right after the switch back, before the home trajectory is sent
                for k in range(15):
                    spin(0.1)
                    print(f"   +{(k + 1) * 0.1:.1f}s lift/elbow/wrist1 "
                          f"{[round(state['q'].get(j, float('nan')), 2) for j in JOINTS[1:4]]}  "
                          f"jtc reference {[round(x, 2) for x in jtc.get('ref', [])[1:4]]} output {[round(x, 2) for x in jtc.get('out', [])[1:4]]}")
            tr = JointTrajectory(joint_names=JOINTS)
            tr.points = [JointTrajectoryPoint(positions=[float(x) for x in q_home],
                                              time_from_start=Duration(seconds=5).to_msg())]
            for _ in range(5):
                traj_pub.publish(tr)
                spin(0.1)
            for k in range(7):                 # trace the return: q and controller states once per second
                spin(1.0)
                print(f"   t+{k + 1}s q {np.round([state['q'].get(j, np.nan) for j in JOINTS], 2).tolist()}")
            if os.environ.get("EFF_DEBUG"):
                print(subprocess.run("ros2 control list_controllers", shell=True, capture_output=True, text=True,
                                     env=dict(os.environ, ROS_DOMAIN_ID=str(args.domain))).stdout)
            err = float(np.max(np.abs(q_now() - q_home)))
            print(f"   back home, max joint error {err:.3f} rad; q now {np.round(q_now(), 2).tolist()}")
            if err > 0.1:
                print("   did not return home; stopping so the next phase does not start from a different pose")
                break
        out = Path(args.csv) if args.csv else REPO / "testing" / "_out" / time.strftime("effort_diag_%Y%m%d_%H%M%S.csv")
        out.parent.mkdir(exist_ok=True)
        with open(out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["phase", "joint", "obs_accel", "pred_accel", "ratio", "verdict", "cmd_nm", "mean_effort_nm", "samples"])
            w.writerows(rows)
        print(f"wrote {out}")
    finally:
        for p in reversed(procs):
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGINT)
            except Exception:   # noqa: BLE001
                pass
        time.sleep(6)
        bench.stop_sim([])
        try:
            import rclpy
            rclpy.shutdown()
        except Exception:       # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
