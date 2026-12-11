#!/usr/bin/env python3
"""Record /joint_states to a CSV that trajlens reads (t + one column per joint), so doctor_run.py score --traj has a real log.

    python3 testing/record_joints.py --out run_joints.csv --seconds 30            # arm joints only, ROS 2 sourced
    python3 testing/doctor_run.py score --traj run_joints.csv --force press_force.csv ...

Only subscribes; it never publishes or commands anything. Time is seconds since the first sample (header stamp, so sim time
is respected). Samples with a missing arm joint are skipped and counted, not filled in.
"""
import argparse
import csv
import sys

ARM = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]


def to_rows(samples, joints=ARM):
    """samples: iterable of (stamp_s, {joint: position}). Returns (rows, skipped). t starts at 0."""
    rows, skipped, t0, last = [], 0, None, None
    for stamp, pos in samples:
        if any(j not in pos for j in joints):
            skipped += 1
            continue
        if last is not None and stamp <= last:     # repeated or out-of-order stamp: trajlens needs increasing time
            skipped += 1
            continue
        t0 = stamp if t0 is None else t0
        last = stamp
        rows.append([round(stamp - t0, 6)] + [pos[j] for j in joints])
    return rows, skipped


def write_csv(path, rows, joints=ARM):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t"] + list(joints))
        w.writerows(rows)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seconds", type=float, default=30.0)
    ap.add_argument("--topic", default="/joint_states")
    a = ap.parse_args(argv)
    import rclpy
    from rclpy.node import Node
    from sensor_msgs.msg import JointState
    rclpy.init()
    node = Node("record_joints")
    samples = []
    node.create_subscription(JointState, a.topic, lambda m: samples.append(
        (m.header.stamp.sec + m.header.stamp.nanosec * 1e-9, dict(zip(m.name, m.position)))), 50)
    end = node.get_clock().now().nanoseconds + int(a.seconds * 1e9)
    try:
        while node.get_clock().now().nanoseconds < end and rclpy.ok():
            rclpy.spin_once(node, timeout_sec=0.1)
    except KeyboardInterrupt:
        pass
    rows, skipped = to_rows(samples)
    write_csv(a.out, rows)
    print(f"wrote {len(rows)} samples to {a.out} ({skipped} skipped)")
    node.destroy_node()
    rclpy.shutdown()
    return 0 if rows else 1


if __name__ == "__main__":
    sys.exit(main())
