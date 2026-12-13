"""Render-only UR3 for MuJoCo: the real visual meshes on the URDF kinematic chain (numbers from ur_description ur_robot.urdf).

Not for physics. Physics stays on ur_rl_training/models/ur3/ur3.xml; copy its joint angles in with set_q() and render.
Needs the .obj meshes from testing/convert_ur3_meshes.py.
"""
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
MESHDIR = REPO / "ur_rl_training" / "models" / "ur3" / "visual"
JOINTS = ["shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint", "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"]
PI = np.pi
TOOL_LEN = 0.082      # flange face to probe tip


def rpy_quat(r, p, y):
    """URDF rpy (fixed-axis XYZ, R = Rz Ry Rx) as a w x y z quaternion string."""
    cr, sr, cp, sp, cy, sy = np.cos(r / 2), np.sin(r / 2), np.cos(p / 2), np.sin(p / 2), np.cos(y / 2), np.sin(y / 2)
    q = (cr * cp * cy + sr * sp * sy, sr * cp * cy - cr * sp * sy, cr * sp * cy + sr * cp * sy, cr * cp * sy - sr * sp * cy)
    return " ".join(f"{v:.9f}" for v in q)


# name, mesh, joint origin (xyz, rpy), visual origin (xyz, rpy), rgba
CHAIN = [
    ("shoulder_link", "shoulder", ((0, 0, 0.1519), (0, 0, 0)), ((0, 0, 0), (0, 0, PI)), (0.78, 0.80, 0.84, 1)),
    ("upper_arm_link", "upperarm", ((0, 0, 0), (1.570796327, 0, 0)), ((0, 0, 0.1198), (PI / 2, 0, -PI / 2)), (0.86, 0.87, 0.90, 1)),
    ("forearm_link", "forearm", ((-0.24365, 0, 0), (0, 0, 0)), ((0, 0, 0.0275), (PI / 2, 0, -PI / 2)), (0.86, 0.87, 0.90, 1)),
    ("wrist_1_link", "wrist1", ((-0.21325, 0, 0.11235), (0, 0, 0)), ((0, 0, -0.085), (PI / 2, 0, 0)), (0.78, 0.80, 0.84, 1)),
    ("wrist_2_link", "wrist2", ((0, -0.08535, 0), (1.570796327, 0, 0)), ((0, 0, -0.083), (0, 0, 0)), (0.78, 0.80, 0.84, 1)),
    ("wrist_3_link", "wrist3", ((0, 0.0819, 0), (1.570796326589793, PI, PI)), ((0, -0.00255, -0.082), (PI / 2, 0, 0)), (0.30, 0.31, 0.34, 1)),
]


def mjcf(wall_z=None, wall_xy=(0.0, 0.0)):
    assets = ['<mesh name="base" file="base.obj"/>'] + [f'<mesh name="{c[1]}" file="{c[1]}.obj"/>' for c in CHAIN]
    body = ""
    close = ""
    for i, (name, mesh, (jx, jr), (vx, vr), rgba) in enumerate(CHAIN):
        body += (f'<body name="{name}" pos="{" ".join(map(str, jx))}" quat="{rpy_quat(*jr)}">'
                 f'<joint name="{JOINTS[i]}" axis="0 0 1" type="hinge"/>'
                 f'<geom type="mesh" mesh="{mesh}" pos="{" ".join(map(str, vx))}" quat="{rpy_quat(*vr)}" '
                 f'rgba="{" ".join(map(str, rgba))}" contype="0" conaffinity="0" material="metal"/>')
        close += "</body>"
    # force sensor puck + steel probe along the tool axis (wrist_3 +z). The physics presses with the flange face, so the
    # drawn wall is lowered by TOOL_LEN in mjcf() to make the tip touch it; cosmetic only.
    tool = ('<geom type="cylinder" fromto="0 0 0 0 0 0.03" size="0.025" rgba="0.18 0.19 0.22 1" contype="0" conaffinity="0" material="metal"/>'
            '<geom type="cylinder" fromto="0 0 0.03 0 0 0.036" size="0.027" rgba="0.75 0.55 0.15 1" contype="0" conaffinity="0"/>'
            '<geom type="cylinder" fromto="0 0 0.036 0 0 0.075" size="0.007" rgba="0.85 0.86 0.9 1" contype="0" conaffinity="0" material="metal"/>'
            '<geom type="sphere" pos="0 0 0.075" size="0.007" rgba="0.85 0.86 0.9 1" contype="0" conaffinity="0" material="metal"/>')
    wall = ""
    if wall_z is not None:
        wall = (f'<geom type="box" pos="{wall_xy[0]} {wall_xy[1]} {wall_z - TOOL_LEN - 0.004}" size="0.09 0.09 0.004" rgba="0.75 0.25 0.2 1" '
                f'contype="0" conaffinity="0" name="wall"/>'
                f'<geom type="box" pos="{wall_xy[0]} {wall_xy[1]} {(wall_z - TOOL_LEN - 0.008) / 2}" '
                f'size="0.05 0.05 {(wall_z - TOOL_LEN - 0.008) / 2}" rgba="0.45 0.47 0.5 1" contype="0" conaffinity="0"/>')
    return f"""<mujoco model="ur3_visual">
  <compiler meshdir="{MESHDIR}"/>
  <visual><headlight ambient="0.35 0.35 0.35" diffuse="0.6 0.6 0.6" specular="0.1 0.1 0.1"/><global offwidth="1600" offheight="1200"/>
          <quality shadowsize="4096" offsamples="8"/></visual>
  <asset>
    {"".join(assets)}
    <texture name="sky" type="skybox" builtin="gradient" rgb1="0.62 0.74 0.88" rgb2="0.92 0.94 0.97" width="256" height="256"/>
    <texture name="grid" type="2d" builtin="checker" rgb1="0.82 0.84 0.86" rgb2="0.74 0.76 0.79" width="256" height="256"/>
    <material name="floor" texture="grid" texrepeat="12 12" reflectance="0.0"/>
    <material name="metal" specular="0.5" shininess="0.6"/>
  </asset>
  <worldbody>
    <light pos="0.6 -0.8 1.6" dir="-0.3 0.5 -1" directional="true" diffuse="0.8 0.8 0.8" castshadow="true"/>
    <geom type="plane" size="2 2 0.1" material="floor" pos="0 0 -0.001"/>
    <body name="base_link_inertia" quat="{rpy_quat(0, 0, PI)}">
      <geom type="mesh" mesh="base" quat="{rpy_quat(0, 0, PI)}" rgba="0.30 0.31 0.34 1" contype="0" conaffinity="0" material="metal"/>
      {body}{tool}{close}
    </body>
    {wall}
  </worldbody>
</mujoco>"""


