# ur_dual_coordination

Whole-body coordination of the two UR3 arms carrying one object. A single node solves all 12 joints together (Pinocchio) so the hands keep their relative pose while the object follows a target.

## Node

`coordinator_node.py` runs at 50 Hz and streams short joint trajectories to `/left_arm_controller/joint_trajectory` and `/right_arm_controller/joint_trajectory` (params `left_topic`, `right_topic`).

- Subscribes: `/robot_description`, `/joint_states`, `/dual/object_target` (PoseStamped).
- Services: `/dual/grasp` (freeze the hands' relative pose), `/dual/release` (stop commanding), `/dual/transfer` (timed arm-to-arm handover: the receiver keeps the object, the other arm opens its gripper and backs away).
- Publishes: `/dual/status`.
- Params: `rate_hz`, `max_object_speed` (0.05 m/s), `min_move_time`, `max_joint_speed`, `joint_state_timeout`, `resync_threshold`.

`controller.py` and `kinematics.py` hold the solver. `handover.py` is the pure timed sequence behind `/dual/transfer`
(parameters `transfer_receiver`, `transfer_settle`, `transfer_open_time`, `transfer_retreat_distance`, `transfer_retreat_time`).
`pregrasp.py` is the second style (`transfer_style:=pregrasp`): the giver holds the object, the receiver opens, backs off
`transfer_pregrasp_distance`, approaches, closes (finger state must read holding), then the giver opens and backs away.
Both styles are gated on the finger joints when `transfer_use_gripper_state` is true and are only checked in simulation.
The release is timed, not triggered by a force: the simulated grippers give no force or touch signal. Tested offline only;
not yet run in Gazebo.

`cpp/` holds a C++ port of the controller (`dual_controller.hpp`, header only, Pinocchio and Eigen) and a scenario runner.
`testing/test_dual_cpp_equivalence.py` checks it against the Python controller step for step; it is not yet wired into
the node or the build.

## Run

```bash
ros2 launch ur_dual_coordination dual_coordination.launch.py
ros2 service call /dual/grasp std_srvs/srv/Trigger {}
ros2 topic pub --once /dual/object_target geometry_msgs/msg/PoseStamped "{header: {frame_id: world}, pose: {position: {x: 0.2, y: 0.0, z: 0.35}, orientation: {w: 1.0}}}"
ros2 service call /dual/release std_srvs/srv/Trigger {}
```

Bring both hands to the object first (for example with the dual MTC pipeline). Needs the dual-arm Gazebo simulation.

Optional grasp sensor: publish `std_msgs/Bool` on `/dual/left/fingertip_contact` and `/dual/right/fingertip_contact` (true while the fingertips touch the object).
With `transfer_use_gripper_state:=true`, a fresh reading (newer than `contact_timeout`) decides "holding" vs "empty" for a stopped gripper, so the handover works on a bar that closes to 0.80 either way. Without a reading the finger position alone is used. The sensor and its bridge are not part of this package yet.

## ros2_control controller

`cpp/src/dual_arm_object_controller.cpp` is `ur_dual_coordination/DualArmObjectController`, a ros2_control plugin that
runs the C++ controller inside the controller manager at the control rate (position command and state on the 12 arm
joints), instead of streaming trajectories from the Python node. Config: `config/dual_arm_object_controller.yaml`.
Services `~/grasp` and `~/release` (Trigger), topic `~/object_target` (PoseStamped). It reads `/robot_description`.
Swap it in for `left_arm_controller` and `right_arm_controller` (they claim the same joints). It covers grasp, move and
release only: `/dual/transfer` (handover sequencing, separation, carrier) still lives in the Python node and is not
available through this controller yet. It builds and registers; it has not been run in Gazebo.
