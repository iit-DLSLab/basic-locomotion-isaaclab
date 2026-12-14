"""Terrain curriculum of the rough envs: "velocity" (level up/down from the velocity tracking error) or "sgs"
(Success-Guided Sampling of the terrain tile and of the travel direction, see sgs.py).

The curriculum manager runs the term at every reset before the reset events, so the term can record the outcome of
the episodes that just ended and set the env origins (and, with SGS, the spawn yaw read by
events.reset_root_state_locomotion) of the next ones. Both need the terrain generated as a curriculum (rows = levels,
cols = types): the env cfg sets terrain_generator.curriculum when the term is active.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import torch

from isaaclab.managers import CurriculumTermCfg, ManagerTermBase
from isaaclab.utils import configclass

from .sgs import SuccessGuidedSampler
from .utils import resolve_env_ids

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


@configclass
class SgsCfg:
    """Parameters of Success-Guided Sampling (same names as the CurriculumCfg of the direct env)."""

    sgs_num_directions: int = 4
    """Travel direction bins (spawn yaw): configurations = rows x cols x directions of the terrain."""
    sgs_history_length: int = 16
    """Outcomes kept for each configuration."""
    sgs_target_success: float = 0.66
    sgs_kappa: float = 5.0
    sgs_temperature: float = 2.0
    sgs_eps: float = 1e-8
    sgs_neighbor: float = 0.25
    sgs_success_max_lin_vel_error_percent: float = 35.0
    """An episode is a success if the robot does not fall, its linear velocity L1 error stays below this [%] ..."""
    sgs_success_max_ang_vel_z_error: float = 0.25
    """... and its mean yaw rate error below this [rad/s] (turning away is not a success)."""


class terrain_curriculum(ManagerTermBase):
    """See the module docstring. Logged as Curriculum/<term name>/terrain_levels and, with SGS, .../SGS/..."""

    def __init__(self, cfg: CurriculumTermCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.mode = cfg.params["mode"]
        if self.mode not in ("velocity", "sgs"):
            raise ValueError(f"Unknown terrain curriculum: {self.mode}")
        self.terrain = env.scene.terrain
        generator_cfg = self.terrain.cfg.terrain_generator
        if generator_cfg is None or not generator_cfg.curriculum:
            raise ValueError("The terrain curriculum needs a terrain generator with curriculum=True")
        self.sgs = None
        if self.mode == "sgs":
            self.sgs = SuccessGuidedSampler(
                cfg.params["sgs_cfg"], env.num_envs, self.terrain.terrain_origins, generator_cfg, env.device
            )

    def spawn_yaw(self, env_ids: torch.Tensor) -> torch.Tensor | None:
        """Yaw of the travel direction sampled by SGS for the new episodes (None without SGS)."""
        if self.sgs is None:
            return None
        return self.sgs.spawn_yaw(self.sgs.env_config_ids[env_ids])

    def __call__(
        self,
        env: ManagerBasedRLEnv,
        env_ids,
        mode: str = "velocity",
        command_name: str = "base_velocity",
        velocity_move_up_error_percent: float = 20.0,
        velocity_move_down_error_percent: float = 50.0,
        sgs_cfg: SgsCfg | None = None,
    ) -> dict[str, float]:
        ids = resolve_env_ids(env, env_ids)
        command = env.command_manager.get_term(command_name)
        has_linear = command.has_linear_commands(ids)
        lin_vel_error_percent = command.lin_vel_l1_error_percent(ids)

        if self.mode == "velocity":
            move_up = has_linear & (lin_vel_error_percent < velocity_move_up_error_percent)
            move_down = has_linear & (lin_vel_error_percent > velocity_move_down_error_percent)
            self.terrain.update_env_origins(ids, move_up, move_down)
        else:
            # Record the outcome of the episodes that just ended, the always standing envs excluded
            terminated = env.termination_manager.terminated[ids]
            success = (
                ~terminated
                & (~has_linear | (lin_vel_error_percent < sgs_cfg.sgs_success_max_lin_vel_error_percent))
                & (command.ang_vel_z_l1_error(ids) < sgs_cfg.sgs_success_max_ang_vel_z_error)
            )
            valid = ~command.standing_envs[ids]
            self.sgs.record(ids, success, valid)

            # New configuration (terrain tile, travel direction). After a reset of all the envs the episode lengths
            # are randomized by the runner, so those episodes are not recorded
            config_ids = self.sgs.sample(ids)
            self.sgs.env_record[ids] = len(ids) != env.num_envs
            levels = self.sgs.terrain_levels[config_ids]
            types = self.sgs.terrain_types[config_ids]
            self.terrain.terrain_levels[ids] = levels
            self.terrain.terrain_types[ids] = types
            self.terrain.env_origins[ids] = self.terrain.terrain_origins[levels, types]

        log = {"terrain_levels": torch.mean(self.terrain.terrain_levels.float()).item()}
        if self.sgs is not None:
            log.update(self.sgs.log())
        return log
