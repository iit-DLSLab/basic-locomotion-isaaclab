from __future__ import annotations

import os

import torch

from isaaclab.assets import Articulation
from isaaclab.managers import SceneEntityCfg

from . import custom_rewards


def _supervised_network_path(self, filename):
    # Inside the run folder (logs/rsl_rl/<experiment>/<run>/exported), next to the exported policy, when the
    # train script set cfg.log_dir. Otherwise in the current folder, as before
    log_dir = getattr(self.cfg, "log_dir", None)
    if log_dir is None:
        return filename
    return os.path.join(log_dir, "exported", filename)


def _normalize_actuator_gain(gain: torch.Tensor, nominal_gain: torch.Tensor) -> torch.Tensor:
    """Normalize an explicit actuator gain without dividing by a zero nominal gain."""
    valid = nominal_gain.abs() > torch.finfo(nominal_gain.dtype).eps
    denominator = torch.where(valid, nominal_gain, torch.ones_like(nominal_gain))
    return torch.where(valid, gain / denominator, torch.zeros_like(gain))


def _get_concurrent_state_estimation(self):
    # Using a supervised learning state estimation
    obs_concurrent_state_est = torch.cat(
        [
            tensor
            for tensor in (
                #self._imu.data.lin_acc_b,
                self._imu.data.ang_vel_b,
                self._pva.data.projected_gravity_b,
                self._commands,
                self._base_pose_commands if self._use_base_pose_commands else None,
                self._robot.data.joint_pos[:, self._ids_joints_order] - self._robot.data.default_joint_pos[:, self._ids_joints_order],
                self._robot.data.joint_vel[:, self._ids_joints_order],
                self._actions,
            )
            if tensor is not None
        ],
        dim=-1,
    )
    #the bottom element is the newest observation!!
    self._observation_history_concurrent_state_est = torch.cat(
        (self._observation_history_concurrent_state_est[:, 1:, :], obs_concurrent_state_est.unsqueeze(1)), dim=1
    )
    obs_concurrent_state_est = torch.flatten(self._observation_history_concurrent_state_est, start_dim=1)

    # Add noise to the observation - this is usually done in direct_rl.py in IsaacLab, but
    # the obs of concurrent SE does not pass from there - its prediciton yes instead!
    if self.cfg.observation_noise_model:
        obs_concurrent_state_est = self._observation_noise_model_concurrent_state_est(obs_concurrent_state_est)

    # Saving data
    output_concurrent_state_est = self._robot.data.root_lin_vel_b
    self._concurrent_state_est_network.dataset.add_sample(obs_concurrent_state_est, output_concurrent_state_est)

    # Prediction
    num_episode_from_start = self.common_step_counter / 24. #self.max_episode_length #HACK this should be taken from rsl rl
    num_final_episode_from_start = 8000.
    if num_episode_from_start > self.cfg.concurrent_state_est_cfg.concurrent_state_est_ep_saving_start:
        with torch.no_grad():
            prediction_concurrent_state_est = self._concurrent_state_est_network(obs_concurrent_state_est)
        linear_velocity_b = prediction_concurrent_state_est[:, :3]
        # Optional smooth transition: in the first interval after the start, blend ground truth
        # and prediction with a weight alpha on the ground truth decreasing linearly from 1 to 0
        if getattr(self.cfg.concurrent_state_est_cfg, "concurrent_state_est_blend_transition", False):
            progress = (num_episode_from_start - self.cfg.concurrent_state_est_cfg.concurrent_state_est_ep_saving_start) / self.cfg.concurrent_state_est_cfg.concurrent_state_est_ep_saving_interval
            alpha = max(0.0, 1.0 - progress)
            if alpha > 0.0:
                linear_velocity_b = alpha * self._robot.data.root_lin_vel_b + (1.0 - alpha) * linear_velocity_b
    else:
        linear_velocity_b = self._robot.data.root_lin_vel_b

    # Train at some interval
    if (num_episode_from_start % self.cfg.concurrent_state_est_cfg.concurrent_state_est_ep_saving_interval == 0 and
        num_episode_from_start > self.cfg.concurrent_state_est_cfg.concurrent_state_est_ep_saving_start - 1 and
            num_episode_from_start < num_final_episode_from_start - 500):  # Adjust the interval as needed
        self._concurrent_state_est_network.train_network(batch_size=self.cfg.concurrent_state_est_cfg.concurrent_state_est_batch_size,
                                                        epochs=self.cfg.concurrent_state_est_cfg.concurrent_state_est_train_epochs,
                                                        learning_rate=self.cfg.concurrent_state_est_cfg.concurrent_state_est_lr, device=self.device)
        # Save the network
        self._concurrent_state_est_network.save_network(_supervised_network_path(self, "concurrent_state_estimator.pth"), self.device)

    return linear_velocity_b


