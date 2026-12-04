// Whole-body controller for two UR3 arms holding one object (C++ port of ur_dual_coordination/controller.py and
// kinematics.py). Header only; needs Pinocchio and Eigen. The Python version is the reference: test_dual_cpp_equivalence.py
// feeds both the same scenario and compares every step.
#pragma once

#include <pinocchio/algorithm/frames.hpp>
#include <pinocchio/algorithm/jacobian.hpp>
#include <pinocchio/algorithm/joint-configuration.hpp>
#include <pinocchio/algorithm/kinematics.hpp>
#include <pinocchio/algorithm/model.hpp>
#include <pinocchio/parsers/urdf.hpp>
#include <pinocchio/spatial.hpp>

#include <Eigen/Dense>

#include <algorithm>
#include <cmath>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

namespace ur_dual {

using Eigen::MatrixXd;
using Eigen::VectorXd;
using pinocchio::SE3;

inline const std::vector<std::string>& armJoints() {
  static const std::vector<std::string> j = {"shoulder_pan_joint", "shoulder_lift_joint", "elbow_joint",
                                              "wrist_1_joint",      "wrist_2_joint",       "wrist_3_joint"};
  return j;
}
inline const std::vector<std::string>& guardLinks() {
  static const std::vector<std::string> l = {"upper_arm_link", "forearm_link", "wrist_2_link", "wrist_3_link", "tool0"};
  return l;
}

struct Config {
  double k_rel = 8.0, k_obj = 3.0, k_post = 0.5, damping = 0.01, max_joint_speed = 1.2;
  double safe_distance = 0.12, k_avoid = 6.0, limit_margin = 0.05;
};

struct State {
  VectorXd q;
  double obj_error = 0, rel_error = 0, min_distance = 0;
  std::vector<std::string> saturated;
};

class DualArm {
 public:
  pinocchio::Model model;
  pinocchio::Data data;
  int nv = 0;
  std::vector<std::string> joint_names;
  std::map<std::string, int> col;
  int tool_left = 0, tool_right = 0;
  std::vector<int> guard_left, guard_right;
  VectorXd lower, upper;

  explicit DualArm(const std::string& urdf_xml, const std::string& tool_frame = "tool0") {
    pinocchio::Model full;
    pinocchio::urdf::buildModelFromXML(urdf_xml, full);
    for (const char* side : {"left", "right"})
      for (const auto& j : armJoints()) joint_names.push_back(std::string(side) + "_" + j);
    std::vector<pinocchio::JointIndex> lock;
    for (pinocchio::JointIndex id = 1; id < full.names.size(); ++id)
      if (std::find(joint_names.begin(), joint_names.end(), full.names[id]) == joint_names.end()) lock.push_back(id);
    model = pinocchio::buildReducedModel(full, lock, pinocchio::neutral(full));
    data = pinocchio::Data(model);
    nv = model.nv;
    for (const auto& n : joint_names) col[n] = model.idx_qs[model.getJointId(n)];
    tool_left = static_cast<int>(model.getFrameId("left_" + tool_frame));
    tool_right = static_cast<int>(model.getFrameId("right_" + tool_frame));
    for (const auto& l : guardLinks()) {
      guard_left.push_back(static_cast<int>(model.getFrameId("left_" + l)));
      guard_right.push_back(static_cast<int>(model.getFrameId("right_" + l)));
    }
    lower = model.lowerPositionLimit;
    upper = model.upperPositionLimit;
  }

  void update(const VectorXd& q) {
    pinocchio::forwardKinematics(model, data, q);
    pinocchio::updateFramePlacements(model, data);
  }
  const SE3& placement(int frame) const { return data.oMf[frame]; }
  MatrixXd jacobianLocal(const VectorXd& q, int frame) {
    MatrixXd J = MatrixXd::Zero(6, nv);
    pinocchio::computeFrameJacobian(model, data, q, frame, pinocchio::LOCAL, J);
    return J;
  }
  MatrixXd jacobianWorldLinear(const VectorXd& q, int frame) {
    MatrixXd J = MatrixXd::Zero(6, nv);
    pinocchio::computeFrameJacobian(model, data, q, frame, pinocchio::LOCAL_WORLD_ALIGNED, J);
    return J.topRows(3);
  }
  std::string nameOfColumn(int c) const {
    for (const auto& n : joint_names)
      if (col.at(n) == c) return n;
    return std::to_string(c);
  }
};

inline MatrixXd pinv(const MatrixXd& J, double damping) {
  MatrixXd A = J * J.transpose() + damping * damping * MatrixXd::Identity(J.rows(), J.rows());
  return J.transpose() * A.inverse();
}

class Controller {
 public:
  Controller(DualArm& dual, const Config& cfg = Config()) : d_(dual), cfg_(cfg), q_posture_(VectorXd::Zero(dual.nv)) {}

