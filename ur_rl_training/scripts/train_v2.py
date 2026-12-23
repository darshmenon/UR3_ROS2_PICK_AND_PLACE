"""
Fast SAC training with the v2 environment (fixed reward shaping).

Run from ur_rl_training/:
    python3 scripts/train_v2.py

Key differences from train.py:
  - Uses UR3PickPlaceEnvV2 (zero reward at >0.12 m, gripper closure bonus)
  - 8 s episode limit (vs 20 s) — faster iteration
  - 16 parallel envs on CPU
  - Smaller net (64×64) — faster inference per step
  - Higher entropy target — more exploration
  - 1 M timesteps with eval every 20 k
"""

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")

# The system triton package segfaults on import when torch builds an Adam
# optimizer (SAC._build). Block it before torch/stable_baselines3 load —
# CPU training here never needs triton kernels anyway. Same fix as
# ur_rl_training/policy_node.py.
sys.modules["triton"] = None

# TensorBoard logging pulls in TensorFlow if it is installed, and loading it here hangs at full CPU before training
# starts. TensorBoard works without it.
sys.modules["tensorflow"] = None

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from envs.ur3_pick_place_env_v2 import UR3PickPlaceEnvV2
from stable_baselines3 import SAC
from stable_baselines3.common.callbacks import (
    CallbackList, CheckpointCallback, EvalCallback,
)
from stable_baselines3.common.vec_env import DummyVecEnv, SubprocVecEnv, VecMonitor, VecNormalize

try:
    from torch.optim.optimizer import Optimizer

    for _method_name in ("add_param_group", "load_state_dict", "state_dict", "zero_grad"):
        _method = getattr(Optimizer, _method_name, None)
        _unwrapped = getattr(_method, "__wrapped__", None)
        if _unwrapped is not None:
            setattr(Optimizer, _method_name, _unwrapped)
except Exception:
    pass

LOG_ROOT   = str(REPO_ROOT / "logs")
MODEL_ROOT = str(REPO_ROOT / "models" / "checkpoints")


def make_env(curriculum_mode="grasp_focus", seed=0):
    def _init():
        env = UR3PickPlaceEnvV2(curriculum_mode=curriculum_mode, domain_randomisation=True)
        env.reset(seed=seed)
        return env
    return _init


