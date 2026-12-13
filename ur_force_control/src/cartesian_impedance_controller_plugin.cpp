/**
 * ros2_control Cartesian impedance plugin.
 *
 * Runs in the controller_manager update() loop (effort command interfaces), so there is no
 * ForwardCommandController topic hop. Law matches the legacy node:
 *   tau = J^T [K (x_des - x) - D v] + g(q) - d_joint * qd
 *
 * Topics / services (controller node namespace):
 *   sub  ~/target_pose   PoseStamped
 *   sub  ~/stiffness     Float64MultiArray [kx ky kz krx kry krz]
 *   sub  ~/wrench        WrenchStamped     (only if enable_admittance)
 *   pub  ~/tip_pose      PoseStamped
 *   srv  ~/hold_current_pose  Trigger
 *
 * Optional in-loop translational admittance (enable_admittance:=true) collapses the old
 * Python admittance -> ROS target_pose cascade into the same RT tick.
 */
#include <ur_force_control/admittance.hpp>

#include <controller_interface/controller_interface.hpp>
#include <geometry_msgs/msg/pose_stamped.hpp>
#include <geometry_msgs/msg/wrench_stamped.hpp>
#include <pluginlib/class_list_macros.hpp>
#include <rcl_interfaces/msg/set_parameters_result.hpp>
#include <rclcpp/rclcpp.hpp>
#include <std_msgs/msg/float64_multi_array.hpp>
#include <std_msgs/msg/string.hpp>
#include <std_srvs/srv/trigger.hpp>

#include <pinocchio/algorithm/frames.hpp>
#include <pinocchio/algorithm/jacobian.hpp>
#include <pinocchio/algorithm/joint-configuration.hpp>
#include <pinocchio/algorithm/rnea.hpp>
#include <pinocchio/multibody/data.hpp>
#include <pinocchio/multibody/model.hpp>
#include <pinocchio/parsers/urdf.hpp>

#include <Eigen/Dense>

#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

namespace ur_force_control
{

class CartesianImpedanceController : public controller_interface::ControllerInterface
{
public:
  using CallbackReturn = rclcpp_lifecycle::node_interfaces::LifecycleNodeInterface::CallbackReturn;

  CallbackReturn on_init() override
  {
    try {
      // CM may already declare YAML params before on_init — use auto_declare.
      auto_declare<std::vector<std::string>>(
        "joints",
        {"shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint",
          "wrist_1_joint", "wrist_2_joint", "wrist_3_joint"});
      auto_declare<std::string>("tip_frame", "peg_tip");
      auto_declare<std::vector<double>>(
        "stiffness", {800.0, 800.0, 800.0, 30.0, 30.0, 30.0});
      auto_declare<std::vector<double>>(
        "effort_limits", {56.0, 56.0, 28.0, 12.0, 12.0, 12.0});
      auto_declare<double>("m_eff_lin", 0.3);
      auto_declare<double>("m_eff_rot", 0.0005);
      auto_declare<double>("joint_damping", 0.1);
      auto_declare<double>("gravity_scale", 1.0);
      auto_declare<double>("velocity_lpf_alpha", 0.2);
      auto_declare<double>("velocity_clamp", 3.0);
      auto_declare<double>("target_timeout_s", 0.5);
      auto_declare<bool>("enable_admittance", false);
      auto_declare<std::vector<double>>("admittance_mass", {2.0, 2.0, 2.0});
      auto_declare<std::vector<double>>("admittance_damping", {150.0, 150.0, 150.0});
      auto_declare<std::vector<double>>("admittance_stiffness", {0.0, 0.0, 0.0});
      auto_declare<double>("admittance_max_speed", 0.02);
      auto_declare<std::vector<double>>("admittance_selection", {1.0, 1.0, 1.0});
      auto_declare<std::vector<double>>("force_setpoint", {0.0, 0.0, 0.0});
      auto_declare<double>("force_limit_n", 30.0);
      auto_declare<double>("wrench_sign", -1.0);
      auto_declare<double>("wrench_timeout_s", 0.5);
      // Interface config may be queried before on_configure; keep joints ready.
      joints_ = get_node()->get_parameter("joints").as_string_array();
    } catch (const std::exception & e) {
      fprintf(stderr, "cartesian_impedance_controller: %s\n", e.what());
      return CallbackReturn::ERROR;
    }
    return CallbackReturn::SUCCESS;
  }

