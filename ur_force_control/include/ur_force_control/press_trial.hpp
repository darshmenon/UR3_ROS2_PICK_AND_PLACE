// C++ port of PressTrial / PressConfig from ur_force_control/press_core.py (the control loop only; metrics stay Python).
#pragma once
#include <algorithm>
#include <cmath>
#include <optional>
#include <stdexcept>
#include <string>
#include "ur_force_control/admittance.hpp"

namespace ur_force_control {

constexpr double kMaxDt = 0.02;

struct PressConfig {
  double surface_z = 1.135, hover = 0.02, overshoot = 0.002, max_depth = 0.006, f_target = 5.0;
  double mass = 25.0, damping = 1000.0, abort_force = 60.0, stale_after = 0.1, duration = 15.0, window = 3.0;

  double speed() const { return f_target / damping; }

  void check() const {
    if (!(mass > 0 && damping > 0 && f_target > 0 && hover > 0)) {  // also false for NaN
      throw std::invalid_argument("mass, damping, f_target and hover must be positive");
    }
    if (damping * kMaxDt / mass >= 1.0) {
      throw std::invalid_argument("unstable: damping * max_dt / mass must be below 1 for the explicit velocity update");
    }
    if (hover / speed() + window >= duration) {
      throw std::invalid_argument("duration too short to reach the face and fill the steady window");
    }
  }
};

class PressTrial {
 public:
  enum class Mode { Position, Admittance };

  PressTrial(Mode mode, const PressConfig & cfg) : mode_(mode), cfg_(cfg) {
    cfg_.check();
    z_ = cfg_.surface_z + cfg_.hover;
    adm_.mass = {cfg_.mass, cfg_.mass, cfg_.mass};
    adm_.damping = {cfg_.damping, cfg_.damping, cfg_.damping};
    adm_.max_speed = cfg_.speed();
    adm_.reset({0.0, 0.0, z_});
  }

  // Commanded z for this tick, or nullopt once the trial has finished or aborted.
  std::optional<double> step(double t, double dt, double force, double force_age) {
    if (!aborted_.empty() || t >= cfg_.duration) return std::nullopt;
    if (!std::isfinite(force) || force_age > cfg_.stale_after) {
      aborted_ = "no force measurement";
    } else if (force > cfg_.abort_force) {
      aborted_ = "force limit";
    }
    if (!aborted_.empty()) return std::nullopt;
    dt = std::min(std::max(dt, 0.0), kMaxDt);
    if (mode_ == Mode::Position) {
      z_ = std::max(cfg_.surface_z - cfg_.overshoot, z_ - cfg_.speed() * dt);
      return z_;
    }
    const Vec3 pos = adm_.step({0.0, 0.0, force - cfg_.f_target}, adm_.pos, dt);
    const double floor = cfg_.surface_z - cfg_.max_depth;
    if (pos[2] <= floor) {
      hit_depth_limit_ = true;
      adm_.pos[2] = floor;
      adm_.vel[2] = std::max(adm_.vel[2], 0.0);
    }
    z_ = adm_.pos[2];
    return z_;
  }

  const std::string & aborted() const { return aborted_; }
  bool hit_depth_limit() const { return hit_depth_limit_; }

 private:
  Mode mode_;
  PressConfig cfg_;
  double z_ = 0.0;
  std::string aborted_;
  bool hit_depth_limit_ = false;
  Admittance adm_;
};

}  // namespace ur_force_control
