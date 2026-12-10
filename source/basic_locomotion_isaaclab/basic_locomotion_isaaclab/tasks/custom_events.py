# Copyright (c) 2022-2024, The Berkeley Humanoid Project Developers.
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import torch
import isaaclab.utils.math as math_utils
from typing import TYPE_CHECKING, Literal

from isaaclab.assets import Articulation
from isaaclab.managers import SceneEntityCfg
from isaaclab.envs.mdp.events import _randomize_prop_by_op

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedEnv



def randomize_joint_parameters(
    env: ManagerBasedEnv,
    env_ids: torch.Tensor | None,
    asset_cfg: SceneEntityCfg,
    friction_distribution_params: tuple[float, float] | None = None,
    armature_distribution_params: tuple[float, float] | None = None,
    lower_limit_distribution_params: tuple[float, float] | None = None,
    upper_limit_distribution_params: tuple[float, float] | None = None,
    operation: Literal["add", "scale", "abs"] = "abs",
    distribution: Literal["uniform", "log_uniform", "gaussian"] = "uniform",
):

    # extract the used quantities (to enable type-hinting)
    asset: Articulation = env.scene[asset_cfg.name]

    # resolve environment ids
    if env_ids is None:
        env_ids = torch.arange(env.scene.num_envs, device=asset.device)

    # resolve joint indices
    if asset_cfg.joint_ids == slice(None):
        joint_ids = slice(None)  # for optimization purposes
    else:
        joint_ids = torch.tensor(asset_cfg.joint_ids, dtype=torch.int, device=asset.device)

    if env_ids != slice(None) and joint_ids != slice(None):
        env_ids_for_slice = env_ids[:, None]
    else:
        env_ids_for_slice = env_ids

    # sample joint properties from the given ranges and set into the physics simulation
    # joint friction coefficient
    if friction_distribution_params is not None:
        friction_coeff = _randomize_prop_by_op(
            asset.data.default_joint_friction_coeff.clone(),
            friction_distribution_params,
            env_ids,
            joint_ids,
            operation=operation,
            distribution=distribution,
        )

        # ensure the friction coefficient is non-negative
        friction_coeff = torch.clamp(friction_coeff, min=0.0)

        # Always set static friction (indexed once)
        static_friction_coeff = friction_coeff[env_ids_for_slice, joint_ids]

        # Randomize raw tensors
        #dynamic_friction_coeff = _randomize_prop_by_op(
        #    asset.data.default_joint_dynamic_friction_coeff.clone(),
        #    friction_distribution_params,
        #    env_ids,
        #    joint_ids,
        #    operation=operation,
        #    distribution=distribution,
        #)
        viscous_friction_coeff = _randomize_prop_by_op(
            asset.data.default_joint_viscous_friction_coeff.clone(),
            friction_distribution_params,
            env_ids,
            joint_ids,
            operation=operation,
            distribution=distribution,
        )

        # Clamp to non-negative
        #dynamic_friction_coeff = torch.clamp(dynamic_friction_coeff, min=0.0)
        viscous_friction_coeff = torch.clamp(viscous_friction_coeff, min=0.0)

        # Ensure dynamic ≤ static (same shape before indexing)
        #dynamic_friction_coeff = torch.minimum(dynamic_friction_coeff, friction_coeff)

        # Index once at the end
        #dynamic_friction_coeff = dynamic_friction_coeff[env_ids_for_slice, joint_ids]
        viscous_friction_coeff = viscous_friction_coeff[env_ids_for_slice, joint_ids]


        # Newton exposes a single dry-friction value, while PhysX backends also
        # provide a separate dynamic-friction coefficient.
        if hasattr(asset, "write_joint_dynamic_friction_coefficient_to_sim_index"):
            asset.write_joint_friction_coefficient_to_sim_index(
                joint_friction_coeff=static_friction_coeff,
                joint_dynamic_friction_coeff=static_friction_coeff,
                joint_viscous_friction_coeff=viscous_friction_coeff,
                joint_ids=joint_ids,
                env_ids=env_ids,
            )
        else:
            asset.write_joint_friction_coefficient_to_sim_index(
                joint_friction_coeff=static_friction_coeff,
                joint_viscous_friction_coeff=viscous_friction_coeff,
                joint_ids=joint_ids,
                env_ids=env_ids,
            )

    # joint armature
    if armature_distribution_params is not None:
        armature = _randomize_prop_by_op(
            asset.data.default_joint_armature.clone(),
            armature_distribution_params,
            env_ids,
            joint_ids,
            operation=operation,
            distribution=distribution,
        )
        asset.write_joint_armature_to_sim_index(
            armature=armature[env_ids_for_slice, joint_ids], joint_ids=joint_ids, env_ids=env_ids
        )