  controller_interface::InterfaceConfiguration command_interface_configuration() const override
  {
    std::vector<std::string> names;
    names.reserve(joints_.size());
    for (const auto & j : joints_) {
      names.push_back(j + "/effort");
    }
    return {controller_interface::interface_configuration_type::INDIVIDUAL, names};
  }

  controller_interface::InterfaceConfiguration state_interface_configuration() const override
  {
    std::vector<std::string> names;
    names.reserve(joints_.size() * 2);
    for (const auto & j : joints_) {
      names.push_back(j + "/position");
      names.push_back(j + "/velocity");
    }
    return {controller_interface::interface_configuration_type::INDIVIDUAL, names};
  }

  CallbackReturn on_configure(const rclcpp_lifecycle::State &) override
  {
    auto n = get_node();
    joints_ = n->get_parameter("joints").as_string_array();
    tip_frame_ = n->get_parameter("tip_frame").as_string();
    stiffness_ = n->get_parameter("stiffness").as_double_array();
    effort_limits_ = n->get_parameter("effort_limits").as_double_array();
    m_eff_lin_ = n->get_parameter("m_eff_lin").as_double();
    m_eff_rot_ = n->get_parameter("m_eff_rot").as_double();
    joint_damping_ = n->get_parameter("joint_damping").as_double();
    gravity_scale_ = n->get_parameter("gravity_scale").as_double();
    velocity_lpf_alpha_ = n->get_parameter("velocity_lpf_alpha").as_double();
    velocity_clamp_ = n->get_parameter("velocity_clamp").as_double();
    target_timeout_s_ = n->get_parameter("target_timeout_s").as_double();
    if (!(velocity_lpf_alpha_ > 0.0 && velocity_lpf_alpha_ <= 1.0) || !(velocity_clamp_ > 0.0)) {
      RCLCPP_ERROR(n->get_logger(), "velocity_lpf_alpha must be in (0,1], velocity_clamp > 0");
      return CallbackReturn::ERROR;
    }
    qd_filt_.setZero(6);
    qd_filt_ready_ = false;
    enable_admittance_ = n->get_parameter("enable_admittance").as_bool();
    force_limit_n_ = n->get_parameter("force_limit_n").as_double();
    wrench_sign_ = n->get_parameter("wrench_sign").as_double();
    wrench_timeout_s_ = n->get_parameter("wrench_timeout_s").as_double();

    if (joints_.size() != 6 || stiffness_.size() != 6 || effort_limits_.size() != 6) {
      RCLCPP_ERROR(n->get_logger(), "joints, stiffness, effort_limits must each have 6 entries");
      return CallbackReturn::ERROR;
    }

    {
      const auto mass = n->get_parameter("admittance_mass").as_double_array();
      const auto damp = n->get_parameter("admittance_damping").as_double_array();
      const auto stiff = n->get_parameter("admittance_stiffness").as_double_array();
      const auto fsp = n->get_parameter("force_setpoint").as_double_array();
      if (mass.size() != 3 || damp.size() != 3 || stiff.size() != 3 || fsp.size() != 3) {
        RCLCPP_ERROR(n->get_logger(), "admittance mass/damping/stiffness/force_setpoint need 3 values");
        return CallbackReturn::ERROR;
      }
      for (int i = 0; i < 3; ++i) {
        adm_.mass[i] = mass[i];
        adm_.damping[i] = damp[i];
        adm_.stiffness[i] = stiff[i];
        force_setpoint_[i] = fsp[i];
      }
      adm_.max_speed = n->get_parameter("admittance_max_speed").as_double();
      const auto sel = n->get_parameter("admittance_selection").as_double_array();
      if (sel.size() != 3) {
        RCLCPP_ERROR(n->get_logger(), "admittance_selection needs 3 values");
        return CallbackReturn::ERROR;
      }
      for (int i = 0; i < 3; ++i) adm_.selection[i] = sel[i];
    }

    rclcpp::QoS latched(1);
    latched.transient_local().reliable();
    description_sub_ = n->create_subscription<std_msgs::msg::String>(
      "/robot_description", latched,
      [this](const std_msgs::msg::String::SharedPtr m) { onDescription(m->data); });

    target_sub_ = n->create_subscription<geometry_msgs::msg::PoseStamped>(
      "~/target_pose", 10,
      [this](const geometry_msgs::msg::PoseStamped::SharedPtr m) {
        std::lock_guard<std::mutex> lk(mtx_);
        x_des_ = Eigen::Vector3d(m->pose.position.x, m->pose.position.y, m->pose.position.z);
        R_des_ = Eigen::Quaterniond(
          m->pose.orientation.w, m->pose.orientation.x, m->pose.orientation.y,
          m->pose.orientation.z)
                   .normalized()
                   .toRotationMatrix();
        target_set_ = true;
        target_streamed_ = true;
        last_target_sec_ = get_node()->now().seconds();
        if (enable_adm_flag_.load()) {
          if (!adm_started_) {
            adm_.reset({x_des_(0), x_des_(1), x_des_(2)});
            adm_started_ = true;
          } else {
            // Move the equilibrium with the target, keeping the compliance offset.
            for (int i = 0; i < 3; ++i) {
              adm_.pos[i] += x_des_(i) - x_ref_(i);
            }
          }
          x_ref_ = x_des_;
        }
      });

    stiff_sub_ = n->create_subscription<std_msgs::msg::Float64MultiArray>(
      "~/stiffness", 10,
      [this](const std_msgs::msg::Float64MultiArray::SharedPtr m) {
        if (m->data.size() != 6) {
          return;
        }
        for (double v : m->data) {
          if (!std::isfinite(v) || v < 0.0) {
            return;
          }
        }
        std::lock_guard<std::mutex> lk(mtx_);
        stiffness_ = m->data;
      });

    // Always subscribe; enable_admittance can be flipped after configure.
    wrench_sub_ = n->create_subscription<geometry_msgs::msg::WrenchStamped>(
      "~/wrench", rclcpp::SensorDataQoS(),
      [this](const geometry_msgs::msg::WrenchStamped::SharedPtr m) {
        std::lock_guard<std::mutex> lk(mtx_);
        force_ = wrench_sign_ * Eigen::Vector3d(
          m->wrench.force.x, m->wrench.force.y, m->wrench.force.z);
        last_wrench_sec_ = get_node()->now().seconds();
      });

    hold_srv_ = n->create_service<std_srvs::srv::Trigger>(
      "~/hold_current_pose",
      [this](
        const std::shared_ptr<std_srvs::srv::Trigger::Request>,
        std::shared_ptr<std_srvs::srv::Trigger::Response> res) {
        std::lock_guard<std::mutex> lk(mtx_);
        if (!have_tip_) {
          res->success = false;
          res->message = "no tip pose yet";
          return;
        }
        x_des_ = x_;
        R_des_ = R_;
        target_set_ = true;
        target_streamed_ = false;
        if (enable_adm_flag_.load()) {
          adm_.reset({x_(0), x_(1), x_(2)});
          x_ref_ = x_;
          adm_started_ = true;
        }
        res->success = true;
        res->message = "target = current tip pose";
      });

    tip_pub_ = n->create_publisher<geometry_msgs::msg::PoseStamped>("~/tip_pose", 10);

    enable_adm_flag_.store(enable_admittance_);
    param_cb_ = n->add_on_set_parameters_callback(
      [this](const std::vector<rclcpp::Parameter> & params) {
        rcl_interfaces::msg::SetParametersResult result;
        result.successful = true;
        for (const auto & p : params) {
          if (p.get_name() == "enable_admittance" && p.get_type() == rclcpp::ParameterType::PARAMETER_BOOL) {
            enable_adm_flag_.store(p.as_bool());
          }
        }
        return result;
      });

    RCLCPP_INFO(
      n->get_logger(),
      "configured (tip=%s, admittance=%s). Activate instead of arm_controller / "
      "forward_command_controller_effort.",
      tip_frame_.c_str(), enable_admittance_ ? "on" : "off");
    return CallbackReturn::SUCCESS;
  }

