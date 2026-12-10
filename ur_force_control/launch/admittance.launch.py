from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    # raw_wrench: /ft/estimated_wrench (current/effort based) or a real F/T topic such as /force_torque_sensor_broadcaster/wrench
    sim_time = ParameterValue(LaunchConfiguration("use_sim_time"), value_type=bool)
    return LaunchDescription([
        DeclareLaunchArgument("raw_wrench", default_value="/ft/estimated_wrench"),
        DeclareLaunchArgument("use_sim_time", default_value="true"),
        Node(package="ur_force_control", executable="wrench_filter_node.py", name="wrench_filter", output="screen",
             parameters=[{"cutoff_hz": 5.0, "deadband_force": 2.0, "deadband_torque": 0.1,
                          "use_sim_time": sim_time}],
             remappings=[("~/input", LaunchConfiguration("raw_wrench"))]),
        Node(package="ur_force_control", executable="admittance_node.py", name="admittance", output="screen",
             parameters=[{"mass": [2.0] * 3, "damping": [150.0] * 3, "stiffness": [0.0] * 3, "max_speed": 0.02,
                          "rate_hz": 200.0, "force_limit_n": 30.0,
                          "use_sim_time": sim_time}],
             remappings=[("~/wrench", "/wrench_filter/output"),
                         ("~/tip_pose", "/cartesian_impedance_controller/tip_pose"),
                         ("~/target_pose", "/cartesian_impedance_controller/target_pose")]),
    ])
