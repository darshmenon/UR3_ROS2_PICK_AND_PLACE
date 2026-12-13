cmake_minimum_required(VERSION 3.10)
project(ur_visual_servo)

find_package(ament_cmake REQUIRED)
find_package(ament_cmake_python REQUIRED)

ament_python_install_package(${PROJECT_NAME})

install(PROGRAMS
  ur_visual_servo/servo_node.py
  ur_visual_servo/marker_servo_node.py
  ur_visual_servo/dual_marker_servo_node.py
  DESTINATION lib/${PROJECT_NAME}
)

install(DIRECTORY launch DESTINATION share/${PROJECT_NAME})

ament_package()
