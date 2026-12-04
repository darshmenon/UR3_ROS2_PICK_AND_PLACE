// Arm-to-arm handover as one MoveIt Task Constructor task (dual-arm MoveIt config: left_arm/right_arm groups).
//
// The giver holds the object (attached to its grasp frame). The task plans, in order:
//   1. open the receiver's gripper
//   2. receiver arm moves to a pre-grasp pose next to the object (Connect, OMPL)
//   3. receiver approaches along its tool axis and closes on the object (collisions with the object allowed)
//   4. the object is re-attached from the giver's hand to the receiver's hand
//   5. the giver opens its gripper and backs away along its tool axis
// Service /run_handover (std_srvs/Trigger) plans; with the parameter `execute` true it also executes.
// The object is added to the planning scene from `object_pose` / `object_dimensions` (a box) when `add_object` is true;
// give it the pose of the object where it is held. Not run against the simulator yet.
#include <moveit/planning_scene/planning_scene.h>
#include <moveit/task_constructor/solvers/cartesian_path.h>
#include <moveit/task_constructor/solvers/joint_interpolation.h>
#include <moveit/task_constructor/solvers/pipeline_planner.h>
#include <moveit/task_constructor/stages/compute_ik.h>
#include <moveit/task_constructor/stages/connect.h>
#include <moveit/task_constructor/stages/current_state.h>
#include <moveit/task_constructor/stages/generate_pose.h>
#include <moveit/task_constructor/stages/modify_planning_scene.h>
#include <moveit/task_constructor/stages/move_relative.h>
#include <moveit/task_constructor/stages/move_to.h>
#include <moveit/task_constructor/task.h>
#include <moveit_msgs/msg/collision_object.hpp>
#include <moveit_task_constructor_msgs/action/execute_task_solution.hpp>
#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <shape_msgs/msg/solid_primitive.hpp>
#include <std_srvs/srv/trigger.hpp>
#include <tf2/LinearMath/Quaternion.h>
#include <tf2_geometry_msgs/tf2_geometry_msgs.hpp>

#include <atomic>
#include <memory>
#include <string>
#include <thread>
#include <vector>

namespace mtc = moveit::task_constructor;

namespace {

geometry_msgs::msg::Pose poseFromXYZRPY(const std::vector<double>& v) {
  geometry_msgs::msg::Pose p;
  p.position.x = v[0];
  p.position.y = v[1];
  p.position.z = v[2];
  tf2::Quaternion q;
  q.setRPY(v[3], v[4], v[5]);
  p.orientation = tf2::toMsg(q);
  return p;
}

// A planned segment that does not move (every waypoint the same, all at time 0) is a valid MTC solution but the
// joint trajectory controller rejects it; replace it by an empty trajectory, which execution skips.
void dropZeroMotionSegments(moveit_task_constructor_msgs::msg::Solution& solution, const rclcpp::Logger& log) {
  for (auto& sub : solution.sub_trajectory) {
    auto& pts = sub.trajectory.joint_trajectory.points;
    if (pts.size() < 2) continue;
    bool increasing = true, same = true;
    for (size_t i = 1; i < pts.size(); ++i) {
      if (rclcpp::Duration(pts[i].time_from_start) <= rclcpp::Duration(pts[i - 1].time_from_start)) increasing = false;
      if (pts[i].positions != pts.front().positions) same = false;
    }
    if (!increasing && same) {
      RCLCPP_WARN(log, "dropping a zero-motion segment (%zu identical waypoints)", pts.size());
      pts.clear();
    }
  }
}

}  // namespace

