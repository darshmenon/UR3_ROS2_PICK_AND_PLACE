from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description():
    return LaunchDescription([Node(package="ur_visual_servo", executable="dual_marker_servo_node.py",
                                   name="dual_marker_servo_node", output="screen")])
