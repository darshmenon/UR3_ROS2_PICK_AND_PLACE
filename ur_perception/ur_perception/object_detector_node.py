#!/usr/bin/env python3
"""
ObjectDetectorNode - Color + optional YOLO hybrid perception node.

Subscribes to (defaults = Gazebo head camera; remap for wrist / real RealSense):
  <color_topic>          (sensor_msgs/Image)
  <depth_topic>          (sensor_msgs/Image)
  <camera_info_topic>    (sensor_msgs/CameraInfo)  [once]

Publishes:
  /detected_objects    (ur_interfaces/msg/DetectedObjectArray)
  /detection_image     (sensor_msgs/Image)  annotated BGR image
  /planning_scene      (moveit_msgs/msg/PlanningScene)

Parameters:
  use_yolo               (bool,  default False)
  confidence_threshold   (float, default 0.5)
  publish_planning_scene (bool,  default True)
  min_depth_m            (float, default 0.1)
  max_depth_m            (float, default 2.0)
  color_topic            (str,   default /camera_head/color/image_raw)
  depth_topic            (str,   default /camera_head/depth/image_rect_raw)
  camera_info_topic      (str,   default /camera_head/camera_info)
  depth_scale            (float, default 1.0)
                         Gazebo depth is metres → 1.0.
                         Real Intel RealSense uint16 mm depth → 0.001.
"""

import sys
import threading
from typing import List, Optional, Dict, Any

import cv2
import numpy as np

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, QoSReliabilityPolicy, QoSHistoryPolicy, QoSDurabilityPolicy

import message_filters
from ur_perception.image_convert import NumpyBridge as CvBridge, CvBridgeError

from sensor_msgs.msg import Image, CameraInfo
from geometry_msgs.msg import Pose, PoseStamped, TransformStamped
from std_msgs.msg import Header
from shape_msgs.msg import SolidPrimitive
from moveit_msgs.msg import PlanningScene, CollisionObject

import tf2_ros
import tf2_geometry_msgs  # registers PoseStamped transforms

from ur_perception.color_detector import ColorDetector
from ur_perception.depth_pose_estimator import DepthPoseEstimator

# Optional YOLO import - graceful fallback
_YOLO_AVAILABLE = False
try:
    from ultralytics import YOLO as _YOLO
    _YOLO_AVAILABLE = True
except ImportError:
    pass

# Fallback cylinder dimensions for planning scene collision objects, used
# only if a per-detection size estimate is out of sane bounds (noisy bbox
# or depth). Real dims are estimated per-object from bbox + depth — see
# DepthPoseEstimator.bbox_size_m().
_CYLINDER_HEIGHT = 0.15   # metres
_CYLINDER_RADIUS = 0.04   # metres

# Sane clamps for the per-object size estimate (metres)
_MIN_RADIUS_M = 0.01
_MAX_RADIUS_M = 0.15
_MIN_HEIGHT_M = 0.02
_MAX_HEIGHT_M = 0.40

# QoS for image topics (sensor data - best effort)
_SENSOR_QOS = QoSProfile(
    reliability=QoSReliabilityPolicy.BEST_EFFORT,
    history=QoSHistoryPolicy.KEEP_LAST,
    depth=1,
)

# QoS for CameraInfo — must be VOLATILE to match ros_gz_bridge publisher
_CAM_INFO_QOS = QoSProfile(
    reliability=QoSReliabilityPolicy.RELIABLE,
    history=QoSHistoryPolicy.KEEP_LAST,
    depth=1,
    durability=QoSDurabilityPolicy.VOLATILE,
)