def randomize_joint_friction_model(
    env: ManagerBasedEnv,
    env_ids: torch.Tensor | None,
    asset_cfg: SceneEntityCfg,
    friction_distribution_params: tuple[float, float] | None = None,
    armature_distribution_params: tuple[float, float] | None = None,
    first_order_delay_filter_distribution_params: tuple[float, float] | None = None,
    second_order_delay_filter_distribution_params: tuple[float, float] | None = None,
    operation: Literal["add", "scale", "abs"] = "abs",
    distribution: Literal["uniform", "log_uniform", "gaussian"] = "uniform",
):
    """
    Randomize the friction parameters used in joint friction model. 
    """
    # extract the used quantities (to enable type-hinting)
    asset: Articulation = env.scene[asset_cfg.name]

    # resolve environment ids
    if env_ids is None:
        env_ids = torch.arange(env.scene.num_envs, device=asset.device)

    # resolve joint indices
    if asset_cfg.joint_ids == slice(None):
        joint_ids = slice(None)  # for optimization purposes
    else:
        joint_ids = torch.tensor(asset_cfg.joint_ids, dtype=torch.int, device=asset.device)

    # sample joint properties from the given ranges and set into the physics simulation
    # -- friction
    if friction_distribution_params is not None:
        for actuator in asset.actuators.values():
            actuator_joint_ids = [joint_id in joint_ids for joint_id in actuator.joint_indices]
            if sum(actuator_joint_ids) > 0:
                friction = actuator.friction_static.to(asset.device).clone()
                friction = _randomize_prop_by_op(
                    friction, friction_distribution_params, env_ids, torch.arange(friction.shape[1]), operation=operation, distribution=distribution
                )[env_ids][:, actuator_joint_ids]
                actuator.friction_static[env_ids[:, None], actuator_joint_ids] = friction

                friction = actuator.friction_dynamic.to(asset.device).clone()
                friction = _randomize_prop_by_op(
                    friction, friction_distribution_params, env_ids, torch.arange(friction.shape[1]), operation=operation, distribution=distribution
                )[env_ids][:, actuator_joint_ids]
                actuator.friction_dynamic[env_ids[:, None], actuator_joint_ids] = friction

    if armature_distribution_params is not None:
        for actuator in asset.actuators.values():
            actuator_joint_ids = [joint_id in joint_ids for joint_id in actuator.joint_indices]
            if sum(actuator_joint_ids) > 0:
                armature = actuator.armature.to(asset.device).clone()
                armature = _randomize_prop_by_op(
                    armature, armature_distribution_params, env_ids, torch.arange(armature.shape[1]), operation=operation, distribution=distribution
                )[env_ids][:, actuator_joint_ids]
                actuator.armature[env_ids[:, None], actuator_joint_ids] = armature


def randomize_joint_delay_model(
    env: ManagerBasedEnv,
    env_ids: torch.Tensor | None,
    asset_cfg: SceneEntityCfg,
    friction_distribution_params: tuple[float, float] | None = None,
    armature_distribution_params: tuple[float, float] | None = None,
    first_order_delay_filter_distribution_params: tuple[float, float] | None = None,
    second_order_delay_filter_distribution_params: tuple[float, float] | None = None,
    operation: Literal["add", "scale", "abs"] = "abs",
    distribution: Literal["uniform", "log_uniform", "gaussian"] = "uniform",
):

    """
    Randomize the delay used in joint hydraulic model. 
    """
    # extract the used quantities (to enable type-hinting)
    asset: Articulation = env.scene[asset_cfg.name]

    # resolve environment ids
    if env_ids is None:
        env_ids = torch.arange(env.scene.num_envs, device=asset.device)

    # resolve joint indices
    if asset_cfg.joint_ids == slice(None):
        joint_ids = slice(None)  # for optimization purposes
    else:
        joint_ids = torch.tensor(asset_cfg.joint_ids, dtype=torch.int, device=asset.device)

    if first_order_delay_filter_distribution_params is not None:
        for actuator in asset.actuators.values():
            actuator_joint_ids = [joint_id in joint_ids for joint_id in actuator.joint_indices]
            if sum(actuator_joint_ids) > 0:
                first_order_delay_filter = actuator.first_order_delay_filter.to(asset.device).clone()
                first_order_delay_filter = _randomize_prop_by_op(
                    first_order_delay_filter, first_order_delay_filter_distribution_params, env_ids, torch.arange(first_order_delay_filter.shape[1]), operation=operation, distribution=distribution
                )[env_ids][:, actuator_joint_ids]
                actuator.first_order_delay_filter[env_ids[:, None], actuator_joint_ids] = first_order_delay_filter

    if second_order_delay_filter_distribution_params is not None:
        for actuator in asset.actuators.values():
            actuator_joint_ids = [joint_id in joint_ids for joint_id in actuator.joint_indices]
            if sum(actuator_joint_ids) > 0:
                second_order_delay_filter = actuator.second_order_delay_filter.to(asset.device).clone()
                second_order_delay_filter = _randomize_prop_by_op(
                    second_order_delay_filter, second_order_delay_filter_distribution_params, env_ids, torch.arange(second_order_delay_filter.shape[1]), operation=operation, distribution=distribution
                )[env_ids][:, actuator_joint_ids]
                actuator.second_order_delay_filter[env_ids[:, None], actuator_joint_ids] = second_order_delay_filter