  CallbackReturn on_activate(const rclcpp_lifecycle::State &) override
  {
    std::lock_guard<std::mutex> lk(mtx_);
    target_set_ = false;
    target_streamed_ = false;
    have_tip_ = false;
    adm_started_ = false;
    qd_filt_ready_ = false;
    last_target_sec_ = 0.0;
    last_wrench_sec_ = 0.0;
    force_.setZero();
    return CallbackReturn::SUCCESS;
  }

  CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) override
  {
    for (size_t i = 0; i < command_interfaces_.size(); ++i) {
      command_interfaces_[i].set_value(0.0);
    }
    return CallbackReturn::SUCCESS;
  }

  controller_interface::return_type update(
    const rclcpp::Time & time, const rclcpp::Duration & period) override
  {
    if (!model_ready_.load() || command_interfaces_.size() != 6 || state_interfaces_.size() != 12) {
      return controller_interface::return_type::OK;
    }

    Eigen::VectorXd q = pinocchio::neutral(model_);
    Eigen::VectorXd v = Eigen::VectorXd::Zero(model_.nv);
    Eigen::Matrix<double, 6, 1> k;
    Eigen::Vector3d x_des;
    Eigen::Matrix3d R_des;
    bool target_set = false;
    Eigen::Vector3d force = Eigen::Vector3d::Zero();
    double last_wrench = 0.0;
    bool adm_ok = false;

    {
      std::unique_lock<std::mutex> lk(mtx_, std::try_to_lock);
      if (!lk.owns_lock()) {
        // Keep last effort commands if a callback holds the lock.
        return controller_interface::return_type::OK;
      }
      for (size_t i = 0; i < 6; ++i) {
        k(static_cast<int>(i)) = stiffness_[i];
      }
      x_des = x_des_;
      R_des = R_des_;
      target_set = target_set_;
      force = force_;
      last_wrench = last_wrench_sec_;
      enable_admittance_ = enable_adm_flag_.load();
      adm_ok = enable_admittance_ && adm_started_;
    }

    Eigen::Matrix<double, 6, 1> qdot_raw;
    for (size_t i = 0; i < 6; ++i) {
      const double qi = state_interfaces_[2 * i].get_value();
      double vi = state_interfaces_[2 * i + 1].get_value();
      if (!std::isfinite(vi)) {
        vi = 0.0;
      }
      qdot_raw(static_cast<Eigen::Index>(i)) = vi;
      const auto jid = model_.getJointId(joints_[i]);
      q(model_.joints[jid].idx_q()) = qi;
    }
    if (!qd_filt_ready_) {
      qd_filt_ = qdot_raw;
      qd_filt_ready_ = true;
    } else {
      qd_filt_ = velocity_lpf_alpha_ * qdot_raw + (1.0 - velocity_lpf_alpha_) * qd_filt_;
    }
    for (size_t i = 0; i < 6; ++i) {
      const double vi = std::clamp(qd_filt_(static_cast<Eigen::Index>(i)), -velocity_clamp_, velocity_clamp_);
      const auto jid = model_.getJointId(joints_[i]);
      v(model_.joints[jid].idx_v()) = vi;
    }

    pinocchio::forwardKinematics(model_, data_, q, v);
    pinocchio::computeJointJacobians(model_, data_, q);
    pinocchio::updateFramePlacements(model_, data_);
    Eigen::Matrix<double, 6, Eigen::Dynamic> J(6, model_.nv);
    J.setZero();
    pinocchio::getFrameJacobian(model_, data_, tip_id_, pinocchio::LOCAL_WORLD_ALIGNED, J);
    const auto & T = data_.oMf[tip_id_];
    const Eigen::Vector3d x = T.translation();
    const Eigen::Matrix3d R = T.rotation();
    const Eigen::Matrix<double, 6, 1> vel = J * v;

    const double now_sec = time.seconds();
    {
      std::unique_lock<std::mutex> lk(mtx_, std::try_to_lock);
      if (lk.owns_lock()) {
        x_ = x;
        R_ = R;
        have_tip_ = true;
        if (!target_set_) {
          x_des_ = x;
          R_des_ = R;
          target_set_ = true;
          // First tick: hold only (gravity + soft impedance at current tip).
          target_set = true;
          x_des = x;
          R_des = R;
        }
        // A stopped target stream latches the current tip once, so the spring still holds.
        if (target_streamed_ && target_timeout_s_ > 0.0 &&
          (now_sec - last_target_sec_) > target_timeout_s_)
        {
          target_streamed_ = false;
          if (!enable_admittance_) {
            x_des_ = x;
            R_des_ = R;
            x_des = x;
            R_des = R;
          }
        }
        if (!enable_admittance_) {
          adm_started_ = false;
        }
        if (enable_admittance_ && !adm_started_) {
          adm_.reset({x(0), x(1), x(2)});
          x_ref_ = x;
          adm_started_ = true;
        }
        adm_ok = enable_admittance_ && adm_started_;
      }
    }

    // In-loop admittance: wrench moves the translational target; orientation stays R_des.
    if (adm_ok) {
      const double dt = period.seconds();
      Eigen::Vector3d f_cmd = force;
      bool hold = false;
      if (last_wrench <= 0.0 || (now_sec - last_wrench) > wrench_timeout_s_) {
        hold = true;
      } else if (f_cmd.norm() > force_limit_n_) {
        hold = true;
      }
      std::unique_lock<std::mutex> lk(mtx_, std::try_to_lock);
      if (lk.owns_lock()) {
        if (hold) {
          adm_.vel = {0.0, 0.0, 0.0};
          f_cmd.setZero();
        }
        try {
          // Holding means zero net force: subtracting the setpoint here would keep pushing at it.
          const Vec3 f = hold ? Vec3{{0.0, 0.0, 0.0}}
                              : Vec3{{f_cmd(0) - force_setpoint_[0], f_cmd(1) - force_setpoint_[1],
                                      f_cmd(2) - force_setpoint_[2]}};
          const Vec3 xref{{x_ref_(0), x_ref_(1), x_ref_(2)}};
          const Vec3 p = adm_.step(f, xref, std::max(0.0, dt));
          x_des = Eigen::Vector3d(p[0], p[1], p[2]);
          x_des_ = x_des;
        } catch (const std::exception &) {
          // Unstable dt/gains: keep previous x_des.
        }
      }
    }

    const Eigen::Matrix3d Re = R_des * R.transpose();
    const Eigen::Vector3d e_rot = 0.5 * Eigen::Vector3d(
      Re(2, 1) - Re(1, 2), Re(0, 2) - Re(2, 0), Re(1, 0) - Re(0, 1));

    Eigen::Matrix<double, 6, 1> wrench;
    wrench.setZero();
    if (target_set) {
      for (int i = 0; i < 3; ++i) {
        const double d = 2.0 * std::sqrt(std::max(0.0, k(i) * m_eff_lin_));
        wrench(i) = k(i) * (x_des(i) - x(i)) - d * vel(i);
      }
      for (int i = 0; i < 3; ++i) {
        const double d = 2.0 * std::sqrt(std::max(0.0, k(3 + i) * m_eff_rot_));
        wrench(3 + i) = k(3 + i) * e_rot(i) - d * vel(3 + i);
      }
    }

    const Eigen::VectorXd g = pinocchio::computeGeneralizedGravity(model_, data_, q);
    Eigen::VectorXd tau = J.transpose() * wrench + gravity_scale_ * g - joint_damping_ * v;

    for (size_t i = 0; i < 6; ++i) {
      const auto jid = model_.getJointId(joints_[i]);
      const double raw = tau(model_.joints[jid].idx_v());
      command_interfaces_[i].set_value(std::clamp(raw, -effort_limits_[i], effort_limits_[i]));
    }

    geometry_msgs::msg::PoseStamped tip;
    tip.header.stamp = time;
    tip.header.frame_id = "base_link";
    tip.pose.position.x = x.x();
    tip.pose.position.y = x.y();
    tip.pose.position.z = x.z();
    const Eigen::Quaterniond qt(R);
    tip.pose.orientation.w = qt.w();
    tip.pose.orientation.x = qt.x();
    tip.pose.orientation.y = qt.y();
    tip.pose.orientation.z = qt.z();
    tip_pub_->publish(tip);

    return controller_interface::return_type::OK;
  }

private:
  void onDescription(const std::string & urdf)
  {
    std::lock_guard<std::mutex> lk(mtx_);
    if (model_ready_.load()) {
      return;
    }
    try {
      pinocchio::urdf::buildModelFromXML(urdf, model_);
      data_ = pinocchio::Data(model_);
      tip_id_ = model_.getFrameId(tip_frame_);
      if (tip_id_ >= static_cast<pinocchio::FrameIndex>(model_.nframes)) {
        RCLCPP_ERROR(get_node()->get_logger(), "frame '%s' not in URDF", tip_frame_.c_str());
        return;
      }
      for (const auto & jn : joints_) {
        if (model_.getJointId(jn) >= static_cast<pinocchio::JointIndex>(model_.njoints)) {
          RCLCPP_ERROR(get_node()->get_logger(), "joint '%s' not in URDF", jn.c_str());
          return;
        }
      }
      model_ready_.store(true);
      RCLCPP_INFO(
        get_node()->get_logger(), "model ready nq=%d nv=%d tip=%s", model_.nq, model_.nv,
        tip_frame_.c_str());
    } catch (const std::exception & e) {
      RCLCPP_ERROR(get_node()->get_logger(), "URDF parse failed: %s", e.what());
    }
  }

