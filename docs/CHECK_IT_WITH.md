# Check it with

Small read-only tools that were run on this repo's own models and press-test logs. The output below is real, from this repo.

## mjcf_doctor: the MuJoCo models

```bash
git clone https://github.com/darshmenon/mjcf_doctor.git
cd mjcf_doctor
python3 -m mjcf_doctor ../UR3_ROS2_PICK_AND_PLACE/ur_rl_training/models/ur3/ur3.xml
python3 -m mjcf_doctor ../UR3_ROS2_PICK_AND_PLACE/ur_rl_training/models/robotiq_2f85/scene.xml
```

It needs the `mujoco` Python package. Output:

```
# ur3.xml
INFO  [NO_FREE_BODY] no free-joint body
WARN  [ACT_RANGE_EXCEEDS_JOINT] actuator elbow ctrlrange -6.28..6.28 exceeds joint range -3.14..3.14  -> A position actuator can be commanded past its joint limit; the joint will press on its stop. Narrow ctrlrange to the joint range.

# scene.xml
INFO  [THIN_TIP_INFO] object critical tilt 45 deg
```

Finding: the elbow actuator accepts twice the range its joint allows. Only the elbow differs; the other five joints match. Narrowing the elbow `ctrlrange` to the joint range removes the warning (not changed yet, see `TODO.md`).

## forcetrace: the press test

A press run (`testing/press_ab.py`) writes one force log per trial under `testing/_out/press_ab/<time>/`. Compare the two modes on the same wall:

```bash
pip install git+https://github.com/darshmenon/forcetrace.git
forcetrace analyze force_01_position.csv
forcetrace analyze force_01_admittance.csv
```

Real result from a recorded run on the sprung plate (20 kN/m), trial 1:

| | position mode | admittance mode |
|---|---|---|
| peak force | 51.5 N | 12.0 N |
| mean force in contact | 39.2 N | 5.0 N |
| steady axial force | 40.0 N | 5.0 N |
| axial overshoot | 28.7 % | 139.5 % |

Position mode pushes about eight times harder than the 5 N target; admittance holds the target but overshoots it at first touch. The verdict line says `NO DEPTH DATA` because the press logs have no depth column, so no insertion verdict is given.

## Not run, and why

| Tool | Why not |
|---|---|
| trajlens | needs a joint-angle trajectory; the press trial files hold the z command and force, not joint angles |
| qos_lint, tf_audit, armdoc | need a running ROS 2 graph (or a saved dump) from the simulation |
| bag_diff | needs two recorded bags; none are stored in the repo |
| reachlens | downloads an arm model first, not tried here |
| graspdoc | needs a pick trial record in its JSON format |

An optional workflow, `.github/workflows/offline-checks.yml`, runs the model check by hand (manual trigger only).
