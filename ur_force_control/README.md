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
- `admittance_node.py`: wrench in, compliant position target out for `cartesian_impedance_controller/target_pose`. `selection` (plugin: `admittance_selection`) makes it hybrid: 1 is a force axis, 0 a position axis. Prefer plugin `enable_admittance` when possible.
- `payload_node.py`: payload mass and centre of mass from the wrench at rest (services `~/capture` at two or more tool orientations, `~/solve`, `~/clear`), and a compensated wrench on `~/output`. Maths in `payload.py`. `admittance_node.py` can also turn the tool from the moment with `rotational:=true`.
- `current_to_torque_node.py`: real UR3 only. Converts motor currents (`~/currents`, amps) to joint torques on `/joint_states_torque` using per-joint `torque_const`. The defaults are rough and must be calibrated against g(q). The wrench estimator reads that topic via its `joint_states_topic` param.
- `peg_in_hole_task`: descends over a hole and optionally spiral-searches, driving the Cartesian controller and logging a CSV.

![UR3 pressing a spring wall at a 5 N target in MuJoCo](../assets/admittance_press_mujoco.png)

*MuJoCo, not Gazebo: `admittance_node` presses a 20 kN/m wall and settles at 5.6 N against a 5 N target; the wrench estimate reads 5.0 N.*

![Admittance press force against time at two approach speeds](../assets/admittance_overshoot.png)

*MuJoCo: the same press at `max_speed` 0.05 and 0.02 m/s. The first contact peaks at 8.8 N and 5.6 N; both settle at 5.6 N true wall force while the estimate reads 5.0 N. The offset is the conditioner: its 0.5 N deadband shrinks every reading toward zero, and the estimator's damped inverse (`lam` 0.05) takes about 0.08 N more. With deadband 0 and `lam` 0.005 the same press settles at 5.00 N with a 5.3 N peak. Keep the deadband in mind when you set a force target. Reproduce with `testing/plot_force_figs.py`.*

![Payload mass estimate error](../assets/payload_estimate.png)

*MuJoCo: `payload_node` maths on five payloads from 0.05 to 1.5 kg. Exact without noise; with 0.1 Nm joint torque noise the mass error is 20% for the 0.05 kg cube, 12% for the 0.08 kg bar, and under 4% from 0.3 kg up. The centre of mass is wrong by tens of mm below 0.8 kg and within about 22 mm at 0.8 kg.*

![Hybrid force and position control, z force and x position](../assets/hybrid_force_position.png)

*Pure-Python admittance against a 20 kN/m wall with `selection:=[0,0,1]`: z is force-controlled and holds 5 N while x is position-controlled and slides 50 mm along the reference. Reproduce with `testing/plot_hybrid.py`; `testing/plot_hybrid.m` plots the same CSV in MATLAB or Octave.*

![Hybrid motion in MuJoCo with force and x position graphs](../assets/hybrid_motion.gif)

*MuJoCo closed loop (Cartesian impedance, gravity compensation, wrench estimate, admittance with `selection=[0,0,1]`): the tool presses a 20 kN/m wall at 5 N and slides 40 mm along x. The estimate reads 5.00 N and the true wall force settles at 5.6 N, the gap being estimator bias; x tracks the ramp within 0.1 mm. Reproduce with `MUJOCO_GL=osmesa python3.12 testing/mujoco_hybrid_gif.py --gif assets/hybrid_motion.gif`; `testing/mujoco_hybrid_loop.py` prints the numbers without rendering.*

**Gazebo press test** (`testing/press_ab.py --pad-stiffness 20000`, 20 kN/m sprung plate, measured 19.7 kN/m). The rigid wall stopped every trial at the 60 N limit, so the plate stands in for a compliant surface.