def _get_rma(self):
    # Learning privileged information via supervised learning
    obs_rma = torch.cat(
        [
            tensor
            for tensor in (
                #self._imu.data.lin_acc_b,
                self._imu.data.ang_vel_b,
                self._pva.data.projected_gravity_b,
                self._commands,
                self._base_pose_commands if self._use_base_pose_commands else None,
                self._robot.data.joint_pos[:, self._ids_joints_order] - self._robot.data.default_joint_pos[:, self._ids_joints_order],
                self._robot.data.joint_vel[:, self._ids_joints_order],
                self._actions,
            )
            if tensor is not None
        ],
        dim=-1,
    )
    #the bottom element is the newest observation!!
    self._observation_history_rma = torch.cat((self._observation_history_rma[:, 1:, :], obs_rma.unsqueeze(1)), dim=1)
    obs = torch.flatten(self._observation_history_rma, start_dim=1)

    # Add noise to the observation - this is usually done in direct_rl.py in IsaacLab, but
    # the obs of concurrent SE does not pass from there - its prediciton yes instead!
    if self.cfg.observation_noise_model:
        obs = self._observation_noise_model_rma(obs.clone())

    outputs_rma = _get_privileged_observation_rma(self)

    if self.cfg.rma_cfg.rma_use_latent_space:
        with torch.no_grad():
            target_rma = self._rma_latent_encoder.encode(outputs_rma)
    else:
        target_rma = outputs_rma

    self._rma_network.dataset.add_sample(obs, target_rma)

    # Prediction
    num_episode_from_start = self.common_step_counter / 24. #self.max_episode_length #HACK this should be taken from rsl rl
    num_final_episode_from_start = 8000.
    if num_episode_from_start > self.cfg.rma_cfg.rma_ep_saving_start:
        with torch.no_grad():
            prediction_rma = self._rma_network(obs)
        obs_rma = prediction_rma
    else:
        obs_rma = target_rma

    # Train at some interval
    if (num_episode_from_start % self.cfg.rma_cfg.rma_ep_saving_interval == 0 and
        num_episode_from_start > self.cfg.rma_cfg.rma_ep_saving_start - 1 and
            num_episode_from_start < num_final_episode_from_start - 500):  # Adjust the interval as needed
        self._rma_network.train_network(batch_size=self.cfg.rma_cfg.rma_batch_size,
                                        epochs=self.cfg.rma_cfg.rma_train_epochs,
                                        learning_rate=self.cfg.rma_cfg.rma_lr,
                                        device=self.device)
        # Save the network
        self._rma_network.save_network(_supervised_network_path(self, "rma.pth"), self.device)

    return obs_rma


