// ros2_control controller for two arms holding one object: object-space control of all 12 joints at the control rate.
// It wraps ur_dual::Controller (the C++ port of controller.py). Interfaces: position command and state on the 12 arm joints.
//   ~/object_target (geometry_msgs/PoseStamped)  where the held object should go (needs ~/grasp first)
//   ~/grasp, ~/release (std_srvs/Trigger)        freeze the hands' relative pose / stop and hold the current joints
// The URDF comes from /robot_description (latched). Do not run it together with the joint trajectory controllers of the
// same joints. Not tested in Gazebo.
#include <ur_dual_coordination/dual_controller.hpp>

#include <controller_interface/controller_interface.hpp>
#include <geometry_msgs/msg/pose_stamped.hpp>
#include <pluginlib/class_list_macros.hpp>
#include <rclcpp/rclcpp.hpp>
#include <std_msgs/msg/string.hpp>
#include <std_srvs/srv/trigger.hpp>

#include <algorithm>
#include <memory>
#include <optional>
#include <mutex>
#include <string>
#include <vector>

namespace ur_dual {

namespace {
double minJerk(double s) {
  s = std::min(std::max(s, 0.0), 1.0);
  return 10 * s * s * s - 15 * s * s * s * s + 6 * s * s * s * s * s;
}
}  // namespace

class DualArmObjectController : public controller_interface::ControllerInterface {
 public:
  using CallbackReturn = rclcpp_lifecycle::node_interfaces::LifecycleNodeInterface::CallbackReturn;

  CallbackReturn on_init() override {
    try {
      auto n = get_node();
      n->declare_parameter<std::vector<std::string>>("joints", std::vector<std::string>{});
      n->declare_parameter<double>("max_object_speed", 0.05);
      n->declare_parameter<double>("min_move_time", 1.5);
      n->declare_parameter<double>("max_joint_speed", 1.0);
      n->declare_parameter<double>("resync_threshold", 0.35);
      n->declare_parameter<double>("safe_distance", 0.12);
    } catch (const std::exception& e) {
      fprintf(stderr, "dual_arm_object_controller: %s\n", e.what());
      return CallbackReturn::ERROR;
    }
    return CallbackReturn::SUCCESS;
  }

  controller_interface::InterfaceConfiguration command_interface_configuration() const override {
    return {controller_interface::interface_configuration_type::INDIVIDUAL, interfaceNames()};
  }
  controller_interface::InterfaceConfiguration state_interface_configuration() const override {
    return {controller_interface::interface_configuration_type::INDIVIDUAL, interfaceNames()};
  }

  CallbackReturn on_configure(const rclcpp_lifecycle::State&) override {
    auto n = get_node();
    joints_ = n->get_parameter("joints").as_string_array();
    if (joints_.size() != 12) {
      RCLCPP_ERROR(n->get_logger(), "'joints' must list the 12 arm joints (left arm first), got %zu", joints_.size());
      return CallbackReturn::ERROR;
    }
    speed_ = n->get_parameter("max_object_speed").as_double();
    min_time_ = n->get_parameter("min_move_time").as_double();
    resync_ = n->get_parameter("resync_threshold").as_double();
    cfg_.max_joint_speed = n->get_parameter("max_joint_speed").as_double();
    cfg_.safe_distance = n->get_parameter("safe_distance").as_double();

    rclcpp::QoS latched(1);
    latched.transient_local().reliable();
    description_sub_ = n->create_subscription<std_msgs::msg::String>(
        "/robot_description", latched, [this](const std_msgs::msg::String::SharedPtr m) { onDescription(m->data); });
    target_sub_ = n->create_subscription<geometry_msgs::msg::PoseStamped>(
        "~/object_target", 10, [this](const geometry_msgs::msg::PoseStamped::SharedPtr m) { onTarget(*m); });
    grasp_srv_ = n->create_service<std_srvs::srv::Trigger>(
        "~/grasp", [this](const std::shared_ptr<std_srvs::srv::Trigger::Request>,
                          std::shared_ptr<std_srvs::srv::Trigger::Response> r) {
          std::lock_guard<std::mutex> lk(mtx_);
          if (!dual_) { r->success = false; r->message = "no /robot_description yet"; return; }
          grasp_requested_ = true;
          r->success = true;
          r->message = "grasp requested: the hands' relative pose freezes at the next update";
        });
    release_srv_ = n->create_service<std_srvs::srv::Trigger>(
        "~/release", [this](const std::shared_ptr<std_srvs::srv::Trigger::Request>,
                            std::shared_ptr<std_srvs::srv::Trigger::Response> r) {
          std::lock_guard<std::mutex> lk(mtx_);
          holding_ = false;
          grasp_requested_ = false;
          r->success = true;
          r->message = "released";
        });
    return CallbackReturn::SUCCESS;
  }

  CallbackReturn on_activate(const rclcpp_lifecycle::State&) override {
    std::lock_guard<std::mutex> lk(mtx_);
    holding_ = grasp_requested_ = has_goal_ = false;
    have_cmd_ = false;
    return CallbackReturn::SUCCESS;
  }

  CallbackReturn on_deactivate(const rclcpp_lifecycle::State&) override {
    std::lock_guard<std::mutex> lk(mtx_);
    holding_ = grasp_requested_ = false;
    return CallbackReturn::SUCCESS;
  }

