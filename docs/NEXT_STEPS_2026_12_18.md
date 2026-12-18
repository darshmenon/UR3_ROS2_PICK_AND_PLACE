# Next steps and improvements (written 2026-12-18, no sim run for this note)

Status from the 2026-12-15 to 12-18 sessions. Nothing here is committed.

## Verified headless
- CI test list: 23 files, 208 passed.
- `testing/mujoco_dual_lift.py`: PASS (rise 87 mm, tilt 1.8 deg, drift 1 mm).

## Dual marker servo in Gazebo (open)
1. Marker size: the bar texture's black pattern is 79.8% of the 0.05 m patch, so run with `marker_size:=0.04`. Make it the default for the handover world, or document it in `ur_visual_servo/README.md`.
2. The grasp stage needs `dual_handover.world` (or `dual_handover_stand.world`), not `dual_marker.world`, whose markers lie flat on the table.
3. `tool_heading`: the default leaves the bar about 35 deg off the finger axis. `tool_heading:=1.5708` aligns the fingers but the end markers leave the wrist camera view. Either choose a heading that keeps one marker in view, or servo to the bar centre from the two marker positions (more robust).
4. Rerun the hover check with the new dual start pose (`moveit_config/config/dual_initial_positions.yaml`) when the machine is quiet. Untested in sim.
5. Grip check before lift: `grip_reason()` now lives in `dual_servo.py` with a unit test, and refused a lift with open fingers live. Still to do: a full grasp then lift run.

## Two-hand bar pick with RG2 (`testing/dual_pick.py bar`)
- One run: first lift rose 31 mm and the script does not count that as lifted; the re-grip tilted the bar 34 deg; the handover fallback found no reachable height. Known cause in README: 12 Nm wrist torque limit.
- Ideas: shorter `--raise-max`, grip nearer the bar centre, try `dual_handover_stand.world` (bar 3 cm off the table, pads reach the sides).

## Stand world
- `ur_gazebo/worlds/dual_handover_stand.world`: bar stayed level on the posts for 25 s (z 1.135). Yaw creeps about 0.03 deg per 25 s. If it matters, raise post friction above 1.0.
- A fresh `colcon build` is needed to link the new world and `dual_initial_positions.yaml` into `install/` (I linked them by hand).

## Start pose
- Shared `initial_positions.yaml` (single arm, MTC) is an elbow-0, tool-sideways pose with a near-singular Jacobian (min singular value 0.035 vs 0.20 for a bent elbow). Only the dual launch was changed. Decide whether the single arm and MTC demos should follow, and whether the SRDF `home` states should match.
- Other uncommitted edits to the SRDFs and `ur_description/config/initial_positions.yaml` are not from this work; keep them separate when committing.

## Other
- Press test: try position admittance against the stiff-contact failure (20/20 hit the force limit) in MuJoCo (`mujoco_admittance_loop.py`, max_speed 0.02, damping 150).
- Pad friction sweep, live `doctor_run ready`: unchanged from `docs/TODO_v2.md`.
- Isaac Sim 4.5.0 is installed in `~/isaac/env_isaaclab`; the first run needs the NVIDIA EULA accepted by the user. Isaac Lab 2.1.0 is cloned, not pip-installed. No UR3 Isaac Lab task exists yet.
- Disk is tight (about 7.6 GB free); prune old checkpoints before any training.

## Sim hygiene
- Kill sim processes by exact PID. A leftover `gz sim -s` on the same partition breaks the next launch (controllers fail, cameras silent).
- Use `PATH=/usr/bin:$PATH` so nodes use system python3.10, not 3.12.
- Other sessions' sims share the machine; use a private `GZ_PARTITION`.
