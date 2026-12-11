cmake_minimum_required(VERSION 3.8)
project(ur_perception)

find_package(ament_cmake REQUIRED)
find_package(ament_cmake_python REQUIRED)

# -----------------------------------------------------------------------
# Python package (object_detector_node — colour + YOLO)
# -----------------------------------------------------------------------
ament_python_install_package(${PROJECT_NAME})
install(PROGRAMS
  ur_perception/object_detector_node.py
  ur_perception/vlm_grounding_node.py
  ur_perception/label_target_node.py
  ur_perception/object_reconstructor_node.py
  ur_perception/reconstruct_sweep_node.py
  ur_perception/ply_viewer_node.py
  ur_perception/policy_visualizer_node.py
  ur_perception/scene_audit_node.py
  DESTINATION lib/${PROJECT_NAME}
)

# -----------------------------------------------------------------------
# Shared install dirs
# -----------------------------------------------------------------------
install(DIRECTORY launch config rviz DESTINATION share/${PROJECT_NAME})

ament_package()
