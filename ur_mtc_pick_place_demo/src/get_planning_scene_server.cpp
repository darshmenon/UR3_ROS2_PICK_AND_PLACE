/**
 * @file get_planning_scene_server.cpp
 * @brief ROS 2 service for processing point cloud data to generate a MoveIt planning scene.
 *
 * This program implements a ROS 2 service that processes point cloud and RGB image data
 * to generate CollisionObjects for a MoveIt planning scene. It segments the input point cloud,
 * fits primitive shapes to the segments, creates corresponding CollisionObjects, and provides
 * the necessary data for subsequent grasp generation.
 *
 * Service:
 *     get_planning_scene_ur (ur_interfaces/srv/GetPlanningScene):
 *         Processes point cloud data and returns a planning scene
 *
 * Subscription Topics:
 *     [point_cloud_topic] (sensor_msgs/PointCloud2): Input point cloud data
 *     [rgb_image_topic] (sensor_msgs/Image): Input RGB image data
 *
 * Service Input:
 *     target_shape (string): Target object shape (e.g., "cylinder", "box")
 *     target_dimensions (vector<double>): Approximate target object dimensions
 *
 * Service Output:
 *     scene_world (moveit_msgs/PlanningSceneWorld): Contains CollisionObjects for all detected objects
 *     full_cloud (sensor_msgs/PointCloud2): Full scene point cloud
 *     rgb_image (sensor_msgs/Image): RGB image of the scene
 *     target_object_id (string): ID of the target object in the PlanningSceneWorld
 *     support_surface_id (string): ID of the support surface in the PlanningSceneWorld
 *     success (bool): Indicates if the operation was successful
 *
 * @author Addison Sears-Collins
 * @date December 20, 2024
 */

#include <rclcpp/rclcpp.hpp>
#include <rclcpp/qos.hpp>
#include <thread>
#include <limits>
#include "ur_mtc_pick_place_demo/cluster_extraction.h"
#include "ur_mtc_pick_place_demo/normals_curvature_and_rsd_estimation.h"
#include "ur_mtc_pick_place_demo/cloud_filters.hpp"
#include "ur_mtc_pick_place_demo/object_segmentation.h"
#include "ur_mtc_pick_place_demo/plane_segmentation.h"
#include <ur_interfaces/srv/get_planning_scene.hpp>
#include <sensor_msgs/msg/point_cloud2.hpp>
#include <sensor_msgs/msg/image.hpp>
#include <geometry_msgs/msg/pose_stamped.hpp>
#include <mutex>
#include <moveit_msgs/msg/planning_scene_world.hpp>
#include <shape_msgs/msg/solid_primitive.hpp>
#include <tf2_ros/buffer.h>
#include <tf2_ros/transform_listener.h>
#include <tf2_eigen/tf2_eigen.hpp>
#include <pcl_conversions/pcl_conversions.h>
#include <pcl/filters/crop_box.h>
#include <pcl/segmentation/sac_segmentation.h>
#include <pcl/segmentation/extract_clusters.h>
#include <pcl/search/kdtree.h>
#include <pcl/filters/statistical_outlier_removal.h>
#include <pcl/features/normal_3d.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <set>
#include <moveit_msgs/msg/planning_scene.hpp>

class GetPlanningSceneServer : public rclcpp::Node {
 public:
  GetPlanningSceneServer(const rclcpp::NodeOptions& options = rclcpp::NodeOptions())
      : Node("get_planning_scene_server", options) {
    declareParameters();
    createSubscribers();
    createService();
    scene_pub = this->create_publisher<moveit_msgs::msg::PlanningScene>("/planning_scene", 10);
    // The region of interest the detector actually sees (crop box + robot mask applied); add it in RViz as a
    // PointCloud2 display. The box itself is the crop_* parameters, which can be changed while running.
    roi_cloud_pub = this->create_publisher<sensor_msgs::msg::PointCloud2>("/perception/roi_cloud", 1);
    // Track what the gripper is holding so the live refresh never re-adds a picked object as an obstacle.
    scene_sub = this->create_subscription<moveit_msgs::msg::PlanningScene>(
        "/monitored_planning_scene", 10, [this](moveit_msgs::msg::PlanningScene::ConstSharedPtr msg) {
          std::lock_guard<std::mutex> lock(attached_mutex);
          if (!msg->robot_state.is_diff) attached_ids.clear();
          for (const auto& aco : msg->robot_state.attached_collision_objects) {
            if (aco.object.operation == moveit_msgs::msg::CollisionObject::REMOVE) {
              attached_ids.erase(aco.object.id);
            } else {
              attached_ids.insert(aco.object.id);
            }
          }
        });
    const double live_hz = this->get_parameter("live_scene_hz").as_double();
    if (live_hz > 0.0) {
      // Keeps the MoveIt scene (and rviz) in sync with the camera. Leave off while MTC is holding an object:
      // a refresh would re-add the picked object as a world obstacle.
      scene_timer = this->create_wall_timer(
          std::chrono::duration<double>(1.0 / live_hz), [this]() {
            // handleService blocks waiting for camera data; on this single-threaded executor that would
            // starve the very subscriptions that deliver it, so only refresh once data has arrived.
            if (!latest_point_cloud || !latest_rgb_image) return;
            {
              std::lock_guard<std::mutex> lock(attached_mutex);
              if (!attached_ids.empty()) return;  // an object is in the gripper: leave the scene alone
            }
            auto req = std::make_shared<ur_interfaces::srv::GetPlanningScene::Request>();
            req->target_shape = this->get_parameter("live_scene_shape").as_string();
            req->target_dimensions = this->get_parameter("live_scene_dimensions").as_double_array();
            auto res = std::make_shared<ur_interfaces::srv::GetPlanningScene::Response>();
            handleService(req, res);
          });
      RCLCPP_INFO(this->get_logger(), "Live scene refresh at %.2f Hz", live_hz);
    }
    tf_buffer_ = std::make_unique<tf2_ros::Buffer>(this->get_clock());
    tf_listener_ = std::make_shared<tf2_ros::TransformListener>(*tf_buffer_);
  }

 private:
  // Cluster ids from the previous frame, so cylinder_2 stays cylinder_2 when
  // Euclidean clustering emits the neighbours in a different order.
  std::vector<ur_mtc::ObjectTrack> object_tracks_;
  int object_track_seq_ = 0;

  // Parameters for inputs
  std::string point_cloud_topic;
  std::string rgb_image_topic;
  std::string target_frame;

  // Cropping parameters
  bool enable_cropping;
  double crop_min_x;
  double crop_max_x;
  double crop_min_y;
  double crop_max_y;
  double crop_min_z;
  double crop_max_z;

  // Parameters for plane and object segmentation
  int max_iterations;
  double distance_threshold;
  double z_tolerance;
  double angle_tolerance;
  double plane_segmentation_threshold;
  int min_cluster_size;
  int max_cluster_size;
  double cluster_tolerance;
  int normal_estimation_k;
  double w_inliers;
  double w_size;
  double w_distance;
  double w_orientation;
  int max_plane_segmentation_iterations;
  double plane_segmentation_distance_threshold;

  // Parameters for creating the support plane
  std::string support_surface_name;
  double min_surface_thickness;
  double support_min_z;

  // Parameters for normal, curvature, and RSD estimation
  int k_neighbors;
  double max_plane_error;
  int max_iterations_normals;
  int min_boundary_neighbors;
  double rsd_radius;
  pcl::PointCloud<PointXYZRGBNormalRSD>::Ptr cloud_with_features;

  // Parameters for cluster extraction
  int nearest_neighbors;
  float smoothness_threshold;
  float curvature_threshold;

  // Parameters for object segmentation
  int num_iterations;
  int inlier_threshold;
  int hough_radius_bins;
  int hough_center_bins;
  double ransac_distance_threshold;
  int ransac_max_iterations;
  // Parameters for circle filtering
  int circle_min_cluster_size;
  int circle_max_clusters;
  double circle_height_tolerance;
  double circle_curvature_threshold;
  double circle_radius_tolerance;
  double circle_normal_angle_threshold;
  double circle_cluster_tolerance;
  // Parameters for line filtering
  int line_min_cluster_size;
  int line_max_clusters;
  double line_curvature_threshold;
  double line_cluster_tolerance;
  double line_rho_threshold;
  double line_theta_threshold;

  // Legacy...remove later Shape fitting parameters
  int shape_fitting_max_iterations;
  double shape_fitting_distance_threshold;
  double shape_fitting_min_radius;
  double shape_fitting_max_radius;
  double shape_fitting_normal_distance_weight;
  double shape_fitting_normal_search_radius;

  // For output pcd (point cloud) files
  std::string output_directory;
  std::string debug_pcd_filename;

  // Subscribers. Their own callback group so a service/timer that waits for the
  // first frame cannot block the callbacks that deliver it.
  rclcpp::CallbackGroup::SharedPtr sensor_cb_group_;
  rclcpp::Subscription<sensor_msgs::msg::PointCloud2>::SharedPtr point_cloud_sub;
  rclcpp::Subscription<sensor_msgs::msg::Image>::SharedPtr rgb_image_sub;
  // Optional VLM target (vlm_grounding_node): the detected object nearest to this pose is chosen as the target.
  rclcpp::Subscription<geometry_msgs::msg::PoseStamped>::SharedPtr vlm_target_sub;
  std::mutex vlm_mutex;
  geometry_msgs::msg::PoseStamped vlm_target_pose;
  rclcpp::Time vlm_target_time{0, 0, RCL_ROS_TIME};
  bool have_vlm_target = false;

  // Service
  rclcpp::Service<ur_interfaces::srv::GetPlanningScene>::SharedPtr service;
  rclcpp::Publisher<moveit_msgs::msg::PlanningScene>::SharedPtr scene_pub;
  rclcpp::Publisher<sensor_msgs::msg::PointCloud2>::SharedPtr roi_cloud_pub;
  rclcpp::TimerBase::SharedPtr scene_timer;
  std::set<std::string> published_ids;
  rclcpp::Subscription<moveit_msgs::msg::PlanningScene>::SharedPtr scene_sub;
  std::set<std::string> attached_ids;
  std::mutex attached_mutex;

  // Latest data storage
  sensor_msgs::msg::PointCloud2::SharedPtr latest_point_cloud;
  sensor_msgs::msg::Image::SharedPtr latest_rgb_image;

  // TF2 objects
  std::unique_ptr<tf2_ros::Buffer> tf_buffer_;
  std::shared_ptr<tf2_ros::TransformListener> tf_listener_;

