# UR3 pick-and-place TODO v2 (dated 2026-11-26, updated 2026-11-28)
Ranked by value for the cost. Cost: S = under 1 h, no sim; M = one sim run; L = several runs or a design decision.

1. [done 2026-11-27] False-success guard: 20-trial run had no false retries and caught 1 real stall (1.99 rad). Committed in cf1f778a with a planning timeout and recovery move; 1 s planning timeout and forced recovery tested in sim (an accepted recovery move was not observable at tolerance 0). Uncommitted in mtc_node.cpp: execution_end_tolerance parameter, 5 s settle window (cf1f778a still has 3 s), scene-compare timeout fix (0 timeouts in 225 lines over 3 trials; about 12 s faster per trial, n=3).
2. [done 2026-12-10] score-settle default raised to 12 s; summarise prints held+lifted / placed upright / within-tol stage counts and the success criterion; docs note y 0.20 was rerun at 12 s (6/6 toppled).
3. [done 2026-12-10] Mesh is the default for `cylinder_5cm` (`colored_cylinder_mesh.world`); primitive kept as `cylinder_5cm_primitive`. `colored_two_objects` and `colored_small_cylinder` also use mesh collision (`red_cylinder_mesh` / `red_cylinder_mesh_small`). Primitive tip rates stay withdrawn; mesh rates from mesh_bench (47/50) are the meaningful ones.
4. [done 2026-12-10] ExecuteTaskSolution logs + stall-trace compare: stalls are 4–5 rad tracking error, not plan-dt vs sim-dt. Keep `execution_duration_monitoring` off until A/B.
5. [M, medium, harness ready 2026-12-11] Friction notes in docs; 2F-140 `inner_finger` torsional 0.456. Sweep driver: `testing/_out/run_pad_friction_all.sh` (edits xacro, rebuilds, runs cells, restores). Deprioritized vs two-hand pick: earlier mu↑ made cylinders worse (7/20). Run when idle if tip-rate A/B is still wanted.
6. [done 2026-12-11] Dual-arm adaptive horizon + arrival wait. Retest `dual_sim_test --domain 91`: lift/forward/sideways/return all ~1.9–2.0 mm midpoint (was 27–65 mm short on sideways/return under a hard 14 s wall); hand-to-hand drift ≤5.3 mm. `dual_sim_test` now waits until midpoint arrives (2 mm) with a 45 s budget. `dual_pick.Robot.move` uses the same adaptive `time_from_start` formula as the coordinator (max of step and 1.3·Δq/ω). Log: `testing/_out/dual_sim_sideways_retest.log`.
7. [done 2026-12-10] Padding A/B RG2 cube n=3: pad0 2/3 pick&place (67%), pad6 3/3 (100%). CSVs `testing/_out/padding_pad{0,6}_rg2_cube.csv`.
8. [done 2026-12-10] summarise and make_report print the success criterion with every table.
9. [parked 2026-12-11] RG6: approach_object_min/max bumped 0.08/0.35 → 0.12/0.40 for torso/camera-pole clearance. Structural reach vs torso on close cylinders (x~0.22–0.28) is still a geometry limit, not an IK-budget bug — park until a sim probe; not worth more design without numbers.
10. [S, done offline 2026-12-11] Doctor harness: `testing/doctor_run.py` + `test_doctor_run.py` (8 pass). `ready` = armdoc; `score` = object_success + optional trajlens/forcetrace. Uncommitted.
11. [S, next] Wire `doctor_run score` into benchmark trial loops; add test to CI; live `ready` when domain free.
12. [M/L, outside repo] Finish `sim-parity-check`; consider `graspdoc` for false-success/tip/empty-grasp (armdoc gap). Skip new pick-and-place / VLA monorepos.

Headless check 2026-12-10 (domain 91, colored_blocks, 2F-85): point cloud → `box_0` collision OK; one MTC execute logged `ExecuteTaskSolution result: action_code=4 moveit_error=1 planned_duration=22.03s arm_waypoints=200`, false-success residual 0.0076 rad, then "Task executed successfully". Nothing committed.

Sources: SceneReplica https://arxiv.org/html/2306.15620v3 ; placement tolerance examples in https://arxiv.org/pdf/2412.13211 and https://arxiv.org/pdf/2110.00992 ; contact tuning threads https://answers.gazebosim.org/question/22215/ and https://answers.ros.org/question/347512/gazebo-slipping-problem (Gazebo Classic, not verified for Harmonic).
Not found: a canonical standard for placement stability after release.
