"""Switch the arm to the ros2_control Cartesian impedance plugin.

Does not start Gazebo. After the sim is up:

  ros2 launch ur_force_control cartesian_impedance.launch.py

Optional in-loop admittance (no separate admittance_node):

  ros2 launch ur_force_control cartesian_impedance.launch.py enable_admittance:=true
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, ExecuteProcess, OpaqueFunction, RegisterEventHandler
from launch.event_handlers import OnProcessExit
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
            # One flag: a repeated --deactivate replaces the earlier list.
            "--deactivate", "arm_controller", "forward_command_controller_effort",
            "--activate", "cartesian_impedance_controller",
        ],
        output="screen",
    ))
    # Run one after another: the switch fails if the controller is not loaded yet.
    chain = [RegisterEventHandler(OnProcessExit(target_action=prev, on_exit=[nxt]))
             for prev, nxt in zip(cmds[:-1], cmds[1:])]
    return chain + [cmds[0]]


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument("enable_admittance", default_value="false"),
        OpaqueFunction(function=_switch),
    ])
