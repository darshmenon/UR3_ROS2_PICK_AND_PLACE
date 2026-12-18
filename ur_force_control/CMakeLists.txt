cmake_minimum_required(VERSION 3.5)
project(ur_force_control)

if(CMAKE_COMPILER_IS_GNUCXX OR CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

find_package(ament_cmake REQUIRED)
find_package(ament_cmake_python REQUIRED)
find_package(rclcpp REQUIRED)
find_package(moveit_ros_planning_interface REQUIRED)
find_package(moveit_core REQUIRED)
find_package(geometry_msgs REQUIRED)
find_package(sensor_msgs REQUIRED)
find_package(std_msgs REQUIRED)
find_package(std_srvs REQUIRED)
find_package(pinocchio REQUIRED)
find_package(controller_interface QUIET)
find_package(pluginlib QUIET)
find_package(rclcpp_lifecycle QUIET)

ament_python_install_package(${PROJECT_NAME})

install(PROGRAMS
  ur_force_control/ft_monitor_node.py
  ur_force_control/peg_in_hole_task.py
  ur_force_control/wrench_filter_node.py
  ur_force_control/admittance_node.py
  ur_force_control/position_admittance_node.py
  ur_force_control/current_to_torque_node.py
  ur_force_control/payload_node.py
  DESTINATION lib/${PROJECT_NAME}
)

add_executable(external_wrench_estimator src/external_wrench_estimator.cpp)
target_compile_features(external_wrench_estimator PUBLIC cxx_std_17)
ament_target_dependencies(external_wrench_estimator
  rclcpp
  moveit_ros_planning_interface
  moveit_core
  geometry_msgs
  sensor_msgs
  std_msgs
  std_srvs
)
target_link_libraries(external_wrench_estimator
  pinocchio::pinocchio_default
  pinocchio::pinocchio_parsers
)

add_executable(joint_impedance_controller src/joint_impedance_controller.cpp)
target_compile_features(joint_impedance_controller PUBLIC cxx_std_17)
ament_target_dependencies(joint_impedance_controller
  rclcpp
  moveit_ros_planning_interface
  moveit_core
  sensor_msgs
  std_msgs
  std_srvs
)
target_link_libraries(joint_impedance_controller
  pinocchio::pinocchio_default
  pinocchio::pinocchio_parsers
)

add_executable(cartesian_impedance_controller src/cartesian_impedance_controller.cpp)
target_compile_features(cartesian_impedance_controller PUBLIC cxx_std_17)
ament_target_dependencies(cartesian_impedance_controller
  rclcpp
  geometry_msgs
  sensor_msgs
  std_msgs
  std_srvs
)
target_link_libraries(cartesian_impedance_controller
  pinocchio::pinocchio_default
  pinocchio::pinocchio_parsers
)

install(TARGETS external_wrench_estimator joint_impedance_controller cartesian_impedance_controller
  DESTINATION lib/${PROJECT_NAME}
)

include_directories(include)

# Real ros2_control plugin (effort interfaces in the CM update loop). Optional if deps missing.
if(controller_interface_FOUND AND pluginlib_FOUND AND rclcpp_lifecycle_FOUND)
  add_library(cartesian_impedance_controller_plugin SHARED src/cartesian_impedance_controller_plugin.cpp)
  target_compile_features(cartesian_impedance_controller_plugin PUBLIC cxx_std_17)
  target_include_directories(cartesian_impedance_controller_plugin PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
    $<INSTALL_INTERFACE:include>)
  ament_target_dependencies(cartesian_impedance_controller_plugin
    controller_interface
    pluginlib
    rclcpp
    rclcpp_lifecycle
    geometry_msgs
    std_msgs
    std_srvs
  )
  target_link_libraries(cartesian_impedance_controller_plugin
    pinocchio::pinocchio_default
    pinocchio::pinocchio_parsers
  )
  pluginlib_export_plugin_description_file(controller_interface cartesian_impedance_controller_plugins.xml)
  install(TARGETS cartesian_impedance_controller_plugin DESTINATION lib)
  install(FILES cartesian_impedance_controller_plugins.xml DESTINATION share/${PROJECT_NAME})
else()
  message(WARNING "controller_interface/pluginlib missing: cartesian impedance ros2_control plugin not built")
endif()
add_executable(admittance_cli src/admittance_cli.cpp)
add_executable(admittance_bench src/admittance_bench.cpp)
target_compile_features(admittance_cli PUBLIC cxx_std_17)
add_executable(press_trial_cli src/press_trial_cli.cpp)
target_compile_features(admittance_bench PUBLIC cxx_std_17)
target_compile_features(press_trial_cli PUBLIC cxx_std_17)
install(TARGETS admittance_cli admittance_bench press_trial_cli DESTINATION lib/${PROJECT_NAME})
install(DIRECTORY include/ DESTINATION include)

install(DIRECTORY launch
  DESTINATION share/${PROJECT_NAME}
)

ament_package()
