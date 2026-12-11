# ur_force_control

Force and impedance control for the UR3: joint and Cartesian impedance controllers, an external wrench estimator, a gripper force monitor, and a peg-in-hole task. See `PEG_IN_HOLE.md` for the peg-in-hole recording workflow.

## Preferred path: ros2_control Cartesian impedance plugin

`ur_force_control/CartesianImpedanceController` runs **inside** `controller_manager` and writes joint **effort** interfaces every CM tick (default 500 Hz). No `ForwardCommandController` topic hop.

```bash
# sim already up with arm_controller active
ros2 launch ur_force_control cartesian_impedance.launch.py
# optional: fold admittance into the same RT loop (remap wrench in)
ros2 param set /cartesian_impedance_controller enable_admittance true   # before activate, or use launch arg
```

Topics (same names as the old node): `~/target_pose`, `~/stiffness`, `~/tip_pose`, service `~/hold_current_pose`. With `enable_admittance:=true`, also `~/wrench`. Stale `target_pose` past `target_timeout_s` freezes at the current tip.

Do **not** run the legacy `cartesian_impedance_controller` executable at the same time as this plugin (same topic namespace). Deactivate `arm_controller` before activating the plugin (Gazebo position claims beat effort).

## Nodes (legacy / helpers)

- `joint_impedance_controller` (C++ node → `forward_command_controller_effort`): joint-space impedance + gravity. Still useful until a joint plugin exists.
- `cartesian_impedance_controller` (**legacy node** → forward effort topic): same law as the plugin; keep for offline/scripts. Prefer the plugin above.
- `external_wrench_estimator` (C++): estimates the end-effector wrench from joint efforts. Publishes `/ft/estimated_wrench` and `/ft/arm_contact_detected`; service `/ft/zero_wrench`. Params `planning_group`, `force_threshold_n`, `damping_lambda`.
- `ft_monitor_node`: watches finger effort, publishes `/ft/finger_effort` and `/ft/contact_detected`, and offers `/ft/compliant_close` (close until contact). Params `effort_threshold`, `close_step`, `step_interval_s`, `max_effort_limit`.
- `wrench_filter_node.py`: bias removal, 5 Hz low-pass and deadband on a wrench (`~/input` to `~/output`, service `~/zero`). Use it between a noisy source and the admittance node.
- `admittance_node.py`: wrench in, compliant position target out for `cartesian_impedance_controller/target_pose`. Prefer plugin `enable_admittance` when possible.
- `payload_node.py`: payload mass and centre of mass from the wrench at rest (services `~/capture` at two or more tool orientations, `~/solve`, `~/clear`), and a compensated wrench on `~/output`. Maths in `payload.py`. `admittance_node.py` can also turn the tool from the moment with `rotational:=true`.
- `current_to_torque_node.py`: real UR3 only. Converts motor currents (`~/currents`, amps) to joint torques on `/joint_states_torque` using per-joint `torque_const`. The defaults are rough and must be calibrated against g(q). The wrench estimator reads that topic via its `joint_states_topic` param.
- `peg_in_hole_task`: descends over a hole and optionally spiral-searches, driving the Cartesian controller and logging a CSV.

`scripts/` has the MuJoCo peg-in-hole scripts, a Gazebo recorder (`record_peg_in_hole.py`) and a Drake dynamics check.

## Launch files

`cartesian_impedance.launch.py` (activate plugin), `joint_impedance.launch.py`, `wrench_estimator.launch.py`, `ft_monitor.launch.py`, `admittance.launch.py` (filter + outer admittance node), `real_current_sensing.launch.py`.

## Run

```bash
ros2 launch ur_force_control wrench_estimator.launch.py
ros2 launch ur_force_control cartesian_impedance.launch.py
ros2 run ur_force_control peg_in_hole_task --ros-args -p use_sim_time:=true -p search:=true
```
