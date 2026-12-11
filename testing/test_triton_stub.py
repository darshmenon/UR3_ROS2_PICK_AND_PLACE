"""The RL training scripts must stub out the system triton package before torch loads (it segfaults on optimizer build)."""
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "ur_rl_training" / "scripts"


def test_triton_stub_before_torch_import():
    for name in ("dagger.py", "flow_policy.py", "eval_policy.py"):
        text = (SCRIPTS / name).read_text()
        assert 'sys.modules["triton"] = None' in text, name
        assert text.index('sys.modules["triton"] = None') < text.index("import torch"), name