| Mode and setup | Trials passed | Steady force |
|---|---|---|
| position only | 0 of 10 | 39.7 N, peak 51 N |
| admittance, damping 1000, mass 25 | 10 of 10 | 5.00 N, std 0.001 |
| hybrid (z force, 20 mm slide in y), same gains | 10 of 10 | 5.00 N, y tracks within 0.26 mm |
| hybrid, 15 ms latency, same gains | 0 of 4 | swings 2 Hz, +-2 N |
| hybrid, damping 2000, mass 50, 0.3 N noise, latency 5 to 30 ms | 3 of 3 at each | std 0.02 to 0.11 N |
| same gains, latency 40 ms | 0 of 3 | std about 1 N |

Latency, not noise, causes the swing; doubling the damping halves the loop gain and the approach speed (2.5 mm/s). Three trials per latency, simulated delay only, nothing run on the real arm.

**Position-interface press for a real arm** (`position_admittance_node.py`, launch `position_admittance.launch.py`). Admittance on z with IK and joint commands to the trajectory controller: no controller switch, no effort command. Dry run by default (publishes nothing); live it holds `f_target` (default 2 N) and stops on stale force, force above `abort_force` (10 N), the depth limit, an IK failure, or an arm that lags its command by more than `follow_tol`. In Gazebo on the 20 kN/m pad (`testing/position_admittance_sim.py`): dry run left the arm still (0.0 mm); live, over 10 runs (2026-12-20): 9 held 2.000 N (std 0.001 N in 8 runs, 0.17 N in one) with first-contact peaks of 6.5 to 8.5 N, then retreated; 1 stopped on the force limit (a non-z axis crossed 10 N). Simulation only, one pad; the ROS wiring is checked there, the real UR topics (`scaled_joint_trajectory_controller`, your F/T topic) and a real surface are not.

Optional `jerk_limit` (m/s^3, default 0.0 = off) caps the jerk of the z command in `position_admittance_node.py`; the limited z never goes below the depth limit. Unit-tested only, not run in Gazebo.

## Analysis figures

Pure-Python press model (20 kN/m spring wall, 5 N target), no ROS or simulator. `python3 testing/plot_extra.py` writes PNGs to `assets/`; add `--paper --formats pdf,png --out assets/paper` for vector, colourblind-safe versions.

![Force-loop stability against damping and wall stiffness](../assets/stability_heatmap.png)

*Stable region with 15 ms latency and 2 kg virtual mass. Stiffer walls oscillate at lower damping; damping near 1000 N s/m breaks the explicit step (`D * dt / M` reaches 1).*

![Monte Carlo of default and tuned gains](../assets/montecarlo_boxplot.png)

*100 random presses (wall 2-150 kN/m, bias +-0.5 N, noise 0.05-0.4 N, latency 0-20 ms). Tuned gains (D 150, 20 mm/s) against defaults (D 60, 50 mm/s): median peak 10.3 N vs 22.5 N, median steady error 1.88 N vs 7.28 N.*

![Controller handoff drift check](../assets/handoff_timeline.png)

*`Handoff` with a fake clock and joints (not hardware): a clean switch passes; a 60 mrad jump fails the 20 mrad limit.*

More: [Bode](../assets/bode_closed_loop.png), [step metrics](../assets/step_metrics.png), [phase portrait](../assets/phase_portrait.png), [impact vs speed](../assets/impact_vs_speed.png), [noise](../assets/noise_sensitivity.png), [contact energy](../assets/passivity_energy.png), [compliance ellipse](../assets/impedance_ellipse.png), [spiral by force](../assets/spiral_force_map.png).

`scripts/` has the MuJoCo peg-in-hole scripts, a Gazebo recorder (`record_peg_in_hole.py`) and a Drake dynamics check.

## Launch files

`cartesian_impedance.launch.py` (activate plugin), `joint_impedance.launch.py`, `wrench_estimator.launch.py`, `ft_monitor.launch.py`, `admittance.launch.py` (filter + outer admittance node), `real_current_sensing.launch.py`.

## Run

```bash
ros2 launch ur_force_control wrench_estimator.launch.py
ros2 launch ur_force_control cartesian_impedance.launch.py
ros2 run ur_force_control peg_in_hole_task --ros-args -p use_sim_time:=true -p search:=true
```