class DualHandoverNode : public rclcpp::Node {
 public:
  DualHandoverNode() : rclcpp::Node("dual_handover_node", rclcpp::NodeOptions().automatically_declare_parameters_from_overrides(true)) {
    auto decl = [this](const std::string& name, auto value) {
      if (!has_parameter(name)) declare_parameter(name, value);
    };
    decl("giver", std::string("left"));
    decl("receiver", std::string("right"));
    decl("left_gripper_frame", std::string("left_gripper_grasp_frame"));
    decl("right_gripper_frame", std::string("right_gripper_grasp_frame"));
    decl("gripper_open_pose", std::string("open"));
    decl("gripper_close_pose", std::string("closed"));
    decl("object_name", std::string("carry_bar"));
    decl("add_object", true);
    decl("object_dimensions", std::vector<double>{ 0.05, 0.32, 0.10 });
    decl("object_pose", std::vector<double>{ 0.20, 0.0, 1.10, 0.0, 0.0, 0.0 });
    // receiver's grasp frame in the object frame: 12 cm along the bar from the centre, tool pointing down
    decl("receiver_grasp_offset", std::vector<double>{ 0.0, -0.12, 0.0, 3.14159265, 0.0, 1.57079633 });
    decl("approach_distance", 0.12);
    decl("retreat_distance", 0.12);
    decl("cartesian_velocity_scaling", 0.1);
    decl("cartesian_step_size", 0.005);
    decl("max_ik_solutions", 8);
    decl("max_solutions", 10);
    decl("execute", false);
    decl("auto_run_on_startup", false);

    service_ = create_service<std_srvs::srv::Trigger>(
        "run_handover", [this](const std::shared_ptr<std_srvs::srv::Trigger::Request>,
                               std::shared_ptr<std_srvs::srv::Trigger::Response> res) {
          if (busy_.exchange(true)) {
            res->success = false;
            res->message = "a handover is already being planned or executed";
            return;
          }
          res->success = true;
          res->message = "handover started; see the node log for the result";
          std::thread([this]() {
            const bool ok = run();
            RCLCPP_INFO(get_logger(), "handover %s", ok ? "finished" : "FAILED");
            busy_ = false;
          }).detach();
        });
    if (get_parameter("auto_run_on_startup").as_bool()) {
      timer_ = create_wall_timer(std::chrono::seconds(2), [this]() {
        timer_->cancel();
        if (!busy_.exchange(true)) {
          std::thread([this]() { run(); busy_ = false; }).detach();
        }
      });
    }
    RCLCPP_INFO(get_logger(), "ready: call /run_handover (std_srvs/Trigger)");
  }