  void declareParameters() {
    auto declare_parameter = [this](const std::string& name, const auto& default_value, const std::string& description = "") {
      rcl_interfaces::msg::ParameterDescriptor descriptor;
      descriptor.description = description;

      if (!this->has_parameter(name)) {
        this->declare_parameter(name, default_value, descriptor);
      }
    };

    // Declare parameters with default values and descriptions
    declare_parameter("point_cloud_topic", "/camera_head/depth/color/points", "Topic name for incoming point cloud data");
    declare_parameter("rgb_image_topic", "/camera_head/color/image_raw", "Topic name for incoming RGB image data");
    declare_parameter("target_frame", "base_link", "Target frame for the planning scene");

    // Declare cropping parameters
    declare_parameter("enable_cropping", true, "Enable or disable point cloud cropping");
    declare_parameter("crop_min_x", 0.10, "Minimum X value for crop box");
    declare_parameter("crop_max_x", 1.1, "Maximum X value for crop box");
    declare_parameter("crop_min_y", 0.00, "Minimum Y value for crop box");
    declare_parameter("crop_max_y", 0.90, "Maximum Y value for crop box");
    declare_parameter("crop_min_z", -std::numeric_limits<double>::infinity(), "Minimum Z value for crop box");
    declare_parameter("crop_max_z", std::numeric_limits<double>::infinity(), "Maximum Z value for crop box");

    // Declare parameters for plane and object segmentation
    declare_parameter("max_iterations", 100, "Maximum iterations for RANSAC");
    declare_parameter("distance_threshold", 0.01, "Distance threshold for RANSAC");
    declare_parameter("z_tolerance", 0.03, "Tolerance for z-coordinate of the support plane");
    declare_parameter("angle_tolerance", 0.9990482216, "Angle tolerance for surface normals");
    declare_parameter("plane_segmentation_threshold", 0.001, "Threshold for plane segmentation");
    declare_parameter("min_cluster_size", 100, "Minimum size of a cluster");
    declare_parameter("max_cluster_size", 1000000, "Maximum size of a cluster");
    declare_parameter("cluster_tolerance", 0.02, "Tolerance for Euclidean clustering");
    declare_parameter("normal_estimation_k", 30, "Number of neighbors for normal estimation");
    declare_parameter("w_inliers", 1.0, "Weight for inlier score in plane model selection");
    declare_parameter("w_size", 1.0, "Weight for size score in plane model selection");
    declare_parameter("w_distance", 1.0, "Weight for distance score in plane model selection");
    declare_parameter("w_orientation", 1.0, "Weight for orientation score in plane model selection");
    declare_parameter("max_plane_segmentation_iterations", 1000, "Maximum iterations for plane segmentation RANSAC");
    declare_parameter("plane_segmentation_distance_threshold", 0.01, "Distance threshold for plane segmentation (in meters)");

    // Declare parameters for creating the support surface
    declare_parameter("support_surface_name", "support_surface", "Name of the support surface collision object");
    declare_parameter("min_surface_thickness", 0.02, "Minimum thickness for the support surface (in meters)");
    declare_parameter("publish_scene", true, "Apply every successful result to the MoveIt planning scene so rviz shows the detected table, objects and floor");
    declare_parameter("live_scene_hz", 0.0, "If > 0, re-run detection at this rate and keep the planning scene updated (needs a restart to change; keep 0 while picking)");
    declare_parameter("live_scene_shape", "box", "target_shape used by the live refresh");
    declare_parameter("live_scene_dimensions", std::vector<double>{0.05, 0.05, 0.05}, "target_dimensions used by the live refresh (the detector needs a non-empty size)");
    declare_parameter("support_extend_to_floor", false, "Make the detected table a solid block from its top down to the floor");
    declare_parameter("support_bounds", std::vector<double>{}, "Optional table extent [xmin, xmax, ymin, ymax] in target_frame; the support box is widened to cover it (the camera sees only part of the table)");
    declare_parameter("enable_rsd_fallback", false, "Run the older RSD pipeline when the PCL detector finds nothing. It has no robot mask and turns arm links into phantom objects");
    declare_parameter("add_mount_table", true, "Add the slab (and legs) the robot is bolted to, matching the Gazebo mount_table model");
    declare_parameter("mount_table_size", std::vector<double>{1.5, 0.8, 0.03}, "Mount table slab size [x, y, z] (m)");
    declare_parameter("mount_table_top_z", -0.035, "Z of the slab top in target_frame. A little under 0 so the robot's own base/mast links, which sit slightly below the base plane, do not start in collision");
    declare_parameter("mount_table_xy", std::vector<double>{0.0, 0.0}, "Slab centre [x, y] in target_frame");
    declare_parameter("mount_table_legs", false, "Add four legs from the slab down to the floor");
    declare_parameter("mount_leg_xy", std::vector<double>{0.68, 0.38}, "Leg offsets [dx, dy] from the slab centre (mirrored to all four corners)");
    declare_parameter("mount_leg_radius", 0.02, "Leg radius (m)");
    declare_parameter("add_floor", true, "Add a large thin 'floor' collision box so the arm cannot plan below the table or into the ground");
    declare_parameter("floor_z", -1.015, "Z of the floor top face in target_frame (m); Gazebo base_link sits 1.015 m above the ground");
    declare_parameter("floor_size", 3.0, "Side length (m) of the square floor collision box");
    declare_parameter("support_min_z", 0.015,
                     "Reject fitted support whose top face z is below this (filters mount_table at z≈0)");

    // Declare parameters for the model-free fallback detector (used when the RSD pipeline finds no target)
    declare_parameter("simple_detect_enabled", true, "Enable the PCL plane/cluster/primitive object detector");
    declare_parameter("prefer_simple_detector", true,
                      "Run the PCL detector first and use the RSD pipeline only if it finds nothing (the RSD cylinder height was ~50% off)");
    declare_parameter("simple_detect_min_x", 0.15, "Ignore clusters whose centroid x is below this (robot base / links)");
    declare_parameter("simple_ground_z", 0.0, "Plane height assumed when no table/ground plane is visible");
    declare_parameter("simple_cluster_tolerance", 0.015, "Euclidean cluster tolerance for the fallback detector (m)");
    declare_parameter("simple_min_cluster_points", 30, "Minimum points for a fallback-detector cluster");
    declare_parameter("simple_max_object_size", 0.20, "Largest footprint dimension accepted as a graspable object (m)");
    declare_parameter("simple_max_object_height", 0.20,
                      "Tallest cluster accepted as an object (m); taller clusters are robot links seen by the camera");
    declare_parameter("simple_min_object_height", 0.015, "Shortest object accepted by the fallback detector (m)");
    declare_parameter("enable_robot_mask", true,
                      "Drop cloud points within robot_mask_radius of any robot link frame known to TF (arm seen by the camera)");
    declare_parameter("robot_mask_chain",
                      std::vector<std::string>{"base_link_inertia", "shoulder_link", "upper_arm_link", "forearm_link",
                                               "wrist_1_link", "wrist_2_link", "wrist_3_link", "tool0"},
                      "Arm link frames in order; the robot mask also covers the segments between them");
    declare_parameter("robot_mask_step", 0.05, "Spacing (m) of the extra mask points along each arm segment");
    declare_parameter("robot_mask_radius", 0.12, "Radius (m) around each robot link frame whose points are dropped");

    // Declare parameters for normal, curvature, and RSD estimation
    declare_parameter("k_neighbors", 30, "Number of neighbors to consider for normal estimation");
    declare_parameter("max_plane_error", 0.01, "Threshold for MLESAC plane fitting");
    declare_parameter("max_iterations_normals", 100, "Maximum iterations for MLESAC in normal estimation");
    declare_parameter("min_boundary_neighbors", 10, "Minimum number of neighbors for boundary points");
    declare_parameter("rsd_radius", 0.01, "Radius for RSD estimation");

    // Declare new parameters for cluster extraction
    declare_parameter("nearest_neighbors", 30, "Number of neighbors to consider for region growing");
    declare_parameter("smoothness_threshold", 20.0f, "Smoothness threshold for the region growing algorithm (in degrees)");
    declare_parameter("curvature_threshold", 0.2f, "Curvature threshold for the region growing algorithm");

    // Declare new parameters for object segmentation
    declare_parameter("num_iterations", 5, "Number of iterations for the inner loop");
    declare_parameter("inlier_threshold", 85, "Threshold for the number of inliers to consider a model valid");
    declare_parameter("hough_radius_bins", 50, "Number of radius bins for the circle Hough space");
    declare_parameter("hough_center_bins", 50, "Number of center bins (in each dimension) for the circle Hough space");
    declare_parameter("ransac_distance_threshold", 0.001, "Distance threshold for RANSAC (how close a point must be to the model to be considered an inlier)");
    declare_parameter("ransac_max_iterations", 1000, "Maximum number of iterations for the RANSAC algorithm");
    // Declare parameters for circle filtering
    declare_parameter("circle_min_cluster_size", 20, "Minimum size for a cluster of circle inliers");
    declare_parameter("circle_max_clusters", 2, "Maximum number of allowed clusters for circles");
    declare_parameter("circle_height_tolerance", 0.025, "Tolerance for height difference between circle clusters");
    declare_parameter("circle_curvature_threshold", 0.0015, "Threshold for point curvature in circle fitting");
    declare_parameter("circle_radius_tolerance", 0.020, "Tolerance for difference between point RSD min value and circle radius");
    declare_parameter("circle_normal_angle_threshold", 0.2, "Threshold for angle between point normal and circle radial vector");
    declare_parameter("circle_cluster_tolerance", 0.025, "The maximum distance between two points to be considered in the same cluster");
    // Declare new parameters for line filtering
    declare_parameter("line_min_cluster_size", 20, "Minimum number of points for a valid cluster");
    declare_parameter("line_max_clusters", 1, "Maximum number of allowed clusters for lines");
    declare_parameter("line_curvature_threshold", 0.0011, "Threshold for point curvature in line fitting");
    declare_parameter("line_cluster_tolerance", 0.025, "The maximum distance between two points to be considered in the same cluster for lines");
    declare_parameter("line_rho_threshold", 0.01, "Tolerance for rho. Used for clustering similar candidate line models before voting.");
    declare_parameter("line_theta_threshold", 0.1, "Tolerance for theta. Used for clustering similar candidate line models before voting.");
    // Legacy...remove these later
    declare_parameter("shape_fitting_max_iterations", 1000, "Maximum iterations for shape fitting RANSAC");
    declare_parameter("shape_fitting_distance_threshold", 0.01, "Distance threshold for shape fitting (in meters)");
    declare_parameter("shape_fitting_min_radius", 0.01, "Minimum radius for cylinder fitting (in meters)");
    declare_parameter("shape_fitting_max_radius", 0.1, "Maximum radius for cylinder fitting (in meters)");
    declare_parameter("shape_fitting_normal_distance_weight", 0.1, "Normal distance weight for cylinder fitting");
    declare_parameter("shape_fitting_normal_search_radius", 0.05, "Search radius for normal estimation in shape fitting (in meters)");

    // Output directory for point clouds. Useful for debugging
    // ros2 run pcl_ros pcd_to_pointcloud --ros-args -p file_name:=<path>/my_debug_cloud.pcd -p frame_id:=base_link -p interval:=1.0
    declare_parameter("output_directory", "/tmp/", "Directory to save output PCD files");
    declare_parameter("debug_pcd_filename", "debug_cloud.pcd", "Filename for debug PCD output");

    // Get parameter values
    point_cloud_topic = this->get_parameter("point_cloud_topic").as_string();
    rgb_image_topic = this->get_parameter("rgb_image_topic").as_string();
    target_frame = this->get_parameter("target_frame").as_string();

    // Get parameters for cropping
    enable_cropping = this->get_parameter("enable_cropping").as_bool();
    crop_min_x = this->get_parameter("crop_min_x").as_double();
    crop_max_x = this->get_parameter("crop_max_x").as_double();
    crop_min_y = this->get_parameter("crop_min_y").as_double();
    crop_max_y = this->get_parameter("crop_max_y").as_double();
    crop_min_z = this->get_parameter("crop_min_z").as_double();
    crop_max_z = this->get_parameter("crop_max_z").as_double();

    // Get parameters for plane and object segmentation
    max_iterations = this->get_parameter("max_iterations").as_int();
    distance_threshold = this->get_parameter("distance_threshold").as_double();
    z_tolerance = this->get_parameter("z_tolerance").as_double();
    angle_tolerance = this->get_parameter("angle_tolerance").as_double();
    plane_segmentation_threshold = this->get_parameter("plane_segmentation_threshold").as_double();
    min_cluster_size = this->get_parameter("min_cluster_size").as_int();
    max_cluster_size = this->get_parameter("max_cluster_size").as_int();
    cluster_tolerance = this->get_parameter("cluster_tolerance").as_double();
    normal_estimation_k = this->get_parameter("normal_estimation_k").as_int();
    w_inliers = this->get_parameter("w_inliers").as_double();
    w_size = this->get_parameter("w_size").as_double();
    w_distance = this->get_parameter("w_distance").as_double();
    w_orientation = this->get_parameter("w_orientation").as_double();
    max_plane_segmentation_iterations = this->get_parameter("max_plane_segmentation_iterations").as_int();
    plane_segmentation_distance_threshold = this->get_parameter("plane_segmentation_distance_threshold").as_double();

    // Get parameters for creating the support plane
    support_surface_name = this->get_parameter("support_surface_name").as_string();
    min_surface_thickness = this->get_parameter("min_surface_thickness").as_double();
    support_min_z = this->get_parameter("support_min_z").as_double();

    // Get parameters for normal, curvature, and RSD estimation
    k_neighbors = this->get_parameter("k_neighbors").as_int();
    max_plane_error = this->get_parameter("max_plane_error").as_double();
    max_iterations_normals = this->get_parameter("max_iterations_normals").as_int();
    min_boundary_neighbors = this->get_parameter("min_boundary_neighbors").as_int();
    rsd_radius = this->get_parameter("rsd_radius").as_double();

    // Get clustering parameter values
    nearest_neighbors = this->get_parameter("nearest_neighbors").as_int();
    smoothness_threshold = this->get_parameter("smoothness_threshold").as_double();
    curvature_threshold = this->get_parameter("curvature_threshold").as_double();

    // Get object segmentation values
    num_iterations = this->get_parameter("num_iterations").as_int();
    inlier_threshold = this->get_parameter("inlier_threshold").as_int();
    hough_radius_bins = this->get_parameter("hough_radius_bins").as_int();
    hough_center_bins = this->get_parameter("hough_center_bins").as_int();
    ransac_distance_threshold = this->get_parameter("ransac_distance_threshold").as_double();
    ransac_max_iterations = this->get_parameter("ransac_max_iterations").as_int();
    // Get parameter values for circle filtering
    circle_min_cluster_size = this->get_parameter("circle_min_cluster_size").as_int();
    circle_max_clusters = this->get_parameter("circle_max_clusters").as_int();
    circle_height_tolerance = this->get_parameter("circle_height_tolerance").as_double();
    circle_curvature_threshold = this->get_parameter("circle_curvature_threshold").as_double();
    circle_radius_tolerance = this->get_parameter("circle_radius_tolerance").as_double();
    circle_normal_angle_threshold = this->get_parameter("circle_normal_angle_threshold").as_double();
    circle_cluster_tolerance = this->get_parameter("circle_cluster_tolerance").as_double();
    // Get parameter values for line filtering
    line_min_cluster_size = this->get_parameter("line_min_cluster_size").as_int();
    line_max_clusters = this->get_parameter("line_max_clusters").as_int();
    line_curvature_threshold = this->get_parameter("line_curvature_threshold").as_double();
    line_cluster_tolerance = this->get_parameter("line_cluster_tolerance").as_double();
    line_rho_threshold = this->get_parameter("line_rho_threshold").as_double();
    line_theta_threshold = this->get_parameter("line_theta_threshold").as_double();

    // Legacy...remove later Get shape fitting parameter values
    shape_fitting_max_iterations = this->get_parameter("shape_fitting_max_iterations").as_int();
    shape_fitting_distance_threshold = this->get_parameter("shape_fitting_distance_threshold").as_double();
    shape_fitting_min_radius = this->get_parameter("shape_fitting_min_radius").as_double();
    shape_fitting_max_radius = this->get_parameter("shape_fitting_max_radius").as_double();
    shape_fitting_normal_distance_weight = this->get_parameter("shape_fitting_normal_distance_weight").as_double();
    shape_fitting_normal_search_radius = this->get_parameter("shape_fitting_normal_search_radius").as_double();

    // Output directory for point cloud files
    output_directory = this->get_parameter("output_directory").as_string();
    debug_pcd_filename = this->get_parameter("debug_pcd_filename").as_string();
  }

