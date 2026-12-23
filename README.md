
# UR Robotic Arm with Robotiq 2-Finger Gripper for ROS 2

Blog post (dev journey, engineering details): [How I'm Building an Autonomous Pick-and-Place System with ROS 2 Jazzy and Gazebo Harmonic](https://medium.com/@darshmenon02/how-i-am-building-an-autonomous-pick-and-place-system-with-ros-2-jazzy-and-gazebo-harmonic-6474cbcc8dc7)

A UR3 arm with a choice of four grippers, picking and placing objects in **Gazebo Harmonic** on **ROS 2 Humble**. MoveIt Task Constructor plans top-down grasps from a depth point cloud, and the same arm can instead be driven by a colour detector, a behaviour tree, a prototype LLM planner (Ollama) or an RL policy. The repository is a working testbed for comparing those ways of choosing the next motion on one simulated robot, with demo recording for behaviour cloning. The simulation is the only target; nothing here has been run on a real UR3.

**New here? Start with [Full MTC Pick-and-Place Demo](#full-mtc-pick-and-place-demo)** — one command to run.

### Quickstart

After the dependencies in [Installation](#installation) are installed:

```bash
git clone https://github.com/darshmenon/UR3_ROS2_PICK_AND_PLACE.git && cd UR3_ROS2_PICK_AND_PLACE
GZ_VERSION=harmonic colcon build --symlink-install --cmake-args -DCMAKE_POLICY_VERSION_MINIMUM=3.5
source install/setup.bash && bash ur_mtc_pick_place_demo/scripts/robot.sh   # add USE_GAZEBO_GUI=false to run without a window
```

### What is in it

| Feature | What it is here | Where |
|---|---|---|
| MoveIt 2 and MoveIt Task Constructor | MTC source vendored in `src/moveit_task_constructor/`; top-down pick and place planned from the depth cloud | [MTC setup](#moveit-task-constructor-setup), [launch](#launch-instructions) |
| Gazebo Harmonic | ros2_control with `gz_ros2_control` built from source (the apt package targets Fortress) | [Installation](#installation) |
| Grippers | Robotiq 2F-85, 2F-140, OnRobot RG2 and RG6, chosen with `UR_GRIPPER` | [Supported grippers](#supported-grippers) |
| Behaviour tree | `ur_bt_planner`, built on `py_trees` (not BehaviorTree.CPP) | [Behavior tree planner](#behavior-tree-task-planner-ur_bt_planner) |
| LLM commands | Prototype planner through Ollama, `brain:=llm`; it does not use MTC | [Full autonomous pipeline](#full-autonomous-pipeline) |
| Reinforcement learning | SAC training in MuJoCo with a curriculum and domain randomisation, and a path to deploy in Gazebo; no scored policy is claimed here | [UR3 RL (SAC)](#ur3-reinforcement-learning-sac) |
| Dual arm, force control, grasp detection, conveyor | Separate packages (`ur_dual_coordination`, `ur_force_control`, `ur_grasp`, `ur_conveyor`) | [Dual-arm support](#dual-arm-support) |

Related: the same idea of a classical controller as reference with learned policies measured against it, on a mobile base, is in [pickplace-rl-mobile-manipulator](https://github.com/darshmenon/pickplace-rl-mobile-manipulator).

<details>
<summary><strong>Table of Contents</strong></summary>

- [Installation](#installation)
- [Standalone tools](#standalone-tools)
- [MoveIt Task Constructor Setup](#moveit-task-constructor-setup)
- [How the Planning Scene and MTC Work](#how-the-planning-scene-and-mtc-work)
- [Launch Instructions](#launch-instructions)
- [Supported Grippers](#supported-grippers)
- [Move the Arm from CLI](#move-the-arm-from-cli)
- [Full Autonomous Pipeline](#full-autonomous-pipeline)
- [Grasp Detection (ur_grasp)](#grasp-detection-ur_grasp)
- [UR3 Reinforcement Learning (SAC)](#ur3-reinforcement-learning-sac)
- [Force Control / Compliant Grasping (ur_force_control)](#force-control--compliant-grasping-ur_force_control)
- [Behavior Tree Task Planner (ur_bt_planner)](#behavior-tree-task-planner-ur_bt_planner)
- [Conveyor Belt Simulation (ur_conveyor)](#conveyor-belt-simulation-ur_conveyor)
- [Dual-Arm Support](#dual-arm-support)
- [Visualization & Logging](#visualization--logging)
- [Gripper Benchmark (testing/)](#gripper-benchmark-testing)
- [Future Scope / Work in Progress](#future-scope--work-in-progress)

</details>

---

**Contents**
- [Demo](#demo)
- [Installation](#installation)
- [MoveIt Task Constructor Setup](#moveit-task-constructor-setup)
- [How the Planning Scene and MTC Work](#how-the-planning-scene-and-mtc-work)
- [Launch Instructions](#launch-instructions)
- [Supported Grippers](#supported-grippers)
- [Move the Arm from CLI](#move-the-arm-from-cli)
- [Full Autonomous Pipeline](#full-autonomous-pipeline)
- [Grasp Detection (ur_grasp)](#grasp-detection-urgrasp)
- [UR3 Reinforcement Learning (SAC)](#ur3-reinforcement-learning-sac)
- [Force Control / Compliant Grasping (`ur_force_control`)](#force-control--compliant-grasping-urforcecontrol)
- [Behavior Tree Task Planner (`ur_bt_planner`)](#behavior-tree-task-planner-urbtplanner)
- [Conveyor Belt Simulation (`ur_conveyor`)](#conveyor-belt-simulation-urconveyor)
- [Dual-Arm Support](#dual-arm-support)
- [Visualization & Logging](#visualization--logging)
- [Gripper Benchmark (`testing/`)](#gripper-benchmark-testing)
- [VLM Target Selection and Grasp Comparison](#vlm-target-selection-and-grasp-comparison)
- [Future Scope / Work in Progress](#future-scope--work-in-progress)
- [Limits](#limits)

## Demo

![alt text](<assets/gazebo_simonline-video-cutter.com-ezgif.com-video-to-gif-converter (1).gif>)

---

## Installation

Requires [ROS 2 Humble](https://docs.ros.org/en/humble/index.html) and **Gazebo Harmonic** (`gz-sim` 8.x) — Ignition Fortress (gz-sim 6) will not work.

```bash
git clone https://github.com/darshmenon/UR3_ROS2_PICK_AND_PLACE.git
cd UR3_ROS2_PICK_AND_PLACE

export ROS_DISTRO=humble   # or jazzy
sudo apt install ros-$ROS_DISTRO-rviz2 ros-$ROS_DISTRO-joint-state-publisher \
  ros-$ROS_DISTRO-robot-state-publisher ros-$ROS_DISTRO-ros2-control \
  ros-$ROS_DISTRO-ros2-controllers ros-$ROS_DISTRO-controller-manager \
  ros-$ROS_DISTRO-joint-trajectory-controller ros-$ROS_DISTRO-position-controllers \
  ros-$ROS_DISTRO-gz-ros2-control ros-$ROS_DISTRO-ros2controlcli \
  ros-$ROS_DISTRO-moveit ros-$ROS_DISTRO-moveit-ros-perception \
  ros-$ROS_DISTRO-simple-grasping ros-$ROS_DISTRO-cv-bridge \
  ros-$ROS_DISTRO-tf2-ros ros-$ROS_DISTRO-tf2-geometry-msgs ros-$ROS_DISTRO-pcl-ros

# Jazzy only, also install: ros-jazzy-ros-gz-sim ros-jazzy-ros-gz-bridge ros-jazzy-moveit-planners-stomp
# (STOMP isn't packaged for Humble — leave it out, the planner init fails silently and is harmless)

pip3 install -r requirements.txt
pip3 install py-trees          # required for ur_bt_planner

# Ollama, for the LLM planner: install from https://ollama.com, then
ollama pull llama2:latest

# Build for Gazebo Harmonic. gz_ros2_control is built from source in src/ because the apt package
# (ros-humble-gz-ros2-control) targets Ignition Fortress and silently fails to load on Harmonic.
source /opt/ros/$ROS_DISTRO/setup.bash
GZ_VERSION=harmonic colcon build --symlink-install --cmake-args -DCMAKE_POLICY_VERSION_MINIMUM=3.5
source install/setup.bash
```

### Standalone tools

Small tools that work on any ROS 2 arm, not only this one. They are separate repositories and change nothing on the robot unless noted.

| Tool | Answers |
|---|---|
| [armdoc](https://github.com/darshmenon/armdoc) | Why isn't my arm moving? |
| [armchaos](https://github.com/darshmenon/armchaos) | Does my arm software notice bad joint data? (simulation and test setups only: it corrupts a copy of the topic and can switch a controller off) |
| [forcetrace](https://github.com/darshmenon/forcetrace) | Did the press or insertion work, or jam, and how hard did it push? |
| [trajlens](https://github.com/darshmenon/trajlens) | Is this arm motion smooth and within limits? |
| [graspdoc](https://github.com/darshmenon/graspdoc) | A pick-and-place trial says success (or failed): what really happened? Reads one trial record and names the failure, no ROS or simulator needed. |

```bash
source /opt/ros/humble/setup.bash
python3 -m venv --system-site-packages ~/doctor-venv && source ~/doctor-venv/bin/activate
pip install armdoc
armdoc --once 10 --moveit      # drop --moveit if MoveIt is not running
```

A report with no errors does not prove the pick will succeed. See each repository for its install and usage.

---

## MoveIt Task Constructor Setup

[MTC](https://github.com/ros-planning/moveit_task_constructor) source is already patched and vendored in `src/moveit_task_constructor/` for both Humble and Jazzy — `colcon build` above covers it, no extra steps.

MTC needs MongoDB (`warehouse_ros_mongo`) running:

```bash
curl -fsSL https://www.mongodb.org/static/pgp/server-7.0.asc | \
  sudo gpg -o /usr/share/keyrings/mongodb-server-7.0.gpg --dearmor
echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-7.0.gpg ] https://repo.mongodb.org/apt/ubuntu jammy/mongodb-org/7.0 multiverse" | \
  sudo tee /etc/apt/sources.list.d/mongodb-org-7.0.list
sudo apt-get update && sudo apt-get install -y mongodb-org
sudo systemctl enable --now mongod
```

Verify with `mongosh`. Humble/Jazzy API differences: [`ur_mtc_pick_place_demo/README.md`](ur_mtc_pick_place_demo/README.md).

Run MTC with one command (Gazebo + MoveIt first, MTC started after it is up), then trigger a pick and place:

```bash
ros2 launch ur_gazebo mtc_demo.launch.py gripper:=robotiq_2f_85        # default gripper is $UR_GRIPPER, else onrobot_rg2
ros2 service call /mtc_bt/run std_srvs/srv/Trigger {}                  # retries on failure; progress on /mtc_bt/status
```

**Quickstart: MTC with Gazebo and RViz** (after the install above, in a new terminal):

```bash
source /opt/ros/humble/setup.bash && source install/setup.bash
ros2 launch ur_gazebo mtc_demo.launch.py                      # Gazebo window + RViz + MoveIt + MTC
```

1. Wait about 80 s until the log prints `MTCRetryNode ready`. Gazebo and MoveIt start first, MTC follows after `mtc_delay` (50 s).
2. In a second terminal (same `source` lines) start the pick and place: `ros2 service call /mtc_bt/run std_srvs/srv/Trigger {}`
3. Watch it in RViz (Motion Planning Tasks panel shows each stage) and in the Gazebo window. `Task executed successfully` in the launch log means it worked.

| Argument | Default | Use |
|---|---|---|
| `gripper` | `$UR_GRIPPER`, else `onrobot_rg2` | `robotiq_2f_85`, `robotiq_2f_140`, `onrobot_rg2`, `onrobot_rg6` |
| `use_gazebo_gui` / `use_rviz` | `true` / `true` | set `false` to run without that window |
| `world_file` | `colored_cylinder.world` | any file from `ur_gazebo/worlds/` |
| `table_height` | `1.015` | arm mount height, must match the world; use `0.0` for the conveyor world |
| `max_attempts` | `5` | retries before giving up |

To run several setups side by side, or on a machine with other ROS 2 systems, set `export ROS_DOMAIN_ID=77` in every terminal first.

<table>
  <tr>
    <td align="center"><img src="assets/gifs/mtc_rg2_cylinder.gif" width="340"><br><sub><b>OnRobot RG2</b>, 5 cm cylinder</sub></td>
    <td align="center"><img src="assets/gifs/mtc_2f85_cube.gif" width="340"><br><sub><b>Robotiq 2F-85</b>, 5 cm cube</sub></td>
  </tr>
</table>

<sub>MTC plans the whole pick and place before moving; the long planning pause is cut from these GIFs.</sub>

RViz view of one MTC pick and place per object shape (OnRobot RG2). The table, the mount table and the detected object are collision objects built from the point cloud, and the task tree shows the grasp candidates.

<table>
  <tr>
    <td align="center"><img src="assets/gifs/mtc_rviz_pick_box.gif" width="400"><br><sub><b>Box</b>, 5 cm</sub></td>
    <td align="center"><img src="assets/gifs/mtc_rviz_pick_cylinder.gif" width="400"><br><sub><b>Cylinder</b>, 5 cm diameter, 8 cm tall</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="assets/gifs/mtc_rviz_pick_tall_box.gif" width="400"><br><sub><b>Tall box</b>, 4 x 4 x 9 cm</sub></td>
    <td align="center"><img src="assets/gifs/mtc_rviz_pick_ball.gif" width="400"><br><sub><b>Ball</b>, 6 cm diameter</sub></td>
  </tr>
</table>

Reproduce: `python3 testing/benchmark_mtc.py --grippers robotiq_2f_140 --objects cylinder_5cm --trials 10 --attempts 2 --record-dir <dir>`

---

## How the Planning Scene and MTC Work

<img src="assets/architecture_planning_mtc.svg" alt="Planning scene server and MoveIt Task Constructor architecture" width="100%">

1. **Perception** (`get_planning_scene_server`) turns the head depth camera's point cloud into collision objects: it crops to a region of interest, masks the arm, fits the table plane, clusters the objects and fits a box, cylinder or sphere to each. It also adds the mount table the arm stands on.
2. **MTC** (`mtc_node`) asks the server for those objects and the target, adds them to the MoveIt planning scene, then builds one task: open gripper, move to pick, approach, grasp, lift, move to place, release, retreat, park the arm. It plans the whole task before moving.
3. **MoveIt** (`move_group`) checks every motion against the planning scene and its collision matrix, and sends the joint trajectories to the arm and gripper controllers in Gazebo.
4. **Choosing the target** is separate from perception: `label_target_node` turns a colour or YOLO label into `/vlm/target_pose`, and the server picks the point-cloud object nearest that pose.

Scene audit (not yet run live): `ros2 run ur_perception scene_audit_node` logs a warning when a collision object overlaps the arm's own links (the phantom-cluster failure), is both in the world and attached, or sits below the table. Checks are in `ur_perception/scene_audit.py` with offline tests.

Server settings (crop box, mount table, floor, ROI cloud) are in `ur_mtc_pick_place_demo/config/get_planning_scene_server.yaml`; planning timeout and joint speed are in `mtc_node_params*.yaml`.

---

## Launch Instructions

### Full MTC Pick-and-Place Demo

![alt text](assets/mtc.png)

![alt text](assets/exec.gif)

```bash
source install/setup.bash
bash ur_mtc_pick_place_demo/scripts/robot.sh              # GUI
USE_GAZEBO_GUI=false bash ur_mtc_pick_place_demo/scripts/robot.sh   # no window
```

That script just runs three launches in order (sim+MoveIt → planning scene server → pick/place task). Success looks like `Task executed successfully`. Occasional execute `-3` is RRTConnect random-seed variance, not a bug — rerun, or use the MTC retry wrapper (`ur_bt_planner`, see [its README](ur_bt_planner/README.md)) for automatic retry.

Or run the three launches yourself, one terminal each (`export ROS_DOMAIN_ID=77` and `source install/setup.bash` in all of them):

```bash
ros2 launch ur_gazebo full_demo.launch.py brain:=none world:=colored_blocks.world   # 1. Gazebo + MoveIt + RViz
ros2 launch ur_mtc_pick_place_demo get_planning_scene_server.launch.py             # 2. point cloud -> collision objects
ros2 launch ur_mtc_pick_place_demo pick_place_demo.launch.py                       # 3. one MTC pick and place
```

Wait for `You can start planning now!` in terminal 1 before starting 2 and 3.

`get_planning_scene_server` turns the head depth cloud into MoveIt collision objects: crops to the workspace, masks the arm, RANSAC-fits the support plane and the object (box, cylinder or sphere), adds the mount table, and serves them via `/get_planning_scene_ur`. The cropped cloud is published on `/perception/roi_cloud` (add it in RViz as a PointCloud2); the crop box, mount table and floor are parameters in `ur_mtc_pick_place_demo/config/get_planning_scene_server.yaml`. Falls back to a known table+cylinder if perception fails or `force_fallback_scene:=true`.

### Pick a Chosen Object (several objects on the table)

Six objects on the table, one picked by colour. Each GIF is one run of the commands below with a different label.

<table>
  <tr>
    <td align="center"><img src="assets/gifs/mtc_gz_pick_green.gif" width="400"><br><sub><b>green</b>: green box</sub></td>
    <td align="center"><img src="assets/gifs/mtc_gz_pick_blue.gif" width="400"><br><sub><b>blue</b>: blue box</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="assets/gifs/mtc_gz_pick_yellow.gif" width="400"><br><sub><b>yellow</b>: yellow cylinder</sub></td>
    <td align="center"><img src="assets/gifs/mtc_gz_pick_orange.gif" width="400"><br><sub><b>orange</b>: orange tall box</sub></td>
  </tr>
</table>

Run each block in its own terminal (`source /opt/ros/humble/setup.bash && source install/setup.bash` first in every terminal).

```bash
# 1. Gazebo (window on) + MoveIt. Wait for "You can start planning now!"
export ROS_DOMAIN_ID=77
ros2 launch ur_gazebo ur.gazebo.launch.py world_file:=colored_two_objects.world use_rviz:=false gripper:=onrobot_rg2
```

```bash
# 2. Colour detector, planning scene server, label to target bridge (wait about 20 s afterwards)
export ROS_DOMAIN_ID=77
ros2 launch ur_perception perception.launch.py use_sim_time:=true &
ros2 launch ur_mtc_pick_place_demo get_planning_scene_server.launch.py &
ros2 run ur_perception label_target_node.py
```

```bash
# 3. Choose the object (green, blue, yellow or orange) and run one pick and place
export ROS_DOMAIN_ID=77
ros2 topic pub --once /target/select std_msgs/msg/String "{data: green}"
ros2 launch ur_mtc_pick_place_demo pick_place_demo.launch.py gripper:=onrobot_rg2
```

`red` matches two objects (a cylinder and a ball), so use a colour that is unique. Planning time varies (about 10 s to a couple of minutes, the planners are randomised); execution takes about 20 s. `Task executed successfully` in terminal 3 means it worked.

### Full Simulation in Gazebo

```bash
ros2 launch ur_gazebo ur.gazebo.launch.py                       # default, Robotiq 2F-85
ros2 launch ur_gazebo ur.gazebo.launch.py gripper:=robotiq_2f_140
ros2 launch ur_gazebo ur.gazebo.launch.py gripper:=onrobot_rg2   # or onrobot_rg6
ros2 launch ur_gazebo ur.gazebo.launch.py wrist_camera:=true     # eye-in-hand instead of head cam
```

| World | Table | Objects |
|---|---|---|
| `empty.world` | no | none |
| `empty_red_cylinder.world` | no | red cylinder at `(0.36, 0, 0.06)` |
| `pick_and_place_demo.world` | yes | red cylinder + YCB props |

Launch args: `use_rviz`, `use_move_group`, `use_gazebo_gui` (all default `true`), `gripper` (default `robotiq_2f_85`), `world_file`, `table_height`, `rviz_config` (default `moveit_config/rviz/moveit.rviz` — see [Visualization & Logging](#visualization--logging) for a leaner alternative).

### Interactive MoveIt Planning in RViz

Starts move_group + RViz with `ompl` (default) and `pilz_industrial_motion_planner` pipelines.

1. **Planning Group** → `arm`
2. **Context** → Planning Library → `OMPL`, Planner → `RRTConnectkConfigDefault`
3. Drag the interactive marker to a goal, click **Plan & Execute**

Cartesian (straight-line) moves: RViz **Cartesian Path** tab, or Pilz `LIN`/`PTP`/`CIRC` planners. Configs: `moveit_config/config/ompl_planning.yaml`, `pilz_cartesian_limits.yaml`.

To attach RViz/MoveIt to a sim already running without a window, use `moveit_config move_group.launch.py` with `use_move_group`/`use_rviz`/`use_sim_time` flags instead.

Wait ~10-15s after launch, then confirm:

```bash
ros2 control list_controllers   # arm_controller, gripper_controller, joint_state_broadcaster — all active
```

---

## Supported Grippers

| Gripper | Arg | Actuated joint | Range (open→closed) |
|---|---|---|---|
| Robotiq 2F-85 | `robotiq_2f_85` | `finger_joint` | 0.0 → 0.8 |
| Robotiq 2F-140 | `robotiq_2f_140` | `finger_joint` | 0.0 → 0.8 |
| OnRobot RG2 | `onrobot_rg2` | `gripper_joint` | 0.0 → 1.3 |
| OnRobot RG6 | `onrobot_rg6` | `gripper_joint` | 0.0 → 1.3 |

**Default gripper: `onrobot_rg2`** (best benchmark result, see below). Every single-arm launch file reads `UR_GRIPPER`, so `export UR_GRIPPER=robotiq_2f_85` switches the whole stack (Gazebo, MoveIt, MTC, `MotionExecutor`) at once; the `gripper:=` launch argument still overrides it. The dual-arm launches stay on the Robotiq grippers.

All use `position_controllers/GripperActionController`. Mimic joints are state-only — Gazebo Harmonic enforces `<mimic>` constraints at the physics level.

![alt text](assets/gripper.png)

```bash
ros2 action send_goal /gripper_controller/gripper_cmd control_msgs/action/GripperCommand \
  "{command: {position: 0.5, max_effort: 50.0}}"
```

Useful debug commands: `ros2 topic echo /joint_states`, `ros2 topic hz /camera_head/depth/color/points`, `ros2 run tf2_ros tf2_echo base_link tool0`.

---

## Move the Arm from CLI

```bash
ros2 action send_goal /arm_controller/follow_joint_trajectory control_msgs/action/FollowJointTrajectory \
'{"trajectory": {"joint_names": ["shoulder_pan_joint","shoulder_lift_joint","elbow_joint","wrist_1_joint","wrist_2_joint","wrist_3_joint"],
  "points": [{"positions": [0.0, -1.57, 1.57, 0.0, 1.57, 0.0], "time_from_start": {"sec": 2, "nanosec": 0}}]}}'
```

Automation script: `python3 ur_system_tests/scripts/arm_gripper_loop_controller.py`. GUI: `python3 ur_system_tests/scripts/gui.py`.

![alt text](assets/looponline-video-cutter.com-ezgif.com-video-to-gif-converter.gif)

---

## Full Autonomous Pipeline

`full_demo.launch.py` brings up Gazebo, MoveIt, perception, grasp detection, and a selectable brain (mutually exclusive):

```bash
ros2 launch ur_gazebo full_demo.launch.py brain:=llm      # Ollama, via /llm_planner/command
ros2 launch ur_gazebo full_demo.launch.py brain:=rl model_path:=ur_rl_training/models/checkpoints/<run>/best_model.zip
ros2 launch ur_gazebo full_demo.launch.py brain:=openvla task:="pick the red block and place it in the bin"
ros2 launch ur_gazebo full_demo.launch.py brain:=none     # perception + grasp only
```

Startup sequence: Gazebo+MoveIt → perception (60s) → grasp (62s) → brain (65s).

None of the brains here use MTC: the LLM brain drives the arm through `MotionExecutor`, and the RL and OpenVLA policies publish joint trajectories directly. The MTC pipeline with its own point-cloud scene server and behavior-tree retry is a separate launch (`ros2 launch ur_gazebo mtc_demo.launch.py`); the two are not chained.

```
Camera/Depth  → ur_perception → /detected_objects        → LLM planner / RL policy
PointCloud2   → ur_grasp      → /ur_grasp/grasp_pose      → RL policy (overrides perception)
Camera        → OpenVLA       → /arm_controller/joint_trajectory
```

---

## Grasp Detection (ur_grasp)

Estimates grasp poses from the D435 point cloud — `simple_grasping` (PCL RANSAC, primary) or a built-in HSV-centroid fallback.

```bash
ros2 launch ur_grasp grasp_detection.launch.py colour:=red
python3 testing/test_grasp.py --colour red --execute
```

For eye-in-hand: launch sim with `wrist_camera:=true`, then point `grasp_detection.launch.py` at `camera_topic:=/camera_wrist/depth/color/points`. Publishes `/ur_grasp/grasp_pose` and `/ur_grasp/grasp_marker`.

---

## UR3 Reinforcement Learning (SAC)

Trains SAC in MuJoCo, deploys to Gazebo — reach → grasp → lift → place curriculum (auto-advances at eval reward ≥ 400), with domain randomization on mass/friction/size/noise.

```bash
cd ur_rl_training
python3 scripts/train.py --timesteps 3000000
python3 scripts/train.py --resume models/checkpoints/<run>/best_model   # resume from checkpoint
```

Deploy to Gazebo:

```bash
ros2 launch ur_gazebo ur.gazebo.launch.py world_file:=rl_policy_demo.world
ros2 launch ur_rl_training rl_policy.launch.py model_path:=ur_rl_training/models/checkpoints/<run>/best_model.zip
```

Key params: `action_scale` (0.1), `step_dt` (0.01), `control_rate_hz` (100), `phase` (0-3); object position auto-overridden by perception/grasp topics when running.

Eval without a window: `python3 ur_rl_training/scripts/eval_headless.py --model <path> --episodes 20`.

Compare training runs (reads all `ur_rl_training/logs/*/evaluations.npz`, no launch needed):

```bash
python3 testing/plot_rl_run_comparison.py
# -> testing/rl_learning_curves.png, testing/rl_best_reward_bar.png
```

---

## Force Control / Compliant Grasping (`ur_force_control`)

**Gripper contact.** Watches `finger_joint` effort and stops before crushing.

```bash
ros2 launch ur_force_control ft_monitor.launch.py
```
Topics `/ft/finger_effort`, `/ft/contact_detected`; service `/ft/compliant_close`. Also `MotionExecutor.compliant_close_gripper()` and `.compliant_pick()`.

**Wrench estimate (no F/T sensor).** `F ≈ pinv_damped(Jᵀ)·τ_ext` from joint effort, gravity from Pinocchio.

```bash
ros2 launch ur_force_control wrench_estimator.launch.py
ros2 topic echo /ft/estimated_wrench
ros2 service call /ft/zero_wrench std_srvs/srv/Trigger {}
```
Params: `force_threshold_n` (15.0), `damping_lambda` (0.05). Gazebo effort readback does not track commanded torque, so use the estimate for contact detection, not absolute force.

**Impedance control.** Use the Cartesian impedance plugin (effort in the controller-manager loop: 250 Hz with the default `ros2_controllers.yaml`, 500 Hz with `ros2_controllers_peg.yaml`). Joint impedance (`τ = K(q_des−q) − D·q̇ + g(q)`) is legacy and needs the effort bridge.

```bash
ros2 launch ur_force_control cartesian_impedance.launch.py
# legacy joint impedance
ros2 launch ur_force_control joint_impedance.launch.py
ros2 control switch_controllers --deactivate arm_controller --activate forward_command_controller_effort
ros2 topic pub --once /joint_impedance_controller/target_positions std_msgs/msg/Float64MultiArray "{data: [0.0, -1.57, 1.57, 0.0, 1.57, 0.0]}"
ros2 control switch_controllers --deactivate forward_command_controller_effort cartesian_impedance_controller --activate arm_controller
```
Use `arm_controller` for MoveIt. Joint impedance holds pose via `/joint_impedance_controller/hold_current_pose`.

**Admittance and payload.** `admittance_node` moves a target pose to hold a set force (defaults `max_speed` 0.02, damping 150; `rotational:=true` also turns the tool from the moment). `payload_node` estimates payload mass and centre of mass from the wrench at rest in two or more orientations and publishes a compensated wrench. Checked offline and in MuJoCo only (`testing/mujoco_admittance_loop.py`, `testing/mujoco_payload_estimate.py`), not in Gazebo. Details and analysis figures: `ur_force_control/README.md`.

<img src="assets/gifs/admittance_press_mujoco.gif" alt="UR3 pressing a wall at 5 N with the admittance controller in MuJoCo" width="560">

*MuJoCo, not Gazebo: a 20 kN/m wall, settles at 5.6 N against a 5 N target; the estimate reads 5.0 N. MP4: `assets/gifs/admittance_press_mujoco.mp4`.*

**Peg in hole (Cartesian impedance + spiral search).** In Gazebo without a window the UR3 holds a peg over a hole and pushes it in. If the peg lands on the top face (axial force up, depth about 0), the task node spirals around the nominal hole until `hole_found` (axial force low, depth > 3 mm). Control law and spiral: `ur_force_control/admittance.py`.

<table>
  <tr>
    <td align="center"><img src="assets/gifs/peg_in_hole_ur3.gif" width="260"><br><sub>0.4 mm off: goes straight in</sub></td>
    <td align="center"><img src="assets/gifs/peg_in_hole_ur3_jam.gif" width="260"><br><sub>4 mm off, no search: jams</sub></td>
    <td align="center"><img src="assets/gifs/peg_in_hole_ur3_spiral.gif" width="260"><br><sub>4 mm off, spiral search: finds the hole</sub></td>
  </tr>
</table>

| Case | Start offset | Result | Peak axial force |
|---|---|---|---|
| Aligned | 0.4 mm | inserted 27 mm | 0.7 N |
| Jammed (no search) | 4 mm | stuck at 1 mm depth | 21.6 N |
| Spiral search | 4 mm | inserted 27 mm in ~14 s | 3.6 N while searching |

Force plots are `assets/gifs/peg_in_hole_ur3*_forces.png`, with raw data in the matching `.csv`.

```bash
python3 ur_force_control/scripts/record_peg_in_hole.py --out assets/gifs/peg_in_hole_ur3_spiral.gif --offset-x 0.004 --search
```
Runs the sim without a window, films the close-up camera, and writes the GIF, CSV and force plot. Forces come from the joint-effort estimate, so they are relative, not calibrated.

---

## Behavior Tree Task Planner (`ur_bt_planner`)

Hierarchical [py_trees](https://py-trees.readthedocs.io/) pick-and-place with IK-failure retry via a Selector fallback:

```bash
ros2 launch ur_bt_planner bt_planner.launch.py pick_x:=0.35 pick_y:=0.0 pick_z:=0.05 place_x:=0.15 place_y:=0.30 place_z:=0.08
ros2 service call /bt/run_pick_place std_srvs/srv/Trigger {}
```

---

## Conveyor Belt Simulation (`ur_conveyor`)

Spawns random-color boxes at the belt entry, moves them to the pick zone, publishes `/conveyor/object_ready`.

```bash
ros2 launch ur_conveyor conveyor.launch.py spawn_interval_s:=6.0 belt_speed:=0.03
ros2 service call /conveyor/start std_srvs/srv/Trigger {}
```

Topics/services: `/conveyor/object_ready`, `/conveyor/picked`, `/conveyor/start`, `/conveyor/stop`.

The arm picks each box off the belt and drops it on the bin of its colour (`python3 testing/conveyor_pick_demo.py`).

<p align="center"><img src="assets/gifs/conveyor_pick_place.gif" width="560"></p>

<table align="center">
  <tr>
    <td align="center"><img src="assets/gifs/conveyor_belt.gif" width="380"><br><sub>belt feed</sub></td>
    <td align="center"><img src="assets/gifs/yolo_conveyor.gif" width="380"><br><sub>YOLO detection on the belt</sub></td>
  </tr>
</table>

---

## Dual-Arm Support

![alt text](assets/dual_arm_rviz.png)

Two UR3 arms (`left_`/`right_`) in one Gazebo model.

```bash
ros2 launch ur_gazebo dual_ur.gazebo.launch.py
ros2 launch ur_gazebo dual_mtc_pick_place.launch.py
ros2 launch ur_bt_planner dual_mtc_retry.launch.py
ros2 launch ur_sorting_demo dual_sorting_demo.launch.py
```

MoveIt groups: `left_arm`, `right_arm`, `left_gripper`, `right_gripper`, `both_arms`.

| Coordinated carry | Handover | Bottle opening |
|:---:|:---:|:---:|
| <img src="assets/gifs/dual_arm_carry.gif" alt="Both arms carrying one object" width="300"> | <img src="assets/gifs/dual_arm_handover.gif" alt="Left arm hands a bar to the right arm" width="300"> | <img src="assets/gifs/dual_arm_bottle.gif" alt="One arm holds a bottle while the other twists the cap" width="300"> |
| 12 joints solved together | 26 cm bar, 18 cm up, 4 degrees of tilt | 6.11 of 6.28 rad, sim cap has no threads |

### Coordinated carry

`ur_dual_coordination` solves all 12 joints together while both hands hold one object.

```bash
ros2 launch ur_dual_coordination dual_coordination.launch.py   # with the dual-arm sim running
ros2 service call /dual/grasp std_srvs/srv/Trigger {}
ros2 topic pub --once /dual/object_target geometry_msgs/msg/PoseStamped \
  "{header: {frame_id: world}, pose: {position: {x: 0.2, y: 0.0, z: 0.31}, orientation: {w: 1.0}}}"
ros2 service call /dual/release std_srvs/srv/Trigger {}
```

### Pick by name and handover

An overhead depth camera finds the named object. The grip depends on its shape:

| Object | Grip |
|---|---|
| 21 cm or longer | Two hands, either side of the middle |
| Shorter | One hand at the middle |
| Wider than 7.5 cm or flatter than 2.5 cm | Refused |

`testing/dual_pick.py bar --hold 4` is the two-hand pick with a stepped, drift-checked lift (`lift_together`), one re-grip, then a handover fallback. With joint effort limits scaled 5x it lifts the bar 20 cm with no slip, so the failure is the 12 Nm wrist torque limit, not the planning. With the stock limits the first lift works (75 mm, 1 degree tilt) and the extra raise still drops a hand, so it is not reliable yet.

In the handover the left arm lifts, the right arm takes hold, then the left lets go. The two-hand pick straight off the table is not reliable yet.

### Marker visual servoing

Goal: two arms find an object by sight and pick it up together. Each wrist camera spots an ArUco marker on its end of a bar and steers the gripper to it. The arms arrive together and keep clear of each other. Built from a Kalman filter, position-based visual servoing, damped least-squares IK, arrival-time sync and a whole-arm distance guard.

<p align="center"><img src="assets/gifs/dual_marker_servo.gif" alt="Two UR3 arms servoing to two ArUco markers from their wrist cameras" width="560"></p>

```bash
ros2 launch ur_gazebo dual_ur.gazebo.launch.py world_file:=dual_marker.world use_dual_wrist_cameras:=true
ros2 launch ur_visual_servo dual_marker_servo.launch.py
ros2 service call /dual_marker_servo/look_down std_srvs/srv/Trigger {}
ros2 service call /dual_marker_servo/start std_srvs/srv/Trigger {}
```

Picking the bar up with both hands (MuJoCo has no camera: marker position is the true bar-end point plus noise):

Progress:

| Step | MuJoCo (no camera) | Gazebo (camera in the loop) |
|---|---|---|
| Find the markers and reach them | done, within 4 mm | done, within 1 mm in XY and about 8 mm in height |
| Grasp the bar with both hands | done, 20 of 20 runs | in progress |
| Lift it together | done, 8 cm or more, under 15 degrees of tilt | in progress |

MuJoCo: 20 of 20 at 2 mm and 6 mm marker noise, and with the bar moved up to 3 cm. Gazebo: single runs. Run: `python3.12 testing/mujoco_dual_lift.py [--gif out.gif]`.

<p align="center"><img src="assets/gifs/single_marker_approach.gif" alt="One UR3 finding a marker on a cube with its wrist camera and descending onto it" width="560"></p>

*Single arm, Gazebo, one run, 4x speed: finds the marker with the wrist camera, squares the gripper to the cube and descends. This clip stops before the grasp. In separate runs with the OnRobot RG2 the cube was lifted in 2 of 3, but it slipped out of the grip later, so grasping is not reliable.*

Details in [`ur_visual_servo/README.md`](ur_visual_servo/README.md); the ROS-free modules are also in [marker-servo](https://github.com/darshmenon/marker-servo).

---

## Visualization & Logging

**RViz.** The default config (`moveit_config/rviz/moveit.rviz`, also used by `dual_ur.gazebo.launch.py` via `dual_ur.rviz`) now starts framed on the workspace instead of zoomed out to the whole world, has the MTC **Motion Planning Tasks** panel pre-expanded with computation times shown, and carries a **Detection Image** display (`/detection_image`, off by default — enable it in the Displays panel when `ur_perception`'s object detector is running).

For a monitoring-only view (no planning controls, no MTC debug panel), pass an alternate config:

```bash
ros2 launch ur_gazebo ur.gazebo.launch.py \
  rviz_config:=$(ros2 pkg prefix moveit_config)/share/moveit_config/rviz/operator_view.rviz
```

**Native log/plot viewers.** `rqt_console` and PlotJuggler, wired up as a convenience launch:

```bash
ros2 launch ur_web_dashboard view_logs.launch.py                    # both
ros2 launch ur_web_dashboard view_logs.launch.py plotjuggler:=false # rqt_console only
```

---

## Gripper Benchmark (`testing/`)

### Pick and place with each gripper

<table>
  <tr>
    <td align="center"><img src="assets/gifs/2f85_cylinder.gif" width="340"><br><sub><b>Robotiq 2F-85</b>, 5 cm cylinder</sub></td>
    <td align="center"><img src="assets/gifs/2f140_cube.gif" width="340"><br><sub><b>Robotiq 2F-140</b>, 5 cm cube</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="assets/gifs/rg2_cube.gif" width="340"><br><sub><b>OnRobot RG2</b> (default), 5 cm cube</sub></td>
    <td align="center"><img src="assets/gifs/rg6_cube.gif" width="340"><br><sub><b>OnRobot RG6</b>, 5 cm cube</sub></td>
  </tr>
</table>

### Different shapes (OnRobot RG2)

<table>
  <tr>
    <td align="center"><img src="assets/gifs/rg2_tall_box.gif" width="340"><br><sub>tall box</sub></td>
    <td align="center"><img src="assets/gifs/rg2_cylinder.gif" width="340"><br><sub>5 cm cylinder</sub></td>
  </tr>
</table>

<details>
<summary>The same runs as still contact sheets (arm at home, approach, grasp, lift, carry, placed)</summary>

<table>
  <tr>
    <td align="center"><img src="assets/pick_and_place_robotiq_2f_85.png" width="400"><br><sub>Robotiq 2F-85, 5 cm cube</sub></td>
    <td align="center"><img src="assets/pick_and_place_robotiq_2f_140.png" width="400"><br><sub>Robotiq 2F-140, 5 cm cube</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="assets/pick_and_place_onrobot_rg2.png" width="400"><br><sub>OnRobot RG2, 5 cm cube</sub></td>
    <td align="center"><img src="assets/pick_and_place_onrobot_rg6.png" width="400"><br><sub>OnRobot RG6, 5 cm cube</sub></td>
  </tr>
</table>

</details>

### Pad friction in Gazebo

Friction set on a link that a fixed joint merges into its parent is dropped from the generated SDF, so the 2F-85 pads had no friction until it was also set on the inner finger. Check with `gz sdf -p`. **Primitive-cylinder placement results are withdrawn** (simulation only). Gazebo Harmonic with Bullet-featherstone can topple a slightly tilted *primitive* cylinder on its own (60 of 60 at 5–15 deg). Benchmark `cylinder_5cm` now uses a shrunk mesh collision (`colored_cylinder_mesh.world`); use `cylinder_5cm_primitive` only to reproduce the old artefact. See `docs/CYLINDER_SIM_ARTEFACT_2026-11-28.md`.

### Running it

```bash
python3 testing/benchmark_grippers.py --trials 5 --domain 91 --output results.csv   # all grippers x objects
python3 testing/benchmark_grippers.py --grippers onrobot_rg2 --objects cube_5cm --record-dir frames/   # + PASS/FAIL image strips
python3 testing/benchmark_grippers.py --summarise-csv results.csv                   # print the table again
```

### Demo data linter (`testing/demo_lint.py`)

Checks recorded demonstrations before imitation learning (BC, ACT) uses them: non-finite values, short episodes, timestamp gaps or reversals, idle stretches, jerk spikes, episodes where the object never moved, and actions that do not match the next state. Reads the MTC `.npz` demos, the `expert_demos.py` transition files and `.h5` episodes. Thresholds are constants at the top of the file; checks that need a missing field (for example no clock in the transition files) are reported as skipped, not passed. Idle stretches and jerk spikes are advisory: their thresholds are not calibrated, so they are shown but do not change the exit status.

```bash
python3 testing/demo_lint.py ~/ur3_rl_demos/mtc             # exit 0 no hard flags, 1 hard flag or unreadable file, 2 nothing readable
python3 testing/demo_lint.py ~/ur3_rl_demos/expert.npz --json report.json
python3 -m pytest testing/test_demo_lint.py                 # synthetic good and bad episodes
```

---

## VLM Target Selection and Grasp Comparison

A local vision-language model picks *which* object to grab from a text query; the colour + depth detector
supplies the precise 3D pose. No cloud, no API key.

```bash
ollama pull qwen2.5vl:3b                      # 3.2 GB, one time
ros2 launch ur_perception perception.launch.py
ros2 run ur_perception vlm_grounding_node.py   # publishes /vlm/target_pose and /vlm/target_object_id
ros2 topic pub --once /vlm/query std_msgs/String "{data: 'the red cylinder'}"
```

The VLM returns a box, and the detected object inside it becomes the pose (the 3B model's boxes are loose, so the
pose never comes from the box). No match publishes nothing. `get_planning_scene_server` picks the object nearest
`/vlm/target_pose`.

<p align="center"><img src="assets/vlm_target.png" width="640"><br><sub>Query "the red cylinder": VLM box (green) and the detected object it selects (cross)</sub></p>

```bash
ros2 topic echo /vlm/target_object_id          # which detected object the VLM chose
ros2 topic echo /vlm/target_pose               # its pose in base_link
ros2 topic pub --once /vlm/query std_msgs/String "{data: 'the red cylinder'}"
```

The node log prints each answer, for example
`"the red cylinder": box=(245,145,267,172) -> red_0 at base_link (0.342, -0.014, 0.118)`.
The first query takes 15-30 s while Ollama loads the model; later ones take a few seconds.

Picked and placed from a text query, with several objects on the table (Robotiq 2F-85):

<table>
  <tr>
    <td align="center"><img src="assets/gifs/vlm_pick_yellow_cylinder.gif" width="380"><br><sub><b>"the yellow cylinder"</b></sub></td>
    <td align="center"><img src="assets/gifs/vlm_pick_red_cylinder.gif" width="380"><br><sub><b>"the red cylinder"</b></sub></td>
  </tr>
  <tr>
    <td align="center"><img src="assets/gifs/ycb_soup_can_pick.gif" width="380"><br><sub><b>"the soup can"</b> (YCB objects)</sub></td>
  </tr>
</table>

The VLM chose the right object in every run. The pick-and-place itself succeeded in about half of the runs: MTC
sometimes stops when the arm clips a neighbouring object (see `testing/vlm_pick_check.py`).

Check it against Gazebo ground truth (cylinder at 0.35, 0.00):

```bash
python3 testing/vlm_check.py --object cylinder_5cm --domain 78
```

| Method | xy error vs truth | Notes |
|---|---|---|
| Colour + depth detector | 16 mm | red objects only |
| VLM (qwen2.5vl:3b) + detector | 16 mm | picks the right object from "the red cylinder"; refuses absent objects |
| Contact-GraspNet (PyTorch port) | 16-23 mm (contact point) | 58 grasps on the cylinder, all within its 25 mm radius; side grasps, ~6 s per pass |

Contact-GraspNet runs on a captured view with `testing/graspnet_check.py capture|run` (no CUDA build; model
weights come with the repo). It needs the GPU free, so unload the VLM first.

Point-cloud detector fix: clusters taller than `simple_max_object_height` (0.20 m) are dropped. They were the arm's
own links, which made MTC stop mid-execution with "path became invalid". On the 2F-140 + 5 cm cylinder benchmark
the fix addresses that abort (the cylinder pass rates
recorded around it are withdrawn, see *Pad friction in Gazebo*).

## Future Scope / Work in Progress

Checked against the repo (Dec 2026). Already done, so not listed again: VLM text grounding, Contact-GraspNet offline check, `ur_dual_coordination` (12-joint Pinocchio carry + adaptive horizon; sideways/return stall fixed to ~2 mm), `llm_planner_node` VLM target routing, `full_sorting_demo.launch.py`, HDF5 → LeRobot export, doctor harness offline (`testing/doctor_run.py`).

### Arm work left (priority order)

Decided from what actually blocks picks today vs what only matters after sim is trustworthy:

1. **Score every trial the same way.** Wire `doctor_run score` into `benchmark_mtc` / `benchmark_grippers` / `dual_pick` (before/after pose + optional trajlens/forcetrace). Live `doctor_run ready` once a domain is free. Without this, false-success and empty-grasp keep looking like planner wins.
2. **Two-hand pick under stock wrist torque.** `dual_pick.py bar` lifts ~75 mm then drops a hand on the extra raise; 5× effort limits pass. Left: shorter raise (`--raise-max`), grip nearer centre, re-grip, then seeds on bar / cylinder / thin_bar / thick_rod. Coordinated carry itself is fine; the open failure is execution torque, not planning.
3. **Fused cloud into the MTC scene.** `object_reconstructor_node` already publishes a box of the fused cloud to `/planning_scene` as `reconstructed_object`, and `mtc_node` already adds the segmentation objects and inflates the non-target ones (`neighbor_object_margin`). Left: find out whether neighbour clipping on VLM picks (~half of `testing/vlm_pick_check.py`) comes from loose boxes or from objects missing at plan time (`mtc_node` clears known objects at the start of each run), then publish the fused mesh as collision geometry for the neighbours only. Same mesh feeds FoundationPose later.
4. **Obstacle stop and replan.** Today only `testing/obstacle_midexec_demo.py` cancels on tracking error / contact and does not replan. Next: hold before contact, add the object to the planning scene, replan from the stop pose. Single arm first, then dual / MTC.
5. **Dual-arm handover poses + Merger.** Replace placeholder object / place / handover poses (headers still say unconfirmed). Use MTC `Merger` for the two approaches, then hand the grasped object to `/dual/object_target`. MTC still cannot plan two Cartesian goals in one stage ([moveit_task_constructor#390](https://github.com/moveit/moveit_task_constructor/issues/390)); keep the Pinocchio coordinator for the shared carry.
6. **Close the last centimetres in the loop.** MTC plans the whole task open-loop. Pilz `LIN` is already configured for approach / lift / retreat; `ur_visual_servo` already servos to `/ur_grasp/grasp_pose` and is never called from the pick. A/B both on the same seeds for cycle time and the 20 mm place rate.
7. **Sorting supervisor.** `ur_bt_planner` is not yet the supervisor in `full_sorting_demo`. Dual bin YAMLs (`bins_left.yaml` / `bins_right.yaml`) are still single-arm defaults shifted sideways.
8. **Real UR3 path (when hardware exists).** Swap Gazebo `gz_ros2_control` for [Universal_Robots_ROS2_Driver](https://github.com/UniversalRobots/Universal_Robots_ROS2_Driver): factory calibration (TCP is centimetres off without it), `scaled_joint_trajectory_controller`, RTDE `actual_current` bridge for `/current_to_torque/currents`, and hand-eye before any real-camera pick ([easy_handeye2](https://github.com/marcoesposito1988/easy_handeye2) — prove in sim by shifting the camera a known amount). Real gripper is separate: [robotiq/robotiq-ros](https://github.com/robotiq/robotiq-ros); on Jazzy the action is `ParallelGripperCommand`, so `MotionExecutor` must grow that goal type.
9. **Leave force control alone until Gazebo holds.** Admittance / payload / Cartesian impedance exist and pass MuJoCo offline checks; after the switch to effort mode the arm still drifts in this Gazebo and the drift is not repeatable. Do not A/B peg-in-hole or payload estimates here until `testing/effort_diagnostic.py` shows a stable hold. On a real arm, calibrate the placeholder torque constants (11 / 7 Nm/A) against `g(q)`.
10. **Parked / later.** RG6 reach vs torso on close cylinders (geometry, not IK budget). Conveyor moving pick (today is stop-then-grasp). Pad-friction tip-rate A/B (harness ready; earlier mu↑ made cylinders worse). Clutter planner via [isaac_ros_cumotion](https://github.com/nvidia-isaac-ros/isaac_ros_cumotion) (needs a UR3 XRDF) — only after the fused cloud is in the scene, not another padding sweep.

### Perception / policy (after the arm list above)

- **6-DoF object pose.** FoundationPose ROS 2 wrappers ([ammar-n-abbas/FoundationPoseROS2](https://github.com/ammar-n-abbas/FoundationPoseROS2), [IRVLUTD/FoundationPoseROS](https://github.com/IRVLUTD/FoundationPoseROS)); YCB meshes are already in `ur_gazebo`; the pose still has to enter the MoveIt scene.
- **6-DoF grasps into MTC.** GraspGen ([NVlabs/GraspGen](https://github.com/NVlabs/GraspGen), Robotiq 2F-140 checkpoint) ranked grasps should replace the cylinder heuristic in the MTC grasp stage. Contact-GraspNet stays the offline check.
- **VLA fine-tune, not stock OpenVLA.** Prefer OpenVLA-OFT ([arXiv:2502.19645](https://arxiv.org/abs/2502.19645)) or π₀.₅ ([openpi](https://github.com/Physical-Intelligence/openpi)) from the existing LeRobot export. Collector does not write RLDS yet; write the observation/action contract before either training run.

Contributions welcome, especially around sim stability, false-success scoring, and perception-to-action integration.

## Limits

- **Simulation only.** Gazebo and MuJoCo; the arm has not been tested on real hardware.
- **No scored reinforcement-learning policy is claimed.** The SAC training in MuJoCo and its path to Gazebo are a pipeline, not a measured result.
- **Force control on stiff contact.** In the 2026-12-14 rigid-wall test, 8 of 8 admittance and hybrid runs hit the 60 N limit, with peaks of 167 to 238 N. A slower approach and hybrid mode changed nothing, so the cause is the stiff contact under the position-interface servo, not the gains. A soft pad (measured 19.7 kN/m) held 5 N in the admittance run (10 of 10), while the position-only controller held 0 of 10.
- **One run each for some checks.** The position-admittance node on the 20 kN/m Gazebo pad was run live 10 times (2026-12-20): 9 held 2.000 N with first-contact peaks of 6.5 to 8.5 N, and 1 stopped on the force limit. One pad, simulation only.
- **Platform notes.** STOMP is not packaged for ROS 2 Humble, so the planner is left out there.

## Works well with

| Repo | How |
|---|---|
| [armdoc](https://github.com/darshmenon/armdoc) | find why the arm will not move |
| [graspdoc](https://github.com/darshmenon/graspdoc) | find why a grasp fails |
| [trajlens](https://github.com/darshmenon/trajlens) | check planned paths are smooth and in limits |
| [reachlens](https://github.com/darshmenon/reachlens) | check a target is reachable first |
| [forcetrace](https://github.com/darshmenon/forcetrace) | judge insert and press tasks from force logs |
| [armchaos](https://github.com/darshmenon/armchaos) | test how it handles bad joint data |
| [marker-servo](https://github.com/darshmenon/marker-servo) | ArUco visual servoing |
| [ctrlbench](https://github.com/darshmenon/ctrlbench) | C++ vs Python control timings |
| [ur-arm-rl](https://github.com/darshmenon/ur-arm-rl) | uses or checks this repo |
| [isaac-arms](https://github.com/darshmenon/isaac-arms) | uses or checks this repo |
| [pickplace-rl-mobile-manipulator](https://github.com/darshmenon/pickplace-rl-mobile-manipulator) | uses or checks this repo |
| [franka_ros2_robotics](https://github.com/darshmenon/franka_ros2_robotics) | uses or checks this repo |
| [unified_manip_ros2](https://github.com/darshmenon/unified_manip_ros2) | uses or checks this repo |
| [RoboCloud-Hub](https://github.com/darshmenon/RoboCloud-Hub) | uses or checks this repo |

More robotics tools and stacks: [github.com/darshmenon](https://github.com/darshmenon?tab=repositories). If this helps you, a star on the repos you use is appreciated.