  controller_interface::return_type update(const rclcpp::Time& time, const rclcpp::Duration& period) override {
    const size_t n = joints_.size();
    std::vector<double> measured(n);
    for (size_t i = 0; i < n; ++i) measured[i] = state_interfaces_[i].get_value();

    std::unique_lock<std::mutex> lk(mtx_, std::try_to_lock);
    if (!lk.owns_lock() || !dual_) {            // a callback holds the lock: keep the last command
      if (!have_cmd_) { for (size_t i = 0; i < n; ++i) command_interfaces_[i].set_value(measured[i]); }
      return controller_interface::return_type::OK;
    }
    VectorXd q_meas = VectorXd::Zero(dual_->nv);
    for (size_t i = 0; i < n; ++i) q_meas[dual_->col.at(joints_[i])] = measured[i];
    if (!have_cmd_) { q_cmd_ = q_meas; have_cmd_ = true; }

    if (grasp_requested_) {
      controller_ = std::make_unique<Controller>(*dual_, cfg_);
      controller_->setGrasp(q_meas);
      q_cmd_ = q_meas;
      start_ = goal_ = controller_->objectPose(q_meas);
      t0_ = time.seconds();
      dur_ = 1.0;
      has_goal_ = false;
      holding_ = true;
      grasp_requested_ = false;
    }
    if (holding_ && controller_) {
      if ((q_meas - q_cmd_).cwiseAbs().maxCoeff() > resync_) q_cmd_ = q_meas;   // the arm lags: restart from where it is
      if (pending_goal_) {
        start_ = controller_->objectPose(q_cmd_);
        goal_ = *pending_goal_;
        pending_goal_.reset();
        const double dist = (goal_.translation() - start_.translation()).norm();
        const double ang = pinocchio::log3(start_.rotation().transpose() * goal_.rotation()).norm();
        dur_ = std::max({min_time_, dist / speed_, ang / 0.4});
        t0_ = time.seconds();
        has_goal_ = true;
      }
      const double s = has_goal_ ? minJerk((time.seconds() - t0_) / dur_) : 1.0;
      const Eigen::Vector3d p = start_.translation() + s * (goal_.translation() - start_.translation());
      const Eigen::Matrix3d R =
          start_.rotation() * pinocchio::exp3(s * pinocchio::log3(start_.rotation().transpose() * goal_.rotation()));
      State st = controller_->step(q_cmd_, SE3(R, p), period.seconds());
      q_cmd_ = st.q;
    } else {
      q_cmd_ = q_meas;                           // not holding: hold the measured joints
    }
    for (size_t i = 0; i < n; ++i) command_interfaces_[i].set_value(q_cmd_[dual_->col.at(joints_[i])]);
    return controller_interface::return_type::OK;
  }

 private:
  std::vector<std::string> interfaceNames() const {
    std::vector<std::string> names;
    for (const auto& j : joints_) names.push_back(j + "/position");
    return names;
  }

  void onDescription(const std::string& urdf) {
    std::lock_guard<std::mutex> lk(mtx_);
    if (dual_) return;
    try {
      dual_ = std::make_unique<DualArm>(urdf);
      RCLCPP_INFO(get_node()->get_logger(), "dual-arm model loaded (%d joints)", dual_->nv);
    } catch (const std::exception& e) {
      RCLCPP_ERROR(get_node()->get_logger(), "could not build the dual-arm model: %s", e.what());
    }
  }

  void onTarget(const geometry_msgs::msg::PoseStamped& m) {
    std::lock_guard<std::mutex> lk(mtx_);
    if (!holding_ && !grasp_requested_) {
      RCLCPP_WARN(get_node()->get_logger(), "ignoring ~/object_target: call ~/grasp first");
      return;
    }
    const auto& p = m.pose;
    Eigen::Quaterniond q(p.orientation.w, p.orientation.x, p.orientation.y, p.orientation.z);
    q.normalize();
    pending_goal_ = SE3(q.toRotationMatrix(), Eigen::Vector3d(p.position.x, p.position.y, p.position.z));
  }

  std::vector<std::string> joints_;
  Config cfg_;
  double speed_ = 0.05, min_time_ = 1.5, resync_ = 0.35;

  std::mutex mtx_;                              // guards everything below
  std::unique_ptr<DualArm> dual_;
  std::unique_ptr<Controller> controller_;
  VectorXd q_cmd_;
  bool have_cmd_ = false, holding_ = false, grasp_requested_ = false, has_goal_ = false;
  SE3 start_ = SE3::Identity(), goal_ = SE3::Identity();
  std::optional<SE3> pending_goal_;
  double t0_ = 0.0, dur_ = 1.0;

  rclcpp::Subscription<std_msgs::msg::String>::SharedPtr description_sub_;
  rclcpp::Subscription<geometry_msgs::msg::PoseStamped>::SharedPtr target_sub_;
  rclcpp::Service<std_srvs::srv::Trigger>::SharedPtr grasp_srv_, release_srv_;
};

}  // namespace ur_dual

PLUGINLIB_EXPORT_CLASS(ur_dual::DualArmObjectController, controller_interface::ControllerInterface)
