"""Termination terms of the locomotion env."""

from __future__ import annotations

from typing import TYPE_CHECKING

import torch

from isaaclab.managers import SceneEntityCfg

from .utils import feet_contacts

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


def illegal_contact_any(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg, threshold: float = 1.0) -> torch.Tensor:
    """Any body of sensor_cfg (base, hips) with a contact force norm above the threshold over the sensor history (the
    total force, as the direct env, not only its normal component as isaaclab's illegal_contact)."""
    return torch.any(feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids, threshold), dim=1)


def time_out_direct(env: ManagerBasedRLEnv) -> torch.Tensor:
    """Time out one step before the maximum episode length, as the direct env (episodes of max_episode_length - 1
    steps, so the last step of the velocity command schedule is the one at max_episode_length - 2)."""
    return env.episode_length_buf >= env.max_episode_length - 1