  std::vector<std::string> joints_;
  std::string tip_frame_;
  std::vector<double> stiffness_, effort_limits_;
  double m_eff_lin_{0.3}, m_eff_rot_{0.0005}, joint_damping_{0.1}, gravity_scale_{1.0};
  double velocity_lpf_alpha_{0.2}, velocity_clamp_{3.0};
  Eigen::Matrix<double, 6, 1> qd_filt_{Eigen::Matrix<double, 6, 1>::Zero()};
  bool qd_filt_ready_{false};
  double target_timeout_s_{0.5};
  bool enable_admittance_{false};
  std::atomic<bool> enable_adm_flag_{false};
  double force_limit_n_{30.0}, wrench_sign_{-1.0}, wrench_timeout_s_{0.5};
  std::array<double, 3> force_setpoint_{0, 0, 0};
  Admittance adm_;

  pinocchio::Model model_;
  pinocchio::Data data_;
  pinocchio::FrameIndex tip_id_{0};
  // Set once, after model_/data_ are built; update() reads them only after seeing it.
  std::atomic<bool> model_ready_{false};

  std::mutex mtx_;
  Eigen::Vector3d x_des_{Eigen::Vector3d::Zero()}, x_{Eigen::Vector3d::Zero()};
  Eigen::Vector3d x_ref_{Eigen::Vector3d::Zero()};
  Eigen::Matrix3d R_des_{Eigen::Matrix3d::Identity()}, R_{Eigen::Matrix3d::Identity()};
  Eigen::Vector3d force_{Eigen::Vector3d::Zero()};
  bool target_set_{false}, target_streamed_{false}, have_tip_{false}, adm_started_{false};
  double last_target_sec_{0.0}, last_wrench_sec_{0.0};

  rclcpp::Subscription<std_msgs::msg::String>::SharedPtr description_sub_;
  rclcpp::Subscription<geometry_msgs::msg::PoseStamped>::SharedPtr target_sub_;
  rclcpp::Subscription<std_msgs::msg::Float64MultiArray>::SharedPtr stiff_sub_;
  rclcpp::Subscription<geometry_msgs::msg::WrenchStamped>::SharedPtr wrench_sub_;
  rclcpp::Publisher<geometry_msgs::msg::PoseStamped>::SharedPtr tip_pub_;
  rclcpp::Service<std_srvs::srv::Trigger>::SharedPtr hold_srv_;
  rclcpp::node_interfaces::OnSetParametersCallbackHandle::SharedPtr param_cb_;
};

}  // namespace ur_force_control

PLUGINLIB_EXPORT_CLASS(
  ur_force_control::CartesianImpedanceController, controller_interface::ControllerInterface)
