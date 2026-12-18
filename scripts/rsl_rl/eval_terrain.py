# Copyright (c) 2022-2025, The Isaac Lab Project Developers (https://github.com/isaac-sim/IsaacLab/blob/main/CONTRIBUTORS.md).
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Evaluate a checkpoint on a fixed grid of terrains (type x difficulty level), the same for every policy.

The training logs are not comparable between runs with a different terrain curriculum (none / velocity / sgs), since
each run sees a different terrain distribution. Here every policy sees the same terrains: the rough terrain is laid out
as a curriculum (rows = difficulty levels, cols = terrain types by proportion) and the envs are spread evenly over all
the tiles, which never change. Each env runs exactly one full episode (from a standing start, with the training
command distribution), and its outcome is stored per terrain type and level.

Metrics of each episode:
- fall: the episode ended before the time out (base or hip contact)
- lin_err_pct: L1 error of the xy base velocity, relative to the L1 norm of the command, over the episode (as
  Episode_Metric/lin_vel_l1_error_percent of the training logs)
- lin_err_filt_pct: the same, with the base velocity averaged over --filter_time_s (about a gait cycle), so the
  oscillation of the base within the steps is not counted
- ang_err: mean absolute yaw rate error [rad/s]
- success: the SGS success (no fall, lin_err_pct < 35 or no linear command, ang_err < 0.25)

Example:
    python scripts/rsl_rl/eval_terrain.py --task Locomotion-Go2-Rough-Blind --headless \
        --checkpoint logs/rsl_rl/rough_direct/<run>/model_9999.pt
