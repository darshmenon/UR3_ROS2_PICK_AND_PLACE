"""Payload compensation in front of the wrench filter and admittance node.

  ros2 launch ur_force_control payload.launch.py
  ros2 service call /payload/capture std_srvs/srv/Trigger
  ros2 service call /payload/solve std_srvs/srv/Trigger

Hold the tool still and free of contact, capture at two or more orientations, then solve.
The compensated wrench is published on /payload/output and fed to the wrench filter.
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    sim_time = ParameterValue(LaunchConfiguration("use_sim_time"), value_type=bool)
    return LaunchDescription([
        DeclareLaunchArgument("raw_wrench", default_value="/ft/estimated_wrench"),
        DeclareLaunchArgument("tip_pose", default_value="/cartesian_impedance_controller/tip_pose"),
        DeclareLaunchArgument("mass", default_value="0.0"),
        DeclareLaunchArgument("use_sim_time", default_value="true"),
        Node(package="ur_force_control", executable="payload_node.py", name="payload", output="screen",
             parameters=[{"mass": ParameterValue(LaunchConfiguration("mass"), value_type=float),
                          "use_sim_time": sim_time}],
             remappings=[("~/wrench", LaunchConfiguration("raw_wrench")),
                         ("~/tip_pose", LaunchConfiguration("tip_pose"))]),
        Node(package="ur_force_control", executable="wrench_filter_node.py", name="wrench_filter", output="screen",
             parameters=[{"cutoff_hz": 5.0, "deadband_force": 2.0, "deadband_torque": 0.1,
                          "use_sim_time": sim_time}],
             remappings=[("~/input", "/payload/output")]),
        Node(package="ur_force_control", executable="admittance_node.py", name="admittance", output="screen",
             parameters=[{"mass": [2.0] * 3, "damping": [150.0] * 3, "stiffness": [0.0] * 3, "max_speed": 0.02,
                          "rate_hz": 200.0, "force_limit_n": 30.0,
                          "use_sim_time": sim_time}],
             remappings=[("~/wrench", "/wrench_filter/output"),
                         ("~/tip_pose", LaunchConfiguration("tip_pose")),
                         ("~/target_pose", "/cartesian_impedance_controller/target_pose")]),
    ])