  void createSubscribers() {
    // Use BEST_EFFORT QoS to match Gazebo sensor publisher
    auto sensor_qos = rclcpp::QoS(rclcpp::KeepLast(10)).best_effort();

    sensor_cb_group_ = this->create_callback_group(rclcpp::CallbackGroupType::MutuallyExclusive);
    rclcpp::SubscriptionOptions sensor_opts;
    sensor_opts.callback_group = sensor_cb_group_;

    // Create subscriber for point cloud data
    point_cloud_sub = this->create_subscription<sensor_msgs::msg::PointCloud2>(
      point_cloud_topic,
      sensor_qos,
      std::bind(&GetPlanningSceneServer::pointCloudCallback, this, std::placeholders::_1),
      sensor_opts
    );

    // Create subscriber for RGB image data
    rgb_image_sub = this->create_subscription<sensor_msgs::msg::Image>(
      rgb_image_topic,
      sensor_qos,
      std::bind(&GetPlanningSceneServer::rgbImageCallback, this, std::placeholders::_1),
      sensor_opts
    );

    vlm_target_sub = this->create_subscription<geometry_msgs::msg::PoseStamped>(
      "/vlm/target_pose", 1, [this](geometry_msgs::msg::PoseStamped::ConstSharedPtr msg) {
        std::lock_guard<std::mutex> lock(vlm_mutex);
        vlm_target_pose = *msg;
        vlm_target_time = this->now();
        have_vlm_target = true;
      });

    RCLCPP_INFO(this->get_logger(), "Subscribed to point cloud topic: %s", point_cloud_topic.c_str());
    RCLCPP_INFO(this->get_logger(), "Subscribed to RGB image topic: %s", rgb_image_topic.c_str());
  }

  void createService() {
    auto qos = rclcpp::QoS(rclcpp::KeepLast(10)).reliable();
    service = this->create_service<ur_interfaces::srv::GetPlanningScene>(
      "get_planning_scene_ur",
     std::bind(&GetPlanningSceneServer::handleService, this, std::placeholders::_1, std::placeholders::_2),
      qos.get_rmw_qos_profile()
    );

    RCLCPP_INFO(this->get_logger(), "Get planning scene service created and ready to serve requests.");
  }

  void pointCloudCallback(const sensor_msgs::msg::PointCloud2::SharedPtr msg) {
    if (msg != nullptr && !msg->data.empty()) {
      latest_point_cloud = msg;
    }
  }

  void rgbImageCallback(const sensor_msgs::msg::Image::SharedPtr msg) {
    if (msg != nullptr && !msg->data.empty()) {
      latest_rgb_image = msg;
    }
  }

  sensor_msgs::msg::PointCloud2::SharedPtr transformPointCloud(
      const sensor_msgs::msg::PointCloud2::SharedPtr& cloud_msg,
      const std::string& target_frame) {
    RCLCPP_INFO(this->get_logger(), "Transforming point cloud from %s to %s",
      cloud_msg->header.frame_id.c_str(), target_frame.c_str());

    if (cloud_msg->header.frame_id == target_frame) {
      RCLCPP_INFO(this->get_logger(), "Point cloud is already in the target frame");
    }

    geometry_msgs::msg::TransformStamped transform_stamped;
    try {
      // Look up the transformation from the cloud's frame to the target frame
      transform_stamped = tf_buffer_->lookupTransform(
        target_frame, cloud_msg->header.frame_id,
        tf2::TimePointZero);
    } catch (tf2::TransformException& ex) {
      RCLCPP_ERROR(this->get_logger(), "Could not transform point cloud: %s", ex.what());
      return nullptr;
    }

    // Convert ROS PointCloud2 to PCL PointCloud
    auto pcl_cloud = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
    pcl::fromROSMsg(*cloud_msg, *pcl_cloud);

    // Create transformation matrix from transform_stamped
    Eigen::Affine3d transform_eigen;
    transform_eigen = tf2::transformToEigen(transform_stamped);

    // Transform the PCL cloud
    auto transformed_cloud = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
    pcl::transformPointCloud(*pcl_cloud, *transformed_cloud, transform_eigen);

    if (enable_cropping) {
      RCLCPP_INFO(this->get_logger(), "Cropping is enabled. Applying crop box filter.");

      // Crop the transformed cloud
      pcl::CropBox<pcl::PointXYZRGB> crop_box;
      crop_box.setInputCloud(transformed_cloud);

      crop_box.setMin(Eigen::Vector4f(crop_min_x, crop_min_y, crop_min_z, 1.0));
      crop_box.setMax(Eigen::Vector4f(crop_max_x, crop_max_y, crop_max_z, 1.0));

      auto cropped_cloud = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
      crop_box.filter(*cropped_cloud);

      transformed_cloud = cropped_cloud;
      RCLCPP_INFO(this->get_logger(), "Point cloud cropped. New size: %zu points", transformed_cloud->size());
    } else {
      RCLCPP_INFO(this->get_logger(), "Cropping is disabled. Using full transformed point cloud.");
    }

    // Convert back to ROS PointCloud2
    auto cloud_out = std::make_shared<sensor_msgs::msg::PointCloud2>();
    pcl::toROSMsg(*transformed_cloud, *cloud_out);

    // Update the frame_id and timestamp of the transformed cloud
    cloud_out->header.frame_id = target_frame;
    cloud_out->header.stamp = this->now();

    RCLCPP_INFO(this->get_logger(), "Point cloud transformed successfully");
    return cloud_out;
  }

  // Conversion from PointCloud2 to PCL point cloud
  pcl::PointCloud<pcl::PointXYZRGB>::Ptr convertToPCL(
    const sensor_msgs::msg::PointCloud2::SharedPtr& cloud_msg) {
    RCLCPP_INFO(this->get_logger(), "Converting PointCloud2 to PCL PointCloud");

    auto pcl_cloud = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();

    try {
        if (!cloud_msg) {
            throw std::runtime_error("Input PointCloud2 message is null");
        }
        if (cloud_msg->data.empty()) {
            throw std::runtime_error("Input PointCloud2 message has no data");
        }

        pcl::fromROSMsg(*cloud_msg, *pcl_cloud);

        if (pcl_cloud->empty()) {
            throw std::runtime_error("Resulting PCL cloud is empty after conversion");
        }

        RCLCPP_INFO(this->get_logger(), "PointCloud2 successfully converted to PCL PointCloud with %zu points",
            pcl_cloud->size());
    } catch (const pcl::PCLException& e) {
        RCLCPP_ERROR(this->get_logger(), "PCL error in convertToPCL: %s", e.what());
        return nullptr;
    } catch (const std::exception& e) {
        RCLCPP_ERROR(this->get_logger(), "Error in convertToPCL: %s", e.what());
        return nullptr;
    } catch (...) {
        RCLCPP_ERROR(this->get_logger(), "Unknown error occurred in convertToPCL");
        return nullptr;
    }

    return pcl_cloud;
  }

