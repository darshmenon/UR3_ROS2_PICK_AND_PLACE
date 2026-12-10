from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description():
    """Real UR3: currents [A] on /current_to_torque/currents -> torques -> wrench estimator.
    The estimator reads /joint_states_torque instead of /joint_states."""
    return LaunchDescription([
        Node(package="ur_force_control", executable="current_to_torque_node.py", name="current_to_torque",
             output="screen", parameters=[{"use_sim_time": False}]),
        Node(package="ur_force_control", executable="external_wrench_estimator", name="external_wrench_estimator",
             output="screen",
             parameters=[{"planning_group": "arm", "publish_rate_hz": 100.0, "force_threshold_n": 15.0,
                          "joint_states_topic": "/joint_states_torque", "use_sim_time": False}]),
    ])
