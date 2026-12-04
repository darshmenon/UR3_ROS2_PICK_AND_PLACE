cmake_minimum_required(VERSION 3.10)
project(ur_dual_coordination)

find_package(ament_cmake REQUIRED)
find_package(ament_cmake_python REQUIRED)

ament_python_install_package(${PROJECT_NAME})

install(PROGRAMS
  ur_dual_coordination/coordinator_node.py
  DESTINATION lib/${PROJECT_NAME}
)

# Optional ros2_control plugin: built only when controller_interface and Pinocchio are installed.
find_package(controller_interface QUIET)
find_package(pluginlib QUIET)
find_package(rclcpp QUIET)
find_package(geometry_msgs QUIET)
find_package(std_srvs QUIET)
find_package(std_msgs QUIET)
find_package(pinocchio QUIET)
find_package(Eigen3 QUIET)
if(controller_interface_FOUND AND pluginlib_FOUND AND rclcpp_FOUND AND geometry_msgs_FOUND AND std_srvs_FOUND
   AND std_msgs_FOUND AND pinocchio_FOUND AND Eigen3_FOUND)
  add_library(dual_arm_object_controller SHARED cpp/src/dual_arm_object_controller.cpp)
  target_compile_features(dual_arm_object_controller PUBLIC cxx_std_17)
  target_include_directories(dual_arm_object_controller PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/cpp/include> $<INSTALL_INTERFACE:include>)
  ament_target_dependencies(dual_arm_object_controller controller_interface pluginlib rclcpp geometry_msgs std_srvs std_msgs)
  target_link_libraries(dual_arm_object_controller pinocchio::pinocchio Eigen3::Eigen)
  pluginlib_export_plugin_description_file(controller_interface dual_arm_object_controller_plugins.xml)
  install(TARGETS dual_arm_object_controller DESTINATION lib)
else()
  message(WARNING "ros2_control or Pinocchio missing: dual_arm_object_controller is not built")
endif()

install(DIRECTORY launch config DESTINATION share/${PROJECT_NAME})

ament_package()
