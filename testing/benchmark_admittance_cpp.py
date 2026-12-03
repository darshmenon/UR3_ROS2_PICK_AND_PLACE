"""Time admittance steps: Python (numpy) against C++ (-O2), same inputs.

    UR_ADMITTANCE_BENCH=/path/to/admittance_bench python3 testing/benchmark_admittance_cpp.py
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ur_force_control"))
from ur_force_control.admittance import Admittance  # noqa: E402

N = 200_000
rng = np.random.default_rng(0)
forces = rng.normal(0, 10, (N, 3))
ref = np.zeros(3)

a = Admittance()
t = time.perf_counter()
for f in forces:
    a.step(f, ref, 0.001)
py_us = (time.perf_counter() - t) / N * 1e6

out = subprocess.run([os.environ["UR_ADMITTANCE_BENCH"], str(N)], capture_output=True, text=True, check=True).stdout
cpp_us = float(out.split()[0])
print(f"steps={N}  python {py_us:.2f} us/step  c++ {cpp_us:.4f} us/step  speedup {py_us / cpp_us:.0f}x")
