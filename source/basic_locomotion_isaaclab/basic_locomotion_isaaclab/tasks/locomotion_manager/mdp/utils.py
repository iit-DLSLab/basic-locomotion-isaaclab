"""Small helpers shared by the MDP terms of the manager-based locomotion env."""

from __future__ import annotations

from typing import TYPE_CHECKING

import torch

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv

# Names of the legs, in the order used by every per-foot term (and by the deploy)
FEET = ["FL_foot", "FR_foot", "RL_foot", "RR_foot"]
HIPS = ["FL_hip", "FR_hip", "RL_hip", "RR_hip"]
THIGHS = ["FL_thigh", "FR_thigh", "RL_thigh", "RR_thigh"]
CALVES = ["FL_calf", "FR_calf", "RL_calf", "RR_calf"]

# Names of the foot height scanners of the scene (see SceneCfg of the robot cfgs)
FOOT_SCANNERS = ("fl_foot_height_scanner", "fr_foot_height_scanner", "rl_foot_height_scanner", "rr_foot_height_scanner")


def t(x):
    """Isaac Lab 3 data buffers are warp-backed proxies: return the torch view (tensors are returned unchanged)."""
    return x.torch if hasattr(x, "torch") else x


def resolve_env_ids(env: ManagerBasedRLEnv, env_ids) -> torch.Tensor:
    """Environment ids as a long tensor on the env device (None or a slice means all the envs)."""
    if env_ids is None or isinstance(env_ids, slice):
        return torch.arange(env.num_envs, device=env.device, dtype=torch.long)[env_ids if env_ids is not None else slice(None)]
    if not torch.is_tensor(env_ids):
        try:
            import warp as wp

            env_ids = wp.to_torch(env_ids)
        except Exception:
            env_ids = torch.as_tensor(env_ids, device=env.device)
    return env_ids.to(device=env.device, dtype=torch.long)


def is_moving(env: ManagerBasedRLEnv, command_name: str = "base_velocity") -> torch.Tensor:
    """True where the robot is commanded to move."""
    return torch.norm(env.command_manager.get_command(command_name)[:, :3], dim=1) > 0.01


def base_pose_command(env: ManagerBasedRLEnv, command_name: str = "base_pose") -> torch.Tensor:
    """Base pose command (height offset, roll, pitch), zeros if the env has no base pose command."""
    if command_name in env.command_manager.active_terms:
        return env.command_manager.get_command(command_name)
    return torch.zeros(env.num_envs, 3, device=env.device)


def feet_contacts(contact_sensor, body_ids, threshold: float = 1.0) -> torch.Tensor:
    """Contact of each foot over the sensor history (max of the force norms above the threshold)."""
    forces = t(contact_sensor.data.net_forces_w_history)[:, :, body_ids, :]
    return forces.norm(dim=-1).max(dim=1)[0] > threshold
