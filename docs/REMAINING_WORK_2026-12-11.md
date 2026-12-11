# Remaining arm work (checked 2026-12-11)

Sources read: README.md (Future Scope, Dual-Arm), TODO.md, TODO_DOING.md (local only), docs/TODO_v2.md, and the home tools
(`~/armdoc`, `~/graspdoc`, `~/sim-parity-check`, `~/mjcf_doctor`, `~/shared_judge`). Nothing here has been committed.
Everything is simulation only. Items marked "unrun" have code but were never run live.

## Decide first (these block other work)
1. **Commit grouping.** About 35 files are uncommitted from several sessions. Suggested groups: (a) mtc_node.cpp + 6 gripper yamls + worlds;
   (b) benchmark/report scripts + docs; (c) force-control payload/admittance; (d) dual_pick / coordinator / shape_grasp;
   (e) rviz, dagger, flow_policy, png, MUJOCO_LOG.TXT (not part of this work, probably leave out).
2. ~~Two doctor entry points~~ Resolved 2026-12-11: `doctor_run.py batch <csv>` now runs graspdoc; `doctor_gate.sh` deleted.
3. **Cylinder numbers.** Primitive-cylinder rates stay withdrawn; mesh world is now the default. Decide whether to re-measure on the mesh
   (47/50 from mesh_bench) with 20+ seeds before any rate is quoted again.

## Offline, no sim (can start now)
- [done] `test_doctor_run.py` is in the CI offline list (ci.yml, uncommitted; the batch test skips cleanly where graspdoc is absent).
- Make `~/sim-parity-check` its own git repo (it is tracked by the home-directory repo by accident). Ask before `git init`.
- [done] TODO.md gate_run block closed.
- README: no mention of graspdoc, mjcf_doctor or the parity check. Add three lines under the standalone-tools table once they are published.

## One sim run each (domain 91, one at a time; disk 15 GB free, RAM tight)
- **First live run of `benchmark_mtc.py` new columns** (`finger_joint_max_rad`, `tilt_deg`): 3 trials, then
  `python3 -m graspdoc --csv --closed-joint <rad> <csv>`. Unrun.
- **Gazebo effort diagnostic** `testing/effort_diagnostic.py` (unrun), then `impedance_check.py` gravity sweep. Explains the 9.4 Nm lift
  residual that makes parity effort untrusted. Known-mass-on-wrist test is the cleaner cause finder.
- **Parity repeats:** 10 runs per sim with `simparity agg`; needs a MuJoCo model carrying the 0.75 kg gripper and camera mass first.
- **Two-hand pick:** bar with `--raise-max 0.04` and `0.12`, several seeds, then cylinder, thin_bar, thick_rod. Cause known: 12 Nm wrist limit.
- **Clutter false success (~30% of trials):** record frames, find where the grasp is lost; graspdoc will name the class once finger gap is logged.
- **mtc_node.cpp:** rebuild with the uncommitted execution_end_tolerance and scene-compare edits, then one headless trial.
- **Doctors live:** `doctor_run ready --moveit --hints` on a healthy stack and with a controller deactivated.
- Unverified in sim: dual-arm pregrasp/transfer_arrive_time change; `scene_audit_node.py` (topic/frame names unchecked); `test_planners.py` needs a live sim.
- Pad-friction sweep (`testing/_out/run_pad_friction_sweep.sh`): low priority, earlier mu increase made cylinders worse (7/20).

## Bigger builds (need a design decision)
| Item | State | Cost |
|---|---|---|
| Obstacle stop and replan watcher | nothing built; only `obstacle_midexec_demo.py` | large |
| Fused reconstruction cloud into MTC scene | cloud exists, pick never reads it; fixes neighbour clipping on VLM picks | medium |
| Language pick through the planner | `llm_planner_node` ignores `/vlm/target_pose` | small-medium |
| Sorting supervisor (`ur_bt_planner`) | bins files are single-arm defaults | medium |
| 6-DoF pose (FoundationPose) and ranked grasps (GraspGen) | not started; needs GPU weights, check disk first | large |
| Real UR3 path (driver, RTDE current bridge, hand-eye) | not started; hand-eye can be proven in sim | large |
| Force control | parked until Gazebo holds a pose in effort mode | blocked |

## Do not do
New pick-and-place or VLA monorepos, omnimanip, soft-robotics work, expanding the nav/SLAM doctors, README polish without new evidence.

## Honest status of what we can claim
- Tools pass their own tests, which use inputs their authors wrote. No doctor has yet named a cause on a real failed UR3 run.
- graspdoc agrees with the benchmark CSV success flag on all 93 executed trials tried; that is a consistency check, not new evidence.
- Parity: 4 of 5 metrics agree between MuJoCo and Gazebo; effort is not comparable and the Gazebo readback cause is unknown.