def _get_privileged_observation_asymmetric(self):
    asset_cfg = SceneEntityCfg("robot", joint_names=[".*"])
    asset: Articulation = self.scene[asset_cfg.name]

    # PD of the joints
    hip_stiffness = _normalize_actuator_gain(asset.actuators["hip"].stiffness, self._nominal_actuator_stiffness["hip"])
    thigh_stiffness = _normalize_actuator_gain(asset.actuators["thigh"].stiffness, self._nominal_actuator_stiffness["thigh"])
    calf_stiffness = _normalize_actuator_gain(asset.actuators["calf"].stiffness, self._nominal_actuator_stiffness["calf"])

    hip_damping = _normalize_actuator_gain(asset.actuators["hip"].damping, self._nominal_actuator_damping["hip"])
    thigh_damping = _normalize_actuator_gain(asset.actuators["thigh"].damping, self._nominal_actuator_damping["thigh"])
    calf_damping = _normalize_actuator_gain(asset.actuators["calf"].damping, self._nominal_actuator_damping["calf"])

    # height error
    height_data_scanner = self._pose_height_scanner.data.ray_hits_w[..., 2]
    height_data_scanner = torch.nan_to_num(height_data_scanner, nan=0.0, posinf=1.0, neginf=-1.0)
    height_data_scanner = torch.clip(height_data_scanner, min=-5, max=5) # Handle inf values
    mean_height_ray = torch.mean(height_data_scanner, dim=1)
    desired_base_height = self.cfg.rewards_cfg.desired_base_height + self._base_pose_commands[:, 0]
    height_error = torch.abs(desired_base_height + mean_height_ray - self._robot.data.root_state_w[:, 2])

    # terrain orientation
    height_map_resolution = self._pose_height_scanner.cfg.pattern_cfg.resolution
    height_map_x_points = int(round(self._pose_height_scanner.cfg.pattern_cfg.size[0] / height_map_resolution)) + 1
    height_map_y_points = int(round(self._pose_height_scanner.cfg.pattern_cfg.size[1] / height_map_resolution))
    distance_between_front_and_back = (height_map_x_points/2)* height_map_resolution

    cols_back = torch.arange(0, height_data_scanner.shape[1], height_map_x_points).unsqueeze(1) + torch.arange(int(height_map_x_points/2))
    cols_back = cols_back.flatten().to(height_data_scanner.device)
    selected_height_data_back = height_data_scanner[:, cols_back]

    cols_front = torch.arange(int(height_map_x_points/2), height_data_scanner.shape[1], height_map_x_points).unsqueeze(1) + torch.arange(int(height_map_x_points/2))
    cols_front = cols_front.flatten().to(height_data_scanner.device)
    selected_height_data_front = height_data_scanner[:, cols_front]

    mean_height_ray_front = torch.mean(selected_height_data_front, dim=1)
    mean_height_ray_back = torch.mean(selected_height_data_back, dim=1)
    delta_z = mean_height_ray_front - mean_height_ray_back
    delta_s = torch.tensor(distance_between_front_and_back).to(self.device)
    terrain_pitch = -torch.atan2(delta_z, delta_s)
    
    # Foot contact data
    contacts_foot = self._contact_sensor.data.net_forces_w_history[:, :, self._feet_contact_sensor_ids, :].norm(dim=-1).max(dim=1)[0] > 1.0

    # Feet air and contact time
    current_air_time = torch.clip(self._contact_sensor.data.current_air_time[:, self._feet_contact_sensor_ids], max=1.0)
    current_contact_time = torch.clip(self._contact_sensor.data.current_contact_time[:, self._feet_contact_sensor_ids], max=1.0)

    # Foot height tracking error (per foot, relative to local terrain height)
    feet_terrain_height = custom_rewards._get_feet_terrain_heights(self)
    foot_error = torch.abs(
        self.cfg.rewards_cfg.desired_feet_height
        + feet_terrain_height
        # The foot body is the center of the foot sphere: the target is for the foot bottom, foot_radius below it
        + self.cfg.rewards_cfg.foot_radius
        - self._robot.data.body_pos_w[:, self._feet_ids_robot, 2]
    )

    # Pose height scanner data
    height_data = (
        self._pose_height_scanner.data.pos_w[:, 2].unsqueeze(1)
        - self._pose_height_scanner.data.ray_hits_w[..., 2]
        - 0.5
    )
    height_data = torch.nan_to_num(height_data, nan=0.0, posinf=1.0, neginf=-1.0)
    height_data = height_data.clip(-1.0, 1.0)

    # Privileged observation
    obs_privileged = torch.cat((
                        hip_stiffness, thigh_stiffness, calf_stiffness, #P gain
                        hip_damping, thigh_damping, calf_damping, #D gain
                        self._robot.data.root_lin_vel_b,
                        height_error.unsqueeze(1),
                        terrain_pitch.unsqueeze(1),
                        contacts_foot,
                        current_air_time,
                        current_contact_time,
                        foot_error,
                        height_data
                        )
                    , dim=-1)

    # Horizontal distance of each foot from the closest terrain edge, from the fine edge height grid used by
    # feet_edge_stance (the policy only sees the coarser perceptive height map). Clipped to
    # privileged_feet_edge_distance_max, which is also the value of the feet outside the grid or without an edge nearby
    if custom_rewards._has_edge_map(self):
        max_distance = getattr(self.cfg, "privileged_feet_edge_distance_max", 0.3)
        feet_xy, feet_inside_scan = custom_rewards._get_feet_xy_edge_scanner(self)
        feet_edge_distance = custom_rewards._get_edge_distance(self, feet_xy)
        feet_edge_distance = torch.where(feet_inside_scan, feet_edge_distance, torch.full_like(feet_edge_distance, max_distance))
        feet_edge_distance = torch.clamp(feet_edge_distance, max=max_distance)
        obs_privileged = torch.cat((obs_privileged, feet_edge_distance), dim=-1)


    return obs_privileged


def _get_privileged_observation_rma(self):
    asset_cfg = SceneEntityCfg("robot", joint_names=[".*"])
    asset: Articulation = self.scene[asset_cfg.name]

    # PD of the joints
    hip_stiffness = _normalize_actuator_gain(asset.actuators["hip"].stiffness, self._nominal_actuator_stiffness["hip"])
    thigh_stiffness = _normalize_actuator_gain(asset.actuators["thigh"].stiffness, self._nominal_actuator_stiffness["thigh"])
    calf_stiffness = _normalize_actuator_gain(asset.actuators["calf"].stiffness, self._nominal_actuator_stiffness["calf"])

    hip_damping = _normalize_actuator_gain(asset.actuators["hip"].damping, self._nominal_actuator_damping["hip"])
    thigh_damping = _normalize_actuator_gain(asset.actuators["thigh"].damping, self._nominal_actuator_damping["thigh"])
    calf_damping = _normalize_actuator_gain(asset.actuators["calf"].damping, self._nominal_actuator_damping["calf"])

    # Friction of joints
    static_friction = _normalize_actuator_gain(asset.data.joint_friction_coeff.torch, self._nominal_static_friction)
    viscous_friction = _normalize_actuator_gain(asset.data.joint_viscous_friction_coeff.torch, self._nominal_viscous_friction)

    obs_rma = torch.cat((
                        hip_stiffness, thigh_stiffness, calf_stiffness, #P gain
                        hip_damping, thigh_damping, calf_damping, #D gain
                        static_friction, viscous_friction # friction
                        )
                    , dim=-1)


    return obs_rma
