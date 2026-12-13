from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    args = {"marker_id": ("0", int), "marker_size": ("0.10", float), "hover_offset_z": ("0.10", float),
            "image_topic": ("/camera_wrist/color/image_raw", str),
            "camera_info_topic": ("/camera_wrist/camera_info", str), "camera_frame": ("", str)}
    return LaunchDescription(
        [DeclareLaunchArgument(k, default_value=v[0]) for k, v in args.items()] + [
            Node(package="ur_visual_servo", executable="marker_servo_node.py", name="marker_servo_node",
                 output="screen",
                 parameters=[{k: ParameterValue(LaunchConfiguration(k), value_type=v[1]) for k, v in args.items()}])])
