// Benchmark: argv[1] steps with a fixed pseudo-random force; prints microseconds per step.
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <random>
#include "ur_force_control/admittance.hpp"

int main(int argc, char ** argv) {
  using namespace ur_force_control;
  const long n = argc > 1 ? std::atol(argv[1]) : 200000;
  std::mt19937 g(0);
  std::normal_distribution<double> d(0.0, 10.0);
  Admittance a;
  const Vec3 ref{0, 0, 0};
  double sink = 0;
  const auto t = std::chrono::steady_clock::now();
  for (long i = 0; i < n; ++i) sink += a.step({d(g), d(g), d(g)}, ref, 0.001)[0];
  const double us = std::chrono::duration<double, std::micro>(std::chrono::steady_clock::now() - t).count() / n;
  std::printf("%.5f %g\n", us, sink);
}