  moveit_msgs::msg::CollisionObject createSupportSurfaceObject(
      const pcl::PointCloud<pcl::PointXYZRGB>::Ptr& plane_cloud,
      pcl::ModelCoefficients::Ptr plane_coefficients,
      const std::string& frame_id) {
    RCLCPP_INFO(this->get_logger(), "Creating support surface object");

    moveit_msgs::msg::CollisionObject support_surface;

    try {
      // Validate input parameters
      if (!plane_coefficients || plane_coefficients->values.size() != 4) {
        throw std::invalid_argument("Invalid plane coefficients");
      }
      if (frame_id.empty()) {
        throw std::invalid_argument("Empty frame_id");
      }
      if (!plane_cloud || plane_cloud->empty()) {
        throw std::invalid_argument("Invalid or empty plane point cloud");
      }

      // Calculate bounding box of the plane cloud
      Eigen::Vector4f min_pt, max_pt;
      pcl::getMinMax3D(*plane_cloud, min_pt, max_pt);

      // If cropping is enabled, limit the bounding box to the crop box limits
      if (enable_cropping) {
        min_pt[0] = std::max(min_pt[0], static_cast<float>(crop_min_x));
        min_pt[1] = std::max(min_pt[1], static_cast<float>(crop_min_y));
        min_pt[2] = std::max(min_pt[2], static_cast<float>(crop_min_z));
        max_pt[0] = std::min(max_pt[0], static_cast<float>(crop_max_x));
        max_pt[1] = std::min(max_pt[1], static_cast<float>(crop_max_y));
        max_pt[2] = std::min(max_pt[2], static_cast<float>(crop_max_z));
      }

      // Calculate centroid
      Eigen::Vector4f centroid;
      centroid = (min_pt + max_pt) / 2.0f;

      // Create a box primitive
      shape_msgs::msg::SolidPrimitive box_primitive;
      box_primitive.type = shape_msgs::msg::SolidPrimitive::BOX;
      box_primitive.dimensions.resize(3);
      box_primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_X] = max_pt[0] - min_pt[0];
      box_primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Y] = max_pt[1] - min_pt[1];
      box_primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Z] = max_pt[2] - min_pt[2];

      // Ensure a minimum thickness
      if (box_primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Z] < min_surface_thickness) {
        box_primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Z] = min_surface_thickness;
      }

      // Calculate an appropriate pose for the box based on the plane's normal vector
      geometry_msgs::msg::Pose box_pose;
      Eigen::Vector3d normal(plane_coefficients->values[0], plane_coefficients->values[1], plane_coefficients->values[2]);
      normal.normalize();
      // Point the box "up" toward the camera/workspace so thickness extends
      // into the table, not into free space above the plane.
      if (normal.z() < 0.0) {
        normal = -normal;
      }

      // Calculate rotation to align the plane normal with the z-axis
      Eigen::Quaterniond rotation;
      rotation.setFromTwoVectors(Eigen::Vector3d::UnitZ(), normal);

      // Plane fit is the TABLE TOP. Shift the box center down along the
      // normal by half its thickness so the top face stays on the plane
      // (same convention as moveit_task_constructor demo's spawn_table).
      const double half_thickness =
          0.5 * box_primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Z];
      const Eigen::Vector3d center =
          Eigen::Vector3d(centroid[0], centroid[1], centroid[2]) - normal * half_thickness;

      box_pose.position.x = center.x();
      box_pose.position.y = center.y();
      box_pose.position.z = center.z();
      box_pose.orientation.x = rotation.x();
      box_pose.orientation.y = rotation.y();
      box_pose.orientation.z = rotation.z();
      box_pose.orientation.w = rotation.w();

      RCLCPP_INFO(this->get_logger(), "Support surface box dimensions: [%.4f, %.4f, %.4f]",
        box_primitive.dimensions[0], box_primitive.dimensions[1], box_primitive.dimensions[2]);
      RCLCPP_INFO(this->get_logger(), "Support surface orientation: [%.4f, %.4f, %.4f, %.4f]",
        box_pose.orientation.x, box_pose.orientation.y,
        box_pose.orientation.z, box_pose.orientation.w);

      // Set up the CollisionObject
      support_surface.header.frame_id = frame_id;
      support_surface.header.stamp = this->now();
      support_surface.id = support_surface_name;
      support_surface.primitives.push_back(box_primitive);
      support_surface.primitive_poses.push_back(box_pose);
      support_surface.operation = moveit_msgs::msg::CollisionObject::ADD;

      RCLCPP_INFO(this->get_logger(), "Support surface object created successfully as a box");
      RCLCPP_INFO(this->get_logger(), "Support surface normal: [%.4f, %.4f, %.4f]",
        normal.x(), normal.y(), normal.z());
      RCLCPP_INFO(this->get_logger(), "Support surface position: [%.4f, %.4f, %.4f]",
        box_pose.position.x, box_pose.position.y, box_pose.position.z);
      RCLCPP_INFO(this->get_logger(), "Support surface orientation: [%.4f, %.4f, %.4f, %.4f]",
        box_pose.orientation.x, box_pose.orientation.y,
        box_pose.orientation.z, box_pose.orientation.w);
    } catch (const std::exception& e) {
      RCLCPP_ERROR(this->get_logger(), "Error creating support surface object: %s", e.what());
    } catch (...) {
      RCLCPP_ERROR(this->get_logger(), "Unknown error occurred while creating support surface object");
    }
    return support_surface;
  }

  moveit_msgs::msg::CollisionObject fitShapeToCluster(
      const std::shared_ptr<pcl::PointCloud<pcl::PointXYZRGB>>& cluster,
      const std::string& frame_id,
      int index) {
    RCLCPP_INFO(this->get_logger(), "Fitting shape to cluster %d", index);

    moveit_msgs::msg::CollisionObject collision_object;
    collision_object.header.frame_id = frame_id;
    collision_object.id = "object_" + std::to_string(index);

    if (cluster->empty()) {
      RCLCPP_WARN(this->get_logger(), "Empty cluster. Skipping shape fitting.");
      return collision_object;
    }

    // Structure to store fitting results
    struct FitResult {
      std::string shape_type;
      std::shared_ptr<pcl::ModelCoefficients> coefficients;
      std::shared_ptr<pcl::PointIndices> inliers;
      double fitness_score;
    };

    std::vector<FitResult> fit_results;

    // Attempt to fit multiple primitive shapes using RANSAC
    // Box fitting
    {
      auto seg = pcl::make_shared<pcl::SACSegmentation<pcl::PointXYZRGB>>();
      seg->setOptimizeCoefficients(true);
      seg->setModelType(pcl::SACMODEL_PARALLEL_PLANE);
      seg->setMethodType(pcl::SAC_RANSAC);
      seg->setMaxIterations(shape_fitting_max_iterations);
      seg->setDistanceThreshold(shape_fitting_distance_threshold);

      FitResult box_fit;
      box_fit.shape_type = "box";
      box_fit.coefficients = pcl::make_shared<pcl::ModelCoefficients>();
      box_fit.inliers = pcl::make_shared<pcl::PointIndices>();

      seg->setInputCloud(cluster);
      seg->segment(*(box_fit.inliers), *(box_fit.coefficients));

      if (box_fit.inliers->indices.size() > 0) {
        auto box_cloud = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
        pcl::copyPointCloud(*cluster, box_fit.inliers->indices, *box_cloud);
        box_fit.fitness_score = static_cast<double>(box_fit.inliers->indices.size()) / cluster->size();
        fit_results.push_back(box_fit);
      }
    }

    // Cylinder fitting
    {
      auto seg = pcl::make_shared<pcl::SACSegmentationFromNormals<pcl::PointXYZRGB, pcl::Normal>>();
      seg->setOptimizeCoefficients(true);
      seg->setModelType(pcl::SACMODEL_CYLINDER);
      seg->setMethodType(pcl::SAC_RANSAC);
      seg->setMaxIterations(shape_fitting_max_iterations);
      seg->setDistanceThreshold(shape_fitting_distance_threshold);
      seg->setRadiusLimits(shape_fitting_min_radius, shape_fitting_max_radius);
      seg->setNormalDistanceWeight(shape_fitting_normal_distance_weight);

      auto ne = pcl::make_shared<pcl::NormalEstimation<pcl::PointXYZRGB, pcl::Normal>>();
      auto cloud_normals = pcl::make_shared<pcl::PointCloud<pcl::Normal>>();
      auto tree = pcl::make_shared<pcl::search::KdTree<pcl::PointXYZRGB>>();
      ne->setSearchMethod(tree);
      ne->setInputCloud(cluster);
      ne->setRadiusSearch(shape_fitting_normal_search_radius);
      ne->compute(*cloud_normals);

      seg->setInputCloud(cluster);
      seg->setInputNormals(cloud_normals);

      FitResult cylinder_fit;
      cylinder_fit.shape_type = "cylinder";
      cylinder_fit.coefficients = pcl::make_shared<pcl::ModelCoefficients>();
      cylinder_fit.inliers = pcl::make_shared<pcl::PointIndices>();

      seg->segment(*(cylinder_fit.inliers), *(cylinder_fit.coefficients));

      if (cylinder_fit.inliers->indices.size() > 0) {
        cylinder_fit.fitness_score = static_cast<double>(cylinder_fit.inliers->indices.size()) / cluster->size();
        fit_results.push_back(cylinder_fit);
      }
    }

    // Compare fitted shapes and select the best fit
    FitResult best_fit;
    double best_score = 0.0;
    for (const auto& fit : fit_results) {
      if (fit.fitness_score > best_score) {
        best_score = fit.fitness_score;
        best_fit = fit;
      }
    }

    if (best_fit.shape_type.empty()) {
      RCLCPP_WARN(this->get_logger(), "No shape could be fitted to the cluster.");
      return collision_object;
    }

    // Create CollisionObject for the best-fitting shape
    shape_msgs::msg::SolidPrimitive primitive;
    geometry_msgs::msg::Pose pose;

    if (best_fit.shape_type == "box") {
      primitive.type = shape_msgs::msg::SolidPrimitive::BOX;
      primitive.dimensions.resize(3);
      // Calculate box dimensions from point cloud
      Eigen::Vector4f min_pt, max_pt;
      pcl::getMinMax3D(*cluster, min_pt, max_pt);
      primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_X] = max_pt[0] - min_pt[0];
      primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Y] = max_pt[1] - min_pt[1];
      primitive.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Z] = max_pt[2] - min_pt[2];
      pose.position.x = (min_pt[0] + max_pt[0]) / 2;
      pose.position.y = (min_pt[1] + max_pt[1]) / 2;
      pose.position.z = (min_pt[2] + max_pt[2]) / 2;
    } else if (best_fit.shape_type == "cylinder") {
      primitive.type = shape_msgs::msg::SolidPrimitive::CYLINDER;
      primitive.dimensions.resize(2);
      Eigen::Vector3f axis(best_fit.coefficients->values[3], best_fit.coefficients->values[4], best_fit.coefficients->values[5]);
      Eigen::Vector3f center(best_fit.coefficients->values[0], best_fit.coefficients->values[1], best_fit.coefficients->values[2]);
      primitive.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_RADIUS] = best_fit.coefficients->values[6];

      // Calculate cylinder height by projecting every point onto the fitted
      // axis and taking (max projection - min projection). Dotting the AABB
      // diagonal with the axis (the previous approach) only equals the true
      // axis extent when the axis happens to be exactly coordinate-aligned —
      // for any tilted fit it mixes in the box's extent along the other two
      // axes too, over- or under-estimating height. Upright cylinders in
      // this project's scenes mostly kept the old formula accidentally
      // correct, but a noisy/tilted RANSAC fit would silently mis-measure
      // height, which is exactly the kind of few-cm error that turns into a
      // grasp collision given how thin the reachable margins are (see
      // mtc_node.cpp's grasp candidate ladder).
      Eigen::Vector3f axis_unit = axis.normalized();
      float min_proj = std::numeric_limits<float>::max();
      float max_proj = std::numeric_limits<float>::lowest();
      for (const auto& point : cluster->points) {
        float proj = point.getVector3fMap().dot(axis_unit);
        min_proj = std::min(min_proj, proj);
        max_proj = std::max(max_proj, proj);
      }
      primitive.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_HEIGHT] = max_proj - min_proj;

      Eigen::Quaternionf quat = Eigen::Quaternionf::FromTwoVectors(Eigen::Vector3f::UnitZ(), axis);
      pose.position.x = center[0];
      pose.position.y = center[1];
      pose.position.z = center[2];
      pose.orientation.x = quat.x();
      pose.orientation.y = quat.y();
      pose.orientation.z = quat.z();
      pose.orientation.w = quat.w();
    }

    collision_object.id = best_fit.shape_type + "_" + std::to_string(index);
    collision_object.primitives.push_back(primitive);
    collision_object.primitive_poses.push_back(pose);
    collision_object.operation = moveit_msgs::msg::CollisionObject::ADD;

    RCLCPP_INFO(this->get_logger(), "Fitted %s to cluster %d with score %.2f",
                best_fit.shape_type.c_str(), index, best_score);

    return collision_object;
  }

  // The object closest to the latest /vlm/target_pose (fresh and within 6 cm), or "" when there is none.
  std::string vlmTargetObject(const std::vector<moveit_msgs::msg::CollisionObject>& objects) {
    geometry_msgs::msg::PoseStamped pose;
    {
      std::lock_guard<std::mutex> lock(vlm_mutex);
      if (!have_vlm_target || (this->now() - vlm_target_time).seconds() > 60.0) return "";
      pose = vlm_target_pose;
    }
    // Distance from the VLM pose to the object's footprint edge, not its centre: a long object (a banana, 18 cm) has its
    // box-centre pose well away from the cluster centre. Accept a gap of up to 3 cm.
    std::string best, closest;
    double best_d = 0.03, closest_d = 1e9;
    for (const auto& o : objects) {
      if (o.primitives.empty() || o.primitive_poses.empty() || o.id == support_surface_name) continue;
      const auto& p = o.primitive_poses[0].position;
      const auto& dims = o.primitives[0].dimensions;
      double half = 0.04;
      if (o.primitives[0].type == shape_msgs::msg::SolidPrimitive::BOX && dims.size() >= 2) {
        half = 0.5 * std::max(dims[0], dims[1]);
      } else if (o.primitives[0].type == shape_msgs::msg::SolidPrimitive::CYLINDER && dims.size() >= 2) {
        half = dims[1];
      } else if (o.primitives[0].type == shape_msgs::msg::SolidPrimitive::SPHERE && !dims.empty()) {
        half = dims[0];
      }
      const double centre = std::hypot(p.x - pose.pose.position.x, p.y - pose.pose.position.y);
      const double gap = std::max(0.0, centre - half);
      if (gap < closest_d) { closest_d = gap; closest = o.id; }
      if (gap < best_d) { best_d = gap; best = o.id; }
    }
    if (!best.empty()) {
      RCLCPP_INFO(this->get_logger(), "[simple] VLM target -> %s (%.0f mm from the VLM pose)", best.c_str(),
                  best_d * 1000.0);
    } else {
      RCLCPP_WARN(this->get_logger(),
                  "[simple] VLM target (%.3f, %.3f) matched no object (closest %s, %.0f mm gap); using the shape heuristic",
                  pose.pose.position.x, pose.pose.position.y, closest.c_str(), closest_d * 1000.0);
    }
    return best;
  }

  std::string identifyTargetObject(
      const std::vector<moveit_msgs::msg::CollisionObject>& objects,
      const std::string& target_shape,
      const std::vector<double>& target_dimensions) {

    double best_score = 0.0;
    std::string best_match_id;

    for (const auto& object : objects) {
      if (object.primitives.empty()) continue;
      if (object.id == support_surface_name) continue; // never pick the table itself

      const auto& primitive = object.primitives[0];
      double shape_score = 0.0;
      double dimension_score = 0.0;

      // Compare shape types
      const bool is_sphere_prim = primitive.type == shape_msgs::msg::SolidPrimitive::SPHERE;
      // MTC plans a sphere as an upright cylinder, so a "cylinder" request may also pick a ball.
      if ((target_shape == "cylinder" && primitive.type == shape_msgs::msg::SolidPrimitive::CYLINDER) ||
          (target_shape == "box" && primitive.type == shape_msgs::msg::SolidPrimitive::BOX) ||
          ((target_shape == "sphere" || target_shape == "cylinder") && is_sphere_prim)) {
        shape_score = 1.0;
      } else {
        continue; // Skip to next object if shape doesn't match
      }

      // Compare dimensions
      std::vector<double> object_dimensions;
      switch (primitive.type) {
        case shape_msgs::msg::SolidPrimitive::SPHERE:
          if (target_shape == "cylinder") {
            object_dimensions = {2.0 * primitive.dimensions[primitive.SPHERE_RADIUS],
                                 primitive.dimensions[primitive.SPHERE_RADIUS]};
          } else {
            object_dimensions = {primitive.dimensions[primitive.SPHERE_RADIUS]};
          }
          break;
        case shape_msgs::msg::SolidPrimitive::CYLINDER:
          object_dimensions = {primitive.dimensions[primitive.CYLINDER_HEIGHT],
                               primitive.dimensions[primitive.CYLINDER_RADIUS]};
          break;
        case shape_msgs::msg::SolidPrimitive::BOX:
          object_dimensions = {primitive.dimensions[primitive.BOX_X],
                               primitive.dimensions[primitive.BOX_Y],
                               primitive.dimensions[primitive.BOX_Z]};
          break;
        default:
          continue; // Skip to next object if shape is neither cylinder nor box
      }

      // Calculate dimension similarity score
      if (object_dimensions.size() == target_dimensions.size()) {
        double total_diff = 0.0;
        for (size_t i = 0; i < object_dimensions.size(); ++i) {
          double diff = std::abs(object_dimensions[i] - target_dimensions[i]);
          total_diff += diff / target_dimensions[i]; // Normalize the difference
        }
        dimension_score = 1.0 - (total_diff / object_dimensions.size()); // Average normalized similarity
        dimension_score = std::max(0.0, dimension_score); // Ensure non-negative score
      }

      // Calculate overall similarity score
      double similarity_score = 0.7 * shape_score + 0.3 * dimension_score;

      // Update best match if this object has a higher similarity score
      if (similarity_score > best_score) {
        best_score = similarity_score;
        best_match_id = object.id;
      }
    }

    if (!best_match_id.empty()) {
      RCLCPP_INFO(this->get_logger(),
                  "Best matching object found: %s with similarity score: %.2f",
                  best_match_id.c_str(), best_score);
    } else {
      RCLCPP_WARN(this->get_logger(),
                  "No matching object found for the target shape and dimensions");
    }

    return best_match_id;
  }

  moveit_msgs::msg::PlanningSceneWorld assemblePlanningSceneWorld(
    const std::vector<moveit_msgs::msg::CollisionObject>& collision_objects) {

    RCLCPP_INFO(this->get_logger(), "Assembling PlanningSceneWorld");

    moveit_msgs::msg::PlanningSceneWorld planning_scene_world;

    for (const auto& object : collision_objects) {
      planning_scene_world.collision_objects.push_back(object);

      if (object.header.frame_id != target_frame) {
        RCLCPP_WARN(this->get_logger(),
                    "CollisionObject '%s' is in frame '%s', not in target frame '%s'. "
                    "This may cause issues in planning.",
                    object.id.c_str(), object.header.frame_id.c_str(), target_frame.c_str());
      }
    }

    RCLCPP_INFO(this->get_logger(),
                "Assembled PlanningSceneWorld successfully with %zu collision objects",
                planning_scene_world.collision_objects.size());

    return planning_scene_world;
  }

  // Used for debugging to see the point cloud at interim steps
  void savePointCloudToPCD(const pcl::PointCloud<pcl::PointXYZRGB>::Ptr& cloud, const std::string& filename) {
    if (!cloud || cloud->empty()) {
      RCLCPP_WARN(this->get_logger(), "Skipping debug save of %s: cloud is empty", filename.c_str());
      return;
    }
    if (!cloud || cloud->empty()) {
      RCLCPP_WARN(this->get_logger(), "Skipping debug save of %s: cloud is empty", filename.c_str());
      return;
    }
    std::string full_path = output_directory + filename;
    if (pcl::io::savePCDFileBinary(full_path, *cloud) == -1)
    {
      RCLCPP_ERROR(this->get_logger(), "Failed to save %s", full_path.c_str());
    }
    else
    {
      RCLCPP_INFO(this->get_logger(), "Saved %s with %zu points.", full_path.c_str(), cloud->size());
    }
  }

  /***********************************************************************************
   *                                                                                 *
   *   Model-free fallback detector                                                  *
   *   crop -> drop dominant horizontal plane (if any) -> Euclidean clusters ->      *
   *   footprint of the top face -> box / cylinder primitive. Works with no table    *
   *   (height is measured from the visible plane or simple_ground_z) and for boxes. *
   *                                                                                 *
   **********************************************************************************/
  static std::vector<std::pair<double, double>> convexHull2D(std::vector<std::pair<double, double>> pts) {
    if (pts.size() < 3) return pts;
    std::sort(pts.begin(), pts.end());
    auto cross = [](const std::pair<double, double>& o, const std::pair<double, double>& a,
                    const std::pair<double, double>& b) {
      return (a.first - o.first) * (b.second - o.second) - (a.second - o.second) * (b.first - o.first);
    };
    std::vector<std::pair<double, double>> hull(2 * pts.size());
    size_t k = 0;
    for (size_t i = 0; i < pts.size(); ++i) {
      while (k >= 2 && cross(hull[k - 2], hull[k - 1], pts[i]) <= 0) --k;
      hull[k++] = pts[i];
    }
    for (size_t i = pts.size() - 1, t = k + 1; i > 0; --i) {
      while (k >= t && cross(hull[k - 2], hull[k - 1], pts[i - 1]) <= 0) --k;
      hull[k++] = pts[i - 1];
    }
    hull.resize(k - 1);
    return hull;
  }

  static double polygonArea2D(const std::vector<std::pair<double, double>>& poly) {
    double area = 0.0;
    for (size_t i = 0; i < poly.size(); ++i) {
      const auto& a = poly[i];
      const auto& b = poly[(i + 1) % poly.size()];
      area += a.first * b.second - b.first * a.second;
    }
    return std::abs(area) * 0.5;
  }

  static double hullArea2D(const std::vector<std::pair<double, double>>& pts) {
    return polygonArea2D(convexHull2D(pts));
  }

  // Samples points along a closed polygon outline every `step` metres.
  static std::vector<std::pair<double, double>> sampleOutline(
      const std::vector<std::pair<double, double>>& poly, double step) {
    std::vector<std::pair<double, double>> out;
    for (size_t i = 0; i < poly.size(); ++i) {
      const auto& a = poly[i];
      const auto& b = poly[(i + 1) % poly.size()];
      const double len = std::hypot(b.first - a.first, b.second - a.second);
      const int n = std::max(1, static_cast<int>(len / step));
      for (int j = 0; j < n; ++j) {
        const double f = static_cast<double>(j) / n;
        out.emplace_back(a.first + f * (b.first - a.first), a.second + f * (b.second - a.second));
      }
    }
    return out;
  }

  // Algebraic (Kasa) least-squares circle fit; returns false if degenerate.
  static bool fitCircle2D(const std::vector<std::pair<double, double>>& pts,
                          double& cx, double& cy, double& r) {
    if (pts.size() < 3) return false;
    Eigen::MatrixXd A(pts.size(), 3);
    Eigen::VectorXd b(pts.size());
    for (size_t i = 0; i < pts.size(); ++i) {
      A(i, 0) = 2.0 * pts[i].first;
      A(i, 1) = 2.0 * pts[i].second;
      A(i, 2) = 1.0;
      b(i) = pts[i].first * pts[i].first + pts[i].second * pts[i].second;
    }
    const Eigen::Vector3d x = A.colPivHouseholderQr().solve(b);
    cx = x(0);
    cy = x(1);
    const double r2 = x(2) + cx * cx + cy * cy;
    if (!(r2 > 0.0)) return false;
    r = std::sqrt(r2);
    return true;
  }

  std::vector<moveit_msgs::msg::CollisionObject> simpleObjectDetection(
      const pcl::PointCloud<pcl::PointXYZRGB>::Ptr& input, double& plane_z, bool& plane_found,
      std::array<double, 4>& plane_bounds) {
    std::vector<moveit_msgs::msg::CollisionObject> result;
    const double min_x = this->get_parameter("simple_detect_min_x").as_double();
    const double ground_z = this->get_parameter("simple_ground_z").as_double();
    const double tol = this->get_parameter("simple_cluster_tolerance").as_double();
    const int min_pts = this->get_parameter("simple_min_cluster_points").as_int();
    const double max_size = this->get_parameter("simple_max_object_size").as_double();
    const double min_height = this->get_parameter("simple_min_object_height").as_double();
    const double max_height = this->get_parameter("simple_max_object_height").as_double();

    plane_z = ground_z;
    plane_found = false;

    // The ROI is a live parameter set: `ros2 param set /get_planning_scene_server crop_max_x 0.7` takes effect
    // on the next detection, no restart.
    enable_cropping = this->get_parameter("enable_cropping").as_bool();
    crop_min_x = this->get_parameter("crop_min_x").as_double();
    crop_max_x = this->get_parameter("crop_max_x").as_double();
    crop_min_y = this->get_parameter("crop_min_y").as_double();
    crop_max_y = this->get_parameter("crop_max_y").as_double();
    crop_min_z = this->get_parameter("crop_min_z").as_double();
    crop_max_z = this->get_parameter("crop_max_z").as_double();

    // Robot self-mask: positions of link frames in target_frame (best effort; empty if TF is unavailable)
    std::vector<Eigen::Vector3d> mask_centers;
    const double mask_r = this->get_parameter("robot_mask_radius").as_double();
    if (this->get_parameter("enable_robot_mask").as_bool() && mask_r > 0.0) {
      try {
        for (const auto& frame : tf_buffer_->getAllFrameNames()) {
          if (frame == target_frame || frame == "world" || frame == "map" || frame == "odom") continue;
          if (frame.find("camera") != std::string::npos || frame.find("optical") != std::string::npos) continue;
          try {
            auto tf = tf_buffer_->lookupTransform(target_frame, frame, tf2::TimePointZero);
            mask_centers.emplace_back(tf.transform.translation.x, tf.transform.translation.y,
                                      tf.transform.translation.z);
          } catch (const tf2::TransformException&) {
          }
        }
      } catch (const std::exception& e) {
        RCLCPP_WARN(this->get_logger(), "[simple] robot mask unavailable: %s", e.what());
      }
      // Link frames sit at the joints, so a long link (the forearm is ~0.4 m) is not covered by a radius around
      // its two end frames. Add points along each segment of the arm chain so the whole arm is masked.
      const auto chain = this->get_parameter("robot_mask_chain").as_string_array();
      const double step = std::max(0.02, this->get_parameter("robot_mask_step").as_double());
      std::vector<Eigen::Vector3d> chain_pts;
      for (const auto& name : chain) {
        try {
          auto tf = tf_buffer_->lookupTransform(target_frame, name, tf2::TimePointZero);
          chain_pts.emplace_back(tf.transform.translation.x, tf.transform.translation.y,
                                 tf.transform.translation.z);
        } catch (const tf2::TransformException&) {
        }
      }
      size_t added = 0;
      for (size_t i = 1; i < chain_pts.size(); ++i) {
        const Eigen::Vector3d a = chain_pts[i - 1], b = chain_pts[i];
        const int n = static_cast<int>(std::floor((b - a).norm() / step));
        for (int k = 1; k <= n; ++k) {
          mask_centers.push_back(a + (b - a) * (static_cast<double>(k) / (n + 1)));
          ++added;
        }
      }
      if (added > 0)
        RCLCPP_INFO(this->get_logger(), "[simple] robot mask: %zu extra points along %zu arm links", added,
                    chain_pts.size());
      if (mask_centers.empty())
        RCLCPP_WARN(this->get_logger(), "[simple] robot mask enabled but no link frames in TF; skipping mask");
    }
    size_t masked = 0;

    // 1. Crop to the workspace
    auto cloud = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
    for (const auto& p : input->points) {
      if (!std::isfinite(p.x) || !std::isfinite(p.y) || !std::isfinite(p.z)) continue;
      if (ur_mtc::pointNearLinks(p.x, p.y, p.z, mask_centers, mask_r)) { ++masked; continue; }
      if (enable_cropping && (p.x < crop_min_x || p.x > crop_max_x || p.y < crop_min_y ||
                              p.y > crop_max_y || p.z < crop_min_z || p.z > crop_max_z)) continue;
      cloud->push_back(p);
    }
    RCLCPP_INFO(this->get_logger(), "[simple] robot mask dropped %zu points (%zu link frames, r=%.2f m)",
                masked, mask_centers.size(), mask_r);
    RCLCPP_INFO(this->get_logger(), "[simple] %zu points after crop", cloud->size());
    if (roi_cloud_pub && roi_cloud_pub->get_subscription_count() > 0) {
      cloud->width = static_cast<uint32_t>(cloud->size());
      cloud->height = 1;
      cloud->is_dense = false;
      sensor_msgs::msg::PointCloud2 roi_msg;
      pcl::toROSMsg(*cloud, roi_msg);
      roi_msg.header.frame_id = target_frame;
      roi_msg.header.stamp = this->now();
      roi_cloud_pub->publish(roi_msg);
    }
    if (cloud->size() < static_cast<size_t>(min_pts)) return result;

    // 2. Remove a large horizontal plane (table/ground). A plane only counts if it is wide, so the
    //    top face of the object itself is never mistaken for the support.
    pcl::SACSegmentation<pcl::PointXYZRGB> seg;
    seg.setOptimizeCoefficients(true);
    seg.setModelType(pcl::SACMODEL_PERPENDICULAR_PLANE);
    seg.setAxis(Eigen::Vector3f::UnitZ());
    seg.setEpsAngle(0.1);
    seg.setMethodType(pcl::SAC_RANSAC);
    seg.setMaxIterations(300);
    seg.setDistanceThreshold(0.008);
    seg.setInputCloud(cloud);
    auto inliers = pcl::make_shared<pcl::PointIndices>();
    pcl::ModelCoefficients coeff;
    seg.segment(*inliers, coeff);

    std::vector<bool> is_plane(cloud->size(), false);
    if (inliers->indices.size() > 0 && coeff.values.size() == 4 && std::abs(coeff.values[2]) > 0.5) {
      double xmin = 1e9, xmax = -1e9, ymin = 1e9, ymax = -1e9, zsum = 0.0;
      for (int i : inliers->indices) {
        const auto& p = cloud->points[i];
        xmin = std::min<double>(xmin, p.x); xmax = std::max<double>(xmax, p.x);
        ymin = std::min<double>(ymin, p.y); ymax = std::max<double>(ymax, p.y);
        zsum += p.z;
      }
      const bool wide = (xmax - xmin) > 0.25 && (ymax - ymin) > 0.25;
      if (wide) {
        plane_found = true;
        plane_bounds = { xmin, xmax, ymin, ymax };
        plane_z = zsum / inliers->indices.size();
        for (int i : inliers->indices) is_plane[i] = true;
        RCLCPP_INFO(this->get_logger(), "[simple] support plane at z=%.4f (%zu pts)", plane_z, inliers->indices.size());
      }
    }
    if (!plane_found) {
      RCLCPP_INFO(this->get_logger(), "[simple] no table visible — measuring heights from z=%.3f", plane_z);
    }

    auto objects_cloud = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
    for (size_t i = 0; i < cloud->size(); ++i) {
      if (is_plane[i]) continue;
      if (cloud->points[i].z < plane_z + 0.008) continue;  // table edge / ground noise
      objects_cloud->push_back(cloud->points[i]);
    }
    if (objects_cloud->size() < static_cast<size_t>(min_pts)) return result;

    // Flying pixels at depth discontinuities would corrupt object height and top-face selection.
    {
      auto filtered = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
      pcl::StatisticalOutlierRemoval<pcl::PointXYZRGB> sor;
      sor.setInputCloud(objects_cloud);
      sor.setMeanK(15);
      sor.setStddevMulThresh(1.5);
      sor.filter(*filtered);
      RCLCPP_INFO(this->get_logger(), "[simple] outlier removal: %zu -> %zu points",
                  objects_cloud->size(), filtered->size());
      if (filtered->size() >= static_cast<size_t>(min_pts)) objects_cloud = filtered;
    }

    // 3. Euclidean clustering
    auto tree = pcl::make_shared<pcl::search::KdTree<pcl::PointXYZRGB>>();
    tree->setInputCloud(objects_cloud);
    std::vector<pcl::PointIndices> cluster_indices;
    pcl::EuclideanClusterExtraction<pcl::PointXYZRGB> ec;
    ec.setClusterTolerance(tol);
    ec.setMinClusterSize(min_pts);
    ec.setMaxClusterSize(200000);
    ec.setSearchMethod(tree);
    ec.setInputCloud(objects_cloud);
    ec.extract(cluster_indices);
    RCLCPP_INFO(this->get_logger(), "[simple] %zu candidate clusters", cluster_indices.size());

    int idx = 0;
    for (const auto& ci : cluster_indices) {
      // 98th-percentile top height: robust to the few stray points the outlier filter misses
      std::vector<double> zs;
      zs.reserve(ci.indices.size());
      for (int i : ci.indices) zs.push_back(objects_cloud->points[i].z);
      const double ztop = ur_mtc::percentile(std::move(zs), 0.98);
      const double height = ztop - plane_z;

      // Footprint from the top face (fully visible from above, unlike the sides)
      std::vector<std::pair<double, double>> top;
      for (int i : ci.indices) {
        const auto& p = objects_cloud->points[i];
        if (p.z > ztop - 0.01) top.emplace_back(p.x, p.y);
      }
      if (top.size() < 8) {
        top.clear();
        for (int i : ci.indices) top.emplace_back(objects_cloud->points[i].x, objects_cloud->points[i].y);
      }
      double mx = 0.0, my = 0.0;
      for (const auto& t : top) { mx += t.first; my += t.second; }
      mx /= top.size(); my /= top.size();
      // Minimum-area bounding rectangle: PCA is arbitrary for a square top face, so scan angles.
      double theta = 0.0, best_area = 1e9;
      for (int deg = 0; deg < 90; deg += 2) {
        const double a = deg * M_PI / 180.0, ca = std::cos(a), sa = std::sin(a);
        double u0 = 1e9, u1 = -1e9, v0 = 1e9, v1 = -1e9;
        for (const auto& t : top) {
          const double u = ca * (t.first - mx) + sa * (t.second - my);
          const double v = -sa * (t.first - mx) + ca * (t.second - my);
          u0 = std::min(u0, u); u1 = std::max(u1, u);
          v0 = std::min(v0, v); v1 = std::max(v1, v);
        }
        if ((u1 - u0) * (v1 - v0) < best_area) { best_area = (u1 - u0) * (v1 - v0); theta = a; }
      }
      const double c = std::cos(theta), s = std::sin(theta);
      double umin = 1e9, umax = -1e9, vmin = 1e9, vmax = -1e9;
      for (const auto& t : top) {
        const double u = c * (t.first - mx) + s * (t.second - my);
        const double v = -s * (t.first - mx) + c * (t.second - my);
        umin = std::min(umin, u); umax = std::max(umax, u);
        vmin = std::min(vmin, v); vmax = std::max(vmax, v);
      }
      const double w = umax - umin, l = vmax - vmin;
      const double ucen = 0.5 * (umax + umin), vcen = 0.5 * (vmax + vmin);
      const double ox = mx + c * ucen - s * vcen;
      const double oy = my + s * ucen + c * vcen;

      if (ur_mtc::rejectBySize(w, l, height, ox, max_size, min_height, max_height, min_x)) {
        RCLCPP_INFO(this->get_logger(),
                    "[simple] skip cluster (%zu pts) at (%.3f, %.3f): footprint %.3fx%.3f height %.3f",
                    ci.indices.size(), ox, oy, w, l, height);
        continue;
      }

      // Model selection on the fully visible top-face outline: which fits better, a rectangle or a circle?
      const auto hull = convexHull2D(top);
      const auto outline = sampleOutline(hull, 0.002);
      const double fill = polygonArea2D(hull) / std::max(1e-9, w * l);  // box ~1.0, disc ~0.785
      double rms_rect = 0.0, rms_circle = 1e9, ccx = ox, ccy = oy, cr = 0.25 * (w + l);
      if (!outline.empty()) {
        double sum = 0.0;
        for (const auto& q : outline) {
          const double u = c * (q.first - mx) + s * (q.second - my) - ucen;
          const double v = -s * (q.first - mx) + c * (q.second - my) - vcen;
          const double d = std::min(0.5 * w - std::abs(u), 0.5 * l - std::abs(v));
          sum += d * d;
        }
        rms_rect = std::sqrt(sum / outline.size());
        double fx, fy, fr;
        if (fitCircle2D(outline, fx, fy, fr) && fr < max_size) {
          double csum = 0.0;
          for (const auto& q : outline) {
            const double d = std::hypot(q.first - fx, q.second - fy) - fr;
            csum += d * d;
          }
          rms_circle = std::sqrt(csum / outline.size());
          ccx = fx; ccy = fy; cr = fr;
        }
      }
      const bool squarish = std::abs(w - l) / std::max(w, l) < 0.3;
      const bool is_cylinder = squarish && rms_circle < 0.8 * rms_rect;

      // Refine a cylinder with a PCL RANSAC cylinder fit (upright axis) when it is well supported
      if (is_cylinder) {
        auto cl = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
        for (int i : ci.indices) cl->push_back(objects_cloud->points[i]);
        auto normals = pcl::make_shared<pcl::PointCloud<pcl::Normal>>();
        pcl::NormalEstimation<pcl::PointXYZRGB, pcl::Normal> ne;
        auto ntree = pcl::make_shared<pcl::search::KdTree<pcl::PointXYZRGB>>();
        ne.setSearchMethod(ntree);
        ne.setInputCloud(cl);
        ne.setRadiusSearch(0.02);
        ne.compute(*normals);
        pcl::SACSegmentationFromNormals<pcl::PointXYZRGB, pcl::Normal> cseg;
        cseg.setOptimizeCoefficients(true);
        cseg.setModelType(pcl::SACMODEL_CYLINDER);
        cseg.setMethodType(pcl::SAC_RANSAC);
        cseg.setMaxIterations(500);
        cseg.setDistanceThreshold(0.004);
        cseg.setRadiusLimits(0.01, 0.1);
        cseg.setNormalDistanceWeight(0.1);
        cseg.setAxis(Eigen::Vector3f::UnitZ());
        cseg.setEpsAngle(0.15);
        cseg.setInputCloud(cl);
        cseg.setInputNormals(normals);
        pcl::PointIndices cin;
        pcl::ModelCoefficients ccoef;
        cseg.segment(cin, ccoef);
        const double ratio = static_cast<double>(cin.indices.size()) / cl->size();
        if (ccoef.values.size() == 7 && ratio > 0.3 &&
            std::hypot(ccoef.values[0] - ccx, ccoef.values[1] - ccy) < 0.02) {
          RCLCPP_INFO(this->get_logger(),
                      "[simple] RANSAC cylinder refine: r %.4f -> %.4f, center (%.3f,%.3f) -> (%.3f,%.3f), inliers %.0f%%",
                      cr, ccoef.values[6], ccx, ccy, ccoef.values[0], ccoef.values[1], 100.0 * ratio);
          cr = ccoef.values[6];
          ccx = ccoef.values[0];
          ccy = ccoef.values[1];
        }
      }

      // A ball also has a circular outline, so test it against a PCL RANSAC sphere before settling on a cylinder.
      // Accept only a well-supported sphere that rests on the table and whose diameter matches the height.
      bool is_sphere = false;
      double sph_x = 0.0, sph_y = 0.0, sph_r = 0.0;
      if (is_cylinder) {
        auto sc = pcl::make_shared<pcl::PointCloud<pcl::PointXYZRGB>>();
        for (int i : ci.indices) sc->push_back(objects_cloud->points[i]);
        pcl::SACSegmentation<pcl::PointXYZRGB> sseg;
        sseg.setOptimizeCoefficients(true);
        sseg.setModelType(pcl::SACMODEL_SPHERE);
        sseg.setMethodType(pcl::SAC_RANSAC);
        sseg.setMaxIterations(500);
        sseg.setDistanceThreshold(0.003);
        sseg.setRadiusLimits(0.01, 0.1);
        sseg.setInputCloud(sc);
        pcl::PointIndices sin;
        pcl::ModelCoefficients scoef;
        sseg.segment(sin, scoef);
        if (scoef.values.size() == 4 && !sc->empty()) {
          const double ratio = static_cast<double>(sin.indices.size()) / sc->size();
          const double R = scoef.values[3];
          const bool sits_on_plane = std::abs(scoef.values[2] - (plane_z + R)) < 0.015;
          const bool diameter_ok = std::abs(2.0 * R - height) < 0.3 * height;
          RCLCPP_INFO(this->get_logger(),
                      "[simple] RANSAC sphere test: r %.4f, inliers %.0f%%, on plane %d, diameter match %d",
                      R, 100.0 * ratio, sits_on_plane, diameter_ok);
          if (ratio > 0.6 && sits_on_plane && diameter_ok) {
            is_sphere = true;
            sph_x = scoef.values[0];
            sph_y = scoef.values[1];
            sph_r = R;
          }
        }
      }

      moveit_msgs::msg::CollisionObject obj;
      obj.header.frame_id = target_frame;
      shape_msgs::msg::SolidPrimitive prim;
      geometry_msgs::msg::Pose pose;
      pose.position.x = ox;
      pose.position.y = oy;
      pose.position.z = plane_z + 0.5 * height;
      if (is_sphere) {
        prim.type = shape_msgs::msg::SolidPrimitive::SPHERE;
        prim.dimensions.resize(1);
        prim.dimensions[shape_msgs::msg::SolidPrimitive::SPHERE_RADIUS] = sph_r;
        pose.position.x = sph_x;
        pose.position.y = sph_y;
        pose.position.z = plane_z + sph_r;
        pose.orientation.w = 1.0;
        obj.id = "sphere_" + std::to_string(idx);
      } else if (is_cylinder) {
        prim.type = shape_msgs::msg::SolidPrimitive::CYLINDER;
        prim.dimensions.resize(2);
        prim.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_HEIGHT] = height;
        prim.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_RADIUS] = cr;
        pose.position.x = ccx;
        pose.position.y = ccy;
        pose.orientation.w = 1.0;
        obj.id = "cylinder_" + std::to_string(idx);
      } else {
        prim.type = shape_msgs::msg::SolidPrimitive::BOX;
        prim.dimensions.resize(3);
        prim.dimensions[shape_msgs::msg::SolidPrimitive::BOX_X] = w;
        prim.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Y] = l;
        prim.dimensions[shape_msgs::msg::SolidPrimitive::BOX_Z] = height;
        pose.orientation.z = std::sin(0.5 * theta);
        pose.orientation.w = std::cos(0.5 * theta);
        obj.id = "box_" + std::to_string(idx);
      }
      obj.primitives.push_back(prim);
      obj.primitive_poses.push_back(pose);
      obj.operation = moveit_msgs::msg::CollisionObject::ADD;
      RCLCPP_INFO(this->get_logger(),
                  "[simple] %s at (%.3f, %.3f, %.3f): footprint %.3fx%.3f height %.3f fill %.2f rms rect %.4f circle %.4f (%zu pts)",
                  obj.id.c_str(), pose.position.x, pose.position.y, pose.position.z, w, l, height, fill,
                  rms_rect, rms_circle, ci.indices.size());
      result.push_back(obj);
      ++idx;
    }
    if (!result.empty()) {
      std::vector<std::string> shapes;
      std::vector<double> xs, ys;
      shapes.reserve(result.size());
      for (const auto& obj : result) {
        const auto ptype = obj.primitives.empty() ? 0 : obj.primitives[0].type;
        shapes.push_back(ptype == shape_msgs::msg::SolidPrimitive::SPHERE ? "sphere"
                         : ptype == shape_msgs::msg::SolidPrimitive::CYLINDER ? "cylinder" : "box");
        xs.push_back(obj.primitive_poses[0].position.x);
        ys.push_back(obj.primitive_poses[0].position.y);
      }
      const auto ids = ur_mtc::assignStableIds(
          shapes, xs, ys, object_tracks_, 0.04, object_track_seq_);
      for (size_t i = 0; i < result.size(); ++i) result[i].id = ids[i];
    }
    return result;
  }

  // PCL detector: fills the response with the detected objects, the target and a support surface.
  // Returns true on success. `require_no_target` is used when it runs after the RSD pipeline (only act if
  // that found nothing); when it runs first the response is empty anyway.
  bool detectObjects(
      const std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Request> request,
      std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Response> response,
      bool require_no_target) {
    if (!this->get_parameter("simple_detect_enabled").as_bool() || !response) return false;
    if (require_no_target && !response->target_object_id.empty()) return false;
    if (!latest_point_cloud || !latest_rgb_image) return false;
    // Dimensions only pick which object is the target. The live refresh has a shape and no size,
    // and still needs every cluster turned into a collision object.
    if (request->target_shape.empty()) return false;

    RCLCPP_INFO(this->get_logger(), "Running PCL object detector");
    auto transformed = transformPointCloud(latest_point_cloud, target_frame);
    if (!transformed) return false;
    auto pcl_cloud = convertToPCL(transformed);
    if (!pcl_cloud) return false;

    double plane_z = 0.0;
    bool plane_found = false;
    std::array<double, 4> plane_bounds = { 0.0, 0.0, 0.0, 0.0 };
    auto objects = simpleObjectDetection(pcl_cloud, plane_z, plane_found, plane_bounds);
    if (objects.empty()) {
      RCLCPP_WARN(this->get_logger(), "[simple] PCL detector found no objects");
      return false;
    }

    // Drop earlier (failed) object entries, keep the support surface if the RSD pipeline made one
    std::vector<moveit_msgs::msg::CollisionObject> kept;
    for (const auto& o : response->scene_world.collision_objects) {
      if (o.id == support_surface_name) kept.push_back(o);
    }
    for (const auto& o : objects) kept.push_back(o);

    // Pick the target by shape/size; fall back to the closest-sized object of any shape so an
    // object-type mismatch in the request does not leave the arm without a target.
    std::string target_id = vlmTargetObject(objects);
    if (target_id.empty()) {
      target_id = identifyTargetObject(objects, request->target_shape, request->target_dimensions);
    }
    if (target_id.empty()) {
      target_id = objects.front().id;
      RCLCPP_WARN(this->get_logger(), "[simple] no object of shape '%s' — using %s instead",
                  request->target_shape.c_str(), target_id.c_str());
    }

    if (response->support_surface_id.empty()) {
      // Support surface from the detected table plane (its visible extent), or a thin virtual slab at the
      // assumed ground height under the objects when no table was seen.
      moveit_msgs::msg::CollisionObject support;
      support.header.frame_id = target_frame;
      support.id = support_surface_name;
      shape_msgs::msg::SolidPrimitive box;
      box.type = shape_msgs::msg::SolidPrimitive::BOX;
      geometry_msgs::msg::Pose pose;
      double support_thickness = min_surface_thickness;
      if (plane_found) {
        // The camera only sees part of the table top, so widen the box to the configured table bounds
        // [xmin, xmax, ymin, ymax] when given.
        const auto cfg = this->get_parameter("support_bounds").as_double_array();
        if (cfg.size() == 4) {
          plane_bounds[0] = std::min(plane_bounds[0], cfg[0]);
          plane_bounds[1] = std::max(plane_bounds[1], cfg[1]);
          plane_bounds[2] = std::min(plane_bounds[2], cfg[2]);
          plane_bounds[3] = std::max(plane_bounds[3], cfg[3]);
        }
        // A table is a solid column to the floor, not a floating sheet: nothing can plan through it.
        if (this->get_parameter("support_extend_to_floor").as_bool() &&
            this->get_parameter("add_floor").as_bool()) {
          const double floor_top = this->get_parameter("floor_z").as_double();
          if (plane_z - floor_top > support_thickness) support_thickness = plane_z - floor_top;
        }
        box.dimensions = { plane_bounds[1] - plane_bounds[0], plane_bounds[3] - plane_bounds[2],
                           support_thickness };
        pose.position.x = 0.5 * (plane_bounds[0] + plane_bounds[1]);
        pose.position.y = 0.5 * (plane_bounds[2] + plane_bounds[3]);
      } else {
        box.dimensions = {0.4, 0.4, min_surface_thickness};
        pose.position.x = objects.front().primitive_poses[0].position.x;
        pose.position.y = objects.front().primitive_poses[0].position.y;
      }
      pose.position.z = plane_z - 0.5 * support_thickness;  // top face at plane_z
      pose.orientation.w = 1.0;
      support.primitives.push_back(box);
      support.primitive_poses.push_back(pose);
      support.operation = moveit_msgs::msg::CollisionObject::ADD;
      kept.push_back(support);
      response->support_surface_id = support_surface_name;
      RCLCPP_INFO(this->get_logger(), "[simple] support surface from %s, top at z=%.4f",
                  plane_found ? "detected table plane" : "assumed ground", plane_z);
    }

    if (this->get_parameter("add_floor").as_bool()) {
      // Added after target selection so it can never be picked as a target or matched by the VLM pose.
      constexpr double floor_thickness = 0.02;
      const double floor_z = this->get_parameter("floor_z").as_double();
      const double floor_size = this->get_parameter("floor_size").as_double();
      moveit_msgs::msg::CollisionObject floor;
      floor.header.frame_id = target_frame;
      floor.id = "floor";
      shape_msgs::msg::SolidPrimitive fbox;
      fbox.type = shape_msgs::msg::SolidPrimitive::BOX;
      fbox.dimensions = {floor_size, floor_size, floor_thickness};
      geometry_msgs::msg::Pose fpose;
      fpose.position.x = 0.35;
      fpose.position.y = 0.0;
      fpose.position.z = floor_z - 0.5 * floor_thickness;  // top face at floor_z
      fpose.orientation.w = 1.0;
      floor.primitives.push_back(fbox);
      floor.primitive_poses.push_back(fpose);
      floor.operation = moveit_msgs::msg::CollisionObject::ADD;
      kept.push_back(floor);
    }

    if (this->get_parameter("add_mount_table").as_bool()) {
      // What the robot stands on in the world file. The pick table is a thin slab resting on top of it.
      const auto size = this->get_parameter("mount_table_size").as_double_array();
      const auto cxy = this->get_parameter("mount_table_xy").as_double_array();
      const double top = this->get_parameter("mount_table_top_z").as_double();
      if (size.size() == 3 && cxy.size() == 2) {
        moveit_msgs::msg::CollisionObject slab;
        slab.header.frame_id = target_frame;
        slab.id = "mount_table";
        shape_msgs::msg::SolidPrimitive sbox;
        sbox.type = shape_msgs::msg::SolidPrimitive::BOX;
        sbox.dimensions = {size[0], size[1], size[2]};
        geometry_msgs::msg::Pose spose;
        spose.position.x = cxy[0];
        spose.position.y = cxy[1];
        spose.position.z = top - 0.5 * size[2];
        spose.orientation.w = 1.0;
        slab.primitives.push_back(sbox);
        slab.primitive_poses.push_back(spose);
        slab.operation = moveit_msgs::msg::CollisionObject::ADD;
        kept.push_back(slab);

        const auto leg_xy = this->get_parameter("mount_leg_xy").as_double_array();
        const double floor_top = this->get_parameter("floor_z").as_double();
        const double slab_bottom = top - size[2];
        if (this->get_parameter("mount_table_legs").as_bool() && leg_xy.size() == 2 && slab_bottom > floor_top) {
          const double leg_len = slab_bottom - floor_top;
          const double leg_r = this->get_parameter("mount_leg_radius").as_double();
          int leg_i = 0;
          for (const double sx : {1.0, -1.0}) {
            for (const double sy : {1.0, -1.0}) {
              moveit_msgs::msg::CollisionObject leg;
              leg.header.frame_id = target_frame;
              leg.id = "mount_table_leg_" + std::to_string(leg_i++);
              shape_msgs::msg::SolidPrimitive cyl;
              cyl.type = shape_msgs::msg::SolidPrimitive::CYLINDER;
              cyl.dimensions.resize(2);
              cyl.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_HEIGHT] = leg_len;
              cyl.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_RADIUS] = leg_r;
              geometry_msgs::msg::Pose lpose;
              lpose.position.x = cxy[0] + sx * leg_xy[0];
              lpose.position.y = cxy[1] + sy * leg_xy[1];
              lpose.position.z = floor_top + 0.5 * leg_len;
              lpose.orientation.w = 1.0;
              leg.primitives.push_back(cyl);
              leg.primitive_poses.push_back(lpose);
              leg.operation = moveit_msgs::msg::CollisionObject::ADD;
              kept.push_back(leg);
            }
          }
        }
      }
    }

    response->scene_world.collision_objects = kept;
    response->target_object_id = target_id;
    response->full_cloud = *latest_point_cloud;
    response->rgb_image = *latest_rgb_image;
    response->success = true;
    RCLCPP_INFO(this->get_logger(), "[simple] PCL detector selected target '%s'", target_id.c_str());
    return true;
  }

  /***********************************************************************************
   *                                                                                 *
   *                               Main Method                                       *
   *                                                                                 *
   **********************************************************************************/
  // Pushes the detected objects into the MoveIt scene and removes ones that disappeared since the last call.
  void publishScene(const ur_interfaces::srv::GetPlanningScene::Response& response) {
    if (!response.success || !this->get_parameter("publish_scene").as_bool()) return;
    moveit_msgs::msg::PlanningScene diff;
    diff.is_diff = true;
    std::set<std::string> now_ids;
    for (auto obj : response.scene_world.collision_objects) {
      obj.header.stamp = this->now();
      obj.operation = moveit_msgs::msg::CollisionObject::ADD;
      now_ids.insert(obj.id);
      diff.world.collision_objects.push_back(obj);
    }
    for (const auto& id : published_ids) {
      if (now_ids.count(id)) continue;
      moveit_msgs::msg::CollisionObject rm;
      rm.id = id;
      rm.header.frame_id = target_frame;
      rm.operation = moveit_msgs::msg::CollisionObject::REMOVE;
      diff.world.collision_objects.push_back(rm);
    }
    published_ids = now_ids;
    scene_pub->publish(diff);
  }

  void handleService(
      const std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Request> request,
      std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Response> response) {
    handleServiceCore(request, response);
    publishScene(*response);
  }

  void handleServiceCore(
      const std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Request> request,
      std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Response> response) {
    // PCL detector first (accurate heights and works for boxes, cylinders and with no table); the RSD
    // pipeline below only runs when it finds nothing.
    const bool scene_only = request->target_dimensions.empty();
    if (this->get_parameter("prefer_simple_detector").as_bool()) {
      try {
        if (detectObjects(request, response, false)) return;
      } catch (const std::exception& e) {
        RCLCPP_ERROR(this->get_logger(), "PCL detector failed: %s", e.what());
      }
      // The RSD pipeline rejects an empty size and, with no frame yet, sleeps up to 10s in this
      // callback. A live refresh has no size, so stop here.
      if (scene_only) {
        response->success = false;
        return;
      }
      // The RSD pipeline has no robot mask, so when the PCL detector sees nothing (every cluster was
      // the arm itself, or the object is in the gripper) it turns the arm links into phantom cylinders
      // and boxes. Report "nothing found" instead.
      if (!this->get_parameter("enable_rsd_fallback").as_bool()) {
        RCLCPP_WARN(this->get_logger(), "PCL detector found no objects; RSD fallback is disabled, returning failure");
        *response = ur_interfaces::srv::GetPlanningScene::Response();
        response->success = false;
        return;
      }
      *response = ur_interfaces::srv::GetPlanningScene::Response();
    }
    try {
    handleServiceImpl(request, response);
    } catch (const std::exception& e) {
      RCLCPP_ERROR(this->get_logger(), "Unhandled exception in service handler: %s", e.what());
      response->success = false;
    } catch (...) {
      RCLCPP_ERROR(this->get_logger(), "Unknown exception in service handler");
      response->success = false;
    }
    // Safety net when the PCL detector was not run first: use it if the RSD pipeline found no target.
    if (!this->get_parameter("prefer_simple_detector").as_bool()) {
      try {
        detectObjects(request, response, true);
      } catch (const std::exception& e) {
        RCLCPP_ERROR(this->get_logger(), "PCL detector failed: %s", e.what());
      }
    }
  }

  void handleServiceImpl(
      const std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Request> request,
      std::shared_ptr<ur_interfaces::srv::GetPlanningScene::Response> response) {

    /****************************************************
     *                                                  *
     * 1. Initialize response success flag to false     *
     *                                                  *
     ***************************************************/
    response->success = false;

    /****************************************************
     *                                                  *
     * 2. Point cloud and RGB image data available?     *
     *                                                  *
     ***************************************************/
    // Wait up to 10s for first camera frames to arrive
    for (int i = 0; i < 50 && (!latest_point_cloud || !latest_rgb_image); ++i) {
      RCLCPP_INFO(this->get_logger(), "Waiting for camera data... (%d/50)", i + 1);
      std::this_thread::sleep_for(std::chrono::milliseconds(200));
    }
    if (!latest_point_cloud || !latest_rgb_image) {
      RCLCPP_ERROR(this->get_logger(), "Point cloud or RGB image data not available after waiting");
      return;
    }

    /***********************************************************************************
     *                                                                                 *
     * 3. Validate input parameters & prepare point cloud:                             *
     *    - Check if target_shape and target_dimensions are not empty                  *
     *    - Verify that target_shape is one of the valid shapes (cylinder, box)        *
     *    - Store the original point cloud frame for reference                         *
     *    - Transform the point cloud to the target frame for consistent processing    *
     *    - Apply optional clipping (cropping) to the point cloud based on parameters  *
     *    - If any validation or transformation fails, log an error and return early   *
     *                                                                                 *
     **********************************************************************************/
    if (request->target_shape.empty() || request->target_dimensions.empty()) {
      RCLCPP_ERROR(this->get_logger(), "Invalid input parameters: target_shape or target_dimensions is empty");
      return;
    }

    const std::vector<std::string> valid_shapes = {"cylinder", "box"};
    if (std::find(valid_shapes.begin(), valid_shapes.end(), request->target_shape) == valid_shapes.end()) {
      RCLCPP_ERROR(this->get_logger(), "Invalid target_shape: %s", request->target_shape.c_str());
      return;
    }

    // Store the original point cloud frame
    std::string original_cloud_frame = latest_point_cloud->header.frame_id;

    // Transform the point cloud to the target frame for processing
    auto transformed_cloud = transformPointCloud(latest_point_cloud, target_frame);
    if (!transformed_cloud) {
      RCLCPP_ERROR(this->get_logger(), "Failed to transform point cloud to target frame");
      return;
    }

    /***********************************************************************************
     *                                                                                 *
     * 4. Convert PointCloud2 to PCL point cloud                                       *
     *    - Check if conversion was successful and resulting cloud is not empty        *
     *    - If conversion fails, log an error and return early                         *
     *                                                                                 *
     **********************************************************************************/
    auto pcl_cloud = convertToPCL(transformed_cloud);
    if (!pcl_cloud) {
      RCLCPP_ERROR(this->get_logger(), "Failed to convert PointCloud2 to PCL format");
      return;
    }
    //  Used for debugging and visualization
    savePointCloudToPCD(pcl_cloud, "4_convertToPCL_" + debug_pcd_filename);

    /***********************************************************************************
     *                                                                                 *
     * 5. Segment the support plane and objects from a given point cloud.              *
     *                                                                                 *
     **********************************************************************************/
    auto [support_plane_cloud, objects_cloud, plane_coefficients] = segmentPlaneAndObjects(
      pcl_cloud,
      enable_cropping,
      crop_min_x, crop_max_x,
      crop_min_y, crop_max_y,
      crop_min_z, crop_max_z,
      max_plane_segmentation_iterations,
      plane_segmentation_distance_threshold,
      z_tolerance,
      angle_tolerance,
      min_cluster_size,
      max_cluster_size,
      cluster_tolerance,
      normal_estimation_k,
      plane_segmentation_threshold,
      w_inliers,
      w_size,
      w_distance,
      w_orientation
    );

    if (!support_plane_cloud || !objects_cloud || !plane_coefficients) {
      RCLCPP_ERROR(this->get_logger(), "Plane and object segmentation failed");
      return;
    }
    // segmentPlaneAndObjects returns empty-but-non-null clouds on failure
    if (support_plane_cloud->empty() || plane_coefficients->values.empty()) {
      RCLCPP_ERROR(this->get_logger(), "Segmentation returned empty results — point cloud may be invalid or out of range");
      return;
    }

    RCLCPP_INFO(this->get_logger(), "Plane and object segmentation successful");
    RCLCPP_INFO(this->get_logger(), "Support plane cloud size: %zu", support_plane_cloud->size());
    RCLCPP_INFO(this->get_logger(), "Plane coefficients: [%.3f, %.3f, %.3f, %.3f]",
      plane_coefficients->values[0], plane_coefficients->values[1],
      plane_coefficients->values[2], plane_coefficients->values[3]);
    RCLCPP_INFO(this->get_logger(), "Objects cloud size: %zu", objects_cloud->size());

    // For debugging
    savePointCloudToPCD(support_plane_cloud, "5_support_plane_" + debug_pcd_filename);
    savePointCloudToPCD(objects_cloud, "5_objects_cloud_" + debug_pcd_filename);

    /***********************************************************************************
     *                                                                                 *
     * 6. Create CollisionObject for support surface                                   *
     *    - Check if support surface object creation was successful                    *
     *    - If creation fails, log a warning                                           *
     *                                                                                 *
     **********************************************************************************/
    moveit_msgs::msg::CollisionObject support_surface = createSupportSurfaceObject(
      support_plane_cloud,
      plane_coefficients,
      target_frame
    );

    if (support_surface.id.empty()) {
      RCLCPP_WARN(this->get_logger(), "Support surface collision object creation failed or resulted in an invalid object");
    } else {
      const double half_z =
          support_surface.primitives.empty() ? 0.0 : 0.5 * support_surface.primitives[0].dimensions[2];
      const double top_z =
          support_surface.primitive_poses.empty() ? 0.0 :
          support_surface.primitive_poses[0].position.z + half_z;
      if (top_z < support_min_z) {
        RCLCPP_WARN(this->get_logger(),
                    "Rejecting support_surface at top_z=%.4f < support_min_z=%.4f "
                    "(likely mount_table, not the pick table)",
                    top_z, support_min_z);
      } else {
        RCLCPP_INFO(this->get_logger(), "Adding support surface collision object to the planning scene");
        response->scene_world.collision_objects.push_back(support_surface);
        response->support_surface_id = support_surface.id;
      }
    }

    /***********************************************************************************
     *                                                                                 *
     * 7. Estimate normal vectors, curvature values, and RSD values for                *
     *      each point in the point cloud.                                             *
     *                                                                                 *
     **********************************************************************************/
    cloud_with_features = estimateNormalsCurvatureAndRSD(
      objects_cloud,
      k_neighbors,
      max_plane_error,
      max_iterations_normals,
      min_boundary_neighbors,
      rsd_radius
    );

    if (!cloud_with_features || cloud_with_features->empty()) {
      RCLCPP_ERROR(this->get_logger(), "Failed to estimate normals, curvature, and RSD");
      return;
    }

    RCLCPP_INFO(this->get_logger(), "Successfully estimated normals, curvature, and RSD for %zu points",
      cloud_with_features->size());

    /***********************************************************************************
     *                                                                                 *
     * 8. Extract clusters                                                             *
     *    - Extract point cloud clusters using region growing (nearest neighbors).     *
     *                                                                                 *
     **********************************************************************************/
    std::vector<pcl::PointCloud<PointXYZRGBNormalRSD>::Ptr> clusters = extractClusters(
      cloud_with_features,
      min_cluster_size,
      max_cluster_size,
      smoothness_threshold,
      curvature_threshold,
      nearest_neighbors
    );

    if (clusters.empty()) {
      RCLCPP_ERROR(this->get_logger(), "Node '%s' failed to extract any clusters from the point cloud", this->get_name());
      return;
    }

    RCLCPP_INFO(this->get_logger(), "Node '%s' successfully extracted %zu clusters from the point cloud", this->get_name(), clusters.size());

    /***********************************************************************************
     *                                                                                 *
     * 9. Get collision objects                                                        *
     *    - Segment the point cloud clusters into distinct collision objects.          *
     *                                                                                 *
     **********************************************************************************/
    std::vector<moveit_msgs::msg::CollisionObject> segmented_objects = segmentObjects(
      clusters,
      num_iterations,
      target_frame,
      inlier_threshold,
      hough_radius_bins,
      hough_center_bins,
      ransac_distance_threshold,
      ransac_max_iterations,
      circle_min_cluster_size,
      circle_max_clusters,
      circle_height_tolerance,
      circle_curvature_threshold,
      circle_radius_tolerance,
      circle_normal_angle_threshold,
      circle_cluster_tolerance,
      line_min_cluster_size,
      line_max_clusters,
      line_curvature_threshold,
      line_cluster_tolerance,
      line_rho_threshold,
      line_theta_threshold
    );

    RCLCPP_INFO(this->get_logger(), "Segmented %zu objects from the point cloud clusters", segmented_objects.size());

    // Add segmented objects to the planning scene
    for (const auto& object : segmented_objects) {
      response->scene_world.collision_objects.push_back(object);
    }

    /***********************************************************************************
     *                                                                                 *
     * 10. Identify target object                                                      *
     *     - Check if a target object was successfully identified                      *
     *     - If no target found, log a warning                                         *
     *                                                                                 *
     **********************************************************************************/
    std::string target_object_id = identifyTargetObject(
      response->scene_world.collision_objects,
      request->target_shape,
      request->target_dimensions);

    if (!target_object_id.empty()) {
      response->target_object_id = target_object_id;
    }

    /***********************************************************************************
     *                                                                                 *
     * 11. Assemble PlanningSceneWorld                                                 *
     *     - Check if assembly was successful                                          *
     *     - If assembly fails, log an error and return early                          *
     *                                                                                 *
     **********************************************************************************/
    try {
      response->scene_world = assemblePlanningSceneWorld(response->scene_world.collision_objects);

      if (response->scene_world.collision_objects.empty()) {
        RCLCPP_ERROR(this->get_logger(), "PlanningSceneWorld assembly resulted in no collision objects");
        return;
      }
    } catch (const std::exception& e) {
      RCLCPP_ERROR(this->get_logger(), "Failed to assemble PlanningSceneWorld: %s", e.what());
      return;
    } catch (...) {
      RCLCPP_ERROR(this->get_logger(), "Unknown error occurred while assembling PlanningSceneWorld");
      return;
    }

    /***********************************************************************************
     *                                                                                 *
     * 12. Fill the rest of the response:                                              *
     *     - Set full_cloud, rgb_image, and target_object_id                           *
     *     - Set success flag to true if all critical steps were successful            *
     *                                                                                 *
     **********************************************************************************/
    response->full_cloud = *latest_point_cloud;  // Use the transformed cloud
    response->rgb_image = *latest_rgb_image;
    response->target_object_id = target_object_id;

    // Helpful logging
    RCLCPP_INFO(this->get_logger(), " ");
    RCLCPP_INFO(this->get_logger(), "Success: %s", response->success ? "true" : "false");
    RCLCPP_INFO(this->get_logger(), "Target object ID: %s", response->target_object_id.c_str());
    RCLCPP_INFO(this->get_logger(), "Support surface ID: %s", response->support_surface_id.c_str());

    // Point cloud information
    RCLCPP_INFO(this->get_logger(), " ");
    RCLCPP_INFO(this->get_logger(), "Full cloud frame ID: %s", response->full_cloud.header.frame_id.c_str());
    RCLCPP_INFO(this->get_logger(), "Full cloud size: %d x %d",
      response->full_cloud.width, response->full_cloud.height);

    // RGB image information
    RCLCPP_INFO(this->get_logger(), " ");
    RCLCPP_INFO(this->get_logger(), "RGB image frame ID: %s", response->rgb_image.header.frame_id.c_str());
    RCLCPP_INFO(this->get_logger(), "RGB image size: %d x %d",
      response->rgb_image.width, response->rgb_image.height);

    // Collision objects information
    RCLCPP_INFO(this->get_logger(), " ");
    RCLCPP_INFO(this->get_logger(), "Number of collision objects: %zu",
      response->scene_world.collision_objects.size());
    for (const auto& obj : response->scene_world.collision_objects) {
      if (!obj.primitives.empty()) {
        const auto& primitive = obj.primitives[0];
        const auto& pose = obj.primitive_poses[0];
        std::string type_str;
        std::string dimensions_str;

        switch(primitive.type) {
          case shape_msgs::msg::SolidPrimitive::BOX:
            type_str = "BOX";
            dimensions_str = "x=" + std::to_string(primitive.dimensions[0]) + ", " +
                             "y=" + std::to_string(primitive.dimensions[1]) + ", " +
                             "z=" + std::to_string(primitive.dimensions[2]);
            break;
          case shape_msgs::msg::SolidPrimitive::CYLINDER:
            type_str = "CYLINDER";
            dimensions_str = "height=" + std::to_string(primitive.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_HEIGHT]) + ", " +
                             "radius=" + std::to_string(primitive.dimensions[shape_msgs::msg::SolidPrimitive::CYLINDER_RADIUS]);
            break;
          default:
            continue;  // Skip other primitive types
        }

        RCLCPP_INFO(this->get_logger(), " ");
        RCLCPP_INFO(this->get_logger(), "Collision Object: ID=%s, Frame=%s, Type=%s",
          obj.id.c_str(), obj.header.frame_id.c_str(), type_str.c_str());
        RCLCPP_INFO(this->get_logger(), "  Position: x=%.4f, y=%.4f, z=%.4f (meters)",
          pose.position.x, pose.position.y, pose.position.z);
        RCLCPP_INFO(this->get_logger(), "  Orientation: x=%.4f, y=%.4f, z=%.4f, w=%.4f",
          pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w);
        RCLCPP_INFO(this->get_logger(), "  Dimensions: %s", dimensions_str.c_str());
      } else {
        RCLCPP_INFO(this->get_logger(), " ");
        RCLCPP_WARN(this->get_logger(), "Collision Object: ID=%s has no primitives",
          obj.id.c_str());
      }
    }

    // Additional processing information
    RCLCPP_INFO(this->get_logger(), " ");
    RCLCPP_INFO(this->get_logger(), "Original point cloud frame: %s", latest_point_cloud->header.frame_id.c_str());
    RCLCPP_INFO(this->get_logger(), "Target frame used for processing: %s", target_frame.c_str());

    // Check if all critical steps were successful
    if (!response->scene_world.collision_objects.empty() &&
        !response->full_cloud.data.empty() &&
        !response->rgb_image.data.empty() &&
        !response->target_object_id.empty() &&
        !response->support_surface_id.empty()) {
      response->success = true;
      RCLCPP_INFO(this->get_logger(), "===== Service response filled successfully ===== ");
    } else {
      response->success = false;
      RCLCPP_WARN(this->get_logger(), "===== Service response incomplete or invalid. Here is an explanation: =====");
      if (response->scene_world.collision_objects.empty()) {
        RCLCPP_WARN(this->get_logger(), "  No collision objects in the scene");
      }
      if (response->full_cloud.data.empty()) {
        RCLCPP_WARN(this->get_logger(), "  Empty point cloud data");
      }
      if (response->rgb_image.data.empty()) {
        RCLCPP_WARN(this->get_logger(), "  Empty RGB image data");
      }
      if (response->target_object_id.empty()) {
        RCLCPP_WARN(this->get_logger(), "  The target object was not found in the input point cloud");
      }
      if (response->support_surface_id.empty()) {
        RCLCPP_WARN(this->get_logger(), "  The support surface ID is empty");
      }
    }
    RCLCPP_INFO(this->get_logger(), " ");
    RCLCPP_INFO(this->get_logger(), "Service response logging completed!");
  }
};

int main(int argc, char** argv) {
  try {
    rclcpp::init(argc, argv);

    rclcpp::NodeOptions options;
    options.automatically_declare_parameters_from_overrides(true);

    auto node = std::make_shared<GetPlanningSceneServer>(options)
    ;

    rclcpp::executors::MultiThreadedExecutor executor;
    executor.add_node(node);
    executor.spin();

    rclcpp::shutdown();
  } catch (const std::exception& e) {
    RCLCPP_ERROR(rclcpp::get_logger("get_planning_scene_server"), "Caught exception: %s", e.what());
    return 1;
  } catch (...) {
    RCLCPP_ERROR(rclcpp::get_logger("get_planning_scene_server"), "Caught unknown exception");
    return 1;
  }

  return 0;
}