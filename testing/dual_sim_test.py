#!/usr/bin/env python3
"""Simulation test of the dual-arm whole-body coordinator.

Launches the headless dual-arm sim and the coordinator, moves both hands to a meeting pose, "grasps" (freezes the
hands' relative pose), then moves the object along a path while measuring from TF how rigid the hands really stay.

    python3 testing/dual_sim_test.py --domain 91
"""
import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "ur_dual_coordination"))
sys.path.insert(0, str(Path(__file__).resolve().parent))


PICK_Z = 0.21      # tool0 height above 1.015 m for the grasp: the work table top is at 1.055 m, pad centres sit 0.14 m below tool0 (1.085 m), near the plank centre of mass at 1.105 m
PICK_Y = 0.12      # half distance between the hands when both grip the plank from above

BAR_SDF = """<sdf version='1.9'><model name='carry_bar'><pose>{x} {y} {z} 0 0 0</pose><link name='link'>
<inertial><mass>0.06</mass><inertia><ixx>0.0003</ixx><iyy>0.0003</iyy><izz>0.0003</izz></inertia></inertial>
<collision name='c'><geometry><box><size>0.06 {len} 0.06</size></box></geometry>
<surface><friction><ode><mu>4.0</mu><mu2>4.0</mu2></ode></friction></surface></collision>
<visual name='v'><geometry><box><size>0.06 {len} 0.06</size></box></geometry>
<material><ambient>0.9 0.2 0.1 1</ambient><diffuse>0.9 0.2 0.1 1</diffuse></material></visual></link></model></sdf>"""


SHAPE = "box"           # --shape: "box" (width x length x height) or "cylinder" (radius = width, axis along the hands' line)


def bar_sdf(x, y, z, length, width, height, mass):
    """SDF of the carried object: a box, or a cylinder lying along y (the line between the two hands)."""
    if SHAPE == "cylinder":
        r = width
        geom = "<cylinder><radius>%.4f</radius><length>%.4f</length></cylinder>" % (r, length)
        inertia = 0.5 * mass * r * r, mass * (3 * r * r + length * length) / 12
        pose = "%f %f %f 1.5708 0 0" % (x, y, z)
        ixx = iyy = inertia[1]
        izz = inertia[0]
    else:
        geom = "<box><size>%.4f %.4f %.4f</size></box>" % (width, length, height)
        ixx = iyy = izz = 0.0003      # the value every earlier box run used, kept so results stay comparable
        pose = "%f %f %f 0 0 0" % (x, y, z)
    color = "0.9 0.2 0.1 1"
    return ("<sdf version='1.9'><model name='carry_bar'><pose>%s</pose><link name='link'>"
            "<inertial><mass>%g</mass><inertia><ixx>%g</ixx><iyy>%g</iyy><izz>%g</izz></inertia></inertial>"
            "<collision name='c'><geometry>%s</geometry><surface><friction><ode><mu>4.0</mu><mu2>4.0</mu2></ode></friction></surface></collision>"
            "<visual name='v'><geometry>%s</geometry><material><ambient>%s</ambient><diffuse>%s</diffuse></material></visual>"
            "</link></model></sdf>") % (pose, mass, ixx, iyy, izz, geom, geom, color, color)


BLUE = "<ambient>0.10 0.35 0.85 1</ambient><diffuse>0.15 0.45 0.95 1</diffuse><specular>0.6 0.6 0.7 1</specular>"
RED = "<ambient>0.75 0.10 0.08 1</ambient><diffuse>0.95 0.15 0.10 1</diffuse><specular>0.5 0.4 0.4 1</specular>"
STAND = "<ambient>0.55 0.40 0.25 1</ambient><diffuse>0.75 0.55 0.35 1</diffuse><specular>0.1 0.1 0.1 1</specular>"


def bottle_sdf(x, y, z_base, name="bottle", r=0.03, cap_mass=0.03, fixed_cap=False, h=0.14):
    """A bottle (6 cm wide, 14 cm tall) with a 5.5 cm cap on a free revolute joint about the vertical axis. Gazebo has no
    threads: the cap simply spins on the body with a little friction, so the task tests the grasps and the twisting
    motion, not real unscrewing forces. The joint angle is published on /world/default/model/bottle/joint_state."""
    def cyl(r, h, name, z, mass):
        izz = 0.5 * mass * r * r
        ixx = mass * (3 * r * r + h * h) / 12
        return (f'<link name="{name}"><pose>0 0 {z} 0 0 0</pose><inertial><mass>{mass}</mass><inertia><ixx>{ixx:.3e}</ixx>'
                f'<iyy>{ixx:.3e}</iyy><izz>{izz:.3e}</izz></inertia></inertial>'
                f'<collision name="c"><geometry><cylinder><radius>{r}</radius><length>{h}</length></cylinder></geometry>'
                f'<surface><friction><ode><mu>2.0</mu><mu2>2.0</mu2></ode></friction></surface></collision>'
                f'<visual name="v"><geometry><cylinder><radius>{r}</radius><length>{h}</length></cylinder></geometry>'
                f'<material>{BLUE if name == "body" else RED}</material></visual></link>')
    rc = max(r - 0.0025, 0.01)
    joint = ('<joint name="cap_joint" type="fixed"><parent>body</parent><child>cap</child></joint>' if fixed_cap else
             '<joint name="cap_joint" type="revolute"><parent>body</parent><child>cap</child><axis><xyz>0 0 1</xyz>'
             '<limit><lower>-1e16</lower><upper>1e16</upper></limit><dynamics><damping>0.001</damping><friction>0.005</friction></dynamics></axis></joint>')
    return (f'<sdf version="1.9"><model name="{name}"><pose>{x} {y} {z_base} 0 0 0</pose>'
            + cyl(r, h, "body", h / 2, 0.3) + cyl(rc, 0.03, "cap", h + 0.015, cap_mass) + joint +
            '<plugin filename="gz-sim-joint-state-publisher-system" name="gz::sim::systems::JointStatePublisher"/>'
            '</model></sdf>')


def bottle_pose_str(name="bottle"):
    """Bottle position and roll/pitch/yaw from gz (diagnostic, so a toppled bottle is visible in the log)."""
    try:
        out = subprocess.run(["gz", "model", "-m", name, "-p"], capture_output=True, text=True, timeout=10).stdout
        return " ".join(out.split())[:400]
    except Exception:       # noqa: BLE001
        return "n/a"