class ObjectDetectorNode(Node):
    """Hybrid color + YOLO object detector publishing 3-D poses and planning scene objects."""

    def __init__(self) -> None:
        super().__init__('object_detector_node')

        # ------------------------------------------------------------------ #
        # Parameters
        # ------------------------------------------------------------------ #
        self.declare_parameter('use_yolo',               False)
        self.declare_parameter('confidence_threshold',   0.5)
        self.declare_parameter('publish_planning_scene', True)
        self.declare_parameter('min_depth_m',            0.1)
        self.declare_parameter('max_depth_m',            2.0)
        self.declare_parameter('target_colors',          ['red', 'green', 'blue', 'yellow', 'orange'])
        self.declare_parameter('color_topic',            '/camera_head/color/image_raw')
        self.declare_parameter('depth_topic',            '/camera_head/depth/image_rect_raw')
        self.declare_parameter('camera_info_topic',      '/camera_head/camera_info')
        self.declare_parameter('depth_scale',            1.0)
        # A 5cm block (colored_blocks.world) at the head camera's actual mount
        # geometry (~0.73m to the table, D435 sim fx≈223px @ 424x240) projects
        # to ~15px/side ≈ 230px² — below the old hardcoded 500px² floor, which
        # silently dropped it from every detection pass. 120px² covers that
        # with margin; morphological open/close in ColorDetector already
        # suppresses single-pixel noise, so this isn't just opening a noise floor.
        self.declare_parameter('color_min_area_px', 120)

        self._use_yolo               = self.get_parameter('use_yolo').value
        self._conf_thresh            = self.get_parameter('confidence_threshold').value
        self._pub_planning_scene     = self.get_parameter('publish_planning_scene').value
        self._min_depth_m            = self.get_parameter('min_depth_m').value
        self._max_depth_m            = self.get_parameter('max_depth_m').value
        self._target_colors: List[str] = list(self.get_parameter('target_colors').value)
        self._color_topic            = self.get_parameter('color_topic').value
        self._depth_topic            = self.get_parameter('depth_topic').value
        self._camera_info_topic      = self.get_parameter('camera_info_topic').value
        self._depth_scale            = float(self.get_parameter('depth_scale').value)
        self._color_min_area_px      = int(self.get_parameter('color_min_area_px').value)

        self.get_logger().info(
            f"Parameters: use_yolo={self._use_yolo}, "
            f"conf_thresh={self._conf_thresh:.2f}, "
            f"target_colors={self._target_colors}, "
            f"depth_scale={self._depth_scale}, "
            f"color_topic={self._color_topic}"
        )

        # ------------------------------------------------------------------ #
        # Internal state
        # ------------------------------------------------------------------ #
        self._bridge = CvBridge()
        self._camera_info: Optional[CameraInfo] = None
        self._depth_estimator: Optional[DepthPoseEstimator] = None
        self._info_lock = threading.Lock()

        # ------------------------------------------------------------------ #
        # Color detector
        # ------------------------------------------------------------------ #
        self._color_detector = ColorDetector(
            target_colors=self._target_colors,
            min_area=self._color_min_area_px,
        )

        # ------------------------------------------------------------------ #
        # Optional YOLO model
        # ------------------------------------------------------------------ #
        self._yolo_model = None
        if self._use_yolo:
            if _YOLO_AVAILABLE:
                try:
                    self._yolo_model = _YOLO('yolov8n.pt')
                    self.get_logger().info("YOLO model loaded (yolov8n.pt).")
                except Exception as exc:
                    self.get_logger().warn(f"Failed to load YOLO model: {exc}. Falling back to color only.")
                    self._yolo_model = None
            else:
                self.get_logger().warn(
                    "'ultralytics' not installed. use_yolo=True has no effect. "
                    "Install with: pip install ultralytics"
                )

        # ------------------------------------------------------------------ #
        # TF2
        # ------------------------------------------------------------------ #
        self._tf_buffer   = tf2_ros.Buffer()
        self._tf_listener = tf2_ros.TransformListener(self._tf_buffer, self)

        # ------------------------------------------------------------------ #
        # Publishers
        # ------------------------------------------------------------------ #
        # ur_interfaces must be importable at runtime; otherwise no publisher is
        # created (publishing a wrong type would silently break subscribers).
        _det_type = self._import_detected_object_array()
        self._pub_detected_objects = (
            self.create_publisher(_det_type, '/detected_objects', 10)
            if _det_type is not None else None
        )

        self._pub_debug_image = self.create_publisher(
            Image,
            '/detection_image',
            QoSProfile(
                reliability=QoSReliabilityPolicy.BEST_EFFORT,
                history=QoSHistoryPolicy.KEEP_LAST,
                depth=1,
            ),
        )

        self._pub_planning_scene_pub = self.create_publisher(
            PlanningScene,
            '/planning_scene',
            QoSProfile(
                reliability=QoSReliabilityPolicy.RELIABLE,
                history=QoSHistoryPolicy.KEEP_LAST,
                depth=5,
            ),
        )

        # ------------------------------------------------------------------ #
        # Camera info subscription (once)
        # ------------------------------------------------------------------ #
        self._cam_info_sub = self.create_subscription(
            CameraInfo,
            self._camera_info_topic,
            self._cam_info_cb,
            _CAM_INFO_QOS,
        )

        # ------------------------------------------------------------------ #
        # Synchronised image subscriptions
        # ------------------------------------------------------------------ #
        self._color_sub = message_filters.Subscriber(
            self, Image, self._color_topic, qos_profile=_SENSOR_QOS,
        )
        self._depth_sub = message_filters.Subscriber(
            self, Image, self._depth_topic, qos_profile=_SENSOR_QOS,
        )

        self._sync = message_filters.ApproximateTimeSynchronizer(
            [self._color_sub, self._depth_sub],
            queue_size=5,
            slop=0.05,
        )
        self._sync.registerCallback(self._image_cb)

        self.get_logger().info("ObjectDetectorNode started and waiting for camera data.")

    # ------------------------------------------------------------------ #
    # Helpers: dynamic message import
    # ------------------------------------------------------------------ #

    def _import_detected_object_array(self):
        """Import ur_interfaces DetectedObjectArray, with a graceful fallback."""
        try:
            from ur_interfaces.msg import DetectedObjectArray
            self._DetectedObject = __import__(
                'ur_interfaces.msg', fromlist=['DetectedObject']
            ).DetectedObject
            self._DetectedObjectArray = DetectedObjectArray
            self.get_logger().info("ur_interfaces messages imported successfully.")
            return DetectedObjectArray
        except ImportError:
            self.get_logger().error(
                "ur_interfaces not found (build/source it). /detected_objects will NOT be "
                "published: no detections reach downstream nodes until this is fixed."
            )
            self._DetectedObject = None
            self._DetectedObjectArray = None
            return None

    # ------------------------------------------------------------------ #
    # Callbacks
    # ------------------------------------------------------------------ #

    def _cam_info_cb(self, msg: CameraInfo) -> None:
        """Store camera intrinsics once."""
        with self._info_lock:
            if self._camera_info is not None:
                return  # already have it

            self._camera_info = msg
            K = msg.k  # row-major 3x3
            fx, fy = K[0], K[4]
            cx, cy = K[2], K[5]

            self._depth_estimator = DepthPoseEstimator(
                fx=fx, fy=fy, cx=cx, cy=cy,
                # Gazebo: metres → 1.0; real RealSense uint16 mm → 0.001
                depth_scale=self._depth_scale,
                patch_radius=5,
            )
            self.get_logger().info(
                f"Camera intrinsics received: fx={fx:.1f} fy={fy:.1f} cx={cx:.1f} cy={cy:.1f}"
            )
            # Unsubscribe from camera_info — we only need it once
            self.destroy_subscription(self._cam_info_sub)

    def _image_cb(self, color_msg: Image, depth_msg: Image) -> None:
        """Main perception callback — called for every synchronised image pair."""
        with self._info_lock:
            if self._depth_estimator is None:
                self.get_logger().warn(
                    "Camera info not yet received. Skipping frame.",
                    throttle_duration_sec=5.0,
                )
                return
            depth_estimator = self._depth_estimator

        # Convert ROS images to OpenCV / numpy
        try:
            bgr_image   = self._bridge.imgmsg_to_cv2(color_msg, desired_encoding='bgr8')
            depth_image = self._bridge.imgmsg_to_cv2(depth_msg, desired_encoding='passthrough')
        except CvBridgeError as e:
            self.get_logger().error(f"cv_bridge conversion failed: {e}")
            return

        stamp = color_msg.header.stamp

        # ------------------------------------------------------------------ #
        # Color detection
        # ------------------------------------------------------------------ #
        color_detections: List[Dict[str, Any]] = self._color_detector.detect(bgr_image)

        # ------------------------------------------------------------------ #
        # Optional YOLO detection
        # ------------------------------------------------------------------ #
        yolo_detections: List[Dict[str, Any]] = []
        if self._yolo_model is not None:
            yolo_detections = self._run_yolo(bgr_image)

        # Merge detections — color first, then YOLO appended
        all_detections = color_detections + yolo_detections

        # Filter by confidence
        all_detections = [
            d for d in all_detections if d['confidence'] >= self._conf_thresh
        ]

        # ------------------------------------------------------------------ #
        # 3-D pose estimation + TF transform
        # ------------------------------------------------------------------ #
        objects_3d = []   # list of (detection_dict, PoseStamped in base_link, radius_m, height_m)
        for det in all_detections:
            pose_cam = depth_estimator.estimate_object_pose(
                centroid_px=det['centroid_px'],
                bbox=det['bbox'],
                depth_image=depth_image,
                label=det['label'],
                frame_id=self._optical_frame(color_msg.header.frame_id),
                stamp=stamp,
                min_depth_m=self._min_depth_m,
                max_depth_m=self._max_depth_m,
            )
            if pose_cam is None:
                continue

            # z in the camera optical frame is depth — use it (pre-transform)
            # to size the bbox in metres via similar triangles.
            width_m, height_m = depth_estimator.bbox_size_m(det['bbox'], pose_cam.pose.position.z)
            radius_m = width_m / 2.0
            if not (_MIN_RADIUS_M <= radius_m <= _MAX_RADIUS_M):
                radius_m = _CYLINDER_RADIUS
            if not (_MIN_HEIGHT_M <= height_m <= _MAX_HEIGHT_M):
                height_m = _CYLINDER_HEIGHT

            pose_base = self._transform_pose(pose_cam, target_frame='base_link', stamp=stamp)
            if pose_base is None:
                continue

            det['shape'] = self._stable_shape(det['label'], pose_base, det.get('shape', 'cylinder'))
            det['yaw'] = self._base_yaw(pose_cam, det.get('yaw_px', 0.0), stamp) \
                if det.get('shape') == 'box' else 0.0

            objects_3d.append((det, pose_base, radius_m, height_m))

        # ------------------------------------------------------------------ #
        # Publish DetectedObjectArray
        # ------------------------------------------------------------------ #
        self._publish_detected_objects(objects_3d, stamp)

        # ------------------------------------------------------------------ #
        # Publish planning scene
        # ------------------------------------------------------------------ #
        if self._pub_planning_scene and objects_3d:
            self._publish_planning_scene(objects_3d, stamp)

        # ------------------------------------------------------------------ #
        # Publish annotated debug image
        # ------------------------------------------------------------------ #
        vis = self._color_detector.draw_detections(bgr_image, all_detections)
        self._draw_yolo_detections(vis, yolo_detections)
        try:
            debug_msg = self._bridge.cv2_to_imgmsg(vis, encoding='bgr8')
            debug_msg.header.stamp = stamp
            debug_msg.header.frame_id = 'camera_head_link'
            self._pub_debug_image.publish(debug_msg)
        except CvBridgeError as e:
            self.get_logger().error(f"Failed to publish debug image: {e}")

    # ------------------------------------------------------------------ #
    # YOLO helpers
    # ------------------------------------------------------------------ #

    def _run_yolo(self, bgr_image: np.ndarray) -> List[Dict[str, Any]]:
        """Run YOLO inference and return detections in the same dict format as ColorDetector."""
        detections = []
        try:
            results = self._yolo_model(bgr_image, verbose=False)
            for result in results:
                if result.boxes is None:
                    continue
                for box in result.boxes:
                    conf = float(box.conf[0])
                    cls_id = int(box.cls[0])
                    cls_name = self._yolo_model.names.get(cls_id, str(cls_id))
                    x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
                    w = x2 - x1
                    h = y2 - y1
                    cx = x1 + w // 2
                    cy = y1 + h // 2
                    detections.append({
                        'label':       cls_name,
                        'bbox':        (x1, y1, w, h),
                        'centroid_px': (cx, cy),
                        'confidence':  conf,
                        'color_rgb':   (0.5, 0.5, 0.5),
                        'mask':        None,
                        'source':      'yolo',
                    })
        except Exception as e:
            self.get_logger().warn(f"YOLO inference error: {e}", throttle_duration_sec=5.0)
        return detections

    def _draw_yolo_detections(self, vis: np.ndarray, detections: List[Dict[str, Any]]) -> None:
        """Overlay YOLO bounding boxes on the visualisation image (in-place)."""
        for det in detections:
            x, y, w, h = det['bbox']
            label = det['label']
            conf  = det['confidence']
            cv2.rectangle(vis, (x, y), (x + w, y + h), (180, 180, 180), 2)
            cv2.putText(
                vis, f"YOLO:{label} {conf:.2f}", (x, max(0, y - 6)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.45, (180, 180, 180), 1, cv2.LINE_AA,
            )

    # ------------------------------------------------------------------ #
    # TF helper
    # ------------------------------------------------------------------ #

    def _stable_shape(self, label: str, pose_base, shape: str) -> str:
        """Majority vote of the last frames' box/cylinder label for the object at this spot.

        The fill-ratio test flips with viewing angle (a cube seen from above and aside looks
        round), so a single frame is not trusted. Objects are keyed by colour and a 6 cm grid
        cell in base_link, which is stable because the objects sit still while being scanned.
        """
        from collections import Counter, deque
        votes = self.__dict__.setdefault('_shape_votes', {})
        key = (label, round(pose_base.pose.position.x / 0.06), round(pose_base.pose.position.y / 0.06))
        if key not in votes and len(votes) > 200:
            votes.clear()
        hist = votes.setdefault(key, deque(maxlen=9))
        hist.append(shape)
        best, n = Counter(hist).most_common(1)[0]
        return best if n * 2 > len(hist) else shape

    @staticmethod
    def _optical_frame(frame_id: str) -> str:
        """Optical-convention frame (x right, y down, z forward) for an image's frame.

        gz publishes the images in the native camera frame (<name>_depth_frame, x forward), but
        the pixel -> 3D maths here is optical. The URDF already has the optical child frame.
        """
        suffix = '_depth_frame'
        if frame_id.endswith(suffix):
            return frame_id[:-len(suffix)] + '_depth_optical_frame'
        return frame_id

    def _base_yaw(self, pose_cam, yaw_px, stamp) -> float:
        """Yaw about base_link z of an image-plane direction at pose_cam.

        Two points 5 cm apart along the direction (image x/y = optical x/y) are transformed to
        base_link; the angle between them is the yaw. Folded to [-pi/4, pi/4) for boxes.
        """
        import copy
        import math
        tip = copy.deepcopy(pose_cam)
        tip.pose.position.x += 0.05 * math.cos(yaw_px)
        tip.pose.position.y += 0.05 * math.sin(yaw_px)
        a = self._transform_pose(pose_cam, target_frame='base_link', stamp=stamp)
        b = self._transform_pose(tip, target_frame='base_link', stamp=stamp)
        if a is None or b is None:
            return 0.0
        yaw = math.atan2(b.pose.position.y - a.pose.position.y,
                         b.pose.position.x - a.pose.position.x)
        return (yaw + math.pi / 4) % (math.pi / 2) - math.pi / 4

    def _transform_pose(
        self,
        pose_stamped: PoseStamped,
        target_frame: str,
        stamp,
    ) -> Optional[PoseStamped]:
        """Transform a PoseStamped to target_frame. Returns None on failure."""
        try:
            transform = self._tf_buffer.lookup_transform(
                target_frame,
                pose_stamped.header.frame_id,
                rclpy.time.Time(),   # use latest available
                timeout=rclpy.duration.Duration(seconds=0.1),
            )
            transformed = tf2_geometry_msgs.do_transform_pose_stamped(pose_stamped, transform)
            return transformed
        except (
            tf2_ros.LookupException,
            tf2_ros.ConnectivityException,
            tf2_ros.ExtrapolationException,
        ) as e:
            self.get_logger().warn(
                f"TF lookup {pose_stamped.header.frame_id} -> {target_frame} failed: {e}",
                throttle_duration_sec=5.0,
            )
            return None

    # ------------------------------------------------------------------ #
    # Publishers
    # ------------------------------------------------------------------ #

    def _publish_detected_objects(self, objects_3d, stamp) -> None:
        """Build and publish a DetectedObjectArray."""
        if self._DetectedObjectArray is None or self._pub_detected_objects is None:
            self.get_logger().error(
                "ur_interfaces missing: dropping detections, /detected_objects not published",
                throttle_duration_sec=5.0,
            )
            return

        from ur_interfaces.msg import DetectedObjectArray, DetectedObject

        array_msg = DetectedObjectArray()
        array_msg.header.stamp = stamp
        array_msg.header.frame_id = 'base_link'

        for idx, (det, pose_base, radius_m, height_m) in enumerate(objects_3d):
            obj = DetectedObject()
            obj.id = f"{det['label']}_{idx}"
            obj.label = det['label']
            obj.confidence = float(det['confidence'])
            obj.yaw = float(det.get('yaw', 0.0))

            # position — matches geometry_msgs/Point in DetectedObject.msg
            obj.position.x = pose_base.pose.position.x
            obj.position.y = pose_base.pose.position.y
            obj.position.z = pose_base.pose.position.z

            # dimensions — per-object estimate from bbox + depth (x=length, y=width, z=height)
            obj.dimensions.x = radius_m * 2.0
            obj.dimensions.y = radius_m * 2.0
            obj.dimensions.z = height_m

            array_msg.objects.append(obj)

        self._pub_detected_objects.publish(array_msg)

    def _publish_planning_scene(self, objects_3d, stamp) -> None:
        """Publish all detected objects as box/cylinder CollisionObjects to MoveIt."""
        scene_msg = PlanningScene()
        scene_msg.is_diff = True

        for idx, (det, pose_base, radius_m, height_m) in enumerate(objects_3d):
            co = CollisionObject()
            co.id = f"{det['label']}_{idx}"
            co.header.frame_id = 'base_link'
            co.header.stamp = stamp
            co.operation = CollisionObject.ADD

            primitive = SolidPrimitive()
            if det.get('shape') == 'box':
                primitive.type = SolidPrimitive.BOX
                # BOX dimensions: [x, y, z]; footprint is square (width from the bbox)
                primitive.dimensions = [radius_m * 2.0, radius_m * 2.0, height_m]
            else:
                primitive.type = SolidPrimitive.CYLINDER
                # CYLINDER dimensions: [height, radius] — per-object estimate
                primitive.dimensions = [height_m, radius_m]

            co.primitives.append(primitive)
            # The depth sample sits on the object's visible top face, so that z is the top, not the
            # centre. Drop it by half the height or the shape floats above the table.
            centre = Pose()
            centre.position.x = pose_base.pose.position.x
            centre.position.y = pose_base.pose.position.y
            centre.position.z = pose_base.pose.position.z - 0.5 * height_m
            centre.orientation = pose_base.pose.orientation
            co.primitive_poses.append(centre)

            scene_msg.world.collision_objects.append(co)

        self._pub_planning_scene_pub.publish(scene_msg)
        self.get_logger().debug(
            f"Published planning scene with {len(objects_3d)} collision object(s)."
        )


# ---------------------------------------------------------------------- #
# Utility
# ---------------------------------------------------------------------- #

def _safe_set(obj, field: str, value) -> None:
    """Set an attribute on a ROS message only if it exists — avoids AttributeError on unknown fields."""
    if hasattr(obj, field):
        try:
            setattr(obj, field, value)
        except Exception:
            pass


# ---------------------------------------------------------------------- #
# Entry point
# ---------------------------------------------------------------------- #

def main(args=None) -> None:
    rclpy.init(args=args)
    node = ObjectDetectorNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.get_logger().info("ObjectDetectorNode shutting down.")
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