 private:
  mtc::Task buildTask(bool& ok) {
    ok = false;
    const std::string giver = get_parameter("giver").as_string();
    const std::string receiver = get_parameter("receiver").as_string();
    const std::string obj = get_parameter("object_name").as_string();
    const std::string g_arm = giver + "_arm", r_arm = receiver + "_arm";
    const std::string g_grip = giver + "_gripper", r_grip = receiver + "_gripper";
    const std::string g_frame = get_parameter(giver + "_gripper_frame").as_string();
    const std::string r_frame = get_parameter(receiver + "_gripper_frame").as_string();
    const std::string open_pose = get_parameter("gripper_open_pose").as_string();
    const std::string close_pose = get_parameter("gripper_close_pose").as_string();
    const double approach = get_parameter("approach_distance").as_double();
    const double retreat = get_parameter("retreat_distance").as_double();

    mtc::Task task;
    task.stages()->setName("dual handover");
    task.loadRobotModel(shared_from_this());
    const auto model = task.getRobotModel();
    for (const auto& g : { g_arm, r_arm, g_grip, r_grip }) {
      if (!model->hasJointModelGroup(g)) {
        RCLCPP_ERROR(get_logger(), "planning group '%s' does not exist in the robot description", g.c_str());
        return task;
      }
    }
    const auto* g_grip_group = model->getJointModelGroup(g_grip);
    const auto* r_grip_group = model->getJointModelGroup(r_grip);

    auto sampling = std::make_shared<mtc::solvers::PipelinePlanner>(shared_from_this(), "ompl");
    auto interpolation = std::make_shared<mtc::solvers::JointInterpolationPlanner>();
    auto cartesian = std::make_shared<mtc::solvers::CartesianPath>();
    cartesian->setMaxVelocityScalingFactor(get_parameter("cartesian_velocity_scaling").as_double());
    cartesian->setMaxAccelerationScalingFactor(get_parameter("cartesian_velocity_scaling").as_double());
    cartesian->setStepSize(get_parameter("cartesian_step_size").as_double());

    task.setProperty("group", r_arm);
    task.setProperty("eef", r_grip);
    task.setProperty("ik_frame", r_frame);

    mtc::Stage* current_ptr = nullptr;
    {
      auto s = std::make_unique<mtc::stages::CurrentState>("current state");
      current_ptr = s.get();
      task.add(std::move(s));
    }

    if (get_parameter("add_object").as_bool()) {
      moveit_msgs::msg::CollisionObject co;
      co.id = obj;
      co.header.frame_id = "world";
      co.primitives.resize(1);
      co.primitives[0].type = shape_msgs::msg::SolidPrimitive::BOX;
      const auto dims = get_parameter("object_dimensions").as_double_array();
      if (dims.size() != 3) {
        RCLCPP_ERROR(get_logger(), "object_dimensions must have 3 values (x, y, z)");
        return task;
      }
      co.primitives[0].dimensions.resize(3);
      for (size_t i = 0; i < 3; ++i) co.primitives[0].dimensions[i] = dims[i];
      co.primitive_poses.push_back(poseFromXYZRPY(get_parameter("object_pose").as_double_array()));
      auto s = std::make_unique<mtc::stages::ModifyPlanningScene>("add object held by the giver");
      s->addObject(co);
      task.add(std::move(s));
    }
    {
      auto s = std::make_unique<mtc::stages::ModifyPlanningScene>("attach object to the giver");
      s->attachObject(obj, g_frame);
      s->allowCollisions(obj, *g_grip_group, true);
      task.add(std::move(s));
    }
    {
      auto s = std::make_unique<mtc::stages::MoveTo>("open receiver gripper", interpolation);
      s->setGroup(r_grip);
      s->setGoal(open_pose);
      task.add(std::move(s));
    }
    {
      auto s = std::make_unique<mtc::stages::Connect>(
          "move receiver to pre-grasp", mtc::stages::Connect::GroupPlannerVector{ { r_arm, sampling } });
      s->setTimeout(10.0);
      s->properties().configureInitFrom(mtc::Stage::PARENT);
      task.add(std::move(s));
    }

    auto receive = std::make_unique<mtc::SerialContainer>("receive object");
    task.properties().exposeTo(receive->properties(), { "eef", "group", "ik_frame" });
    receive->properties().configureInitFrom(mtc::Stage::PARENT, { "eef", "group", "ik_frame" });
    {
      auto s = std::make_unique<mtc::stages::ModifyPlanningScene>("allow receiver gripper to touch the object");
      s->allowCollisions(obj, *r_grip_group, true);
      receive->insert(std::move(s));
    }
    {
      auto s = std::make_unique<mtc::stages::MoveRelative>("approach object", cartesian);
      s->properties().set("marker_ns", "receive_approach");
      s->properties().set("link", r_frame);
      s->properties().configureInitFrom(mtc::Stage::PARENT, { "group" });
      s->setMinMaxDistance(0.5 * approach, approach);
      geometry_msgs::msg::Vector3Stamped dir;
      dir.header.frame_id = r_frame;
      dir.vector.z = 1.0;
      s->setDirection(dir);
      receive->insert(std::move(s));
    }
    {
      auto gen = std::make_unique<mtc::stages::GeneratePose>("receiver grasp pose");
      gen->properties().configureInitFrom(mtc::Stage::PARENT);
      geometry_msgs::msg::PoseStamped target;
      target.header.frame_id = obj;
      target.pose = poseFromXYZRPY(get_parameter("receiver_grasp_offset").as_double_array());
      gen->setPose(target);
      gen->setMonitoredStage(current_ptr);
      auto ik = std::make_unique<mtc::stages::ComputeIK>("receiver grasp IK", std::move(gen));
      ik->setMaxIKSolutions(static_cast<uint32_t>(get_parameter("max_ik_solutions").as_int()));
      ik->setMinSolutionDistance(1.0);
      ik->setIKFrame(r_frame);
      ik->properties().configureInitFrom(mtc::Stage::PARENT, { "eef", "group" });
      ik->properties().configureInitFrom(mtc::Stage::INTERFACE, { "target_pose" });
      receive->insert(std::move(ik));
    }
    {
      auto s = std::make_unique<mtc::stages::MoveTo>("close receiver gripper", interpolation);
      s->setGroup(r_grip);
      s->setGoal(close_pose);
      receive->insert(std::move(s));
    }
    task.add(std::move(receive));

    {
      auto s = std::make_unique<mtc::stages::ModifyPlanningScene>("detach object from the giver");
      s->detachObject(obj, g_frame);
      task.add(std::move(s));
    }
    {
      auto s = std::make_unique<mtc::stages::ModifyPlanningScene>("attach object to the receiver");
      s->attachObject(obj, r_frame);
      task.add(std::move(s));
    }
    {
      auto s = std::make_unique<mtc::stages::MoveTo>("open giver gripper", interpolation);
      s->setGroup(g_grip);
      s->setGoal(open_pose);
      task.add(std::move(s));
    }
    {
      auto s = std::make_unique<mtc::stages::MoveRelative>("giver retreat", cartesian);
      s->setGroup(g_arm);
      s->setIKFrame(g_frame);
      s->setMinMaxDistance(0.5 * retreat, retreat);
      geometry_msgs::msg::Vector3Stamped dir;
      dir.header.frame_id = g_frame;
      dir.vector.z = -1.0;
      s->setDirection(dir);
      task.add(std::move(s));
    }
    ok = true;
    return task;
  }

