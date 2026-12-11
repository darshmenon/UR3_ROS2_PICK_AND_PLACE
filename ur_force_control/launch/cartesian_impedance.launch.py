"""Switch the arm to the ros2_control Cartesian impedance plugin.

Does not start Gazebo. After the sim is up:

  ros2 launch ur_force_control cartesian_impedance.launch.py

Optional in-loop admittance (no separate admittance_node):

  ros2 launch ur_force_control cartesian_impedance.launch.py enable_admittance:=true
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, ExecuteProcess, OpaqueFunction
from launch.substitutions import LaunchConfiguration


def _switch(context, *args, **kwargs):
    enable = LaunchConfiguration("enable_admittance").perform(context).lower() in ("1", "true", "yes")
    cmds = [
        # Load inactive if not already present (bringup no longer auto-spawns it).
        ExecuteProcess(
            cmd=[
                "ros2", "run", "controller_manager", "spawner",
                "cartesian_impedance_controller",
                "--controller-manager", "/controller_manager",
                "--controller-manager-timeout", "60.0",
                "--inactive",
            ],
            output="screen",
        ),
    ]
    if enable:
        cmds.append(ExecuteProcess(
            cmd=["ros2", "param", "set", "/cartesian_impedance_controller", "enable_admittance", "true"],
            output="screen",
        ))
    cmds.append(ExecuteProcess(
        cmd=[
            "ros2", "control", "switch_controllers",
            "--deactivate", "arm_controller",
            "--deactivate", "forward_command_controller_effort",
            "--activate", "cartesian_impedance_controller",
        ],
        output="screen",
    ))
    return cmds


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument("enable_admittance", default_value="false"),
        OpaqueFunction(function=_switch),
    ])
