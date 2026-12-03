// Test runner. Line 1: "CFG mode surface hover overshoot max_depth f_target mass damping abort stale duration window".
// Then "t dt force age" per step. Prints "Z <z> <hit>" or "NONE <aborted|->"; "ERR <msg>" if the config is rejected.
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <sstream>
#include <string>
#include "ur_force_control/press_trial.hpp"

int main() {
  using namespace ur_force_control;
  std::string line, tag, mode, tok;
  std::getline(std::cin, line);
  std::istringstream c(line);
  c >> tag >> mode;
  PressConfig cfg;
  for (double * p : {&cfg.surface_z, &cfg.hover, &cfg.overshoot, &cfg.max_depth, &cfg.f_target, &cfg.mass,
                     &cfg.damping, &cfg.abort_force, &cfg.stale_after, &cfg.duration, &cfg.window}) {
    c >> tok;
    *p = std::strtod(tok.c_str(), nullptr);
  }
  try {
    PressTrial trial(mode == "position" ? PressTrial::Mode::Position : PressTrial::Mode::Admittance, cfg);
    while (std::getline(std::cin, line)) {
      std::istringstream s(line);
      double v[4];
      int n = 0;
      while (n < 4 && s >> tok) v[n++] = std::strtod(tok.c_str(), nullptr);
      if (n < 4) continue;
      const auto z = trial.step(v[0], v[1], v[2], v[3]);
      if (z) {
        std::printf("Z %.17g %d\n", *z, trial.hit_depth_limit() ? 1 : 0);
      } else {
        std::printf("NONE %s\n", trial.aborted().empty() ? "-" : trial.aborted().c_str());
      }
    }
  } catch (const std::invalid_argument & e) {
    std::printf("ERR %s\n", e.what());
  }
}