def randomize_pace_actuator_delay(
    env: ManagerBasedEnv,
    env_ids: torch.Tensor | None,
    asset_cfg: SceneEntityCfg,
    min_delay: int = 0,
    max_delay: int | None = None,
):
    """Randomize integer delay (in simulation steps) for Pace actuators.

    The sampled delay is applied per-environment at reset through each actuator's
    ``update_time_lags`` method.
    """
    if min_delay < 0:
        raise ValueError(f"min_delay must be >= 0, got {min_delay}.")

    asset: Articulation = env.scene[asset_cfg.name]

    # If max_delay is not specified in the event params, use the maximum default
    # max_delay declared in the Pace actuator configs attached to this asset.
    if max_delay is None:
        inferred_max_delay = 0
        for actuator in asset.actuators.values():
            actuator_cfg = getattr(actuator, "cfg", None)
            actuator_max_delay = getattr(actuator_cfg, "max_delay", None)
            if actuator_max_delay is not None:
                inferred_max_delay = max(inferred_max_delay, int(actuator_max_delay))
        max_delay = inferred_max_delay

    if max_delay < min_delay:
        raise ValueError(f"max_delay must be >= min_delay, got [{min_delay}, {max_delay}].")

    if env_ids is None:
        env_ids = torch.arange(env.scene.num_envs, device=asset.device)

    if len(env_ids) == 0:
        return

    delays = torch.randint(
        low=min_delay,
        high=max_delay + 1,
        size=(len(env_ids),),
        dtype=torch.int,
        device=asset.device,
    )

    for actuator in asset.actuators.values():
        if hasattr(actuator, "update_time_lags"):
            actuator.update_time_lags(delays, env_ids)


def _sample_random_commands(self, env_ids: torch.Tensor | None = None) -> torch.Tensor:
    num_commands = self.num_envs if env_ids is None else env_ids.shape[0]
    commands = torch.empty(num_commands, self._commands.shape[1], device=self.device, dtype=self._commands.dtype)
    commands.uniform_(-1.0, 1.0)
    commands[:, 0] *= self.cfg.commands_cfg.commands_lin_vel_x_max
    commands[:, 1] *= self.cfg.commands_cfg.commands_lin_vel_y_max
    commands[:, 2] *= self.cfg.commands_cfg.commands_ang_vel_z_max
    return commands


def _sample_heading_modes(self, num_commands: int) -> torch.Tensor:
    # True: the yaw rate command comes from a desired heading (see _get_new_random_commands), False: random yaw rate
    return torch.rand(num_commands, device=self.device) < self.cfg.commands_cfg.commands_heading_envs_fraction


def _reset_heading_commands(self, env_ids: torch.Tensor, spawn_yaw: torch.Tensor):
    """At reset the desired heading is the spawn yaw (keep the travel direction, with SGS the sampled one)."""
    self._heading_mode[env_ids] = _sample_heading_modes(self, env_ids.shape[0])
    self._heading_target[env_ids] = spawn_yaw