  bool execute(mtc::Task& task) {
    using Exec = moveit_task_constructor_msgs::action::ExecuteTaskSolution;
    moveit_task_constructor_msgs::msg::Solution msg;
    task.solutions().front()->toMsg(msg, &task.introspection());
    dropZeroMotionSegments(msg, get_logger());
    auto client_node = rclcpp::Node::make_shared("dual_handover_exec_" + std::to_string(now().nanoseconds()));
    auto client = rclcpp_action::create_client<Exec>(client_node, "execute_task_solution");
    if (!client->wait_for_action_server(std::chrono::seconds(5))) {
      RCLCPP_ERROR(get_logger(), "no 'execute_task_solution' action server");
      return false;
    }
    Exec::Goal goal;
    goal.solution = msg;
    auto handle_future = client->async_send_goal(goal);
    if (rclcpp::spin_until_future_complete(client_node, handle_future, std::chrono::seconds(10)) !=
        rclcpp::FutureReturnCode::SUCCESS) {
      RCLCPP_ERROR(get_logger(), "sending the execution goal failed");
      return false;
    }
    auto handle = handle_future.get();
    if (!handle) {
      RCLCPP_ERROR(get_logger(), "the execution goal was rejected");
      return false;
    }
    auto result_future = client->async_get_result(handle);
    if (rclcpp::spin_until_future_complete(client_node, result_future, std::chrono::seconds(300)) !=
        rclcpp::FutureReturnCode::SUCCESS) {
      RCLCPP_ERROR(get_logger(), "execution timed out; cancelling");
      auto cancel = client->async_cancel_goal(handle);
      rclcpp::spin_until_future_complete(client_node, cancel, std::chrono::seconds(10));
      rclcpp::spin_until_future_complete(client_node, result_future, std::chrono::seconds(60));
      return false;
    }
    const auto code = result_future.get().result->error_code.val;
    if (code != moveit_msgs::msg::MoveItErrorCodes::SUCCESS) {
      RCLCPP_ERROR(get_logger(), "execution failed with MoveIt error code %d", code);
      return false;
    }
    return true;
  }

  bool run() {
    try {
      bool ok = false;
      mtc::Task task = buildTask(ok);
      if (!ok) return false;
      task.init();
      if (!task.plan(static_cast<size_t>(get_parameter("max_solutions").as_int()))) {
        RCLCPP_ERROR(get_logger(), "planning the handover failed (see the stage summary below)");
        task.explainFailure(std::cerr);
        return false;
      }
      RCLCPP_INFO(get_logger(), "planned the handover: %zu solutions, best cost %.2f", task.solutions().size(),
                  task.solutions().front()->cost());
      if (!get_parameter("execute").as_bool()) {
        RCLCPP_INFO(get_logger(), "execute is false: not moving the arms");
        return true;
      }
      return execute(task);
    } catch (const mtc::InitStageException& e) {
      RCLCPP_ERROR(get_logger(), "task initialisation failed: %s", e.what());
    } catch (const std::exception& e) {
      RCLCPP_ERROR(get_logger(), "handover error: %s", e.what());
    }
    return false;
  }

  rclcpp::Service<std_srvs::srv::Trigger>::SharedPtr service_;
  rclcpp::TimerBase::SharedPtr timer_;
  std::atomic<bool> busy_{ false };
};

int main(int argc, char** argv) {
  rclcpp::init(argc, argv);
  auto node = std::make_shared<DualHandoverNode>();
  rclcpp::executors::MultiThreadedExecutor exec;
  exec.add_node(node);
  exec.spin();
  rclcpp::shutdown();
  return 0;
}