def dual_mjcf(base_y=0.28, bar_half=(0.025, 0.13, 0.025)):
    """Render-only scene with two UR3s (left at +base_y, right at -base_y), a bar and two-finger grippers.

    The arms are driven by joint angles (set_dual_q); the grippers and the bar are mocap bodies that the caller moves to the
    poses of the physics model's `<side>_grip`, `<side>_f1`, `<side>_f2` and `bar` bodies.
    """
    assets = ['<mesh name="base" file="base.obj"/>'] + [f'<mesh name="{c[1]}" file="{c[1]}.obj"/>' for c in CHAIN]
    arms = ""
    for side, y in (("left", base_y), ("right", -base_y)):
        body, close = "", ""
        for i, (name, mesh, (jx, jr), (vx, vr), rgba) in enumerate(CHAIN):
            body += (f'<body name="{side}_{name}" pos="{" ".join(map(str, jx))}" quat="{rpy_quat(*jr)}">'
                     f'<joint name="{side}_{JOINTS[i]}" axis="0 0 1" type="hinge"/>'
                     f'<geom type="mesh" mesh="{mesh}" pos="{" ".join(map(str, vx))}" quat="{rpy_quat(*vr)}" '
                     f'rgba="{" ".join(map(str, rgba))}" contype="0" conaffinity="0" material="metal"/>')
            close += "</body>"
        arms += (f'<body name="{side}_mount" pos="0 {y} 0"><body name="{side}_base_link_inertia" quat="{rpy_quat(0, 0, PI)}">'
                 f'<geom type="mesh" mesh="base" quat="{rpy_quat(0, 0, PI)}" rgba="0.30 0.31 0.34 1" contype="0" conaffinity="0" material="metal"/>'
                 f'{body}{close}</body></body>')
        arms += (f'<body name="{side}_grip" mocap="true">'
                 '<geom type="box" size="0.045 0.07 0.012" pos="0 0 0.02" rgba="0.16 0.17 0.2 1" contype="0" conaffinity="0" material="metal"/></body>'
                 + "".join(f'<body name="{side}_{f}" mocap="true"><geom type="box" size="0.02 0.008 0.045" rgba="0.8 0.82 0.86 1" '
                           'contype="0" conaffinity="0" material="metal"/></body>' for f in ("f1", "f2")))
    arms += (f'<body name="bar" mocap="true"><geom type="box" size="{" ".join(map(str, bar_half))}" rgba="0.92 0.42 0.18 1" '
             'contype="0" conaffinity="0"/></body>')
    return f"""<mujoco model="dual_ur3_visual">
  <compiler meshdir="{MESHDIR}"/>
  <visual><headlight ambient="0.35 0.35 0.35" diffuse="0.6 0.6 0.6" specular="0.1 0.1 0.1"/><global offwidth="1600" offheight="1200"/>
          <quality shadowsize="4096" offsamples="8"/></visual>
  <asset>
    {"".join(assets)}
    <texture name="sky" type="skybox" builtin="gradient" rgb1="0.62 0.74 0.88" rgb2="0.92 0.94 0.97" width="256" height="256"/>
    <texture name="grid" type="2d" builtin="checker" rgb1="0.82 0.84 0.86" rgb2="0.74 0.76 0.79" width="256" height="256"/>
    <material name="floor" texture="grid" texrepeat="12 12" reflectance="0.0"/>
    <material name="metal" specular="0.5" shininess="0.6"/>
  </asset>
  <worldbody>
    <light pos="0.6 -0.8 1.6" dir="-0.3 0.5 -1" directional="true" diffuse="0.8 0.8 0.8" castshadow="true"/>
    <geom type="plane" size="2 2 0.1" material="floor" pos="0 0 -0.001"/>
    {arms}
  </worldbody>
</mujoco>"""


def load(wall_z=None, wall_xy=(0.0, 0.0)):
    import mujoco
    return mujoco.MjModel.from_xml_string(mjcf(wall_z, wall_xy))


def set_q(model, data, q):
    import mujoco
    data.qpos[:6] = q
    mujoco.mj_forward(model, data)
