#!/usr/bin/env python3
"""Record a multi-camera mosaic of a running sim to an mp4.

Top row: two fixed showcase cameras (1280x720 sources). Bottom row: left and right wrist cameras plus the servo status.
Usage: record_dual_servo.py OUT.mp4 SECONDS   (needs the showcase cameras bridged:
  ros2 run ros_gz_image image_bridge /showcase_cam/image /showcase_cam_dual/image)
"""
import sys
import time

import cv2
import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image
from std_msgs.msg import String

TOPICS = {"fixed view 1": "/showcase_cam/image", "fixed view 2": "/showcase_cam_dual/image",
          "left wrist camera": "/left_camera_wrist/color/image_raw", "right wrist camera": "/right_camera_wrist/color/image_raw"}
W, H, FPS = 960, 540, 15


def to_bgr(m):
    a = np.frombuffer(m.data, np.uint8).reshape(m.height, m.width, -1)
    return cv2.cvtColor(a, cv2.COLOR_RGB2BGR) if m.encoding == "rgb8" else a


def main():
    out, seconds = sys.argv[1], float(sys.argv[2])
    rclpy.init(); n = Node("recorder"); frames, status = {}, {"t": ""}
    for label, topic in TOPICS.items():
        n.create_subscription(Image, topic, lambda m, l=label: frames.__setitem__(l, to_bgr(m)), qos_profile_sensor_data)
    n.create_subscription(String, "/dual_marker_servo/status", lambda m: status.__setitem__("t", m.data), 10)
    vw = cv2.VideoWriter(out, cv2.VideoWriter_fourcc(*"mp4v"), FPS, (2 * W, 2 * H))
    t0 = time.time(); count = 0; last = None
    while time.time() - t0 < seconds:   # headless rendering is slow (a few Hz): write one frame per new camera frame
        rclpy.spin_once(n, timeout_sec=0.01)
        cur = frames.get("fixed view 2")
        if cur is None or cur is last:
            continue
        last = cur; count += 1
        tiles = []
        for label in TOPICS:
            img = frames.get(label)
            tile = np.zeros((H, W, 3), np.uint8) if img is None else cv2.resize(img, (W, H), interpolation=cv2.INTER_CUBIC)
            cv2.putText(tile, label, (14, 34), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 4, cv2.LINE_AA)
            cv2.putText(tile, label, (14, 34), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (30, 30, 30), 2, cv2.LINE_AA)
            tiles.append(tile)
        mosaic = np.vstack([np.hstack(tiles[:2]), np.hstack(tiles[2:])])
        cv2.rectangle(mosaic, (0, 2 * H - 44), (2 * W, 2 * H), (0, 0, 0), -1)
        cv2.putText(mosaic, "t %4.1f s   %s" % (time.time() - t0, status["t"]), (14, 2 * H - 14), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2, cv2.LINE_AA)
        vw.write(mosaic)
    vw.release()
    real_fps = count / max(time.time() - t0, 1e-6)
    print("wrote", out, count, "frames, real rate %.1f Hz" % real_fps, "missing:", [l for l in TOPICS if l not in frames])
    print("REAL_FPS", real_fps)


if __name__ == "__main__":
    main()
