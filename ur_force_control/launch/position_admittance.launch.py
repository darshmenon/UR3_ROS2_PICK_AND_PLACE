"""Admittance press on the position interface. Dry run by default: it publishes nothing to the arm.

  ros2 launch ur_force_control position_admittance.launch.py                    # dry run, watch ~/status
  ros2 launch ur_force_control position_admittance.launch.py dry_run:=false     # live, low force, small depth

Gazebo peg: wrench:=/peg_ft tip_frame:=peg_tip command:=/arm_controller/joint_trajectory
Real UR: command:=/scaled_joint_trajectory_controller/joint_trajectory, wrench:= your F/T topic, tip_frame:=tool0.
Keep f_target and abort_force low for a first contact, and stay at the e-stop.
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    arg = lambda n, d: DeclareLaunchArgument(n, default_value=d)
    num = lambda n: ParameterValue(LaunchConfiguration(n), value_type=float)     # so f_target:=3 is not read as an int
    return LaunchDescription([
        arg("dry_run", "true"), arg("f_target", "2.0"), arg("abort_force", "10.0"), arg("tip_frame", "tool0"),
        arg("wrench", "/ft_sensor/wrench"), arg("command", "/arm_controller/joint_trajectory"),
        arg("expected_contact", "0.02"), arg("damping", "1000.0"), arg("max_depth", "0.004"), arg("use_sim_time", "false"),
        Node(package="ur_force_control", executable="position_admittance_node.py", name="position_admittance", output="screen",
             parameters=[{"dry_run": LaunchConfiguration("dry_run"), "f_target": num("f_target"),
                          "abort_force": num("abort_force"), "tip_frame": LaunchConfiguration("tip_frame"),
                          "expected_contact": num("expected_contact"), "damping": num("damping"),
                          "max_depth": num("max_depth"), "use_sim_time": LaunchConfiguration("use_sim_time")}],
             remappings=[("~/wrench", LaunchConfiguration("wrench")), ("~/command", LaunchConfiguration("command"))]),
    ])
