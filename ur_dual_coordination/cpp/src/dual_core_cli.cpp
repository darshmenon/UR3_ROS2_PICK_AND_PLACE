// Scenario runner for the equivalence test: prints the controller's result for every STEP line.
//   URDF <path>            CFG <name> <value>      QN <joint> <value>      GRASP      TRANSFER <left|right>
//   SEP <metres>           STEP <x> <y> <z> <qw> <qx> <qy> <qz> <dt>
#include <ur_dual_coordination/dual_controller.hpp>

#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <sstream>

int main(int argc, char** argv) {
  if (argc < 2) { std::cerr << "usage: dual_core_cli scenario.txt\n"; return 2; }
  std::ifstream in(argv[1]);
  std::string line;
  std::unique_ptr<ur_dual::DualArm> dual;
  std::unique_ptr<ur_dual::Controller> ctl;
  ur_dual::Config cfg;
  std::map<std::string, double> qn;
  Eigen::VectorXd q;
  std::cout << std::setprecision(17);
  try {
    while (std::getline(in, line)) {
      std::istringstream ss(line);
      std::string cmd;
      ss >> cmd;
      if (cmd == "URDF") {
        std::string path; ss >> path;
        std::ifstream f(path);
        std::stringstream buf; buf << f.rdbuf();
        dual = std::make_unique<ur_dual::DualArm>(buf.str());
      } else if (cmd == "CFG") {
        std::string k; double v; ss >> k >> v;
        if (k == "max_joint_speed") cfg.max_joint_speed = v; else if (k == "damping") cfg.damping = v;
        else if (k == "safe_distance") cfg.safe_distance = v; else throw std::runtime_error("unknown CFG " + k);
      } else if (cmd == "QN") {
        std::string n; double v; ss >> n >> v; qn[n] = v;
      } else if (cmd == "GRASP") {
        q = Eigen::VectorXd::Zero(dual->nv);
        for (auto& kv : dual->col) if (qn.count(kv.first)) q[kv.second] = qn[kv.first];
        ctl = std::make_unique<ur_dual::Controller>(*dual, cfg);
        ctl->setGrasp(q);
      } else if (cmd == "TRANSFER") {
        std::string r; ss >> r; ctl->beginTransfer(r);
      } else if (cmd == "SEP") {
        double e; ss >> e; ctl->setSeparation(e);
      } else if (cmd == "STEP") {
        double x, y, z, w, qx, qy, qz, dt; ss >> x >> y >> z >> w >> qx >> qy >> qz >> dt;
        pinocchio::SE3 target(Eigen::Quaterniond(w, qx, qy, qz).normalized().toRotationMatrix(), Eigen::Vector3d(x, y, z));
        ur_dual::State s = ctl->step(q, target, dt);
        q = s.q;
        std::cout << "S";
        for (int i = 0; i < q.size(); ++i) std::cout << ' ' << q[i];
        std::cout << ' ' << s.obj_error << ' ' << s.rel_error << ' ' << s.min_distance << " |";
        for (auto& n : s.saturated) std::cout << ' ' << n;
        std::cout << '\n';
      }
    }
  } catch (const std::exception& e) {
    std::cerr << "error: " << e.what() << '\n';
    return 1;
  }
  return 0;
}
