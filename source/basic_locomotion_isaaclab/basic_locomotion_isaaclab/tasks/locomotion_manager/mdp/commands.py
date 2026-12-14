"""Command terms of the locomotion env: base velocity, base pose (while standing) and gait (clock of the legs).

They reproduce the command logic of the direct env (locomotion_direct/mdp/events.py):
- base velocity: uniform in +/- the ranges at reset, a new command 400 steps before the time out, a stop from 250 to
  150 steps before it, then a new command; some envs track a desired heading (the yaw rate is a P law on the heading
  error), and the first ``num_standing_envs`` envs always stand;
- base pose: height offset, roll and pitch, only while standing (zero while walking);
- gait: phase of each leg, advanced at a step frequency that ramps with the commanded speed and held at the phase
  offset while standing. The command is the clock [sin(2 pi phase), cos(2 pi phase)] of the four legs.

The command manager updates the terms in the order of the cfg: base_velocity must come before base_pose and gait.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import MISSING
from typing import TYPE_CHECKING

import torch

import isaaclab.utils.math as math_utils
from isaaclab.managers import CommandTerm, CommandTermCfg
from isaaclab.utils import configclass

from .utils import resolve_env_ids, t

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv

# The commands are resampled by the episode schedule, never by the time-based resampling of the command manager
NO_TIME_RESAMPLING = (1.0e9, 1.0e9)


class LocomotionVelocityCommand(CommandTerm):
    """Base velocity command (vx, vy, yaw rate) in the base frame, see the module docstring.

    It also accumulates the episode tracking errors used by the terrain curriculum and logs them at reset
    (``Metrics/base_velocity/lin_vel_l1_error_percent`` and ``.../ang_vel_z_l1_error``).
    """

    cfg: LocomotionVelocityCommandCfg

    def __init__(self, cfg: LocomotionVelocityCommandCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.robot = env.scene[cfg.asset_name]
        self.vel_command_b = torch.zeros(self.num_envs, 3, device=self.device)
        self.heading_mode = torch.zeros(self.num_envs, dtype=torch.bool, device=self.device)
        self.heading_target = torch.zeros(self.num_envs, device=self.device)
        self.standing_envs = torch.zeros(self.num_envs, dtype=torch.bool, device=self.device)
        if self.num_envs > cfg.num_standing_envs:
            self.standing_envs[: cfg.num_standing_envs] = True
        self._ranges = torch.tensor([cfg.lin_vel_x_max, cfg.lin_vel_y_max, cfg.ang_vel_z_max], device=self.device)

        # Episode sums of the tracking errors. Accumulating the L1 error and the command magnitude gives a stable
        # episode-level percentage even when the commands are small
        self.lin_vel_l1_error_sum = torch.zeros(self.num_envs, device=self.device)
        self.lin_vel_command_l1_sum = torch.zeros(self.num_envs, device=self.device)
        self.ang_vel_z_l1_error_sum = torch.zeros(self.num_envs, device=self.device)
        self.error_steps = torch.zeros(self.num_envs, device=self.device)

    def __str__(self) -> str:
        return (
            "LocomotionVelocityCommand:\n"
            f"\tRanges (+/-): vx {self.cfg.lin_vel_x_max}, vy {self.cfg.lin_vel_y_max}, wz {self.cfg.ang_vel_z_max}\n"
            f"\tHeading envs fraction: {self.cfg.heading_envs_fraction}\n"
            f"\tStanding envs: {int(self.standing_envs.sum())}"
        )

    @property
    def command(self) -> torch.Tensor:
        return self.vel_command_b

    # Episode metrics (read by the terrain curriculum before the reset of the command) -------------------------------

    def has_linear_commands(self, env_ids: torch.Tensor) -> torch.Tensor:
        return self.lin_vel_command_l1_sum[env_ids] > 0.0

    def lin_vel_l1_error_percent(self, env_ids: torch.Tensor) -> torch.Tensor:
        return 100.0 * self.lin_vel_l1_error_sum[env_ids] / torch.clamp(self.lin_vel_command_l1_sum[env_ids], min=1.0e-6)

    def ang_vel_z_l1_error(self, env_ids: torch.Tensor) -> torch.Tensor:
        return self.ang_vel_z_l1_error_sum[env_ids] / torch.clamp(self.error_steps[env_ids], min=1.0)

    def reset(self, env_ids: Sequence[int] | None = None) -> dict[str, float]:
        ids = resolve_env_ids(self._env, env_ids)
        has_linear = self.has_linear_commands(ids)
        extras = {
            "lin_vel_l1_error_percent": (
                torch.sum(self.lin_vel_l1_error_percent(ids) * has_linear) / torch.clamp(has_linear.sum(), min=1)
            ).item(),
            "ang_vel_z_l1_error": torch.mean(self.ang_vel_z_l1_error(ids)).item() if len(ids) > 0 else 0.0,
        }
        self.lin_vel_l1_error_sum[ids] = 0.0
        self.lin_vel_command_l1_sum[ids] = 0.0
        self.ang_vel_z_l1_error_sum[ids] = 0.0
        self.error_steps[ids] = 0.0
        extras.update(super().reset(env_ids))
        return extras

    # Implementation ---------------------------------------------------------------------------------------------------

    def _sample(self, num: int) -> torch.Tensor:
        return torch.empty(num, 3, device=self.device).uniform_(-1.0, 1.0) * self._ranges

    def _sample_heading_modes(self, num: int) -> torch.Tensor:
        return torch.rand(num, device=self.device) < self.cfg.heading_envs_fraction

    def _update_metrics(self):
        command = self.vel_command_b
        lin_vel_b = t(self.robot.data.root_lin_vel_b)
        ang_vel_b = t(self.robot.data.root_ang_vel_b)
        lin_vel_command_l1 = torch.sum(torch.abs(command[:, :2]), dim=1)
        tracks_linear_command = lin_vel_command_l1 > 0.01
        lin_vel_l1_error = torch.sum(torch.abs(command[:, :2] - lin_vel_b[:, :2]), dim=1)
        self.lin_vel_l1_error_sum += lin_vel_l1_error * tracks_linear_command
        self.lin_vel_command_l1_sum += lin_vel_command_l1 * tracks_linear_command
        self.ang_vel_z_l1_error_sum += torch.abs(command[:, 2] - ang_vel_b[:, 2])
        self.error_steps += 1.0

    def _resample_command(self, env_ids: Sequence[int]):
        ids = resolve_env_ids(self._env, env_ids)
        self.vel_command_b[ids] = self._sample(len(ids))
        # The desired heading of the heading mode starts at the spawn yaw (the root state is reset before the commands)
        self.heading_mode[ids] = self._sample_heading_modes(len(ids))
        _, _, yaw = math_utils.euler_xyz_from_quat(t(self.robot.data.root_quat_w)[ids])
        self.heading_target[ids] = yaw
        # As in the direct env, the schedule and the constraints are applied right away. The env resets the episode
        # length after the command manager: the reset envs are at the start of their new episode
        self._update_command(reset_ids=ids)

    def _update_command(self, reset_ids: torch.Tensor | None = None):
        episode_length = self._env.episode_length_buf
        if reset_ids is not None:
            episode_length = episode_length.clone()
            episode_length[reset_ids] = 0
        max_episode_length = self._env.max_episode_length

        # Change direction while moving, stop, move again
        resample_1 = episode_length == max_episode_length - 400
        rest = (episode_length >= max_episode_length - 250) & (episode_length < max_episode_length - 150)
        resample_2 = episode_length == max_episode_length - 150
        resample_ids = (resample_1 | resample_2).nonzero(as_tuple=False).squeeze(-1)
        if resample_ids.numel() > 0:
            self.vel_command_b[resample_ids] = self._sample(resample_ids.numel())
            self.heading_mode[resample_ids] = self._sample_heading_modes(resample_ids.numel())
            self.heading_target[resample_ids] = torch.empty(resample_ids.numel(), device=self.device).uniform_(
                -math.pi, math.pi
            )
        self.vel_command_b[rest] = 0.0

        # Heading mode: the yaw rate is a P law on the heading error, so that turning away from the commanded
        # direction costs yaw tracking reward for as long as the robot stays turned (not during the stop)
        _, _, yaw = math_utils.euler_xyz_from_quat(t(self.robot.data.root_quat_w))
        heading_error = math_utils.wrap_to_pi(self.heading_target - yaw)
        heading_yaw_rate = torch.clamp(
            self.cfg.heading_stiffness * heading_error, -self.cfg.ang_vel_z_max, self.cfg.ang_vel_z_max
        )
        self.vel_command_b[:, 2] = torch.where(self.heading_mode & ~rest, heading_yaw_rate, self.vel_command_b[:, 2])

        # Always standing envs
        self.vel_command_b[self.standing_envs] = 0.0


@configclass
class LocomotionVelocityCommandCfg(CommandTermCfg):
    """Configuration of :class:`LocomotionVelocityCommand`."""

    class_type: type = LocomotionVelocityCommand
    resampling_time_range: tuple[float, float] = NO_TIME_RESAMPLING

    asset_name: str = "robot"

    lin_vel_x_max: float = MISSING
    """Each command is sampled uniformly in [-max, max] [m/s]."""
    lin_vel_y_max: float = MISSING
    ang_vel_z_max: float = MISSING
    """[rad/s], also the clip of the yaw rate of the heading mode."""

    num_standing_envs: int = 500
    """The first num_standing_envs envs always get a zero command (they are not recorded by SGS)."""

    heading_envs_fraction: float = 0.5
    """Fraction of the commands whose yaw rate comes from a desired heading."""
    heading_stiffness: float = 0.5
    """[1/s] wz = clip(stiffness * wrap(heading_des - yaw), +/- ang_vel_z_max)."""


class BasePoseCommand(CommandTerm):
    """Base pose command: height offset (from the desired base height), roll and pitch.

    A new pose is sampled at reset and every ``resample_time_s``, and it is active only while the velocity command
    is zero (zero while walking).
    """

    cfg: BasePoseCommandCfg

    def __init__(self, cfg: BasePoseCommandCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.sampled = torch.zeros(self.num_envs, 3, device=self.device)
        self.pose_command = torch.zeros(self.num_envs, 3, device=self.device)
        self._ranges = torch.tensor([cfg.height_range, cfg.roll_range, cfg.pitch_range], device=self.device)
        self._resample_interval = max(int(round(cfg.resample_time_s / env.step_dt)), 1)

    @property
    def command(self) -> torch.Tensor:
        return self.pose_command

    def _sample(self, num: int) -> torch.Tensor:
        commands = torch.empty(num, 3, device=self.device).uniform_(-1.0, 1.0) * self._ranges
        # Some envs get the nominal pose, so standing still at the nominal pose is still learned
        is_nominal = torch.rand(num, 1, device=self.device) < self.cfg.zero_prob
        return commands * ~is_nominal

    def _update_metrics(self):
        pass

    def _resample_command(self, env_ids: Sequence[int]):
        ids = resolve_env_ids(self._env, env_ids)
        self.sampled[ids] = self._sample(len(ids))
        self._update_command()

    def _update_command(self):
        episode_length = self._env.episode_length_buf
        resample = (episode_length % self._resample_interval == 0) & (episode_length > 0)
        resample_ids = resample.nonzero(as_tuple=False).squeeze(-1)
        if resample_ids.numel() > 0:
            self.sampled[resample_ids] = self._sample(resample_ids.numel())
        velocity = self._env.command_manager.get_command(self.cfg.velocity_command_name)
        is_standing = torch.norm(velocity[:, :3], dim=1) <= 0.01
        self.pose_command[:] = self.sampled * is_standing.unsqueeze(1)


@configclass
class BasePoseCommandCfg(CommandTermCfg):
    """Configuration of :class:`BasePoseCommand`."""

    class_type: type = BasePoseCommand
    resampling_time_range: tuple[float, float] = NO_TIME_RESAMPLING

    velocity_command_name: str = "base_velocity"
    height_range: float = 0.10
    """+/- [m] around the desired base height."""
    roll_range: float = 0.349
    """+/- [rad]."""
    pitch_range: float = 0.349
    """+/- [rad]."""
    resample_time_s: float = 3.0
    zero_prob: float = 0.2
    """Probability of sampling the nominal pose (all zeros)."""


class GaitCommand(CommandTerm):
    """Desired gait: phase of each leg in [0, 1), in stance while phase < duty factor.

    The command is the clock of the legs, [sin(2 pi phase) FL..RR, cos(2 pi phase) FL..RR], continuous at the wrap.
    """

    cfg: GaitCommandCfg

    def __init__(self, cfg: GaitCommandCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.phase_offset = torch.tensor(cfg.phase_offset, device=self.device).repeat(self.num_envs, 1) % 1.0
        self.phase = self.phase_offset.clone()
        self.step_freq = torch.full((self.num_envs, 1), cfg.step_freq, device=self.device)
        self.duty_factor = torch.tensor(cfg.duty_factor, device=self.device)

    @property
    def command(self) -> torch.Tensor:
        return torch.cat((torch.sin(2.0 * math.pi * self.phase), torch.cos(2.0 * math.pi * self.phase)), dim=1)

    @property
    def in_stance(self) -> torch.Tensor:
        """Desired contact of each leg."""
        return self.phase < self.duty_factor

    def _update_metrics(self):
        pass

    def _resample_command(self, env_ids: Sequence[int]):
        ids = resolve_env_ids(self._env, env_ids)
        self.phase[ids] = self.phase_offset[ids]

    def _update_command(self):
        velocity = self._env.command_manager.get_command(self.cfg.velocity_command_name)
        # Step frequency: step_freq below step_freq_vel_norm_low, step_freq_max above step_freq_vel_norm_high
        cmd_lin_vel_xy_norm = torch.norm(velocity[:, :2], dim=1, keepdim=True)
        ramp = (cmd_lin_vel_xy_norm - self.cfg.step_freq_vel_norm_low) / (
            self.cfg.step_freq_vel_norm_high - self.cfg.step_freq_vel_norm_low
        )
        ramp = torch.clamp(ramp, 0.0, 1.0)
        self.step_freq = self.cfg.step_freq + ramp * (self.cfg.step_freq_max - self.cfg.step_freq)

        self.phase = (self.phase + self._env.step_dt * self.step_freq) % 1.0
        # While standing the phase is held at the offset, so walking always starts from the same point of the cycle
        should_move = torch.norm(velocity[:, :3], dim=1) > 0.01
        self.phase = torch.where(should_move.unsqueeze(1), self.phase, self.phase_offset)


@configclass
class GaitCommandCfg(CommandTermCfg):
    """Configuration of :class:`GaitCommand`. Defaults: trot."""

    class_type: type = GaitCommand
    resampling_time_range: tuple[float, float] = NO_TIME_RESAMPLING

    velocity_command_name: str = "base_velocity"
    step_freq: float = 1.4
    """[Hz] at (and below) step_freq_vel_norm_low."""
    step_freq_max: float = 2.0
    """[Hz] at (and above) step_freq_vel_norm_high."""
    step_freq_vel_norm_low: float = 0.0
    step_freq_vel_norm_high: float = 0.6
    duty_factor: float = 0.65
    phase_offset: list[float] = [0.0, 0.5, 0.5, 0.0]
    """FL, FR, RL, RR."""