def _get_new_random_commands(self, env_ids: torch.Tensor | None = None):
    if env_ids is not None:
        self._commands[env_ids, :3] = _sample_random_commands(self, env_ids)

    # Change direction while moving
    resample_time = self.episode_length_buf == self.max_episode_length - 400
    commands_resample = torch.zeros_like(self._commands)
    commands_resample[:, :3] = _sample_random_commands(self)[:, :3]
    self._commands[:, :3] = self._commands[:, :3] * ~resample_time.unsqueeze(1).expand(-1, 3) + commands_resample * resample_time.unsqueeze(1).expand(-1, 3)

    # Stop
    rest_time = torch.logical_and(
        self.episode_length_buf >= self.max_episode_length - 250,
        self.episode_length_buf < self.max_episode_length - 150
    )
    self._commands[:, :3] *= ~rest_time.unsqueeze(1).expand(-1, 3)

    # Move again
    resample_time_2 = self.episode_length_buf == self.max_episode_length - 150
    commands_resample_2 = torch.zeros_like(self._commands)
    commands_resample_2[:, :3] = _sample_random_commands(self)[:, :3]
    self._commands[:, :3] = self._commands[:, :3] * ~resample_time_2.unsqueeze(1).expand(-1, 3) + commands_resample_2 * resample_time_2.unsqueeze(1).expand(-1, 3)        

    # Heading mode: in some envs the yaw rate command is a proportional law on a desired heading (as the Isaac Lab
    # heading command). The heading is in the command, so turning away (e.g. to avoid the stairs) costs yaw tracking
    # reward for as long as the robot stays turned, not only while it turns, and the reward stays Markovian. Mode and
    # desired heading are resampled with the commands (the heading at reset is the spawn yaw, see _reset_heading_commands)
    resample_any = resample_time | resample_time_2
    if torch.any(resample_any):
        resample_ids = resample_any.nonzero(as_tuple=False).squeeze(-1)
        self._heading_mode[resample_ids] = _sample_heading_modes(self, resample_ids.numel())
        self._heading_target[resample_ids] = torch.empty(resample_ids.numel(), device=self.device).uniform_(-torch.pi, torch.pi)
    _, _, yaw = math_utils.euler_xyz_from_quat(self._robot.data.root_quat_w.torch)
    heading_error = math_utils.wrap_to_pi(self._heading_target - yaw)
    max_ang_vel_z = self.cfg.commands_cfg.commands_ang_vel_z_max
    heading_yaw_rate = torch.clamp(self.cfg.commands_cfg.commands_heading_stiffness * heading_error, -max_ang_vel_z, max_ang_vel_z)
    # not during the stop phase, where all the commands stay at zero
    self._commands[:, 2] = torch.where(self._heading_mode & ~rest_time, heading_yaw_rate, self._commands[:, 2])

    # Took some envs, and put to zero the vel
    num_fixed_envs = self.cfg.commands_cfg.num_standing_envs
    if self.num_envs > num_fixed_envs:
        fixed_env_ids = torch.arange(num_fixed_envs, device=self.device)
        self._commands[fixed_env_ids, :3] *= 0.0

    # Base pose commands depend on the velocity commands (active only while standing), so they are updated after them
    _get_new_random_base_pose_commands(self, env_ids)


def _sample_random_base_pose_commands(self, num_commands: int) -> torch.Tensor:
    # [height offset from cfg.rewards_cfg.desired_base_height, roll, pitch], uniform in +/- the cfg ranges
    ranges = torch.tensor(
        [
            self.cfg.commands_cfg.base_pose_commands_height_range,
            self.cfg.commands_cfg.base_pose_commands_roll_range,
            self.cfg.commands_cfg.base_pose_commands_pitch_range,
        ],
        device=self.device,
    )
    commands = torch.empty(num_commands, 3, device=self.device).uniform_(-1.0, 1.0) * ranges
    # Some envs get the nominal pose, so standing still at the nominal pose is still learned
    is_nominal = torch.rand(num_commands, 1, device=self.device) < self.cfg.commands_cfg.base_pose_commands_zero_prob
    return commands * ~is_nominal


def _get_new_random_base_pose_commands(self, env_ids: torch.Tensor | None = None):
    if not self._use_base_pose_commands:
        return

    # Resample at reset and periodically during the episode
    if env_ids is not None:
        self._base_pose_commands_sampled[env_ids] = _sample_random_base_pose_commands(self, env_ids.shape[0])
    resample_interval = max(int(round(self.cfg.commands_cfg.base_pose_commands_resample_time_s / self.step_dt)), 1)
    resample = (self.episode_length_buf % resample_interval == 0) & (self.episode_length_buf > 0)
    resample_ids = resample.nonzero(as_tuple=False).squeeze(-1)
    if resample_ids.numel() > 0:
        self._base_pose_commands_sampled[resample_ids] = _sample_random_base_pose_commands(self, resample_ids.numel())

    # The pose is commanded only while standing, while walking it is always zero
    is_standing = torch.norm(self._commands[:, :3], dim=1) <= 0.01
    self._base_pose_commands[:] = self._base_pose_commands_sampled * is_standing.unsqueeze(1)