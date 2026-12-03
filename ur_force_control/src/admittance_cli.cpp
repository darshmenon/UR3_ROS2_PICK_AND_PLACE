// Test runner. Line 1: "CFG m*3 d*3 k*3 max_speed pos*3". Then per step "fx fy fz rx ry rz dt".
// Prints "px py pz" per step with full precision, or "ERR <message>".
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <sstream>
#include <string>
#include "ur_force_control/admittance.hpp"

int main() {
  using namespace ur_force_control;
  Admittance a;
  std::string line, tag;
  std::getline(std::cin, line);
  std::istringstream c(line);
  c >> tag;
  for (auto * v : {&a.mass, &a.damping, &a.stiffness}) c >> (*v)[0] >> (*v)[1] >> (*v)[2];
  Vec3 p;
  c >> a.max_speed >> p[0] >> p[1] >> p[2];
  a.reset(p);
  while (std::getline(std::cin, line)) {
    std::istringstream s(line);
    double v[7];
    std::string tok;
    int n = 0;
    while (n < 7 && s >> tok) v[n++] = std::strtod(tok.c_str(), nullptr);  // strtod parses "nan", istream does not
    if (n < 7) continue;
    const Vec3 f{v[0], v[1], v[2]}, r{v[3], v[4], v[5]};
    const double dt = v[6];
    try {
      const Vec3 q = a.step(f, r, dt);
      std::printf("%.17g %.17g %.17g\n", q[0], q[1], q[2]);
    } catch (const std::invalid_argument & e) {
      std::printf("ERR %s\n", e.what());
    }
  }
}
