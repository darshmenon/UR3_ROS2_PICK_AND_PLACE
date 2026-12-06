#!/usr/bin/env python3
"""Drop a box into the UR3's path while a trajectory is executing and log how the arm reacts.

Start the single-arm sim first (own terminal), e.g. ros2 launch ur_gazebo ur.gazebo.launch.py, then:

    python3 testing/obstacle_midexec_demo.py                 # baseline: no guard, shows what happens today
    python3 testing/obstacle_midexec_demo.py --guard         # cancel the trajectory when contact is detected

The script moves joints shoulder_pan / shoulder_lift by --delta rad over --duration s through
/arm_controller/follow_joint_trajectory. At --spawn-frac of the duration it reads the tool0 pose and velocity from tf and
creates a static box --lead s ahead of the tool along its motion (gz service, world "default"). It then logs the
tracking error (actual - desired) and /ft/arm_contact_detected until the goal ends, prints a summary and writes a CSV
to testing/_out/. The box is removed at the end. Use sim time: the script follows /clock.

Contact is declared when the tracking error on any joint exceeds --err-thresh rad or /ft/arm_contact_detected is true
(run ur_force_control wrench_estimator.launch.py for the latter; the error check works without it).
"""
import argparse
import csv
import subprocess
import time
from pathlib import Path

import rclpy
from builtin_interfaces.msg import Duration
from control_msgs.action import FollowJointTrajectory
from control_msgs.msg import JointTrajectoryControllerState
from rclpy.action import ActionClient
from rclpy.node import Node
from sensor_msgs.msg import JointState
from std_msgs.msg import Bool
from tf2_ros import Buffer, TransformListener
from trajectory_msgs.msg import JointTrajectoryPoint

JOINTS = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]
OBSTACLE = "midexec_obstacle"
OUT = Path(__file__).resolve().parent / "_out"


def gz_box_sdf(size, x, y, z):
    return (f'<sdf version="1.9"><model name="{OBSTACLE}"><static>true</static><pose>{x} {y} {z} 0 0 0</pose>'
            f'<link name="l"><collision name="c"><geometry><box><size>{size} {size} {size}</size></box></geometry></collision>'
            f'<visual name="v"><geometry><box><size>{size} {size} {size}</size></box></geometry>'
            f'<material><ambient>1 0 0 1</ambient><diffuse>1 0 0 1</diffuse></material></visual></link></model></sdf>')


def gz_call(service, reqtype, req):
    r = subprocess.run(["gz", "service", "-s", service, "--reqtype", reqtype, "--reptype", "gz.msgs.Boolean",
                        "--timeout", "3000", "--req", req], capture_output=True, text=True)
    return "true" in r.stdout