  void setGrasp(const VectorXd& q) {
    d_.update(q);
    lMr_des_ = d_.placement(d_.tool_left).inverse() * d_.placement(d_.tool_right);
    lMo_ = SE3(Eigen::Matrix3d::Identity(), 0.5 * lMr_des_.translation());
    q_posture_ = q;
    has_grasp_ = true;
  }

  void beginTransfer(const std::string& receiver) {
    if (receiver != "left" && receiver != "right") throw std::invalid_argument("receiver must be 'left' or 'right'");
    if (!has_grasp_) throw std::invalid_argument("call setGrasp first");
    receiver_ = receiver;
    base_lMr_ = lMr_des_;
    rMo_ = lMr_des_.inverse() * lMo_;
    has_transfer_ = true;
  }

  void setSeparation(double extra) {
    if (!has_transfer_) throw std::invalid_argument("call beginTransfer first");
    Eigen::Vector3d t = base_lMr_.translation();
    Eigen::Vector3d unit = t / std::max(t.norm(), 1e-9);
    lMr_des_ = SE3(base_lMr_.rotation(), t + extra * unit);
    if (receiver_ == "right") lMo_ = lMr_des_ * rMo_;
  }

  SE3 objectPose(const VectorXd& q) {
    d_.update(q);
    return d_.placement(d_.tool_left) * lMo_;
  }

  State step(const VectorXd& q, const SE3& obj_target, double dt) {
    const Config& c = cfg_;
    d_.update(q);
    int fl = d_.tool_left, fr = d_.tool_right;
    SE3 oMl = d_.placement(fl), oMr = d_.placement(fr);
    SE3 lMr = oMl.inverse() * oMr;
    MatrixXd JL = d_.jacobianLocal(q, fl), JR = d_.jacobianLocal(q, fr);

    VectorXd e_rel = pinocchio::log6(lMr_des_.inverse() * lMr).toVector();
    MatrixXd J_rel = JR - lMr.inverse().toActionMatrix() * JL;
    std::vector<MatrixXd> rows{J_rel};
    std::vector<VectorXd> targets{-c.k_rel * e_rel};

    double dmin = 1e300;
    int pa_frame = -1, pb_frame = -1;
    Eigen::Vector3d pa = Eigen::Vector3d::Zero(), pb = Eigen::Vector3d::Zero();
    for (int fa : d_.guard_left)
      for (int fb : d_.guard_right) {
        Eigen::Vector3d a = d_.data.oMf[fa].translation(), b = d_.data.oMf[fb].translation();
        double dist = (a - b).norm();
        if (dist < dmin) {
          dmin = dist; pa_frame = fa; pb_frame = fb; pa = a; pb = b;
        }
      }
    if (dmin < c.safe_distance && pa_frame >= 0) {
      Eigen::Vector3d n = (pa - pb) / std::max((pa - pb).norm(), 1e-6);
      MatrixXd Jd = n.transpose() * (d_.jacobianWorldLinear(q, pa_frame) - d_.jacobianWorldLinear(q, pb_frame));
      rows.push_back(Jd);
      VectorXd t(1);
      t[0] = c.k_avoid * (c.safe_distance - dmin);
      targets.push_back(t);
    }
    int nrows = 0;
    for (const auto& r : rows) nrows += static_cast<int>(r.rows());
    MatrixXd J1(nrows, d_.nv);
    VectorXd v1(nrows);
    int at = 0;
    for (size_t i = 0; i < rows.size(); ++i) {
      J1.middleRows(at, rows[i].rows()) = rows[i];
      v1.segment(at, rows[i].rows()) = targets[i];
      at += static_cast<int>(rows[i].rows());
    }

    SE3 oMo = oMl * lMo_;
    VectorXd e_obj = pinocchio::log6(obj_target.inverse() * oMo).toVector();
    MatrixXd J_obj = lMo_.inverse().toActionMatrix() * JL;
    VectorXd v_obj = -c.k_obj * e_obj;

    std::vector<bool> free(d_.nv, true);
    VectorXd dq = VectorXd::Zero(d_.nv);
    std::vector<std::string> saturated;
    for (int it = 0; it < 4; ++it) {
      dq = solve(J1, v1, J_obj, v_obj, (q_posture_ - q) * c.k_post, free);
      if (withinLimits(q, dq, dt, free, saturated)) break;
    }
    double peak = dq.cwiseAbs().maxCoeff();
    if (peak > c.max_joint_speed) dq *= c.max_joint_speed / peak;
    VectorXd q_next = q + dq * dt;
    for (int i = 0; i < d_.nv; ++i) q_next[i] = std::min(std::max(q_next[i], d_.lower[i] + 1e-3), d_.upper[i] - 1e-3);
    State s;
    s.q = q_next; s.obj_error = e_obj.norm(); s.rel_error = e_rel.norm(); s.min_distance = dmin; s.saturated = saturated;
    return s;
  }

