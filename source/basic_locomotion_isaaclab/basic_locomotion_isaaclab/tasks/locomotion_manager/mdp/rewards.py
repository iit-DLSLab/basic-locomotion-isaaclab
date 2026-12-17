"""Reward terms of the locomotion env.

Each term returns the unscaled reward: the reward manager multiplies it by the weight of the term and by step_dt.
Terms with weight 0 are not computed.

Common parameters:
- ``asset_cfg``: the robot, with ``body_names`` = the feet (FL, FR, RL, RR, preserve_order=True) where per-foot;
- ``sensor_cfg``: the contact sensor, with ``body_names`` = the feet (or the bodies of the term);
- ``command_name``: the base velocity command. The gait (phase, step frequency, duty factor) is the "gait" command;
- ``foot_radius``: radius of the foot collision sphere [m] (the foot body is its center);
- swing height terms: ``desired_feet_height`` (swing height of the foot bottom [m]), ``terrain_height_half_size``
  (the terrain under a foot is the mean of the foot scanner rays within this distance [m]), ``obstacle_clearance``
  (raise the swing height by the obstacle ahead of the foot) and ``obstacle_max_height`` (its clamp [m]);
- edge terms: ``edge_height_threshold``, the height jump between two cells of the edge height grid that is an edge [m].
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import torch

import isaaclab.utils.math as math_utils
from isaaclab.managers import ManagerTermBase, RewardTermCfg, SceneEntityCfg

from . import terrain_utils
from .utils import FOOT_SCANNERS, base_pose_command, feet_contacts, is_moving, t

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


# Base tracking --------------------------------------------------------------------------------------------------------


def track_height_exp(
    env: ManagerBasedRLEnv, desired_base_height: float, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
    sensor_name: str = "pose_height_scanner",
) -> torch.Tensor:
    """Base height above the terrain under it, desired_base_height plus the base pose command offset."""
    robot = env.scene[asset_cfg.name]
    terrain_height = terrain_utils.terrain_height_under_base(env.scene.sensors[sensor_name])
    desired_base_height = desired_base_height + base_pose_command(env)[:, 0]
    height_error = torch.square(desired_base_height + terrain_height - t(robot.data.root_pos_w)[:, 2])
    return torch.exp(-height_error / 0.01)


def track_lin_vel_xy_exp(
    env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"), command_name: str = "base_velocity"
):
    robot = env.scene[asset_cfg.name]
    command = env.command_manager.get_command(command_name)
    error = torch.sum(torch.square(command[:, :2] - t(robot.data.root_lin_vel_b)[:, :2]), dim=1)
    return torch.exp(-error / 0.1)


def track_ang_vel_z_exp(
    env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"), command_name: str = "base_velocity"
):
    robot = env.scene[asset_cfg.name]
    error = torch.square(env.command_manager.get_command(command_name)[:, 2] - t(robot.data.root_ang_vel_b)[:, 2])
    return torch.exp(-error / 0.1)


def lin_vel_z_l2(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot")) -> torch.Tensor:
    return torch.square(t(env.scene[asset_cfg.name].data.root_lin_vel_b)[:, 2])


def ang_vel_xy_l2(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot")) -> torch.Tensor:
    return torch.sum(torch.square(t(env.scene[asset_cfg.name].data.root_ang_vel_b)[:, :2]), dim=1)


def track_orientation_l2(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
    sensor_name: str = "pose_height_scanner",
) -> torch.Tensor:
    """Base roll and pitch error w.r.t. the terrain pitch (plus the base pose command roll and pitch)."""
    robot = env.scene[asset_cfg.name]
    terrain_pitch = terrain_utils.terrain_pitch(env.scene.sensors[sensor_name], env.device)
    roll, pitch, _ = math_utils.euler_xyz_from_quat(t(robot.data.root_quat_w))
    roll = torch.atan2(torch.sin(roll), torch.cos(roll))
    pitch = torch.atan2(torch.sin(pitch), torch.cos(pitch))
    pose_command = base_pose_command(env)
    desired_roll = pose_command[:, 1]
    desired_pitch = terrain_pitch + pose_command[:, 2]
    return torch.square(desired_pitch - pitch) + torch.square(desired_roll - roll)


# Contacts and actions -------------------------------------------------------------------------------------------------


def undesired_contacts(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg, threshold: float = 1.0) -> torch.Tensor:
    """Number of the bodies of sensor_cfg in contact (base, hips, thighs, calves)."""
    return torch.sum(feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids, threshold), dim=1)


def action_rate_l2(env: ManagerBasedRLEnv, action_name: str = "joint_pos") -> torch.Tensor:
    action = env.action_manager.get_term(action_name)
    return torch.sum(torch.square(action.raw_actions - action.prev_actions), dim=1)


def action_smoothness_l2(env: ManagerBasedRLEnv, action_name: str = "joint_pos") -> torch.Tensor:
    action = env.action_manager.get_term(action_name)
    return torch.sum(torch.square(action.raw_actions - 2 * action.prev_actions + action.prev_prev_actions), dim=1)


# Joints ---------------------------------------------------------------------------------------------------------------


def joint_deviation_l2(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg) -> torch.Tensor:
    """Squared deviation of the joints of asset_cfg from their default positions (hips, thighs or calves)."""
    robot = env.scene[asset_cfg.name]
    joint_pos = t(robot.data.joint_pos)[:, asset_cfg.joint_ids]
    default_joint_pos = t(robot.data.default_joint_pos)[:, asset_cfg.joint_ids]
    return torch.sum(torch.square(joint_pos - default_joint_pos), dim=1)


def joint_acc_l2(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot")) -> torch.Tensor:
    return torch.sum(torch.square(t(env.scene[asset_cfg.name].data.joint_acc)), dim=1)


def joint_torques_l2(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot")) -> torch.Tensor:
    return torch.sum(torch.square(t(env.scene[asset_cfg.name].data.applied_torque)), dim=1)


def joint_power_l1(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot")) -> torch.Tensor:
    """Mechanical power of the joints, sum of |torque * velocity| [W]."""
    robot = env.scene[asset_cfg.name]
    return torch.sum(torch.abs(t(robot.data.applied_torque) * t(robot.data.joint_vel)), dim=1)


# Feet: timing ---------------------------------------------------------------------------------------------------------


def feet_air_time(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg, command_name: str = "base_velocity") -> torch.Tensor:
    """Reward the stance and swing durations up to the ones of the gait, then an increasingly steep penalty."""
    gait_term = env.command_manager.get_term("gait")
    step_period = 1.0 / gait_term.step_freq
    desired_contact_time = gait_term.duty_factor * step_period
    desired_air_time = (1.0 - gait_term.duty_factor) * step_period

    contact_sensor = env.scene.sensors[sensor_cfg.name]
    current_air_time = t(contact_sensor.data.current_air_time)[:, sensor_cfg.body_ids]
    current_contact_time = t(contact_sensor.data.current_contact_time)[:, sensor_cfg.body_ids]
    in_contact = current_contact_time > 0.0
    current_time = torch.where(in_contact, current_contact_time, current_air_time)
    desired_time = torch.where(
        in_contact, desired_contact_time.expand_as(current_time), desired_air_time.expand_as(current_time)
    )

    bounded_reward = torch.clamp(current_time / desired_time, max=1.0)
    excess_ratio = torch.clamp((current_time - desired_time) / desired_time, min=0.0)
    excess_penalty = 1.0 * torch.expm1(torch.clamp(2.0 * excess_ratio, max=20.0))
    feet_reward = torch.clamp(bounded_reward - excess_penalty, min=-1.0, max=1.0)
    return torch.sum(feet_reward, dim=1) * is_moving(env, command_name)


def feet_air_time_variance(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg) -> torch.Tensor:
    contact_sensor = env.scene.sensors[sensor_cfg.name]
    last_air_time = torch.clip(t(contact_sensor.data.last_air_time)[:, sensor_cfg.body_ids], max=0.5)
    last_contact_time = torch.clip(t(contact_sensor.data.last_contact_time)[:, sensor_cfg.body_ids], max=0.5)
    air_var = torch.sum(torch.square(last_air_time - last_air_time.mean(dim=1, keepdim=True)), dim=1)
    contact_var = torch.sum(torch.square(last_contact_time - last_contact_time.mean(dim=1, keepdim=True)), dim=1)
    return (air_var + contact_var) / 3.0


def periodic_contact_suggestion(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg, command_name: str = "base_velocity"):
    """Fraction of the feet whose contact matches the one of the gait, while walking."""
    contacts = feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids)
    in_stance = env.command_manager.get_term("gait").in_stance
    matches = torch.sum(in_stance * contacts, dim=1) + torch.sum(~in_stance * ~contacts, dim=1)
    return matches * is_moving(env, command_name) / 4.0


def stance_contact_suggestion(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg, command_name: str = "base_velocity"):
    """Fraction of the feet in contact, while standing."""
    contacts = feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids)
    return torch.sum(contacts, dim=1) * ~is_moving(env, command_name) / 4.0


def feet_min_stance_contacts(
    env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg, max_feet_in_air: int = 2, grace: float = 0.0
) -> torch.Tensor:
    """Number of feet in the air beyond max_feet_in_air (1 for a crawl, 2 for a trot). A foot counts as in the air
    after ``grace`` seconds, so the short swing hand-over overlaps of a crawl are not penalized."""
    air_time = t(env.scene.sensors[sensor_cfg.name].data.current_air_time)[:, sensor_cfg.body_ids]
    return torch.clamp(torch.sum(air_time > grace, dim=1) - max_feet_in_air, min=0).float()


# Feet: swing height ---------------------------------------------------------------------------------------------------


def _feet_z_target_error(robot, feet_ids, feet_terrain_height, feet_z_desired, foot_radius):
    """Error of the foot bottom from the desired swing height above the terrain (higher is penalized 5 times less)."""
    error = feet_z_desired + feet_terrain_height + foot_radius - t(robot.data.body_pos_w)[:, feet_ids, 2]
    error = torch.where(error < 0.0, error * 0.2, error)
    return torch.minimum(torch.abs(error), feet_z_desired)


def _feet_terrain_and_obstacle(
    env, robot, feet_ids, terrain_height_half_size, obstacle_clearance, obstacle_max_height, scanner_names
):
    """Terrain height under each foot and height of the obstacle ahead of it (zero without obstacle_clearance)."""
    feet_terrain_height = terrain_utils.feet_terrain_heights(env, terrain_height_half_size, scanner_names)
    obstacle = terrain_utils.feet_clearance_obstacle(
        env, robot, feet_ids, feet_terrain_height, obstacle_clearance, obstacle_max_height, scanner_names
    )
    return feet_terrain_height, obstacle


def feet_height_clearance_aperiodic(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    desired_feet_height: float,
    foot_radius: float,
    terrain_height_half_size: float,
    obstacle_clearance: bool,
    obstacle_max_height: float,
    scanner_names=FOOT_SCANNERS,
    command_name: str = "base_velocity",
) -> torch.Tensor:
    """Feet at the swing height while moving (weighted by the foot velocity), without the gait."""
    robot = env.scene[asset_cfg.name]
    feet_terrain_height, obstacle = _feet_terrain_and_obstacle(
        env, robot, asset_cfg.body_ids, terrain_height_half_size, obstacle_clearance, obstacle_max_height, scanner_names
    )
    feet_z_desired = desired_feet_height + obstacle
    error = _feet_z_target_error(robot, asset_cfg.body_ids, feet_terrain_height, feet_z_desired, foot_radius)
    foot_velocity_tanh = torch.tanh(2.0 * torch.norm(t(robot.data.body_lin_vel_w)[:, asset_cfg.body_ids, :2], dim=2))
    return torch.exp(-torch.sum(error * foot_velocity_tanh, dim=1) / 0.01) * is_moving(env, command_name)


def feet_height_clearance_periodic(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    desired_feet_height: float,
    foot_radius: float,
    terrain_height_half_size: float,
    obstacle_clearance: bool,
    obstacle_max_height: float,
    scanner_names=FOOT_SCANNERS,
    command_name: str = "base_velocity",
) -> torch.Tensor:
    """Feet at the swing height during the swing phase of the gait."""
    robot = env.scene[asset_cfg.name]
    feet_terrain_height, obstacle = _feet_terrain_and_obstacle(
        env, robot, asset_cfg.body_ids, terrain_height_half_size, obstacle_clearance, obstacle_max_height, scanner_names
    )
    feet_z_desired = desired_feet_height + obstacle
    error = _feet_z_target_error(robot, asset_cfg.body_ids, feet_terrain_height, feet_z_desired, foot_radius)
    in_swing = ~env.command_manager.get_term("gait").in_stance
    return torch.sum(torch.exp(-error / 0.01) * in_swing, dim=1) * is_moving(env, command_name)


class feet_height_clearance_mujoco(ManagerTermBase):
    """Peak height of each swing (the max over the swing, not the current height) w.r.t. the desired swing height,
    raised by the highest obstacle met ahead of the foot during the swing. With ``periodic`` the swing is the one of
    the gait, otherwise the measured one (no contact)."""

    def __init__(self, cfg: RewardTermCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.swing_peak = torch.zeros(env.num_envs, 4, device=env.device)
        # -inf until the first step, so that it never raises the target on terrains below zero
        self.swing_obstacle_top = torch.full((env.num_envs, 4), -torch.inf, device=env.device)

    def reset(self, env_ids=None):
        ids = slice(None) if env_ids is None else env_ids
        self.swing_peak[ids] = 0.0
        self.swing_obstacle_top[ids] = -torch.inf

    def __call__(
        self,
        env: ManagerBasedRLEnv,
        asset_cfg: SceneEntityCfg,
        sensor_cfg: SceneEntityCfg,
        periodic: bool,
        desired_feet_height: float,
        foot_radius: float,
        terrain_height_half_size: float,
        obstacle_clearance: bool,
        obstacle_max_height: float,
        scanner_names=FOOT_SCANNERS,
        command_name: str = "base_velocity",
    ) -> torch.Tensor:
        robot = env.scene[asset_cfg.name]
        feet_ids = asset_cfg.body_ids
        if periodic:
            in_stance = env.command_manager.get_term("gait").in_stance
        else:
            in_stance = feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids)

        self.swing_peak *= ~in_stance
        self.swing_peak = torch.max(self.swing_peak, t(robot.data.body_pos_w)[:, feet_ids, 2].clone())
        feet_terrain_height, obstacle = _feet_terrain_and_obstacle(
            env, robot, feet_ids, terrain_height_half_size, obstacle_clearance, obstacle_max_height, scanner_names
        )
        obstacle_top = feet_terrain_height + obstacle
        self.swing_obstacle_top = torch.where(in_stance, obstacle_top, torch.max(self.swing_obstacle_top, obstacle_top))
        feet_z_desired = desired_feet_height + torch.clamp(self.swing_obstacle_top - feet_terrain_height, min=0.0)
        error = feet_z_desired + feet_terrain_height + foot_radius - self.swing_peak
        error = torch.where(error < 0.0, error * 0.2, error)
        error = torch.minimum(torch.abs(error), feet_z_desired)
        reward = torch.exp(-error / 0.01)
        if periodic:
            reward = reward * ~in_stance
        return torch.sum(reward, dim=1) * is_moving(env, command_name)


def _feet_swing_trajectory(
    env, robot, feet_ids, swing_progress, in_swing, desired_feet_height, foot_radius, terrain_height_half_size,
    obstacle_clearance, obstacle_max_height, scanner_names, command_name,
):
    feet_terrain_height = terrain_utils.feet_terrain_heights(env, terrain_height_half_size, scanner_names)
    feet_z_ref, feet_z_std = terrain_utils.feet_swing_reference(
        env, robot, feet_ids, feet_terrain_height, swing_progress, desired_feet_height, obstacle_clearance,
        obstacle_max_height, scanner_names,
    )
    feet_z = t(robot.data.body_pos_w)[:, feet_ids, 2] - feet_terrain_height - foot_radius
    error = feet_z_ref - feet_z
    error = torch.where(error < 0.0, error * 0.2, error)
    reward = torch.exp(-torch.square(error) / feet_z_std**2) * in_swing
    return torch.sum(reward, dim=1) * is_moving(env, command_name)


def feet_swing_trajectory_periodic(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    desired_feet_height: float,
    foot_radius: float,
    terrain_height_half_size: float,
    obstacle_clearance: bool,
    obstacle_max_height: float,
    scanner_names=FOOT_SCANNERS,
    command_name: str = "base_velocity",
) -> torch.Tensor:
    """Dense tracking of a swing height reference driven by the phase of the gait."""
    gait_term = env.command_manager.get_term("gait")
    in_swing = gait_term.phase >= gait_term.duty_factor
    swing_progress = torch.clamp((gait_term.phase - gait_term.duty_factor) / (1.0 - gait_term.duty_factor), 0.0, 1.0)
    return _feet_swing_trajectory(
        env, env.scene[asset_cfg.name], asset_cfg.body_ids, swing_progress, in_swing, desired_feet_height, foot_radius,
        terrain_height_half_size, obstacle_clearance, obstacle_max_height, scanner_names, command_name,
    )


def feet_swing_trajectory_aperiodic(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    sensor_cfg: SceneEntityCfg,
    desired_feet_height: float,
    foot_radius: float,
    terrain_height_half_size: float,
    obstacle_clearance: bool,
    obstacle_max_height: float,
    scanner_names=FOOT_SCANNERS,
    command_name: str = "base_velocity",
) -> torch.Tensor:
    """Same reference, with the swing progress from the measured air time (liftoff timing left free)."""
    gait_term = env.command_manager.get_term("gait")
    current_air_time = t(env.scene.sensors[sensor_cfg.name].data.current_air_time)[:, sensor_cfg.body_ids]
    desired_air_time = (1.0 - gait_term.duty_factor) / gait_term.step_freq
    in_swing = (current_air_time > 0.0) & (current_air_time < desired_air_time)
    swing_progress = torch.clamp(current_air_time / desired_air_time, 0.0, 1.0)
    return _feet_swing_trajectory(
        env, env.scene[asset_cfg.name], asset_cfg.body_ids, swing_progress, in_swing, desired_feet_height, foot_radius,
        terrain_height_half_size, obstacle_clearance, obstacle_max_height, scanner_names, command_name,
    )


# Feet: contacts, placement --------------------------------------------------------------------------------------------


def feet_slide(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg, sensor_cfg: SceneEntityCfg) -> torch.Tensor:
    contacts = feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids)
    feet_vel = t(env.scene[asset_cfg.name].data.body_lin_vel_w)[:, asset_cfg.body_ids, :2]
    return torch.sum(feet_vel.norm(dim=-1) * contacts, dim=1)


class feet_landing_vel_l2(ManagerTermBase):
    """Squared downward foot velocity at touchdown (the velocity of the step before, still in the air)."""

    def __init__(self, cfg: RewardTermCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.last_feet_vz = torch.zeros(env.num_envs, 4, device=env.device)

    def reset(self, env_ids=None):
        self.last_feet_vz[slice(None) if env_ids is None else env_ids] = 0.0

    def __call__(self, env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg, sensor_cfg: SceneEntityCfg) -> torch.Tensor:
        contact_sensor = env.scene.sensors[sensor_cfg.name]
        first_contact = t(contact_sensor.compute_first_contact(env.step_dt))[:, sensor_cfg.body_ids]
        feet_vz_down = torch.clamp(self.last_feet_vz, max=0.0)
        reward = torch.sum(torch.square(feet_vz_down) * first_contact, dim=1)
        self.last_feet_vz[:] = t(env.scene[asset_cfg.name].data.body_lin_vel_w)[:, asset_cfg.body_ids, 2]
        return reward


def feet_to_hip_distance_l2(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    hip_cfg: SceneEntityCfg,
    desired_hip_offset_x: float = 0.0,
    desired_hip_offset_y: float = 0.0,
    edge_gating: bool = False,
    edge_height_threshold: float = 0.05,
    gating_distance: float = 0.15,
    gating_min_weight: float = 0.2,
    scanner_name: str = "edge_height_scanner",
) -> torch.Tensor:
    """Horizontal distance (heading frame) of each foot from its hip, shifted outward by the desired offsets.

    With edge_gating, the term of each foot is scaled by gating_min_weight + (1 - gating_min_weight) *
    clamp(d / gating_distance, 0, 1), with d the distance of its nominal foothold (the hip shifted by the offsets,
    where the term pulls the foot) from the closest terrain edge of the edge height grid: near an edge the foot is free
    to land elsewhere. The nominal foothold does not depend on the foot, so the policy cannot lower the term by moving
    the foot toward an edge. Weight 1 without the scanner, outside the grid or without an edge nearby.
    """
    robot = env.scene[asset_cfg.name]
    offset_y = torch.tensor([-1.0, 1.0, -1.0, 1.0], device=env.device) * desired_hip_offset_y
    offset_x = torch.tensor([-1.0, -1.0, 1.0, 1.0], device=env.device) * desired_hip_offset_x
    rot_w2h = math_utils.matrix_from_quat(math_utils.yaw_quat(t(robot.data.root_quat_w)))
    root_pos = t(robot.data.root_pos_w)[:, :3].unsqueeze(1)
    body_pos = t(robot.data.body_pos_w)
    feet_h = torch.matmul(rot_w2h.transpose(1, 2), (body_pos[:, asset_cfg.body_ids, :3] - root_pos).transpose(1, 2))
    hips_h = torch.matmul(rot_w2h.transpose(1, 2), (body_pos[:, hip_cfg.body_ids, :3] - root_pos).transpose(1, 2))
    distance_x = torch.square(feet_h[:, 0] + offset_x.unsqueeze(0) - hips_h[:, 0])
    distance_y = torch.square(feet_h[:, 1] + offset_y.unsqueeze(0) - hips_h[:, 1])
    distance = torch.sqrt(distance_x + distance_y)  # (num_envs, 4)

    if edge_gating and scanner_name in env.scene.sensors:
        scanner = env.scene.sensors[scanner_name]
        # nominal footholds in the heading frame (the hips shifted by the offsets), then in the world
        nominal_h = hips_h.clone()  # (num_envs, 3, 4)
        nominal_h[:, 0] -= offset_x.unsqueeze(0)
        nominal_h[:, 1] -= offset_y.unsqueeze(0)
        nominal_w = torch.matmul(rot_w2h, nominal_h).transpose(1, 2) + root_pos  # (num_envs, 4, 3)
        nominal_xy, inside = terrain_utils.points_xy_in_scanner(env, nominal_w, scanner)
        edge_distance = terrain_utils.edge_distance(env, scanner, nominal_xy, edge_height_threshold)
        edge_distance = torch.where(inside, edge_distance, torch.full_like(edge_distance, torch.inf))
        weight = gating_min_weight + (1.0 - gating_min_weight) * torch.clamp(edge_distance / gating_distance, max=1.0)
        distance = distance * weight

    return torch.sum(distance, dim=1) / 4.0


def feet_edge_stance(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    sensor_cfg: SceneEntityCfg,
    foot_radius: float,
    edge_height_threshold: float,
    margin: float = 0.04,
    scanner_name: str = "edge_height_scanner",
) -> torch.Tensor:
    """Stance feet closer than foot_radius + margin to a terrain edge: (foot_radius + margin - distance) / margin per
    foot (not saturated, so moving an overhanging foot toward the tread always lowers it). Zero without the scanner."""
    if scanner_name not in env.scene.sensors:
        return torch.zeros(env.num_envs, device=env.device)
    scanner = env.scene.sensors[scanner_name]
    contacts = feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids)
    feet_xy, inside = terrain_utils.feet_xy_in_scanner(env, env.scene[asset_cfg.name], asset_cfg.body_ids, scanner)
    distance = terrain_utils.edge_distance(env, scanner, feet_xy, edge_height_threshold)
    penalty = torch.clamp((foot_radius + margin - distance) / margin, min=0.0)
    return torch.sum(penalty * (contacts & inside), dim=1)


def feet_edge_swing(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    sensor_cfg: SceneEntityCfg,
    foot_radius: float,
    edge_height_threshold: float,
    margin: float = 0.04,
    height_margin: float = 0.01,
    scanner_name: str = "edge_height_scanner",
) -> torch.Tensor:
    """Swing feet closer than margin to a riser face while still below its top. Zero without the scanner."""
    if scanner_name not in env.scene.sensors:
        return torch.zeros(env.num_envs, device=env.device)
    contact_sensor = env.scene.sensors[sensor_cfg.name]
    distance, riser_contacts = terrain_utils.feet_riser_proximity(
        env, env.scene[asset_cfg.name], asset_cfg.body_ids, contact_sensor, sensor_cfg.body_ids,
        env.scene.sensors[scanner_name], foot_radius, edge_height_threshold, height_margin,
    )
    contacts = torch.linalg.norm(t(contact_sensor.data.net_forces_w)[:, sensor_cfg.body_ids, :], dim=-1) > 1.0
    in_stance = contacts & ~riser_contacts
    too_close = torch.clamp((foot_radius + margin - distance) / margin, 0.0, 1.0)
    return torch.sum(too_close * ~in_stance, dim=1)


def feet_vertical_surface_contacts(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    sensor_cfg: SceneEntityCfg,
    foot_radius: float,
    edge_height_threshold: float,
    height_margin: float = 0.01,
    scanner_name: str = "edge_height_scanner",
) -> torch.Tensor:
    """A foot touching a riser face above the floor at its base (from the geometry, whatever the friction)."""
    if scanner_name not in env.scene.sensors:
        return torch.zeros(env.num_envs, device=env.device)
    robot = env.scene[asset_cfg.name]
    _, riser_contacts = terrain_utils.feet_riser_proximity(
        env, robot, asset_cfg.body_ids, env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids,
        env.scene.sensors[scanner_name], foot_radius, edge_height_threshold, height_margin,
    )
    upright = torch.clamp(-t(robot.data.projected_gravity_b)[:, 2], 0, 0.7) / 0.7
    return torch.any(riser_contacts, dim=1).float() * upright


# Style ----------------------------------------------------------------------------------------------------------------


class fmp_style(ManagerTermBase):
    """Style reward of the Flow-Matching Motion Prior (tasks/fmp_prior.py), in (0, 1], conditioned on the velocity
    command. The reward manager builds the term even with weight 0 but never calls it: the prior is loaded at the
    first call, so it is loaded only when the weight is not 0."""

    def __init__(self, cfg: RewardTermCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.style = None
        self.joint_ids = None

    def _load(self, env, asset_cfg, prior_path, tau_s, num_steps, kappa, group_weights, error_norm_warmup_steps, error_norm):
        from basic_locomotion_isaaclab.tasks.fmp_prior import FMPStyleReward

        self.style = FMPStyleReward(
            prior_path, env.num_envs, env.device, tau_s=tau_s, num_steps=num_steps, kappa=kappa,
            group_weights=group_weights, error_norm_warmup_steps=error_norm_warmup_steps, error_norm=error_norm,
        )
        if abs(self.style.prior.dt - env.step_dt) > 1e-6:
            raise ValueError(f"The FMP prior is trained at dt = {self.style.prior.dt} s, the policy runs at {env.step_dt} s")
        self.joint_ids = env.scene[asset_cfg.name].find_joints(self.style.prior.joint_names, preserve_order=True)[0]
        print(f"[INFO] FMP style reward with the prior {prior_path}")

    def reset(self, env_ids=None):
        if self.style is not None:
            ids = torch.arange(self._env.num_envs, device=self._env.device) if env_ids is None else env_ids
            self.style.reset(ids)

    def __call__(
        self,
        env: ManagerBasedRLEnv,
        prior_path: str,
        asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
        tau_s: float = 0.5,
        num_steps: int = 4,
        kappa: float = 6.0,
        group_weights: dict | None = None,
        error_norm_warmup_steps: int = 1200,
        error_norm: float | None = None,
        command_name: str = "base_velocity",
    ) -> torch.Tensor:
        if self.style is None:
            self._load(env, asset_cfg, prior_path, tau_s, num_steps, kappa, group_weights, error_norm_warmup_steps, error_norm)
        data = env.scene[asset_cfg.name].data
        self.style.push(t(data.root_pos_w), t(data.root_quat_w), t(data.joint_pos)[:, self.joint_ids])
        return self.style.compute(env.command_manager.get_command(command_name)[:, :3])