class Demo(Node):
    def __init__(self, a):
        super().__init__("obstacle_midexec_demo", parameter_overrides=[rclpy.parameter.Parameter(
            "use_sim_time", rclpy.Parameter.Type.BOOL, True)])
        self.a = a
        self.q = None
        self.err = [0.0] * 6
        self.contact = False
        self.create_subscription(JointState, "/joint_states", self._js, 10)
        for topic in ("/arm_controller/state", "/arm_controller/controller_state"):  # name differs between ROS releases
            self.create_subscription(JointTrajectoryControllerState, topic, self._st, 10)
        self.create_subscription(Bool, "/ft/arm_contact_detected", lambda m: setattr(self, "contact", m.data), 10)
        self.tf = Buffer()
        self.tfl = TransformListener(self.tf, self)
        self.ac = ActionClient(self, FollowJointTrajectory, "/arm_controller/follow_joint_trajectory")

    def _js(self, m):
        d = dict(zip(m.name, m.position))
        if all(j in d for j in JOINTS):
            self.q = [d[j] for j in JOINTS]

    def _st(self, m):
        n = dict(zip(m.joint_names, m.error.positions))
        self.err = [n.get(j, 0.0) for j in JOINTS]

    def spin_for(self, s):
        end = self.get_clock().now().nanoseconds + int(s * 1e9)
        while rclpy.ok() and self.get_clock().now().nanoseconds < end:
            rclpy.spin_once(self, timeout_sec=0.02)

    def tool(self):
        t = self.tf.lookup_transform("world", "tool0", rclpy.time.Time()).transform.translation
        return (t.x, t.y, t.z)

    def now_s(self):
        return self.get_clock().now().nanoseconds * 1e-9

    def run(self):
        a = self.a
        while self.q is None or not self.ac.wait_for_server(timeout_sec=0.1):
            rclpy.spin_once(self, timeout_sec=0.1)
        self.spin_for(1.0)
        wall0 = time.time()
        while rclpy.ok() and time.time() - wall0 < 30:       # tf needs a moment after the sim starts
            try:
                self.tool()
                break
            except Exception:
                rclpy.spin_once(self, timeout_sec=0.1)
        else:
            print("tf world -> tool0 never became available")
            return
        q0 = list(self.q)
        q1 = list(q0)
        q1[0] += a.delta
        q1[1] += a.delta
        pt = JointTrajectoryPoint(positions=q1, time_from_start=Duration(sec=int(a.duration), nanosec=int((a.duration % 1) * 1e9)))
        goal = FollowJointTrajectory.Goal()
        goal.trajectory.joint_names = JOINTS
        goal.trajectory.points = [pt]
        t_start = self.now_s()
        gh_f = self.ac.send_goal_async(goal)
        rclpy.spin_until_future_complete(self, gh_f)
        gh = gh_f.result()
        if not gh.accepted:
            print("goal rejected")
            return
        res_f = gh.get_result_async()

        rows, spawned, t_spawn, t_contact, t_cancel, p_prev = [], False, None, None, None, None
        p_prev = (self.now_s(), self.tool())
        gz_ok = False
        wall_start = time.time()
        while rclpy.ok() and not res_f.done():
            rclpy.spin_once(self, timeout_sec=0.02)
            t = self.now_s() - t_start
            if not spawned and t >= a.spawn_frac * a.duration:
                t1, p1 = self.now_s(), self.tool()
                dt = max(t1 - p_prev[0], 1e-3)
                v = [(p1[i] - p_prev[1][i]) / dt for i in range(3)]
                ahead = [p1[i] + v[i] * a.lead for i in range(3)]
                gz_ok = gz_call("/world/default/create", "gz.msgs.EntityFactory",
                                'sdf: "%s"' % gz_box_sdf(a.size, *ahead).replace('"', '\\"'))
                spawned, t_spawn = True, t
                print(f"t={t:.2f}s box {'spawned' if gz_ok else 'SPAWN FAILED'} at {[round(x, 3) for x in ahead]}")
            elif not spawned:
                p_prev = (self.now_s(), self.tool())
            emax = max(abs(e) for e in self.err)
            hit = spawned and t_contact is None and (emax > a.err_thresh or self.contact)
            if hit:
                t_contact = t
                print(f"t={t:.2f}s contact: max tracking error {emax:.3f} rad, wrench flag {self.contact}")
            if a.guard and hit and t_cancel is None:
                t_cancel = t
                gh.cancel_goal_async()
                print(f"t={t:.2f}s guard: trajectory cancelled")
            rows.append([round(t, 3), int(spawned), round(emax, 4), int(self.contact)] + [round(x, 4) for x in self.q])
            if t > a.duration + 5 or time.time() - wall_start > 6 * a.duration + 30:
                break

        self.spin_for(1.0)
        res = res_f.result() if res_f.done() else None
        code = res.result.error_code if res else None
        q_end = list(self.q)
        goal_dist = max(abs(q_end[i] - q1[i]) for i in range(6))
        emax_all = max((r[2] for r in rows), default=0.0)
        print("\nsummary")
        print(f"  mode              {'guard' if a.guard else 'baseline (no guard)'}")
        print(f"  box spawned       {spawned and gz_ok}  (t={t_spawn})")
        print(f"  contact detected  {t_contact}")
        print(f"  cancelled at      {t_cancel}")
        print(f"  controller result {code} (0 = SUCCESSFUL)")
        print(f"  peak track error  {emax_all:.3f} rad")
        print(f"  final dist to goal {goal_dist:.3f} rad")
        OUT.mkdir(exist_ok=True)
        f = OUT / f"obstacle_midexec_{'guard' if a.guard else 'baseline'}_{time.strftime('%H%M%S')}.csv"
        with open(f, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["t", "box_present", "max_track_err", "wrench_contact"] + JOINTS)
            w.writerows(rows)
        print(f"  log               {f}")
        gz_call("/world/default/remove", "gz.msgs.Entity", f'name: "{OBSTACLE}" type: MODEL')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--delta", type=float, default=0.6, help="rad added to shoulder_pan and shoulder_lift")
    p.add_argument("--duration", type=float, default=6.0, help="trajectory time, s")
    p.add_argument("--spawn-frac", type=float, default=0.35, help="fraction of the trajectory when the box appears")
    p.add_argument("--lead", type=float, default=0.4, help="box is placed this many s ahead of the tool")
    p.add_argument("--size", type=float, default=0.12, help="box edge, m")
    p.add_argument("--err-thresh", type=float, default=0.05, help="tracking error (rad) that counts as contact")
    p.add_argument("--guard", action="store_true", help="cancel the trajectory on contact")
    a = p.parse_args()
    rclpy.init()
    n = Demo(a)
    try:
        n.run()
    finally:
        n.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