 private:
  VectorXd solve(const MatrixXd& J1f, const VectorXd& v1, const MatrixXd& J2f, const VectorXd& v2, const VectorXd& postf,
                 const std::vector<bool>& free) {
    std::vector<int> idx;
    for (int i = 0; i < d_.nv; ++i) if (free[i]) idx.push_back(i);
    int n = static_cast<int>(idx.size());
    MatrixXd J1(J1f.rows(), n), J2(J2f.rows(), n);
    VectorXd post(n);
    for (int k = 0; k < n; ++k) { J1.col(k) = J1f.col(idx[k]); J2.col(k) = J2f.col(idx[k]); post[k] = postf[idx[k]]; }
    double lam = cfg_.damping;
    MatrixXd P1 = pinv(J1, lam);
    VectorXd dq1 = P1 * v1;
    MatrixXd N1 = MatrixXd::Identity(n, n) - P1 * J1;
    MatrixXd J2n = J2 * N1;
    VectorXd dq2 = dq1 + pinv(J2n, lam) * (v2 - J2 * dq1);
    MatrixXd Jall(J1.rows() + J2.rows(), n);
    Jall << J1, J2;
    MatrixXd N12 = MatrixXd::Identity(n, n) - pinv(Jall, lam) * Jall;
    VectorXd dq = dq2 + N12 * post;
    VectorXd full = VectorXd::Zero(d_.nv);
    for (int k = 0; k < n; ++k) full[idx[k]] = dq[k];
    return full;
  }

  bool withinLimits(const VectorXd& q, const VectorXd& dq, double dt, std::vector<bool>& free,
                    std::vector<std::string>& saturated) {
    VectorXd nxt = q + dq * dt;
    bool any = false;
    std::vector<int> bad;
    for (int i = 0; i < d_.nv; ++i) {
      double lo = d_.lower[i] + cfg_.limit_margin, hi = d_.upper[i] - cfg_.limit_margin;
      bool b = ((nxt[i] < lo) && (dq[i] < 0)) || ((nxt[i] > hi) && (dq[i] > 0));
      if (b && free[i]) bad.push_back(i);
    }
    if (bad.empty()) return true;
    for (int i : bad) {
      free[i] = false;
      std::string name = d_.nameOfColumn(i);
      if (std::find(saturated.begin(), saturated.end(), name) == saturated.end()) saturated.push_back(name);
      any = true;
    }
    return !any;
  }

  DualArm& d_;
  Config cfg_;
  SE3 lMr_des_ = SE3::Identity(), lMo_ = SE3::Identity(), base_lMr_ = SE3::Identity(), rMo_ = SE3::Identity();
  VectorXd q_posture_;
  std::string receiver_;
  bool has_grasp_ = false, has_transfer_ = false;
};

}  // namespace ur_dual
