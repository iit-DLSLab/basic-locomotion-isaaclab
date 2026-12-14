"""Success-Guided Sampling (SGS) of the task configurations at reset.

From "A Balanced Data Diet: Addressing the Exploration Bottleneck in Mega-Scale RL for Robot Control"
(arXiv:2610.12465, https://sgs-rl.github.io/), following the choices of the reference implementation in
https://github.com/leggedrobotics/terrain-grounded-imagination (tgi/env/sgs.py). Each task configuration keeps the
boolean outcome of its last H episodes, p_i being their mean, and at every reset the next configuration is drawn from

    w_i = max((p_i + eps)^(kappa t) (1 - p_i + eps)^(kappa (1 - t)), eps)
    P(i) = prior(group_i) * softmax_{j in group_i}(log(w_i + eps) / T)

peaked at the target success rate t, so the training focuses on the configurations that are neither solved nor
hopeless, while the others keep a small probability.

Here a configuration is a terrain tile (row = difficulty level, col = terrain type, as generated with the terrain
generator curriculum) times a travel direction bin (the spawn yaw). The groups are the terrain types: the softmax is
taken within each type and the types keep the share given by their proportion, so SGS chooses the difficulty and the
direction without changing the mix of terrains. As in the reference implementation, the success rate of a level is
lifted by the one of the level below it, p_eff[l] = max(p[l], neighbor * p_eff[l - 1]), so that a solved level pulls
the next one in. Unlike it, the configurations never tried get the target success rate, so they are tried soon.
"""

from __future__ import annotations

import math

import numpy as np
import torch


def terrain_column_types(terrain_generator_cfg) -> tuple[np.ndarray, np.ndarray]:
    """Sub-terrain index of each column and the normalized proportions of the sub-terrains, as assigned by
    isaaclab.terrains.TerrainGenerator._generate_curriculum_terrains."""
    proportions = np.array([sub_cfg.proportion for sub_cfg in terrain_generator_cfg.sub_terrains.values()], dtype=float)
    proportions /= np.sum(proportions)
    num_cols = terrain_generator_cfg.num_cols
    column_types = np.array(
        [np.min(np.where(index / num_cols + 0.001 < np.cumsum(proportions))[0]) for index in range(num_cols)],
        dtype=np.int64,
    )
    return column_types, proportions


