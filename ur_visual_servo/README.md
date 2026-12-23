# ur_visual_servo

Position-based visual servoing. `servo_node` reads `/ur_grasp/grasp_pose` and the end-effector pose from TF, then sends small corrective joint-trajectory steps until a virtual TCP (tool0 plus `tcp_offset_xyz`) reaches the target, and optionally closes the gripper.

## Interface

- Services `/visual_servo/start` and `/visual_servo/stop` (Trigger); status on `/visual_servo/status`.
- Subscribes `/ur_grasp/grasp_pose`, `/joint_states`.
- Params: `servo_rate_hz` (5.0), `xy_tolerance` (0.006), `z_tolerance` (0.010), `step_size` (0.025), `grasp_offset_z` (0.05), `auto_grasp`, `max_iterations` (60), `ee_frame` (`tool0`), `tcp_offset_xyz` ([0, 0, 0.145]), `gripper_joint_name`, `gripper_fully_closed`, `gripper_stall_margin`. For OnRobot grippers use `gripper_joint_name:=gripper_joint`.

## Run

```bash
ros2 launch ur_visual_servo visual_servo.launch.py
ros2 service call /visual_servo/start std_srvs/srv/Trigger {}
```

Needs the simulation and `ur_grasp` publishing grasp poses.

## Marker servoing (ArUco, wrist camera)

`marker_servo_node` moves the TCP to a hover point above an ArUco marker (DICT_4X4_50, `marker_id`, `marker_size`).
Pipeline: image -> marker pose -> `base_link` via TF -> Kalman filter (`kalman.py`, outlier gate) -> position law (`pbvs.py`)
-> damped least-squares step with null-space joint centring (`dls_ik.py`) -> `/arm_controller/joint_trajectory`.
UR3 kinematics (`ur3_kinematics.py`) are pinned to TF at start, so the DH frame offset is calibrated automatically.
The wrist camera must be looking at the marker first; `ur3_kinematics.look_down_q` computes a look-down pose.

```bash
WORLD=aruco_marker.world WRIST_CAMERA=true ./launch_headless.sh none
ros2 launch ur_visual_servo marker_servo.launch.py image_topic:=/camera_wrist/color/image_raw \
  camera_info_topic:=/camera_wrist/camera_info camera_frame:=camera_wrist_depth_optical_frame hover_offset_z:=0.20
ros2 service call /marker_servo/start std_srvs/srv/Trigger {}
```

## Dual-arm marker servoing

`dual_marker_servo_node` runs one loop per arm (left marker id 0, right id 1, each from its own wrist camera) and
`dual_servo.py` makes both arms arrive together and slows them when the tool tips get close.

```bash
GZ_PARTITION=ur3_ws ros2 launch ur_gazebo dual_ur.gazebo.launch.py world_file:=dual_marker.world \
  use_dual_wrist_cameras:=true use_gazebo_gui:=false use_rviz:=false
ros2 launch ur_visual_servo dual_marker_servo.launch.py
ros2 service call /dual_marker_servo/look_down std_srvs/srv/Trigger {}
ros2 service call /dual_marker_servo/start std_srvs/srv/Trigger {}
```

Grasping the bar (one run each, 2026-12-15, not a benchmark): `dual_marker.world` has the markers flat on the table, so `descend` stops at the table. Use `world_file:=dual_handover.world` (or `dual_handover_stand.world`, bar on two posts) and start the node with the marker guesses on the bar top and the size of the black pattern, which is 0.04 m on the 0.05 m patch (0.05 makes every depth 25% too far and the filter rejects the markers):

```bash
ros2 run ur_visual_servo dual_marker_servo_node.py --ros-args -p marker_size:=0.04 \
  -p left_marker_guess:="[0.20,0.10,1.156]" -p right_marker_guess:="[0.20,-0.10,1.156]"   # stand world: z 1.186
```

With these the hover settled to about 6 mm. Open: with `tool_heading:=1.5708` the fingers square to the bar but the end markers leave the wrist camera view, and the grasp and lift were not completed with this servo. `lift` refuses to start when a finger reads open or empty (`grip_reason()`).

Sim result: both tool tips reach the marker XY within 1 mm and the hover height within about 8 mm once the filter coasts through brief marker loss.

<p align="center"><img src="../assets/gifs/dual_marker_servo.gif" alt="Two UR3 arms servoing to two ArUco markers from their wrist cameras" width="560"></p>

*Both arms servo to their own marker from the wrist cameras (top: two fixed views, bottom: the wrist cameras). Gazebo, headless, 5 fps GIF of a 45 s clip; MP4: `assets/dual_marker_servo.mp4`.*

Status: servoing and look-down work in Gazebo. A two-hand grasp and lift of the bar has not worked in Gazebo yet. In MuJoCo (no camera, true marker position plus noise) the same servo code lifts the bar 20 of 20 times; see `testing/mujoco_dual_lift.py` and the main README.
Gazebo transport is not isolated by `ROS_DOMAIN_ID`: set `GZ_PARTITION` if another `gz sim` is running on the machine.