Results are printed and saved to <run>/eval/terrain_eval_<checkpoint>_<state>.json.
"""

"""Parse command-line arguments first."""

import argparse
import sys

from isaaclab.app import add_launcher_args, launch_simulation

# local imports
import cli_args  # isort: skip

parser = argparse.ArgumentParser(description="Evaluate an RSL-RL checkpoint on a fixed terrain grid.")
parser.add_argument("--num_envs", type=int, default=4000, help="Number of environments (episodes) to evaluate.")
parser.add_argument("--task", type=str, default=None, help="Name of the task.")
parser.add_argument(
    "--agent", type=str, default="rsl_rl_cfg_entry_point", help="Name of the RL agent configuration entry point."
)
parser.add_argument("--seed", type=int, default=42, help="Seed of the evaluation (same for every policy).")
parser.add_argument(
    "--state",
    type=str,
    default="auto",
    choices=["auto", "ground_truth", "concurrent_se"],
    help="Base velocity of the policy. auto: the concurrent SE saved in <run>/exported if the run used it.",
)
parser.add_argument("--filter_time_s", type=float, default=0.5, help="Averaging window of the filtered velocity error.")
cli_args.add_rsl_rl_args(parser)
add_launcher_args(parser)
args_cli, hydra_args = parser.parse_known_args()
sys.argv = [sys.argv[0]] + hydra_args


"""Rest everything follows."""

import json
import os

import gymnasium as gym
import torch

from rsl_rl.runners import OnPolicyRunner

from isaaclab.utils.assets import retrieve_file_path

from isaaclab_rl.rsl_rl import RslRlVecEnvWrapper

import isaaclab_tasks  # noqa: F401
from isaaclab_tasks.utils import get_checkpoint_path, resolve_task_config

import basic_locomotion_isaaclab.tasks  # noqa: F401
from basic_locomotion_isaaclab.tasks.sgs import terrain_column_types
from basic_locomotion_isaaclab.tasks.supervised_learning_networks import load_network

SUCCESS_MAX_LIN_ERR_PCT = 35.0
SUCCESS_MAX_ANG_ERR = 0.25


def main(env_cfg, agent_cfg):
    agent_cfg = cli_args.update_rsl_rl_cfg(agent_cfg, args_cli)
    from isaaclab_rl.rsl_rl import handle_deprecated_rsl_rl_cfg
    import importlib.metadata as _md

    agent_cfg = handle_deprecated_rsl_rl_cfg(agent_cfg, _md.version("rsl-rl-lib"))

    if args_cli.checkpoint:
        resume_path = retrieve_file_path(args_cli.checkpoint)
    else:
        log_root_path = os.path.abspath(os.path.join("logs", "rsl_rl", agent_cfg.experiment_name))
        resume_path = get_checkpoint_path(log_root_path, agent_cfg.load_run, agent_cfg.load_checkpoint)
    run_dir = os.path.dirname(resume_path)

    # Base velocity source: the policy must be evaluated with the one it was trained with (the concurrent SE also at
    # deploy), but the env only switches to the SE prediction late in training, so the saved SE is loaded below
    if args_cli.state == "auto":
        state = env_cfg.base_state_source if env_cfg.base_state_source in ("ground_truth", "concurrent_se") else "ground_truth"
    else:
        state = args_cli.state
    if state == "concurrent_se" and env_cfg.base_state_source != "concurrent_se":
        raise ValueError("--state concurrent_se needs a task trained with base_state_source = concurrent_se")

    # Fixed terrain grid: curriculum layout, levels never change ("velocity" curriculum that never moves)
    env_cfg.scene.num_envs = args_cli.num_envs
    env_cfg.seed = args_cli.seed
    env_cfg.sim.device = args_cli.device if args_cli.device is not None else env_cfg.sim.device
    env_cfg.log_dir = None  # nothing of the env (e.g. the SE network) is saved into the run folder
    env_cfg.curriculum_cfg.terrain_curriculum = "velocity"
    env_cfg.curriculum_cfg.velocity_move_up_error_percent = -1.0
    env_cfg.curriculum_cfg.velocity_move_down_error_percent = float("inf")
    env_cfg.commands_cfg.num_standing_envs = 0  # every env gets the training (moving) command distribution
    if env_cfg.terrain.terrain_generator is None:
        raise ValueError("The task has no generated terrain (use a rough task)")

    env = gym.make(args_cli.task, cfg=env_cfg)
    env = RslRlVecEnvWrapper(env, clip_actions=agent_cfg.clip_actions)
    unwrapped = env.unwrapped
    device = unwrapped.device
    num_envs = unwrapped.num_envs

    if state == "concurrent_se":
        se_path = os.path.join(run_dir, "exported", "concurrent_state_estimator.pth")
        unwrapped._concurrent_state_est_network = load_network(se_path, device=device)
        # past the start of the SE prediction and past its last training (see custom_observations)
        se_cfg = env_cfg.concurrent_state_est_cfg
        unwrapped.common_step_counter = int(24 * (se_cfg.concurrent_state_est_ep_saving_start + 10000))
    elif env_cfg.base_state_source == "concurrent_se":
        unwrapped.common_step_counter = 0  # the env uses the ground truth before the SE start

    runner = OnPolicyRunner(env, agent_cfg.to_dict(), log_dir=None, device=agent_cfg.device)
    runner.load(resume_path)
    policy = runner.get_inference_policy(device=device)

    # Spread the envs over the tiles: env i -> tile i % (rows * cols), the level varying fastest
    terrain = unwrapped._terrain
    generator_cfg = env_cfg.terrain.terrain_generator
    num_rows, num_cols = generator_cfg.num_rows, generator_cfg.num_cols
    tile = torch.arange(num_envs, device=device) % (num_rows * num_cols)
    levels = tile % num_rows
    cols = tile // num_rows
    terrain.terrain_levels[:] = levels
    terrain.terrain_types[:] = cols
    terrain.env_origins[:] = terrain.terrain_origins[levels, cols]
    column_types, _ = terrain_column_types(generator_cfg)
    type_names = list(generator_cfg.sub_terrains.keys())
    env_types = torch.as_tensor(column_types, device=device)[cols]

    # Restart every env on its tile, all at the beginning of the episode
    all_ids = torch.arange(num_envs, device=device)
    unwrapped._reset_idx(all_ids)
    unwrapped.episode_length_buf[:] = 0
    obs = env.get_observations()
    if hasattr(policy, "reset"):
        policy.reset(torch.ones(num_envs, dtype=torch.bool, device=device))

    dt = unwrapped.step_dt
    alpha = min(dt / args_cli.filter_time_s, 1.0)
    active = torch.ones(num_envs, dtype=torch.bool, device=device)
    fell = torch.zeros(num_envs, dtype=torch.bool, device=device)
    lin_err = torch.zeros(num_envs, device=device)
    lin_err_filt = torch.zeros(num_envs, device=device)
    lin_cmd = torch.zeros(num_envs, device=device)
    ang_err = torch.zeros(num_envs, device=device)
    steps = torch.zeros(num_envs, device=device)
    vel_filt = torch.zeros(num_envs, 2, device=device)
    cmd_filt = torch.zeros(num_envs, 2, device=device)

    max_steps = int(unwrapped.max_episode_length) + 5
    with torch.inference_mode():
        for _ in range(max_steps):
            commands = unwrapped._commands.clone()  # the commands of this step (updated at its end)
            obs, _, dones, _ = env.step(policy(obs))
            if hasattr(policy, "reset"):
                policy.reset(dones)
            done = dones.bool()
            # the envs done in this step have already been reset: their state after the step is not used
            measure = active & ~done
            vel = unwrapped._robot.data.root_lin_vel_b[:, :2]
            wz = unwrapped._robot.data.root_ang_vel_b[:, 2]
            vel_filt = vel_filt + alpha * (vel - vel_filt)
            cmd_filt = cmd_filt + alpha * (commands[:, :2] - cmd_filt)
            cmd_l1 = commands[:, :2].abs().sum(dim=1)
            moving = (cmd_l1 > 0.01) & measure
            lin_err += (commands[:, :2] - vel).abs().sum(dim=1) * moving
            lin_err_filt += (cmd_filt - vel_filt).abs().sum(dim=1) * moving
            lin_cmd += cmd_l1 * moving
            ang_err += (commands[:, 2] - wz).abs() * measure
            steps += measure.float()
            ended = active & done
            fell |= ended & unwrapped.reset_terminated
            active &= ~done
            if not torch.any(active):
                break

    has_cmd = lin_cmd > 0.0
    lin_err_pct = 100.0 * lin_err / lin_cmd.clamp(min=1e-6)
    lin_err_filt_pct = 100.0 * lin_err_filt / lin_cmd.clamp(min=1e-6)
    ang_err_mean = ang_err / steps.clamp(min=1.0)
    success = ~fell & (~has_cmd | (lin_err_pct < SUCCESS_MAX_LIN_ERR_PCT)) & (ang_err_mean < SUCCESS_MAX_ANG_ERR)

    def summary(mask):
        n = int(mask.sum().item())
        if n == 0:
            return None
        cmd_mask = mask & has_cmd
        # ratio of the sums, as the training metric
        return {
            "episodes": n,
            "success": success[mask].float().mean().item(),
            "fall": fell[mask].float().mean().item(),
            "lin_err_pct": (100.0 * lin_err[cmd_mask].sum() / lin_cmd[cmd_mask].sum().clamp(min=1e-6)).item(),
            "lin_err_filt_pct": (100.0 * lin_err_filt[cmd_mask].sum() / lin_cmd[cmd_mask].sum().clamp(min=1e-6)).item(),
            "ang_err": ang_err_mean[mask].mean().item(),
        }

    results = {
        "checkpoint": resume_path,
        "state": state,
        "seed": args_cli.seed,
        "num_envs": num_envs,
        "overall": summary(torch.ones_like(active)),
        "by_type": {name: summary(env_types == t) for t, name in enumerate(type_names)},
        "by_level": {str(l): summary(levels == l) for l in range(num_rows)},
        "by_type_level": {
            name: {str(l): summary((env_types == t) & (levels == l)) for l in range(num_rows)}
            for t, name in enumerate(type_names)
        },
    }

    print(f"\n[EVAL] {resume_path} (state: {state}, {num_envs} episodes)")
    header = f"{'':22s} {'n':>5s} {'success':>8s} {'fall':>6s} {'lin%':>6s} {'linF%':>6s} {'ang':>6s}"
    print(header)
    rows = [("overall", results["overall"])]
    rows += [(name, s) for name, s in results["by_type"].items()]
    rows += [(f"level {l}", s) for l, s in results["by_level"].items()]
    for name, s in rows:
        if s is None:
            continue
        print(
            f"{name:22s} {s['episodes']:5d} {s['success']:8.3f} {s['fall']:6.3f} {s['lin_err_pct']:6.1f}"
            f" {s['lin_err_filt_pct']:6.1f} {s['ang_err']:6.3f}"
        )

    out_dir = os.path.join(run_dir, "eval")
    os.makedirs(out_dir, exist_ok=True)
    checkpoint_name = os.path.splitext(os.path.basename(resume_path))[0]
    out_path = os.path.join(out_dir, f"terrain_eval_{checkpoint_name}_{state}.json")
    with open(out_path, "w") as f:
        json.dump(results, f, indent=2)
    print(f"[EVAL] saved to {out_path}")

    env.close()


if __name__ == "__main__":
    env_cfg, agent_cfg = resolve_task_config(args_cli.task, args_cli.agent)
    with launch_simulation(env_cfg, args_cli):
        main(env_cfg, agent_cfg)