class SuccessGuidedSampler:
    def __init__(self, cfg, num_envs: int, terrain_origins: torch.Tensor, terrain_generator_cfg, device):
        self.cfg = cfg
        self.device = device
        self.history_length = cfg.sgs_history_length
        self.num_dirs = cfg.sgs_num_directions

        # Configurations: id = (row * num_cols + col) * num_dirs + direction
        self.num_rows, self.num_cols = terrain_origins.shape[:2]
        self.num_configs = self.num_rows * self.num_cols * self.num_dirs
        config_ids = torch.arange(self.num_configs, device=device)
        tile_ids = config_ids // self.num_dirs
        self.terrain_levels = tile_ids // self.num_cols
        self.terrain_types = tile_ids % self.num_cols
        self.directions = config_ids % self.num_dirs
        # Same config one level below (-1 on the first level), for the neighbor lift
        self.prev = torch.where(
            self.terrain_levels > 0, config_ids - self.num_cols * self.num_dirs, torch.full_like(config_ids, -1)
        )

        # Groups (terrain type of the column) and their share (proportion, renormalized over the types with columns)
        column_types, proportions = terrain_column_types(terrain_generator_cfg)
        column_types = torch.as_tensor(column_types, device=device)
        types_present = torch.unique(column_types)
        self.group = torch.searchsorted(types_present, column_types[self.terrain_types])
        self.num_groups = types_present.numel()
        prior = torch.as_tensor(proportions, dtype=torch.float, device=device)[types_present]
        self.group_prior = prior / prior.sum()

        # Outcome history of each configuration (ring buffer of the last history_length episodes)
        self.outcomes = torch.zeros(self.num_configs, self.history_length, device=device)
        self.num_outcomes = torch.zeros(self.num_configs, dtype=torch.long, device=device)

        # Configuration of the episode running in each env, and whether that episode has to be recorded
        self.env_config_ids = torch.zeros(num_envs, dtype=torch.long, device=device)
        self.env_record = torch.zeros(num_envs, dtype=torch.bool, device=device)

    def success_rates(self) -> torch.Tensor:
        """Measured success rate of each configuration (target success rate if never tried)."""
        counts = torch.clamp(self.num_outcomes, max=self.history_length)
        rates = self.outcomes.sum(dim=1) / torch.clamp(counts, min=1)
        return torch.where(counts > 0, rates, torch.full_like(rates, self.cfg.sgs_target_success))

    def effective_success_rates(self) -> torch.Tensor:
        """Success rates lifted by the level below: p_eff[l] = max(p[l], neighbor * p_eff[l - 1])."""
        p = self.success_rates()
        if self.cfg.sgs_neighbor <= 0.0:
            return p
        has_prev = self.prev >= 0
        p_eff = p.clone()
        for _ in range(self.num_rows - 1):
            lifted = self.cfg.sgs_neighbor * p_eff[self.prev.clamp(min=0)]
            p_eff = torch.where(has_prev, torch.maximum(p, lifted), p)
        return p_eff

    def sampling_probabilities(self) -> torch.Tensor:
        p = self.effective_success_rates()
        t, kappa, eps = self.cfg.sgs_target_success, self.cfg.sgs_kappa, self.cfg.sgs_eps
        w = torch.pow(p + eps, kappa * t) * torch.pow(1.0 - p + eps, kappa * (1.0 - t))
        logits = torch.log(torch.clamp(w, min=eps) + eps) / max(self.cfg.sgs_temperature, 1.0)
        # Softmax within each group, times the share of the group
        e = torch.exp(logits - logits.max())
        z = torch.zeros(self.num_groups, device=self.device).index_add_(0, self.group, e)
        return self.group_prior[self.group] * e / z[self.group]

    def record(self, env_ids: torch.Tensor, success: torch.Tensor, valid: torch.Tensor):
        """Store the outcome of the episodes that just ended in env_ids (only where valid)."""
        keep = valid & self.env_record[env_ids]
        if not torch.any(keep):
            return
        config_ids = self.env_config_ids[env_ids][keep]
        success = success[keep].float()

        # Several envs may end an episode of the same configuration at the same step: each gets its own slot
        config_ids, order = torch.sort(config_ids)
        success = success[order]
        unique_ids, counts = torch.unique_consecutive(config_ids, return_counts=True)
        group_start = torch.repeat_interleave(torch.cumsum(counts, dim=0) - counts, counts)
        rank = torch.arange(config_ids.numel(), device=self.device) - group_start
        slots = (self.num_outcomes[config_ids] + rank) % self.history_length
        self.outcomes[config_ids, slots] = success
        self.num_outcomes[unique_ids] += counts

    def sample(self, env_ids: torch.Tensor) -> torch.Tensor:
        """Draw a new configuration for each env in env_ids."""
        config_ids = torch.multinomial(self.sampling_probabilities(), env_ids.numel(), replacement=True)
        self.env_config_ids[env_ids] = config_ids
        return config_ids

    def spawn_yaw(self, config_ids: torch.Tensor) -> torch.Tensor:
        """Random yaw within the direction bin of each configuration."""
        width = 2.0 * math.pi / self.num_dirs
        return (self.directions[config_ids].float() + torch.rand(config_ids.numel(), device=self.device)) * width - math.pi

    def log(self) -> dict:
        p = self.success_rates()
        tried = self.num_outcomes > 0
        num_tried = max(tried.sum().item(), 1)
        level_probs = torch.zeros(self.num_rows, device=self.device).index_add_(
            0, self.terrain_levels, self.sampling_probabilities()
        )
        levels = torch.arange(self.num_rows, device=self.device, dtype=torch.float)
        return {
            "SGS/tried_configs_fraction": tried.float().mean().item(),
            "SGS/mean_success_rate": (p * tried).sum().item() / num_tried,
            "SGS/solved_configs_fraction": ((p > 0.9) & tried).sum().item() / num_tried,
            "SGS/unsolved_configs_fraction": ((p < 0.1) & tried).sum().item() / num_tried,
            # expected terrain level of the next sampled configuration (0 = easiest row)
            "SGS/mean_sampled_level": (level_probs * levels).sum().item(),
        }
