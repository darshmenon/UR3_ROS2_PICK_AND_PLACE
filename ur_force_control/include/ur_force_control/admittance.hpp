// C++ port of ur_force_control/admittance.py: M a + D v + K (x - x_ref) = F_ext, semi-implicit Euler.
#pragma once
#include <array>
#include <cmath>
#include <stdexcept>
#include <string>

namespace ur_force_control {

using Vec3 = std::array<double, 3>;

struct Admittance {
  Vec3 mass{2.0, 2.0, 2.0};
  Vec3 damping{60.0, 60.0, 60.0};
  Vec3 stiffness{0.0, 0.0, 0.0};
  double max_speed = 0.05;
  Vec3 selection{1.0, 1.0, 1.0};  // 1 = force axis, 0 = position axis (hybrid)
  Vec3 pos{0, 0, 0};
  Vec3 vel{0, 0, 0};

  void reset(const Vec3 & p) { pos = p; vel = {0, 0, 0}; }

  // Same checks and order as the Python step(); throws std::invalid_argument where Python raises ValueError.
  Vec3 step(const Vec3 & force, const Vec3 & x_ref, double dt) {
    if (!(std::isfinite(dt) && dt >= 0.0)) {
      throw std::invalid_argument("dt must be a finite number of seconds, not negative, got " + std::to_string(dt));
    }
    if (dt == 0.0) return pos;
    for (double f : force) {
      if (!std::isfinite(f)) throw std::invalid_argument("force must be finite");
    }
    for (int i = 0; i < 3; ++i) {
      if (damping[i] * dt / mass[i] >= 1.0) {
        throw std::invalid_argument("unstable: damping * dt / mass must be below 1 for the explicit velocity update");
      }
    }
    for (int i = 0; i < 3; ++i) {
      const double f = selection[i] > 0.5 ? force[i] : 0.0;
      const double acc = (f - damping[i] * vel[i] - stiffness[i] * (pos[i] - x_ref[i])) / mass[i];
      vel[i] = selection[i] > 0.5 ? vel[i] + acc * dt : 0.0;   // position axes carry no velocity (keeps the speed budget)
    }
    const double speed = std::sqrt(vel[0] * vel[0] + vel[1] * vel[1] + vel[2] * vel[2]);
    if (speed > max_speed) {
      for (double & v : vel) v *= max_speed / speed;
    }
    for (int i = 0; i < 3; ++i) {
      if (selection[i] > 0.5) {
        pos[i] += vel[i] * dt;
      } else {
        pos[i] = x_ref[i];
        vel[i] = 0.0;
      }
    }
    return pos;
  }
};

}  // namespace ur_force_control
