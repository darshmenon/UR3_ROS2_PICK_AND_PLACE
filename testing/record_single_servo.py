#!/usr/bin/env python3
"""Record a single-arm marker-servo run: global camera as the main view, wrist camera as an inset, status line below.

Usage: record_single_servo.py OUT.mp4 SECONDS   (needs the showcase camera bridged:
  ros2 run ros_gz_image image_bridge /showcase_cam/image)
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

MAIN, WRIST = "/showcase_cam/image", "/camera_wrist/color/image_raw"
W, H, FPS = 1280, 720, 15
IW, IH = 384, 216                    # wrist inset size


USAGE = "usage: record_single_servo.py OUT.mp4 SECONDS   (SECONDS must be a positive number)"
CONVERT = {"rgb8": cv2.COLOR_RGB2BGR, "rgba8": cv2.COLOR_RGBA2BGR, "bgra8": cv2.COLOR_BGRA2BGR,
           "mono8": cv2.COLOR_GRAY2BGR, "bgr8": None}
CHANNELS = {"rgb8": 3, "bgr8": 3, "rgba8": 4, "bgra8": 4, "mono8": 1}


def to_bgr(m):
    enc = m.encoding.lower()
    if enc not in CONVERT:
        raise ValueError("unsupported image encoding %r (supported: %s)" % (m.encoding, ", ".join(sorted(CONVERT))))
    a = np.frombuffer(m.data, np.uint8).reshape(m.height, m.step)[:, :m.width * CHANNELS[enc]]
    a = a.reshape(m.height, m.width, CHANNELS[enc])
    return a if CONVERT[enc] is None else cv2.cvtColor(a, CONVERT[enc])


def label(img, text, x, y, scale=0.8):
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), 4, cv2.LINE_AA)
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (30, 30, 30), 2, cv2.LINE_AA)


def main():
    if len(sys.argv) != 3:
        sys.exit(USAGE)
    out = sys.argv[1]
    try:
        seconds = float(sys.argv[2])
    except ValueError:
        sys.exit(USAGE)
    if not out.lower().endswith(".mp4") or not seconds > 0 or seconds == float("inf"):
        sys.exit(USAGE)
    rclpy.init(); n = Node("recorder"); frames, status = {}, {"t": ""}
    bad = set()

    def on_image(m, k):
        try:
            frames[k] = to_bgr(m)
        except ValueError as e:
            if k not in bad:             # report each camera once, keep running
                bad.add(k)
                print("error: %s camera: %s" % (k, e), file=sys.stderr)

    for key, topic in (("main", MAIN), ("wrist", WRIST)):
        n.create_subscription(Image, topic, lambda m, k=key: on_image(m, k), qos_profile_sensor_data)
    n.create_subscription(String, "/marker_servo/status", lambda m: status.__setitem__("t", m.data), 10)
    vw = cv2.VideoWriter(out, cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H + 44))
    t0 = time.time(); count = 0; last = None
    while time.time() - t0 < seconds:    # headless rendering is slow: write one frame per new main-camera frame
        rclpy.spin_once(n, timeout_sec=0.01)
        cur = frames.get("main")
        if cur is None or cur is last:
            continue
        last = cur; count += 1
        main_img = cv2.resize(cur, (W, H), interpolation=cv2.INTER_CUBIC)
        label(main_img, "global view", 14, 34)
        wrist = frames.get("wrist")
        if wrist is not None:
            inset = cv2.resize(wrist, (IW, IH), interpolation=cv2.INTER_AREA)
            main_img[H - IH - 12:H - 12, W - IW - 12:W - 12] = inset
            cv2.rectangle(main_img, (W - IW - 12, H - IH - 12), (W - 12, H - 12), (255, 255, 255), 2)
            label(main_img, "wrist camera", W - IW - 4, H - IH - 22, 0.6)
        bar = np.zeros((44, W, 3), np.uint8)
        cv2.putText(bar, "t %4.1f s   %s" % (time.time() - t0, status["t"]), (14, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
        vw.write(np.vstack([main_img, bar]))
    vw.release()
    print("wrote", out, count, "frames, real rate %.1f Hz" % (count / max(time.time() - t0, 1e-6)), "missing:", [k for k in ("main", "wrist") if k not in frames])


if __name__ == "__main__":
    main()
