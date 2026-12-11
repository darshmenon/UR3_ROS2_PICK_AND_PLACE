#!/usr/bin/env python3
"""One-off: convert the UR3 visual .dae meshes to .obj for MuJoCo (system python3, needs trimesh).

    /usr/bin/python3 testing/convert_ur3_meshes.py
Writes ur_rl_training/models/ur3/visual/*.obj. MuJoCo reads obj/stl, not collada.
"""
from pathlib import Path

import trimesh

REPO = Path(__file__).resolve().parent.parent
src = REPO / "ur_description" / "meshes" / "ur3" / "visual"
dst = REPO / "ur_rl_training" / "models" / "ur3" / "visual"
dst.mkdir(parents=True, exist_ok=True)
for f in sorted(src.glob("*.dae")):
    m = trimesh.load(f, force="mesh")
    m.export(dst / (f.stem + ".obj"))
    print(f.stem, len(m.faces), "faces")