def cap_angle():
    """Cap joint angle (rad) read from the bottle's joint_state topic, or None."""
    import re
    try:
        out = subprocess.run(["gz", "topic", "-e", "-t", "/world/default/model/bottle/joint_state", "-n", "1"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:       # noqa: BLE001
        return None
    m = re.search(r"cap_joint.*?position:\s*([-+0-9.eE]+)", out, re.S)
    return float(m.group(1)) if m else None


def gz_create(sdf):
    subprocess.run(["gz", "service", "-s", "/world/default/create", "--reqtype", "gz.msgs.EntityFactory",
                    "--reptype", "gz.msgs.Boolean", "--timeout", "5000", "--req", f'sdf: "{sdf.replace(chr(34), chr(39))}"'],
                   check=False, capture_output=True)


def log_plank(label, hands_mid=None):
    """Print the plank's ground-truth position (world frame) and yaw, and its offset from the hands' midpoint."""
    import benchmark_grippers as bench
    bench.OBJECT = "carry_bar"
    pos, yaw = bench.object_pose(), bench.object_yaw_deg()
    if pos is None:
        print(f"   plank [{label}]: not found", flush=True)
        return
    off = "" if hands_mid is None else " offset from hands (%.0f, %.0f, %.0f) mm" % tuple(
        1000 * (np.array(pos) - np.array(hands_mid)))
    fingers = " fingers L %.3f R %.3f" % (JS.get("left_" + FINGER, float("nan")), JS.get("right_" + FINGER, float("nan")))
    print("   plank [%s]: pos (%.3f, %.3f, %.3f) yaw %.0f deg%s%s" % (label, *pos, yaw or 0.0, off, fingers), flush=True)


JS = {}                 # latest /joint_states positions, filled in main() for the plank log


# per gripper: (pad centre below tool0 in m, close command, name of the finger joint in /joint_states)
GRIPPERS = {"robotiq_2f_85": (0.14, 0.8, "finger_joint"), "onrobot_rg2": (0.18, 1.3, "gripper_joint")}
PAD_SHIFT = 0.0
CLOSE_POS = 0.8         # close command of the selected gripper, set in main()
FINGER = "finger_joint"


PICK_EFFORT = 200.0     # N, max effort of the pick-mode close command (--pick-effort)


def close_grippers(node, position=None, sides=("left", "right")):
    position = CLOSE_POS if position is None else position
    from control_msgs.action import GripperCommand
    from rclpy.action import ActionClient
    # connect every gripper first, then send all goals back to back: connecting one at a time left the first gripper
    # closing for seconds before the second had even been discovered
    clients = {side: ActionClient(node, GripperCommand, f"/{side}_gripper_controller/gripper_cmd") for side in sides}
    for cli in clients.values():
        cli.wait_for_server(timeout_sec=10)
    goal = GripperCommand.Goal()
    goal.command.position = position
    goal.command.max_effort = PICK_EFFORT
    sent = {}
    for side, cli in clients.items():
        cli.send_goal_async(goal)
        sent[side] = time.time()
    if len(sent) > 1:
        print("   grippers commanded %.0f ms apart" % (1000 * (max(sent.values()) - min(sent.values()))), flush=True)
    time.sleep(3.0)


def hold_bar(node, left, right, bar_len):
    """Spawn a bar centred between the two hands and close both grippers on its ends."""
    from control_msgs.action import GripperCommand
    from rclpy.action import ActionClient
    mid = 0.5 * (left.translation + right.translation)
    # A small shelf under the bar's centre holds it in the air while the grippers close, then is removed.
    shelf = ("<sdf version='1.9'><model name='carry_shelf'><static>true</static><pose>%f %f %f 0 0 0</pose><link name='l'>"
             "<collision name='c'><geometry><box><size>0.03 0.03 0.02</size></box></geometry></collision></link></model></sdf>"
             % (mid[0], mid[1], mid[2] - 0.04))
    close_grippers(node)
    gz_create(shelf)
    sdf = bar_sdf(mid[0], mid[1], mid[2], bar_len, 0.06, 0.06, 0.06)
    gz_create(sdf)
    time.sleep(1.0)
    time.sleep(5.0)
    subprocess.run(["gz", "service", "-s", "/world/default/remove", "--reqtype", "gz.msgs.Entity", "--reptype", "gz.msgs.Boolean",
                    "--timeout", "5000", "--req", 'name: "carry_shelf" type: MODEL'], check=False, capture_output=True)
    time.sleep(1.0)
    print("bar spawned and both grippers closed", flush=True)


def run_transfer_check(node, tool_pose, status, bench, receiver="right", timeout=40.0):
    """Call /dual/transfer and judge it from ground truth. Pass: the arms end at least 9 cm further apart, the bar is still
    within 2 cm of where it sat relative to the receiver's tool0, it did not drop more than 3 cm, and the coordinator
    status shows transfer=done. Prints one line per measurement and returns True or False."""
    from std_srvs.srv import Trigger
    bench.OBJECT = "carry_bar"
    giver = "left" if receiver == "right" else "right"

    def snapshot():
        bar = bench.object_pose()
        r, g = tool_pose(receiver), tool_pose(giver)
        return bar, r, g

    bar0, r0, g0 = snapshot()
    if bar0 is None:
        print("transfer: no bar pose before the transfer, cannot judge", flush=True)
        return False
    off0 = r0.inverse().act(np.array(bar0))
    if float(np.linalg.norm(off0)) > 0.25 + max(PAD_SHIFT, 0.0):      # longer fingers put a held bar further from tool0
        # a bar that is not in the hands cannot "stay" in them: a PASS here would only mean it never moved (run 11)
        print("transfer: INVALID, the bar is %.0f mm from the receiver's tool0, so it is not being held; not judged" % (
            1000 * float(np.linalg.norm(off0))), flush=True)
        return False
    gap0 = float(np.linalg.norm(r0.translation - g0.translation))
    cli = node.create_client(Trigger, "/dual/transfer")
    cli.wait_for_service(timeout_sec=20)
    fut = cli.call_async(Trigger.Request())
    end = time.time() + 15
    while not fut.done() and time.time() < end:
        time.sleep(0.1)
    print("transfer:", fut.result().message if fut.done() else "no response", flush=True)
    if not (fut.done() and fut.result().success):
        return False
    t0, done = time.time(), False
    while time.time() - t0 < timeout:
        if "transfer=done" in status["last"]:
            done = True
            break
        bar_now = bench.object_pose()
        if bar_now is not None:
            print("   transfer t=%4.1f %-28s bar (%.3f, %.3f, %.3f) right-hand offset %.0f mm gap %.3f m" % (
                time.time() - t0, status["last"].split("]")[0] + "]", *bar_now,
                1000 * float(np.linalg.norm(tool_pose(receiver).inverse().act(np.array(bar_now)) - off0)),
                float(np.linalg.norm(tool_pose(receiver).translation - tool_pose(giver).translation))), flush=True)
            print("      " + status["last"].split("]", 1)[-1].strip(), flush=True)
        time.sleep(0.5)
    time.sleep(2.0)
    bar1, r1, g1 = snapshot()
    if bar1 is None:
        print("transfer: no bar pose after the transfer", flush=True)
        return False
    gap1 = float(np.linalg.norm(r1.translation - g1.translation))
    shift = float(np.linalg.norm(r1.inverse().act(np.array(bar1)) - off0))
    drop = float(bar0[2] - bar1[2])
    print("transfer: status %r" % status["last"], flush=True)
    print("transfer: arms %.3f -> %.3f m apart (+%.0f mm); bar moved %.0f mm relative to the %s hand; bar z dropped %.0f mm"
          % (gap0, gap1, 1000 * (gap1 - gap0), 1000 * shift, receiver, 1000 * drop), flush=True)
    ok = done and (gap1 - gap0) >= 0.09 and shift <= 0.02 and drop <= 0.03
    print("transfer: %s" % ("PASS" if ok else "FAIL"), flush=True)
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", type=int, default=91)
    ap.add_argument("--shape", choices=["box", "cylinder"], default="box",
                    help="carried object: a box, or a cylinder lying along the hands' line (radius = --plank-width)")
    ap.add_argument("--contact", action="store_true",
                    help="OnRobot only: add fingertip contact sensors + bridge and gate the handover on them (transfer_use_gripper_state)")
    ap.add_argument("--slow", action="store_true",
                    help="slow, gentle motion: object speed 0.02 m/s, fixed 0.3 s command horizon, slower approach/retreat (so a lagging arm can keep up)")
    ap.add_argument("--sequential", action="store_true",
                    help="one arm at a time: left picks the plank at its centre and lifts, right then takes the end, left lets go")
    ap.add_argument("--gui", action="store_true", help="open the Gazebo window (needs a display); default is headless")
    ap.add_argument("--together", action="store_true",
                    help="both hands grip the slab at once, equally far from its centre, lift it together, carry it forward, then hand over "
                         "(= --pick --pick-simultaneous --slow --transfer, 5 cm slab, 60 N close, relaxed resync)")
    ap.add_argument("--pad-z", type=float, default=None, help="override the distance from tool0 to the pad centre (m) for the selected gripper")
    ap.add_argument("--gripper", default="robotiq_2f_85")
    ap.add_argument("--settle", type=float, default=70.0)
    ap.add_argument("--joint-limits", default="", help="UR joint_limits.yaml for the robot model (efforts scaled up, to test whether the joints saturate while holding the plank)")
    ap.add_argument("--plank-mass", type=float, default=0.2, help="mass of the plank in kg (inertia is kept)")
    ap.add_argument("--bottle", action="store_true", help="bimanual bottle task: the left hand holds the bottle, the right hand grips the cap and twists it in regrasp cycles")
    ap.add_argument("--bottle-only", action="store_true", help="no arms: spawn five bottle variants side by side and log how they tilt (stability test)")
    ap.add_argument("--turns", type=float, default=1.0, help="with --bottle: cap turns needed for success")
    ap.add_argument("--no-bar", action="store_true", help="with --together: same descent, grasp and lift but without spawning the plank (is the arm lag from the payload or from the motion?)")
    ap.add_argument("--object", action="store_true", help="spawn a block between the hands and hold it with both grippers")
    ap.add_argument("--pick", action="store_true", help="pick the block up from the table, carry it and set it back down (implies --object)")
    ap.add_argument("--record-from-grasp", action="store_true", help="with --pick: start saving frames once both grippers hold the plank")
    ap.add_argument("--transfer", action="store_true",
                    help="with --object: after the carry steps call /dual/transfer (the receiver keeps the bar, the other arm "
                         "opens and backs away) and check the bar stayed with the receiver and the arms moved apart")
    ap.add_argument("--transfer-style", choices=["release", "pregrasp"], default="release",
                    help="handover style for --transfer: giver lets go of a shared grasp, or the receiver approaches and grasps first")
    ap.add_argument("--coord-param", action="append", default=[], metavar="NAME:=VALUE",
                    help="extra coordinator ROS parameter, repeatable (e.g. transfer_retreat_distance:=0.02)")
    ap.add_argument("--pick-giver-center", action="store_true",
                    help="with --pick: the left hand grips the plank at its centre, the right hand at 12 cm from it (one hand can hold it alone)")
    ap.add_argument("--pick-simultaneous", action="store_true", help="with --pick: close both grippers at the same moment instead of left first")
    ap.add_argument("--plank-width", type=float, default=0.04, help="with --pick: plank width across the jaws (m)")
    ap.add_argument("--pick-effort", type=float, default=200.0, help="max effort (N) when closing the grippers on the plank in --pick mode")
    ap.add_argument("--command-horizon", type=float, default=None, help="fixed time_from_start (s) for the coordinator's streamed points")
    ap.add_argument("--grip-effort", type=float, default=None,
                    help="gripper_effort parameter for the coordinator (N); default keeps the node's own default")
    ap.add_argument("--block-y", type=float, default=0.098, help="block length between the hands (m)")
    ap.add_argument("--record-dir", default="", help="save /showcase_cam_dual/image frames here (for make_gif.py)")
    args = ap.parse_args()
    if args.together:
        args.pick = args.pick_simultaneous = args.slow = args.transfer = True
        args.plank_width, args.pick_effort = 0.05, 60.0
        args.coord_param.append("resync_threshold:=0.6")
    if args.sequential:
        args.pick = args.pick_giver_center = True
    global CLOSE_POS, FINGER, PAD_SHIFT, SHAPE
    SHAPE = args.shape
    if args.gripper not in GRIPPERS:
        sys.exit(f"--gripper must be one of {sorted(GRIPPERS)}")
    pad, CLOSE_POS, FINGER = GRIPPERS[args.gripper]
    pad = pad if args.pad_z is None else args.pad_z
    PAD_SHIFT = pad - GRIPPERS["robotiq_2f_85"][0]          # the hands sit higher/lower for a longer/shorter finger
    args.coord_param.append(f"gripper_close:={CLOSE_POS}")
    if args.slow:
        args.coord_param += ["max_object_speed:=0.02", "command_horizon:=0.3", "min_move_time:=4.0",
                             "transfer_approach_time:=8.0", "transfer_retreat_time:=8.0"]
    if args.contact:
        if not args.gripper.startswith("onrobot"):
            sys.exit("--contact needs an onrobot gripper (the sensors name the OnRobot finger-tip collisions)")
        args.coord_param.append("transfer_use_gripper_state:=true")
    global PICK_EFFORT
    PICK_EFFORT = args.pick_effort
    os.environ["ROS_DOMAIN_ID"] = str(args.domain)
    env = dict(os.environ, ROS_DOMAIN_ID=str(args.domain), GZ_VERSION="harmonic")
    # ROS nodes started with `ros2 run` use the first python3 on PATH; a virtualenv there has no Pinocchio bindings
    # (the coordinator then dies on import and every service call goes unanswered)
    env.pop("VIRTUAL_ENV", None)
    env["PATH"] = os.pathsep.join(d for d in env.get("PATH", "").split(os.pathsep) if "venv" not in d)
    src = f"source /opt/ros/humble/setup.bash && source {REPO}/install/setup.bash && "

    import pinocchio as pin
    import rclpy
    import tf2_ros
    from builtin_interfaces.msg import Duration
    from geometry_msgs.msg import PoseStamped
    from rclpy.node import Node
    from std_srvs.srv import Trigger
    from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint
    from ur_dual_coordination.controller import reach_poses
    from ur_dual_coordination.kinematics import ARM_JOINTS, DualArm
    import benchmark_grippers as bench

    xml = subprocess.run(["bash", "-c", src + f"xacro {REPO}/moveit_config/config/dual_ur.urdf.xacro gripper:={args.gripper}"],
                         capture_output=True, text=True, check=True).stdout
    dual = DualArm(xml)
    q0 = dual.q_from_dict({f"{s}_{j}": v for s in ("left", "right") for j, v in (
        ("shoulder_lift_joint", -1.2), ("elbow_joint", 1.6), ("wrist_1_joint", -1.9), ("wrist_2_joint", -1.57))})
    # Hands 12 cm apart for the bare coordination test; with a bar the fingers point inward ~145 mm, so the tool
    # flanges sit 40 cm apart and the pads meet the bar's two ends.
    HALF_GAP = (0.20 + PAD_SHIFT) if args.object else 0.06      # side grasp: flanges sit one finger length beyond each end of the bar
    left = pin.SE3(np.column_stack([[1, 0, 0], np.cross([0, -1, 0], [1, 0, 0]), [0, -1, 0]]), np.array([0.20, HALF_GAP, 0.25]))
    right = pin.SE3(np.column_stack([[1, 0, 0], np.cross([0, 1, 0], [1, 0, 0]), [0, 1, 0]]), np.array([0.20, -HALF_GAP, 0.25]))
    if args.pick:
        args.object = True
        # Top-down grasp of the two ends of a plank (6 wide x 40 long x 10 tall cm) lying on the table: tool z points down, the fingertips
        # reach ~14.5 cm past tool0, so tool0 is 20.5 cm above the table to grip the plank's top 4 cm.
        dual.lower = np.maximum(dual.lower, -3.0)       # the sim controller rejects trajectories beyond +-pi
        dual.upper = np.minimum(dual.upper, 3.0)
        r_down = np.column_stack([[0, 1, 0], [1, 0, 0], [0, 0, -1]])   # fingers close along world x, across the plank

        def hands(z):
            left_y = 0.0 if args.pick_giver_center else PICK_Y      # giver holds the plank at its centre of mass: no tilting torque
            return (pin.SE3(r_down, np.array([0.20, left_y, z])), pin.SE3(r_down, np.array([0.20, -PICK_Y, z])))
        q_pre, el, er = reach_poses(dual, q0, *hands(0.34 + PAD_SHIFT), iterations=800, q_ref=q0, posture_gain=0.3)
        print(f"hover pose residual {el:.1e}, {er:.1e}", flush=True)
        # straight-down descent in small warm-started steps so no joint (the wrist above all) makes a big turn next to the plank
        q_way, q_cur = [], q_pre
        for z in np.linspace(0.34 + PAD_SHIFT, PICK_Z + PAD_SHIFT, 5)[1:]:
            q_cur, el, er = reach_poses(dual, q_cur, *hands(z), iterations=300, q_ref=q0, posture_gain=0.3)
            q_way.append(q_cur)
        q_meet = q_way[-1]
        left, right = hands(PICK_Z + PAD_SHIFT)
    else:
        q_meet, el, er = reach_poses(dual, q0, left, right)
    print(f"meeting pose found (residual {el:.1e}, {er:.1e})", flush=True)

    (REPO / "logs").mkdir(exist_ok=True)
    sim = subprocess.Popen(["bash", "-c", src + f"exec ros2 launch ur_gazebo dual_ur.gazebo.launch.py use_gazebo_gui:={'true' if args.gui else 'false'} "
                            f"use_rviz:=false use_move_group:=false gripper:={args.gripper}" + (" fingertip_contact:=true" if args.contact else "") + (f" joint_limit_params:={args.joint_limits}" if args.joint_limits else "")], env=env,
                           stdout=open(REPO / "logs" / "dual_sim.log", "w"), stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    time.sleep(args.settle)
    coord = subprocess.Popen(["bash", "-c", src + "exec ros2 run ur_dual_coordination coordinator_node.py --ros-args -p transfer_style:=" + args.transfer_style + (f" -p gripper_effort:={args.grip_effort}" if args.grip_effort else "") + (f" -p command_horizon:={args.command_horizon}" if args.command_horizon else "") + "".join(f" -p {x}" for x in args.coord_param)],
                             env=env, stdout=open(REPO / "logs" / "dual_coord.log", "w"), stderr=subprocess.STDOUT,
                             preexec_fn=os.setsid)
    rclpy.init()
    node = Node("dual_sim_test")
    ex = rclpy.executors.SingleThreadedExecutor()
    ex.add_node(node)
    spin_thread = threading.Thread(target=ex.spin, daemon=True)
    spin_thread.start()
    buf = tf2_ros.Buffer()
    tf2_ros.TransformListener(buf, node)
    bridge = None
    if args.record_dir:
        import cv2
        from sensor_msgs.msg import Image
        Path(args.record_dir).mkdir(parents=True, exist_ok=True)
        bridge = subprocess.Popen(["bash", "-c", src + "exec ros2 run ros_gz_image image_bridge /showcase_cam_dual/image"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=os.setsid)
        cam = {}
        node.create_subscription(Image, "/showcase_cam_dual/image", lambda m: cam.update(img=m), 2)

        rec_on = threading.Event()
        if not args.record_from_grasp:
            rec_on.set()

        def record():
            n = 0
            rec_on.wait()
            while True:
                m = cam.pop("img", None)
                if m is not None:
                    im = np.frombuffer(m.data, np.uint8).reshape(m.height, m.width, -1)
                    cv2.imwrite(f"{args.record_dir}/f{n:05d}.png", cv2.cvtColor(im, cv2.COLOR_RGB2BGR))
                    n += 1
                time.sleep(0.4)
        threading.Thread(target=record, daemon=True).start()
    pubs = {s: node.create_publisher(JointTrajectory, f"/{s}_arm_controller/joint_trajectory", 10) for s in ("left", "right")}
    target_pub = node.create_publisher(PoseStamped, "/dual/object_target", 10)
    from std_msgs.msg import String
    status = {"last": ""}
    node.create_subscription(String, "/dual/status", lambda m: status.update(last=m.data), 10)

    def tool_pose(side):
        t = buf.lookup_transform("world", f"{side}_tool0", rclpy.time.Time()).transform
        return pin.SE3(pin.Quaternion(t.rotation.w, t.rotation.x, t.rotation.y, t.rotation.z).matrix(),
                       np.array([t.translation.x, t.translation.y, t.translation.z]))

    send_bias = [0.0]       # joint-space offset subtracted from every command (set by the bottle task's sag correction)

    def send(q, secs):
        for side, cols in (("left", dual.left_cols), ("right", dual.right_cols)):
            m = JointTrajectory()
            m.joint_names = [f"{side}_{j}" for j in ARM_JOINTS]
            p = JointTrajectoryPoint()
            p.positions = [float(q[c] - send_bias[0][c] if hasattr(send_bias[0], '__len__') else q[c]) for c in cols]
            p.time_from_start = Duration(sec=int(secs))
            m.points = [p]
            pubs[side].publish(m)

    from sensor_msgs.msg import JointState
    js = JS
    node.create_subscription(JointState, "/joint_states", lambda m: js.update(zip(m.name, m.position)), 5)

    def wait_q(q, timeout=150.0, tol=0.03):
        """Block until both arms are within tol rad of q (the sim can run well below real time while recording)."""
        end = time.time() + timeout
        while time.time() < end:
            errs = {f"{side}_{j}": abs(js.get(f"{side}_{j}", 1e3) - float(q[c] - (send_bias[0][c] if hasattr(send_bias[0], "__len__") else 0.0)))
                    for side, cols in (("left", dual.left_cols), ("right", dual.right_cols)) for j, c in zip(ARM_JOINTS, cols)}
            err = max(errs.values())
            if err < tol:
                return True
            time.sleep(0.5)
        worst = max(errs, key=errs.get)
        print("   (timeout waiting for the arms, worst joint %s off by %.2f rad)" % (worst, err), flush=True)
        return False

    def go_to(q, what, attempts=3, targets=None):
        """Send both arms to q and wait for them; resend if they stall, give up (raise) if they never arrive."""
        for attempt in range(attempts):
            for _ in range(3):
                send(q, 8)
                time.sleep(1.0)
            if wait_q(q, timeout=120.0, tol=0.1):
                return
            print(f"   {what}: attempt {attempt + 1} stalled, resending", flush=True)
            if targets is not None:       # where the hands really are against where they were sent (a contact stall shows up here)
                for side, tgt in zip(("left", "right"), targets):
                    err = tool_pose(side).translation - tgt.translation
                    print(f"      {side} hand off by x {1000 * err[0]:+.0f} y {1000 * err[1]:+.0f} z {1000 * err[2]:+.0f} mm", flush=True)
        raise RuntimeError(f"arms never reached the {what}")

    def run_sequential():
        """One arm moves at a time: the left hand picks the plank at its centre and lifts it alone, then the right hand
        comes down onto the plank end and closes, then the left opens and backs up. No coordinator is used."""
        high, low, lift = 0.34 + PAD_SHIFT, PICK_Z + PAD_SHIFT, 0.12
        q_cur = q_pre

        def move(zl, zr, what):
            nonlocal q_cur
            q_cur, _, _ = reach_poses(dual, q_cur, pin.SE3(r_down, np.array([0.20, 0.0, zl])),
                                      pin.SE3(r_down, np.array([0.20, -PICK_Y, zr])), iterations=300, q_ref=q0, posture_gain=0.3)
            go_to(q_cur, what)

        def report(label):
            log_plank(label)
            return bench.object_pose()

        import benchmark_grippers as bench
        bench.OBJECT = "carry_bar"
        move(high, high + lift, "right arm waits above")
        for z in np.linspace(high, low, 5)[1:]:
            move(z, high + lift, "left descends")
        close_grippers(node, sides=("left",))
        report("left closed")
        for z in np.linspace(low, low + lift, 5)[1:]:
            move(z, high + lift, "left lifts alone")
        lifted = report("left lifted")
        if lifted is None or lifted[2] < 1.015 + 0.052 + 0.07:
            print("sequential: FAIL, the left hand did not lift the plank", flush=True)
            return 1
        for z in np.linspace(high + lift, low + lift, 5)[1:]:
            move(low + lift, z, "right comes down")
        close_grippers(node, sides=("right",))
        time.sleep(2.0)
        report("right closed")
        close_grippers(node, position=0.0, sides=("left",))
        time.sleep(2.0)
        before = report("left opened")
        offset0 = tool_pose("right").inverse().act(np.array(before))
        for z in np.linspace(low + lift, low + lift + 0.12, 4)[1:]:
            move(z, low + lift, "left backs up")
        time.sleep(3.0)
        after = report("after left left")
        slip = float(np.linalg.norm(tool_pose("right").inverse().act(np.array(after)) - offset0))
        drop = float(before[2] - after[2])
        ok = slip < 0.02 and drop < 0.03 and after[2] > 1.015 + 0.052 + 0.05
        print("sequential: bar moved %.0f mm in the right hand, dropped %.0f mm, now at z %.3f -> %s" % (
            1000 * slip, 1000 * drop, after[2], "PASS" if ok else "FAIL"), flush=True)
        return 0 if ok else 1

    def run_bottle():
        """Left hand grips the bottle body from the side, right hand grips the cap from above; the right wrist then turns
        the cap, opens, turns back, closes, and repeats until the cap has turned --turns times (or cycles run out)."""
        import math
        dual.lower = np.maximum(dual.lower, -3.0)       # the sim controller rejects trajectories beyond +-pi
        dual.upper = np.minimum(dual.upper, 3.0)
        pad = 0.14 + PAD_SHIFT
        # No stand: the bottle is 14 cm tall and the left hand grips it 11 cm up, which keeps the left wrist_1 joint 2.4 cm above the
        # work table (gripped low it sat inside the table and the elbow stalled). A bottle on a stand tipped over by itself in sim.
        tz, bx, by, body_mid, cap_mid = 0.04, 0.25, -0.15, 0.11, 0.155   # table top in the dual-arm frame (table top is world 1.055 m)
        # Left grip: approach along -y, jaws close along world x. Rolled 180 deg about the approach axis and tilted 20 deg down: the
        # plain roll-0 side approach is out of reach for the left UR3 (static IK scan: 1.5-1.7 rad orientation error at every standoff,
        # the hand then stalled 50-74 mm off the bottle). Roll 180 + tilt 20 solves to ~2 mm and 0.00 rad. Jaws still close along x,
        # so they still clamp the vertical bottle from the sides.
        def _rx(a):
            c, s = math.cos(a), math.sin(a)
            return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])
        r_left = _rx(math.radians(20.0)) @ np.column_stack([[0, 0, -1], [1, 0, 0], [0, -1, 0]]) @ np.diag([-1.0, -1.0, 1.0])
        r_cap = np.column_stack([[0, -1, 0], [-1, 0, 0], [0, 0, -1]])    # top-down, jaws close along world x, wrist_3 near +0.7 (room to twist)

        def left_tool(gx, gy, gz, standoff):
            """tool0 pose that puts the left pads at the grip point (gx, gy, gz), backed off `standoff` along +y."""
            return pin.SE3(r_left, np.array([gx, gy + standoff, gz]) - pad * r_left[:, 2])

        def hands(standoff, cap_up):
            return (left_tool(bx, by, tz + body_mid, standoff),
                    pin.SE3(r_cap, np.array([bx, by, tz + cap_mid + pad + cap_up])))

        q_cur, el, er = reach_poses(dual, q0, *hands(0.10, 0.05), iterations=800, q_ref=q0, posture_gain=0.3)
        if el > 5e-3 or er > 5e-3:      # a cold solve here lands in a folded branch: start from a pose that solves cleanly
            # seed from the old roll-0 left orientation (position reachable, orientation not): it lands the arm in the branch from which
            # the rolled grip solves (static scan: seeding with the rolled pose itself stays at a 0.6 residual)
            r_seed = np.column_stack([[0, 0, -1], [1, 0, 0], [0, -1, 0]])
            q_base, _, _ = reach_poses(dual, q0, pin.SE3(r_seed, np.array([0.25, -0.12 + pad + 0.10, 0.11])),
                                       pin.SE3(r_cap, np.array([0.25, -0.12, 0.07 + 0.095 + pad + 0.05])), iterations=800, q_ref=q0, posture_gain=0.3)
            q_cur, el, er = reach_poses(dual, q_base, *hands(0.10, 0.05), iterations=800, q_ref=q0, posture_gain=0.3)
        print(f"bottle hover pose residual {el:.1e}, {er:.1e}", flush=True)
        go_to(q_cur, "hover pose")
        gz_create(bottle_sdf(bx, by, 1.055 + 0.002))
        for t in (0.3, 1.0, 2.0):
            time.sleep(t)
            print(f"   bottle {t:.1f}s after spawn (wanted {bx:.2f} {by:.2f} {1.055:.3f}): {bottle_pose_str()}", flush=True)
        def settle(timeout=90.0, quiet=2.0):
            """Wait until no joint has moved more than 1 mrad for `quiet` seconds (the arm has come to rest, wherever that is)."""
            end, last, since = time.time() + timeout, dict(js), time.time()
            while time.time() < end:
                time.sleep(0.5)
                if max(abs(js.get(k, 0.0) - v) for k, v in last.items()) > 1e-3:
                    last, since = dict(js), time.time()
                elif time.time() - since > quiet:
                    return True
            return False

        jbias = np.zeros_like(q0)      # measured minus commanded joint angle: the left arm sags ~0.07-0.09 rad under its own weight

        def measured_q():
            q = q_cur.copy()
            for sd, cols in (("left", dual.left_cols), ("right", dual.right_cols)):
                for j, c in zip(ARM_JOINTS, cols):
                    q[c] = js.get(f"{sd}_{j}", q[c])
            return q

        def servo_go(standoff, cap_up, what, rounds=3):
            """Move there, let the arms come to rest, measure the joint-space sag, command the opposite, repeat. The position
            interface is a velocity servo of finite stiffness, so a load (the stretched-out left arm) leaves a steady angle error."""
            nonlocal q_cur, jbias
            for r in range(rounds):
                want = hands(standoff, cap_up)
                q_ik, _, _ = reach_poses(dual, q_cur, *want, iterations=300, q_ref=q0, posture_gain=0.3)
                send_bias[0] = jbias
                for _ in range(3):
                    send(q_ik, 8)
                    time.sleep(1.0)
                settle()
                jbias = jbias + (measured_q() - q_ik)
                q_cur = q_ik
                for sd in ("left", "right"):
                    err = tool_pose(sd).translation - want[0 if sd == "left" else 1].translation - np.array([0.0, 0.0, 1.015])
                    print(f"   {what} round {r + 1}: {sd} hand off by {1000 * np.linalg.norm(err):.0f} mm", flush=True)

        servo_go(0.10, 0.05, "hover correction")
        for st in np.linspace(0.10, 0.0, 4)[1:]:
            servo_go(st, 0.05, "left approaches the bottle", rounds=2)
        close_grippers(node, sides=("left",))
        print("   left hand holds the bottle", flush=True)
        for up in np.linspace(0.05, 0.0, 3)[1:]:
            servo_go(0.0, up, "right descends onto the cap", rounds=2)
        close_grippers(node, sides=("right",))
        print("   right hand holds the cap", flush=True)
        col = dual.col["right_wrist_3_joint"]
        a0 = cap_angle() or 0.0
        need = 2 * math.pi * args.turns
        room_up, room_down = dual.upper[col] - q_cur[col], q_cur[col] - dual.lower[col]
        sign = 1.0 if room_up >= room_down else -1.0
        delta = sign * min(2.5, max(room_up, room_down) - 0.05)
        for cycle in range(1, 13):
            q_turn = q_cur.copy()
            q_turn[col] += delta
            go_to(q_turn, f"cycle {cycle}: twist")
            time.sleep(1.0)
            a = cap_angle()
            turned = None if a is None else abs(a - a0)
            print(f"   cycle {cycle}: cap turned {None if turned is None else round(turned, 2)} of {need:.2f} rad (hand turned {abs(delta):.2f})", flush=True)
            if turned is not None and turned >= 0.9 * need:
                print(f"bottle: cap turned {turned:.2f} rad in {cycle} cycles -> PASS", flush=True)
                return 0
            # Open, lift the hand clear of the cap, turn back (servo_go re-solves to the original wrist angle), come down, close.
            # Turning back with the fingers still around the cap dragged it back: run 3 went 4.05 -> 2.51 rad and then never moved again.
            def log_state(tag):
                w = measured_q()[col]
                print(f"      cycle {cycle} {tag}: cap {cap_angle()}, right wrist_3 {w:+.2f} rad, right hand z {tool_pose('right').translation[2]:.3f}", flush=True)
            log_state("after twist")
            close_grippers(node, position=0.0, sides=("right",))       # open
            time.sleep(1.0)
            log_state("opened")
            servo_go(0.0, 0.04, f"cycle {cycle}: lift and turn back", rounds=1)
            log_state("lifted, turned back")
            servo_go(0.0, 0.0, f"cycle {cycle}: descend onto the cap", rounds=1)
            close_grippers(node, sides=("right",))
            time.sleep(1.0)
            log_state("regripped")
        a = cap_angle()
        print(f"bottle: cap turned {None if a is None else round(abs(a - a0), 2)} of {need:.2f} rad -> FAIL", flush=True)
        return 1

    def _sig(signum, _frame):
        print(f"received signal {signum}", flush=True)
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)       # rclpy's own SIGINT handler shuts the context down without a word
    signal.signal(signal.SIGHUP, _sig)
    result = {}
    try:
        t_end = time.time() + 40
        while time.time() < t_end:
            try:
                tool_pose("left"), tool_pose("right")
                break
            except Exception:       # noqa: BLE001
                time.sleep(1.0)
        for stale in ("red_box", "carry_bar", "bottle", "bottle_stand"):       # the world's own prop(s): the test spawns its object where it needs it
            subprocess.run(["gz", "service", "-s", "/world/default/remove", "--reqtype", "gz.msgs.Entity", "--reptype", "gz.msgs.Boolean",
                            "--timeout", "5000", "--req", f'name: "{stale}" type: MODEL'], check=False, capture_output=True)
        if args.bottle_only:
            import re
            variants = [("v_a", dict(), 0.07), ("v_b", dict(), 0.0), ("v_c", dict(r=0.035, cap_mass=0.1), 0.07),
                        ("v_d", dict(cap_mass=0.1), 0.07), ("v_e", dict(fixed_cap=True), 0.07)]
            for k, (nm, kw, st) in enumerate(variants):
                y = -0.30 + 0.15 * k
                if st:
                    gz_create('<sdf version="1.9"><model name="%s_stand"><static>true</static><pose>0.25 %f %f 0 0 0</pose><link name="l">'
                              '<collision name="c"><geometry><box><size>0.10 0.10 %f</size></box></geometry></collision>'
                              '<visual name="v"><geometry><box><size>0.10 0.10 %f</size></box></geometry><material>%s</material></visual>'
                              '</link></model></sdf>' % (nm, y, 1.055 + st / 2, st, st, STAND))
                gz_create(bottle_sdf(0.25, y, 1.055 + st + 0.002, name=nm, **kw))
            for t in (0.5, 1.5, 3.0, 5.0, 10.0):
                time.sleep(max(0.0, t - (0.0 if t == 0.5 else prev)))
                prev = t
                row = []
                for nm, _, _ in variants:
                    m = re.search(r"\[([-0-9. e]+)\]\s*\[([-0-9. e]+)\]", bottle_pose_str(nm))
                    row.append(nm + " " + (m.group(2).replace("  ", " ")[:28] if m else "n/a"))
                print(f"   t={t:4.1f}s  " + " | ".join(row), flush=True)
            return 0
        if args.bottle:
            try:
                return run_bottle()
            except BaseException as exc:       # noqa: BLE001 - the silent exits had no trace at all
                import traceback
                print(f"bottle: aborted by {type(exc).__name__}: {exc}", flush=True)
                traceback.print_exc()
                return 1
        if args.pick:
            print("sending both arms above the plank", flush=True)
            go_to(q_pre, "hover pose")
            hover_mid = (tool_pose("left").translation if args.pick_giver_center
                         else 0.5 * (tool_pose("left").translation + tool_pose("right").translation))
            # spawn the plank right under the hands as they actually are (they sit up to ~2 cm off the commanded x)
            if not args.no_bar:
                gz_create(bar_sdf(hover_mid[0], hover_mid[1], 1.015 + 0.052, 0.32, args.plank_width, 0.10, args.plank_mass))
            time.sleep(2.0)
        if args.sequential:
            return run_sequential()
        print("sending both arms to the meeting pose", flush=True)
        if args.pick:
            for k, qw in enumerate(q_way):
                go_to(qw, "descent step %d of %d" % (k + 1, len(q_way)))
                log_plank("descent step %d" % (k + 1), 0.5 * (tool_pose("left").translation + tool_pose("right").translation))
        else:
            for _ in range(3):
                send(q_meet, 8)
                time.sleep(1.0)
            time.sleep(10)
        goalL, goalR = tool_pose("left"), tool_pose("right")
        print("meeting pose errors (mm): left %.1f right %.1f" % (
            1000 * np.linalg.norm(goalL.translation - left.translation), 1000 * np.linalg.norm(goalR.translation - right.translation)), flush=True)
        if args.pick:
            # one arm takes the plank first, the other joins, then the coordinator moves it
            log_plank("before grasp")
            if args.pick_simultaneous:
                close_grippers(node, sides=("left", "right"))
                print("both grippers closed together", flush=True)
                log_plank("left closed")
            else:
                close_grippers(node, sides=("left",))
                print("left gripper holds the plank", flush=True)
                log_plank("left closed")
                close_grippers(node, sides=("right",))
            print("right gripper joined", flush=True)
            log_plank("both closed")
            time.sleep(2.0)
            if bridge is not None:
                cam.pop("img", None)
                rec_on.set()
        elif args.object:
            hold_bar(node, goalL, goalR, args.block_y)
        cli = node.create_client(Trigger, "/dual/grasp")
        cli.wait_for_service(timeout_sec=20)
        fut = cli.call_async(Trigger.Request())
        end = time.time() + 15
        while not fut.done() and time.time() < end:
            time.sleep(0.1)
        print("grasp:", fut.result().message if fut.done() else "no response", flush=True)
        time.sleep(3.0)     # let the grip settle before taking the reference relative pose
        rel0 = tool_pose("left").inverse() * tool_pose("right")
        mid0 = 0.5 * (tool_pose("left").translation + tool_pose("right").translation)
        steps = [("lift 6 cm", [0, 0, 0.06]), ("forward 6 cm", [0.06, 0, 0]), ("sideways 6 cm", [0, 0.06, 0]),
                 ("back to start", [0.0, 0.0, 0.0])]
        if args.pick and args.transfer:
            # hand over in the air: lift well clear of the table and skip the return, so a dropped plank is a clear fall
            steps = [("lift 12 cm", [0, 0, 0.12])] + ([("forward 6 cm", [0.06, 0, 0])] if args.together else [])
        mid = mid0.copy()
        for name, delta in steps:
            goal = mid0 + np.array(delta) if name == "back to start" else mid + np.array(delta)
            msg = PoseStamped()
            msg.header.frame_id = "world"
            msg.pose.position.x, msg.pose.position.y, msg.pose.position.z = [float(v) for v in goal]
            msg.pose.orientation.w = 1.0
            # object frame orientation: whatever it was at grasp, so send the current object orientation
            Lp = tool_pose("left")
            qn = pin.Quaternion(Lp.rotation)
            msg.pose.orientation.x, msg.pose.orientation.y, msg.pose.orientation.z, msg.pose.orientation.w = qn.x, qn.y, qn.z, qn.w
            worst = 0.0
            target_pub.publish(msg)
            t0 = time.time()
            # Sideways/return used to stop 27–65 mm short under a hard 14 s wall;
            # wait for the midpoint to arrive (2 mm) with a longer budget.
            step_timeout = 90.0 if args.pick else 45.0
            while time.time() - t0 < step_timeout:
                rel = tool_pose("left").inverse() * tool_pose("right")
                d = float(np.linalg.norm((rel0.inverse() * rel).translation))
                worst = max(worst, d)
                if args.object and name == "lift 6 cm" and int(10 * (time.time() - t0)) % 20 == 0:
                    print("   t=%4.1f drift %.1f mm  left z %.3f right z %.3f  left y %.3f right y %.3f" % (
                        time.time() - t0, 1000 * d, tool_pose("left").translation[2], tool_pose("right").translation[2],
                        tool_pose("left").translation[1], tool_pose("right").translation[1]), flush=True)
                if args.pick and int(10 * (time.time() - t0)) % 10 == 0 and abs(time.time() - t0 - round(time.time() - t0)) < 0.06:
                    print("   %s t=%4.1f fingers L %.3f R %.3f | %s" % (name, time.time() - t0, JS.get("left_" + FINGER, float("nan")),
                          JS.get("right_" + FINGER, float("nan")), status["last"][:170]), flush=True)
                time.sleep(0.1)
                mid_now = 0.5 * (tool_pose("left").translation + tool_pose("right").translation)
                if time.time() - t0 > (4.0 if args.pick else 2.0) and np.linalg.norm(mid_now - goal) < 0.002:
                    break
            mid = 0.5 * (tool_pose("left").translation + tool_pose("right").translation)
            print("   coordinator status:", status["last"], flush=True)
            err = float(np.linalg.norm(mid - goal))
            result[name] = (err, worst)
            if args.pick:
                log_plank(name, mid + np.array([0.0, 0.0, 0.0]))
            print(f"{name:15s} object midpoint error {1000 * err:6.1f} mm | worst hand-to-hand drift {1000 * worst:6.1f} mm", flush=True)
            if args.pick:
                fl, fr = JS.get("left_" + FINGER, float("nan")), JS.get("right_" + FINGER, float("nan"))
                shut = 0.97 * CLOSE_POS      # a finger this far closed has nothing between its pads
                lost = [side for side, f in (("left", fl), ("right", fr)) if f >= shut]
                if len(lost) == 2:
                    print(f"   FAILURE MODE [{name}]: both hands closed on nothing, the object was lost", flush=True)
                elif lost:
                    print(f"   FAILURE MODE [{name}]: the {lost[0]} hand lost the object (finger {max(fl, fr):.2f} = fully closed), "
                          f"the {'right' if lost[0] == 'left' else 'left'} hand still holds it", flush=True)
                elif worst > 0.05:
                    print(f"   FAILURE MODE [{name}]: both hands still grip but drifted {1000 * worst:.0f} mm apart "
                          "(the object is slipping or twisting in the jaws)", flush=True)
        if args.transfer:
            transfer_ok = run_transfer_check(node, tool_pose, status, bench)
            result["transfer"] = (0.0 if transfer_ok else 1.0, 0.0)
        if args.pick:
            rel = node.create_client(Trigger, "/dual/release")
            rel.wait_for_service(timeout_sec=10)
            f = rel.call_async(Trigger.Request())
            time.sleep(1.0)
            close_grippers(node, 0.0)
            for _ in range(3):
                send(q_pre, 8)
                time.sleep(1.0)
            wait_q(q_pre)
            print("block set down, grippers open, arms backed off", flush=True)
    finally:
        for p in (bridge, coord, sim):
            if p is None:
                continue
            for sig in (signal.SIGINT, signal.SIGKILL):
                try:
                    os.killpg(os.getpgid(p.pid), sig)
                    p.wait(timeout=20)
                    break
                except (subprocess.TimeoutExpired, ProcessLookupError):
                    continue
        bench.stop_sim([])
        # stop the spinning thread before rclpy shuts down: a daemon thread still inside rclcpp at interpreter exit
        # aborts with 'terminate called without an active exception' (rc 134) after the result has been printed
        ex.shutdown()
        spin_thread.join(timeout=5.0)
        rclpy.shutdown()
    if args.transfer and result.get("transfer", (1.0, 0.0))[0] != 0.0:
        return 1
    return 0 if result else 1


if __name__ == "__main__":
    sys.exit(main())