def load_demos(model, venv, path, bc_epochs, n_envs):
    """Use expert demonstrations (scripts/expert_demos.py) to give SAC a good start: pretrain the actor by behaviour
    cloning and put the transitions in the replay buffer, so the critics learn from successful episodes from step 0."""
    import numpy as np
    import torch

    d = np.load(os.path.expanduser(path))
    obs, act, rew, nobs, done = (d[k] for k in ("obs", "act", "rew", "next_obs", "done"))
    venv.obs_rms.update(obs)                        # the policy sees VecNormalize'd observations
    n_obs, n_next = venv.normalize_obs(obs), venv.normalize_obs(nobs)
    n_rew = venv.normalize_reward(rew)
    print(f"Demos: {len(obs):,} transitions from {path}")

    if bc_epochs > 0:
        actor = model.policy.actor
        opt = torch.optim.Adam(actor.parameters(), lr=1e-3)
        x = torch.as_tensor(n_obs, dtype=torch.float32, device=model.device)
        y = torch.as_tensor(act, dtype=torch.float32, device=model.device)
        for epoch in range(bc_epochs):
            perm = torch.randperm(len(x), device=model.device)
            total = 0.0
            for i in range(0, len(x), 512):
                idx = perm[i:i + 512]
                mean_a, log_std, _ = actor.get_action_dist_params(x[idx])
                # the mean imitates the expert; log_std is pushed low too, otherwise SAC acts with std ~1 noise
                # (the untrained log_std output) and wipes out the cloned behaviour straight away
                loss = (torch.nn.functional.mse_loss(torch.tanh(mean_a), y[idx])
                        + 0.1 * torch.nn.functional.mse_loss(log_std, torch.full_like(log_std, -3.0)))
                opt.zero_grad()
                loss.backward()
                opt.step()
                total += float(loss) * len(idx)
            if epoch % max(1, bc_epochs // 5) == 0 or epoch == bc_epochs - 1:
                print(f"  BC epoch {epoch + 1}/{bc_epochs}: action MSE {total / len(x):.4f}")

    rb = model.replay_buffer                          # filled n_envs transitions at a time (one buffer row)
    for i in range(0, len(n_obs) - n_envs + 1, n_envs):
        sl = slice(i, i + n_envs)
        rb.add(n_obs[sl], n_next[sl], act[sl], n_rew[sl], done[sl], [{} for _ in range(n_envs)])
    print(f"  replay buffer now holds {rb.size() * n_envs:,} transitions")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--timesteps",   type=int,   default=1_000_000)
    p.add_argument("--n_envs",      type=int,   default=16)
    p.add_argument("--eval_freq",   type=int,   default=50_000)
    p.add_argument("--n_eval_ep",   type=int,   default=5)
    p.add_argument("--curriculum",  default="grasp_focus",
                   choices=["none", "grasp_focus"])
    p.add_argument("--resume",      default="",
                   help="Path to a .zip checkpoint to resume from")
    p.add_argument("--demos",       default="",
                   help="expert_demos.py .npz: pretrain the actor and pre-fill the replay buffer")
    p.add_argument("--bc_epochs",   type=int,   default=20,
                   help="behaviour-cloning epochs on the demos (0 = only fill the replay buffer)")
    p.add_argument("--device",      default="auto",
                   help="Stable-Baselines3 device: auto, cpu, cuda, cuda:0, ...")
    args = p.parse_args()

    run_name  = f"ur3_v2_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    ckpt_dir  = os.path.join(MODEL_ROOT, run_name)
    os.makedirs(ckpt_dir, exist_ok=True)

    print(f"Run: {run_name}")
    print(f"Envs: {args.n_envs}  Timesteps: {args.timesteps:,}  Curriculum: {args.curriculum}")

    # ── training env ─────────────────────────────────────────────────────────
    train_fns = [make_env(args.curriculum, seed=i) for i in range(args.n_envs)]
    train_raw = DummyVecEnv(train_fns) if args.n_envs == 1 else SubprocVecEnv(train_fns)
    train_env = VecNormalize(VecMonitor(train_raw), norm_obs=True, norm_reward=True, clip_obs=10.0)

    # ── eval env (no normalise update, no reward norm) ────────────────────────
    eval_raw = DummyVecEnv([make_env("none", seed=9999)])
    eval_env = VecNormalize(VecMonitor(eval_raw), norm_obs=True, norm_reward=False, training=False)
    eval_env.obs_rms = train_env.obs_rms

    # ── model ─────────────────────────────────────────────────────────────────
    policy_kwargs = dict(net_arch=[64, 64])

    if args.resume:
        print(f"Resuming from {args.resume}")
        model = SAC.load(
            args.resume, env=train_env,
            learning_rate=1e-4,
            verbose=1,
            tensorboard_log=LOG_ROOT,
            device=args.device,
        )
    else:
        model = SAC(
            "MlpPolicy",
            train_env,
            learning_rate=3e-4,
            buffer_size=500_000,
            learning_starts=5_000,
            batch_size=512,
            tau=0.005,
            gamma=0.99,
            train_freq=1,
            gradient_steps=4,
            ent_coef="auto_0.01" if args.demos else "auto_0.2",   # exploration noise would erase the cloned policy
            target_entropy=-4.0,   # 7-dim action space, ~-N/2
            policy_kwargs=policy_kwargs,
            verbose=1,
            tensorboard_log=LOG_ROOT,
            device=args.device,
        )

    if args.demos and not args.resume:
        load_demos(model, train_env, args.demos, args.bc_epochs, args.n_envs)

    # ── callbacks ──────────────────────────────────────────────────────────────
    checkpoint_cb = CheckpointCallback(
        save_freq=max(args.eval_freq // args.n_envs, 1),
        save_path=ckpt_dir,
        name_prefix="ckpt",
    )

    class SyncNormEval(EvalCallback):
        def _on_step(self):
            eval_env.obs_rms = train_env.obs_rms
            prev = self.best_mean_reward
            res  = super()._on_step()
            if self.best_model_save_path and self.best_mean_reward > prev:
                train_env.save(os.path.join(self.best_model_save_path, "vecnormalize.pkl"))
                eval_env.save(os.path.join(self.best_model_save_path, "eval_vecnormalize.pkl"))
            return res

    eval_cb = SyncNormEval(
        eval_env,
        best_model_save_path=ckpt_dir,
        log_path=ckpt_dir,
        eval_freq=max(args.eval_freq // args.n_envs, 1),
        n_eval_episodes=args.n_eval_ep,
        deterministic=True,
        verbose=1,
    )

    # ── train ─────────────────────────────────────────────────────────────────
    model.learn(
        total_timesteps=args.timesteps,
        callback=CallbackList([checkpoint_cb, eval_cb]),
        tb_log_name=run_name,
        reset_num_timesteps=not bool(args.resume),
    )

    model.save(os.path.join(ckpt_dir, "final_model"))
    train_env.save(os.path.join(ckpt_dir, "vecnormalize.pkl"))
    print(f"\nTraining complete. Model saved to {ckpt_dir}")


if __name__ == "__main__":
    main()
