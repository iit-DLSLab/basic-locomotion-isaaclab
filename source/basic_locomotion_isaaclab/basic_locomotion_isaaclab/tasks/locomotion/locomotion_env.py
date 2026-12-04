# Copyright (c) 2022-2024, The Isaac Lab Project Developers.
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import copy
import gymnasium as gym
import math
import torch

import isaaclab.envs.mdp as mdp
import isaaclab.sim as sim_utils
import isaaclab.utils.math as math_utils
from isaaclab.assets import Articulation, ArticulationCfg, AssetBaseCfg
from isaaclab.envs import DirectRLEnv, DirectRLEnvCfg
from isaaclab.managers import EventTermCfg as EventTerm
from isaaclab.scene import InteractiveSceneCfg
from isaaclab.sensors import (
    ContactSensor,
    ContactSensorCfg,
    Imu,
    Pva,
    PvaCfg,
    MultiMeshRayCaster,
    MultiMeshRayCasterCamera,
    MultiMeshRayCasterCameraCfg,
    RayCaster,
    RayCasterCamera,
    RayCasterCameraCfg,
    RayCasterCfg,
    TiledCamera,
    TiledCameraCfg,
    patterns,
)
from isaaclab.sim import SimulationCfg
from isaaclab.terrains import TerrainImporterCfg
from isaaclab.utils.configclass import configclass
from isaaclab.utils.noise import NoiseModel



from .aliengo_env_cfg import AliengoFlatEnvCfg, AliengoRoughBlindEnvCfg, AliengoRoughVisionEnvCfg
from .go2_env_cfg import Go2FlatEnvCfg, Go2RoughVisionEnvCfg, Go2RoughBlindEnvCfg
from .a2_env_cfg import A2FlatEnvCfg, A2RoughVisionEnvCfg, A2RoughBlindEnvCfg
from .hyqreal_env_cfg import HyQRealFlatEnvCfg, HyQRealRoughVisionEnvCfg, HyQRealRoughBlindEnvCfg
from .b2_env_cfg import B2FlatEnvCfg, B2RoughVisionEnvCfg, B2RoughBlindEnvCfg
from .pegasus_env_cfg import PegasusFlatEnvCfg, PegasusRoughVisionEnvCfg, PegasusRoughBlindEnvCfg

from basic_locomotion_isaaclab.tasks.locomotion.unitree_l2_lidar import UnitreeL2Lidar
from basic_locomotion_isaaclab.tasks import custom_observations, custom_rewards, custom_events, custom_visualizations
from basic_locomotion_isaaclab.tasks.supervised_learning_networks import FrozenRandomMlpEncoder, create_supervised_network
from basic_locomotion_isaaclab.tasks.fmp_prior import FEATURE_GROUPS as FMP_FEATURE_GROUPS, FMPStyleReward

class LocomotionEnv(DirectRLEnv):

    def __init__(self, cfg, render_mode: str | None = None, **kwargs):
        self._feet_edge_stance_visualizer = None
        self._feet_edge_swing_visualizer = None
        self._height_map_visualizer = None
        # Isaac Lab 3.0: the InteractiveScene owns the construction and the cloning of the assets and sensors,
        # so they must be declared on cfg.scene before the scene is created
        self._populate_scene_cfg(cfg)
        super().__init__(cfg, render_mode, **kwargs)

        # Joint position command (deviation from default joint positions)
        self._actions = torch.zeros(self.num_envs, gym.spaces.flatdim(self.single_action_space), device=self.device)
        self._previous_actions = torch.zeros(
            self.num_envs, gym.spaces.flatdim(self.single_action_space), device=self.device
        )
        self._previous_previous_actions = torch.zeros(
            self.num_envs, gym.spaces.flatdim(self.single_action_space), device=self.device
        )
        # Vertical feet velocity at the previous step, used to penalize the touchdown velocity
        self._last_feet_vz = torch.zeros(self.num_envs, 4, device=self.device)
        # Output of the exponential moving average action filter
        self._filtered_actions = torch.zeros(
            self.num_envs, gym.spaces.flatdim(self.single_action_space), device=self.device
        )

        # X/Y linear velocity and yaw angular velocity commands
        self._commands = torch.zeros(self.num_envs, 3, device=self.device)
        # Base pose commands (height offset from cfg.rewards_cfg.desired_base_height, roll, pitch). Always allocated, so the rewards
        # can use them unconditionally: with cfg.commands_cfg.use_base_pose_commands False they stay at zero.
        # _base_pose_commands_sampled holds the last sampled pose, _base_pose_commands is the active one
        # (the sampled pose while standing, zero while walking). See custom_events._get_new_random_base_pose_commands
        self._use_base_pose_commands = getattr(self.cfg.commands_cfg, "use_base_pose_commands", False)
        self._base_pose_commands_sampled = torch.zeros(self.num_envs, 3, device=self.device)
        self._base_pose_commands = torch.zeros(self.num_envs, 3, device=self.device)

        # Swing peak
        self._swing_peak = torch.tensor([0.0, 0.0, 0.0, 0.0], device=self.device).repeat(self.num_envs,1)
        self._swing_peak_periodic = torch.tensor([0.0, 0.0, 0.0, 0.0], device=self.device).repeat(self.num_envs,1)
        # Highest obstacle top met ahead of each foot during the swing, for the feet height clearance mujoco rewards
        # (-inf until the first step, so that it never raises the target on terrains below zero)
        self._swing_obstacle_top = torch.full((self.num_envs, 4), -torch.inf, device=self.device)
        self._swing_obstacle_top_periodic = torch.full((self.num_envs, 4), -torch.inf, device=self.device)
        
        # Desired Hip Offset
        self._desired_hip_offset_y = torch.tensor([-self.cfg.rewards_cfg.desired_hip_offset_y, self.cfg.rewards_cfg.desired_hip_offset_y, -self.cfg.rewards_cfg.desired_hip_offset_y, self.cfg.rewards_cfg.desired_hip_offset_y], device=self.device)
        self._desired_hip_offset_x = torch.tensor([-self.cfg.rewards_cfg.desired_hip_offset_x, -self.cfg.rewards_cfg.desired_hip_offset_x, self.cfg.rewards_cfg.desired_hip_offset_x, self.cfg.rewards_cfg.desired_hip_offset_x], device=self.device)
        
        # Periodic gait
        # Step frequency ramps linearly with the commanded xy linear velocity norm, from
        # cfg.rewards_cfg.desired_step_freq (at/below cfg.rewards_cfg.step_freq_vel_norm_low) up to
        # cfg.rewards_cfg.desired_step_freq_max (at/above cfg.rewards_cfg.step_freq_vel_norm_high). See _update_step_freq().
        self._step_freq = torch.full((self.num_envs, 1), self.cfg.rewards_cfg.desired_step_freq, device=self.device)
        self._duty_factor = torch.tensor(self.cfg.rewards_cfg.desired_duty_factor, device=self.device)
        self._phase_offset = torch.tensor(self.cfg.rewards_cfg.desired_phase_offset, device=self.device).repeat(self.num_envs,1)
        self._phase_signal = self._phase_offset.clone()# + self.step_dt * self._step_freq * torch.rand(self.num_envs, 1, device=self.device)*10.
        self._phase_signal = self._phase_signal % 1.0


        # Observation history
        self._observation_history = torch.zeros(self.num_envs, cfg.observations_cfg.history_length, cfg.observations_cfg.single_observation_space, device=self.device)

        # RMA
        if(cfg.use_rma == True):
            self._rma_network = create_supervised_network(
                cfg.rma_cfg.rma_observation_space,
                cfg.rma_cfg.rma_output_space,
                network_type=getattr(cfg.rma_cfg, "rma_network_type", "mlp"),
                sequence_length=cfg.rma_cfg.rma_history_length,
            )
            self._rma_network.to(self.device)
            
            if self.cfg.rma_cfg.rma_use_latent_space:
                self._rma_latent_encoder = FrozenRandomMlpEncoder(
                    cfg.rma_cfg.rma_privileged_observation_space,
                    cfg.rma_cfg.rma_output_space,
                    hidden_features=getattr(cfg.rma_cfg, "rma_latent_encoder_hidden_features", 128),
                    seed=getattr(cfg.rma_cfg, "rma_latent_encoder_seed", 0),
                )
                self._rma_latent_encoder.to(self.device)
            self._observation_history_rma = torch.zeros(self.num_envs, cfg.rma_cfg.rma_history_length, cfg.rma_cfg.single_rma_observation_space, device=self.device)

        # Learned State Estimator
        if(cfg.base_state_source == "concurrent_se"):
            self._concurrent_state_est_network = create_supervised_network(
                cfg.concurrent_state_est_cfg.concurrent_state_est_observation_space,
                cfg.concurrent_state_est_cfg.concurrent_state_est_output_space,
                network_type=getattr(cfg.concurrent_state_est_cfg, "concurrent_state_est_network_type", "mlp"),
                sequence_length=cfg.concurrent_state_est_cfg.concurrent_state_est_history_length,
            )
            self._concurrent_state_est_network.to(self.device)
            self._observation_history_concurrent_state_est = torch.zeros(self.num_envs, cfg.concurrent_state_est_cfg.concurrent_state_est_history_length, cfg.concurrent_state_est_cfg.single_concurrent_state_est_observation_space, device=self.device)

        # Observation noise with a separate std for each term, see cfg.observations_cfg.observation_noise_std.
        # The terms must follow the same order used to build the observations
        if self.cfg.observation_noise_model:
            num_joints = cfg.action_space
            # The policy sees the IMU acceleration only with base_state_source "imu", otherwise a velocity (ground truth or
            # concurrent SE prediction). The RMA and concurrent SE inputs always use the IMU acceleration
            base_linear_term = "base_linear_acc" if cfg.base_state_source == "imu" else "base_linear_vel"
            proprio_terms = [
                (base_linear_term, 3),
                ("base_ang_vel", 3),
                ("projected_gravity", 3),
                ("commands", 3),
                ("joint_pos", num_joints),
                ("joint_vel", num_joints),
                ("actions", num_joints),
            ]
            # The base pose commands follow the velocity commands (policy, RMA and concurrent SE)
            proprio_terms.insert(4, ("base_pose_commands", 3 if self._use_base_pose_commands else 0))
            policy_terms = (proprio_terms + [("clock", 8 if cfg.observations_cfg.use_clock_signal else 0)]) * cfg.observations_cfg.history_length
            # the height map takes whatever is left of the observation space
            rma_size = cfg.rma_cfg.rma_output_space if cfg.use_rma else 0
            height_map_size = cfg.observation_space - sum(size for _, size in policy_terms) - rma_size
            policy_terms += [("height_map", height_map_size), ("rma", rma_size)]

            self._observation_noise_model = self._make_observation_noise_model(policy_terms)
            # Global height map offset, the same for all the cells: a bias sampled at reset plus a noise
            # sampled at every time-step, both shared by the whole height map of an env
            self._height_map_global_bias = torch.zeros(self.num_envs, 1, device=self.device)
            imu_proprio_terms = [("base_linear_acc", 3)] + proprio_terms[1:]
            if cfg.use_rma:
                # the RMA does not use the IMU linear acceleration
                self._observation_noise_model_rma = self._make_observation_noise_model(
                    #imu_proprio_terms * cfg.rma_cfg.rma_history_length
                    proprio_terms[1:] * cfg.rma_cfg.rma_history_length
                )
            if cfg.base_state_source == "concurrent_se":
                # the concurrent SE does not use the IMU linear acceleration
                self._observation_noise_model_concurrent_state_est = self._make_observation_noise_model(
                    #imu_proprio_terms * cfg.concurrent_state_est_cfg.concurrent_state_est_history_length
                    proprio_terms[1:] * cfg.concurrent_state_est_cfg.concurrent_state_est_history_length
                )

        # Logging
        self._episode_sums = {
            key: torch.zeros(self.num_envs, dtype=torch.float, device=self.device)
            for key in [
                "track_height_exp",
                "track_lin_vel_xy_exp",
                "track_lin_vel_z_l2",
                "track_orientation_l2",
                "track_ang_vel_xy_l2",
                "track_ang_vel_z_exp",

                "undesired_contacts",
                "action_rate_l2",
                "action_smoothness_l2",
                
                "joints_hip_pos_l2",
                "joints_thigh_pos_l2",
                "joints_calf_pos_l2",
                "joints_acc_l2",
                "joints_torques_l2",
                "joints_energy_l1",
                
                "feet_air_time",
                "feet_air_time_variance",

                "feet_height_clearance_periodic",
                "feet_height_clearance_aperiodic",
                "feet_height_clearance_mujoco_periodic",
                "feet_height_clearance_mujoco_aperiodic",
                "feet_swing_trajectory_periodic",
                "feet_swing_trajectory_aperiodic",
                "feet_slide",
                "feet_landing_vel_l2",
                "feet_to_hip_distance_l2",
                "feet_edge_stance",
                "feet_edge_swing",
                "feet_vertical_surface_contacts",

                "periodic_contact_suggestion",
                "stance_contact_suggestion",
                "feet_min_stance_contacts",

                "fmp_style",
            ]
        }
        # Per-environment velocity-tracking error used by the terrain curriculum.
        # Accumulating both the L1 error and command magnitude gives a stable
        # episode-level percentage even when individual commands are small.
        self._lin_vel_l1_error_sum = torch.zeros(self.num_envs, dtype=torch.float, device=self.device)
        self._lin_vel_command_l1_sum = torch.zeros(self.num_envs, dtype=torch.float, device=self.device)
        # Get specific body indices
        self._base_contact_sensor_id, _ = self._contact_sensor.find_bodies("base")
        self._feet_contact_sensor_ids, _ = self._contact_sensor.find_bodies(["FL_foot", "FR_foot", "RL_foot", "RR_foot"], preserve_order=True)
        self._hip_contact_sensor_ids, _ = self._contact_sensor.find_bodies(["FL_hip", "FR_hip", "RL_hip", "RR_hip"], preserve_order=True)
        self._thigh_contact_sensor_ids, _ = self._contact_sensor.find_bodies(["FL_thigh", "FR_thigh", "RL_thigh", "RR_thigh"], preserve_order=True)
        self._calf_contact_sensor_ids, _ = self._contact_sensor.find_bodies(["FL_calf", "FR_calf", "RL_calf", "RR_calf"], preserve_order=True)
        # The calves are included so that shins hitting the side of steps and boxes are penalized as well
        self._undesired_contact_body_ids = self._base_contact_sensor_id + self._hip_contact_sensor_ids + self._thigh_contact_sensor_ids + self._calf_contact_sensor_ids

        
        self._feet_ids_robot, _ = self._robot.find_bodies(["FL_foot", "FR_foot", "RL_foot", "RR_foot"], preserve_order=True)
        self._hip_ids_robot, _ = self._robot.find_bodies(["FL_hip", "FR_hip", "RL_hip", "RR_hip"], preserve_order=True)

        # Ensure the order is consistent with the one expected in the cfg
        self._ids_joints_order = self._robot.find_joints(name_keys=self.cfg.desired_joints_order, preserve_order=True)[0]

        # Flow-Matching Motion Prior style reward (scripts/fmp/README_fmp.md), loaded only if its scale is not zero
        self._fmp_style = None
        if getattr(self.cfg.rewards_cfg, "fmp_style_reward_scale", 0.0) != 0.0:
            self._fmp_style = FMPStyleReward(
                self.cfg.rewards_cfg.fmp_prior_path,
                self.num_envs,
                self.device,
                tau_s=self.cfg.rewards_cfg.fmp_tau_s,
                num_steps=self.cfg.rewards_cfg.fmp_num_steps,
                kappa=self.cfg.rewards_cfg.fmp_kappa,
                group_weights=getattr(self.cfg.rewards_cfg, "fmp_group_weights", None),
                error_norm_warmup_steps=self.cfg.rewards_cfg.fmp_error_norm_warmup_steps,
                error_norm=getattr(self.cfg.rewards_cfg, "fmp_error_norm", None),
            )
            prior = self._fmp_style.prior
            if abs(prior.dt - self.step_dt) > 1e-6:
                raise ValueError(
                    f"The FMP prior is trained at dt = {prior.dt} s, the policy runs at step_dt = {self.step_dt} s"
                )
            # The features use the joint order of the dataset the prior is trained on
            self._fmp_joint_ids = self._robot.find_joints(prior.joint_names, preserve_order=True)[0]
            print(f"[INFO] FMP style reward with the prior {self.cfg.rewards_cfg.fmp_prior_path}")

        # Nominal (pre-randomization) explicit-actuator PD gains. Captured here, before any
        # "reset" mode event has run, since asset.data.default_joint_stiffness/damping is a
        # deprecated live snapshot that reads 0 for explicit actuators like PaceDCMotor
        # (the solver's own PD gains are zeroed; the actuator computes effort in Python).
        self._nominal_actuator_stiffness = {}
        self._nominal_actuator_damping = {}
        for joint_type in ("hip", "thigh", "calf"):
            actuator = self._robot.actuators[joint_type]
            self._nominal_actuator_stiffness[joint_type] = actuator.stiffness.clone()
            self._nominal_actuator_damping[joint_type] = actuator.damping.clone()

        # Same reasoning for joint friction: avoid relying on the deprecated
        # default_joint_friction_coeff/default_joint_viscous_friction_coeff snapshot semantics.
        self._nominal_static_friction = self._robot.data.joint_friction_coeff.torch.clone()
        self._nominal_viscous_friction = self._robot.data.joint_viscous_friction_coeff.torch.clone()

        if (
            getattr(self.cfg.rewards_cfg, "visualize_feet_edge_stance_zone", False)
            or getattr(self.cfg.rewards_cfg, "visualize_feet_edge_swing_zone", False)
            or getattr(self.cfg, "visualize_perceptive_height_with_noise", False)
        ):
            self.set_debug_vis(True)


    @staticmethod
    def _populate_scene_cfg(cfg):
        """Declare the robot, the sensors, the terrain and the light on cfg.scene.

        In Isaac Lab 3.0 the InteractiveScene builds the clone plan from the declared entities, constructs them and
        replicates env_0 (including the PhysX collision filtering with the terrain). The entities keep the names used
        so far, and the env cfg fields (cfg.robot, cfg.terrain, ...) are left in place, so the rest of the code and the
        hydra overrides are unchanged.
        """
        scene = cfg.scene
        scene.robot = cfg.robot
        scene.contact_sensor = cfg.contact_sensor
        # Keep the base-centered scanner for base-height and terrain-orientation terms.
        scene.pose_height_scanner = cfg.pose_height_scanner

        # Use one small height map centered on each foot for the clearance rewards.
        for foot_name in ("FL_foot", "FR_foot", "RL_foot", "RR_foot"):
            # Preserve the configured hierarchy, replacing the leg prefix in each link.
            leg_prefix = foot_name.split("_", 1)[0]
            scanner_cfg = cfg.foot_height_scanner.replace(
                prim_path=cfg.foot_height_scanner.prim_path.replace("FL_", f"{leg_prefix}_"),
                visualizer_cfg=cfg.foot_height_scanner.visualizer_cfg.replace(
                    prim_path=f"/Visuals/{foot_name}HeightScanner"
                ),
            )
            setattr(scene, f"{foot_name.lower()}_height_scanner", scanner_cfg)

        # Add the perceptive scanner only for vision-based locomotion.
        if getattr(cfg, "perceptive_height_scanner", None) is not None:
            scene.perceptive_height_scanner = cfg.perceptive_height_scanner
        # The edge scanner is only used by the feet edge rewards (never observed), so it is available for blind locomotion as well
        if getattr(cfg, "edge_height_scanner", None) is not None:
            scene.edge_height_scanner = cfg.edge_height_scanner
        # we add a depth camera if needed for vision-based locomotion
        if getattr(cfg, "use_depth_camera", False):
            scene.depth_camera = cfg.depth_camera
        # we add the Unitree L2 LiDAR if needed for vision-based locomotion
        if getattr(cfg, "use_unitree_l2_lidar", False):
            scene.unitree_l2_lidar = cfg.unitree_l2_lidar.replace(class_type=UnitreeL2Lidar)

        # we add an imu
        scene.imu = cfg.imu
        # Report ideal projected gravity in the same frame as the IMU measurements.
        scene.pva = PvaCfg(
            prim_path=cfg.imu.prim_path,
            update_period=cfg.imu.update_period,
            offset=PvaCfg.OffsetCfg(pos=cfg.imu.offset.pos, rot=cfg.imu.offset.rot),
        )

        # the scene sets num_envs and env_spacing of the terrain
        scene.terrain = cfg.terrain
        # add lights
        scene.light = AssetBaseCfg(
            prim_path="/World/Light", spawn=sim_utils.DomeLightCfg(intensity=2000.0, color=(0.75, 0.75, 0.75))
        )

    def _setup_scene(self):
        # The entities are constructed and cloned by the InteractiveScene, see _populate_scene_cfg
        self._robot = self.scene["robot"]
        self._contact_sensor = self.scene["contact_sensor"]
        self._pose_height_scanner = self.scene["pose_height_scanner"]
        self._foot_height_scanners = [
            self.scene[f"{foot_name.lower()}_height_scanner"] for foot_name in ("FL_foot", "FR_foot", "RL_foot", "RR_foot")
        ]
        if getattr(self.cfg, "perceptive_height_scanner", None) is not None:
            self._perceptive_height_scanner = self.scene["perceptive_height_scanner"]
        if getattr(self.cfg, "edge_height_scanner", None) is not None:
            self._edge_height_scanner = self.scene["edge_height_scanner"]
        if getattr(self.cfg, "use_depth_camera", False):
            self._depth_camera = self.scene["depth_camera"]
        if getattr(self.cfg, "use_unitree_l2_lidar", False):
            self._unitree_l2_lidar = self.scene["unitree_l2_lidar"]
        self._imu = self.scene["imu"]
        self._pva = self.scene["pva"]
        self._terrain = self.scene.terrain


    def _pre_physics_step(self, actions: torch.Tensor):
        self._previous_previous_actions = self._previous_actions.clone()
        self._previous_actions = self._actions.clone()
        self._actions = actions.clone()
        default_joint_pos_ordered = self._robot.data.default_joint_pos[:, self._ids_joints_order]
        
        # Clip the action
        self._actions = torch.clamp(self._actions, -self.cfg.actions_cfg.desired_clip_actions, self.cfg.actions_cfg.desired_clip_actions)

        # Filter the action with an exponential moving average (low-pass on the filter output, not on the raw actions)
        if(self.cfg.actions_cfg.use_filter_actions):
            alpha = self.cfg.actions_cfg.action_filter_alpha
            self._filtered_actions = alpha * self._actions + (1 - alpha) * self._filtered_actions
            self._processed_actions = self.cfg.actions_cfg.action_scale * self._filtered_actions + default_joint_pos_ordered
        else:
            self._processed_actions = self.cfg.actions_cfg.action_scale * self._actions + default_joint_pos_ordered


    def _apply_action(self):
        self._robot.set_joint_position_target(self._processed_actions, joint_ids=self._ids_joints_order)


    def _make_observation_noise_model(self, terms: list[tuple[str, int]]) -> NoiseModel:
        # Expand the (noise std, bias std) of each term to one value per observation dimension
        noise_std = [self.cfg.observations_cfg.observation_noise_std[name][0] for name, size in terms for _ in range(size)]
        bias_std = [self.cfg.observations_cfg.observation_noise_std[name][1] for name, size in terms for _ in range(size)]

        noise_model_cfg = copy.deepcopy(self.cfg.observation_noise_model)
        noise_model_cfg.noise_cfg.std = torch.tensor(noise_std, device=self.device)
        noise_model_cfg.bias_noise_cfg.std = torch.tensor(bias_std, device=self.device)
        noise_model = noise_model_cfg.class_type(noise_model_cfg, num_envs=self.num_envs, device=self.device)

        # A first call sizes the bias to the observation, otherwise the first reset fails
        noise_model(torch.zeros(self.num_envs, len(noise_std), device=self.device))
        return noise_model

    def _get_observations(self) -> dict:

        # Sample new commands if needed
        custom_events._get_new_random_commands(self)


        # Observation --------------------------------------------------------------------------------------
        clock_data = None
        if(self.cfg.observations_cfg.use_clock_signal):
            # Ramp the step frequency linearly with the commanded xy linear velocity norm:
            # cfg.rewards_cfg.desired_step_freq below cfg.rewards_cfg.step_freq_vel_norm_low, cfg.rewards_cfg.desired_step_freq_max
            # above cfg.rewards_cfg.step_freq_vel_norm_high, linear in between.
            cmd_lin_vel_xy_norm = torch.norm(self._commands[:, :2], dim=1, keepdim=True)
            ramp = (cmd_lin_vel_xy_norm - self.cfg.rewards_cfg.step_freq_vel_norm_low) / (
                self.cfg.rewards_cfg.step_freq_vel_norm_high - self.cfg.rewards_cfg.step_freq_vel_norm_low
            )
            ramp = torch.clamp(ramp, 0.0, 1.0)
            self._step_freq = self.cfg.rewards_cfg.desired_step_freq + ramp * (self.cfg.rewards_cfg.desired_step_freq_max - self.cfg.rewards_cfg.desired_step_freq)
            
            # Increment the phase signal by the step frequency and wrap to [0, 1)
            self._phase_signal += self.step_dt * self._step_freq
            self._phase_signal = self._phase_signal % 1.0
            # While standing the phase is held at the phase offset, as after a reset, so walking always
            # starts from the same point of the gait cycle instead of a random one (possibly mid swing)
            should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01
            self._phase_signal = torch.where(should_move.unsqueeze(1), self._phase_signal, self._phase_offset)
            # Encode the phase as sin/cos so the signal stays continuous at the 1 -> 0 wrap: [sin FL..RR, cos FL..RR]
            # While standing this is the clock of the phase offset (all feet in stance, since offsets < duty factor)
            clock_data = torch.cat([torch.sin(2.0 * torch.pi * self._phase_signal), torch.cos(2.0 * torch.pi * self._phase_signal)], dim=1)

            # OLD: for all the envs that are not moving, we put -1 (outside the unit circle, so distinguishable from any phase)
            #clock_data[:, :] = clock_data[:, :]*should_move.unsqueeze(1).expand(-1, 8) + -1.0* ~should_move.unsqueeze(1).expand(-1, 8)


        # Choosing the main source of observation
        if(self.cfg.base_state_source == "concurrent_se"):
            # If concurrent SE/Learned State Estimator, we predict linear and angular vel from IMU
            base_linear = custom_observations._get_concurrent_state_estimation(self)
            base_ang_vel = self._imu.data.ang_vel_b
            projected_gravity_b = self._pva.data.projected_gravity_b
        elif(self.cfg.base_state_source == "imu"):
            # Using directly the IMU
            base_linear = self._imu.data.lin_acc_b * 0.0 # we don't use the IMU linear acceleration for now, since it is too noisy and not very useful for locomotion
            base_ang_vel = self._imu.data.ang_vel_b
            projected_gravity_b = self._pva.data.projected_gravity_b
        else:
            #Using a model-based state estimation
            base_linear = self._robot.data.root_lin_vel_b
            base_ang_vel = self._robot.data.root_ang_vel_b
            projected_gravity_b = self._robot.data.projected_gravity_b
        
        
        # Standard Obs for the Actor/Critic
        obs = torch.cat(
            [
                tensor
                for tensor in (
                    base_linear,
                    base_ang_vel,
                    projected_gravity_b,
                    self._commands,
                    self._base_pose_commands if self._use_base_pose_commands else None,
                    self._robot.data.joint_pos[:, self._ids_joints_order] - self._robot.data.default_joint_pos[:, self._ids_joints_order],
                    self._robot.data.joint_vel[:, self._ids_joints_order],
                    self._actions,
                    clock_data,
                )
                if tensor is not None
            ],
            dim=-1,
        )
        if(self.cfg.observations_cfg.use_observation_history):
            #the bottom element is the newest observation!!
            self._observation_history = torch.cat((self._observation_history[:,1:,:], obs.unsqueeze(1)), dim=1)
            obs = torch.flatten(self._observation_history, start_dim=1)


        observations = {"common": obs}


        # Add heightmap data to obs if needed
        if(getattr(self.cfg, "perceptive_height_scanner", None) is not None):
            height_data = (
                self._perceptive_height_scanner.data.pos_w[:, 2].unsqueeze(1)
                - self._perceptive_height_scanner.data.ray_hits_w[..., 2]
                - 0.5
            )
            height_data = torch.nan_to_num(height_data, nan=0.0, posinf=1.0, neginf=-1.0)
            height_data = height_data.clip(-1.0, 1.0)
            obs = torch.cat((obs, height_data), dim=-1)   
            # The policy also gets the global height map offset, the critic sees the clean height map
            obs_policy = obs
            if self.cfg.observation_noise_model:
                global_noise_std = self.cfg.observations_cfg.observation_noise_std["height_map_global"][0]
                height_map_offset = self._height_map_global_bias + global_noise_std * torch.randn_like(self._height_map_global_bias)
                obs_policy = torch.cat((obs[:, :-height_data.shape[1]], height_data + height_map_offset), dim=-1)
        else:
            obs_policy = obs


        # Critic OBS could be different if needed
        if(self.cfg.observations_cfg.use_asymmetric_ppo):
            obs_critic = custom_observations._get_privileged_observation_asymmetric(self)
            observations["critic"] = torch.cat((obs, obs_critic), dim=-1)
        else:
            observations["critic"] = obs


        # If RMA, we add some other predicted obs AFTER the critic asymmetric obs to avoid duplication
        if(self.cfg.use_rma):
            # Predict the RMA observation
            obs_rma = custom_observations._get_rma(self)
            obs_policy = torch.cat((obs_policy, obs_rma), dim=-1)


        # Actor OBS - here after the critic to avoid duplication with rma obs
        # if asymmetric ppo is used
        observations["policy"] = obs_policy    
        # ------------------------------------------------------------------------------------------

        # AMP related observation if used (use_amp is set by scripts/amp_rl, not in the robot cfgs)
        if getattr(self.cfg, "use_amp", False):
            obs_amp = torch.cat(
                [
                    tensor
                    for tensor in (
                        #self._robot.data.root_quat_w,
                        self._robot.data.joint_pos[:, self._ids_joints_order],
                        self._robot.data.joint_vel[:, self._ids_joints_order],
                        self._robot.data.root_lin_vel_b,
                        self._robot.data.root_ang_vel_b,
                    )
                    if tensor is not None
                ],
                dim=-1,
            )
            observations["amp"] = obs_amp

        # --------------------------------------------------------------------------------------------
        return observations


    def _get_rewards(self) -> torch.Tensor:

        track_height_exp = custom_rewards.track_height_exp(self)
        track_lin_vel_xy_exp = custom_rewards.track_lin_vel_xy_exp(self)
        track_lin_vel_z_l2 = custom_rewards.track_lin_vel_z_l2(self)
        track_orientation_l2 = custom_rewards.track_orientation_l2(self)
        track_ang_vel_xy_l2 = custom_rewards.track_ang_vel_xy_l2(self)
        track_ang_vel_z_exp = custom_rewards.track_ang_vel_z_exp(self)

        undesired_contacts = custom_rewards.undesired_contacts(self)
        action_rate_l2 = custom_rewards.action_rate_l2(self)
        action_smoothness_l2 = custom_rewards.action_smoothness_l2(self)

        joints_hip_pos_l2 = custom_rewards.joints_hip_pos_l2(self)
        joints_thigh_pos_l2 = custom_rewards.joints_thigh_pos_l2(self)
        joints_calf_pos_l2 = custom_rewards.joints_calf_pos_l2(self)
        joints_acc_l2 = custom_rewards.joints_acc_l2(self)
        joints_torques_l2 = custom_rewards.joints_torques_l2(self)
        joints_energy_l1 = custom_rewards.joints_energy_l1(self)

        feet_air_time = custom_rewards.feet_air_time(self)
        feet_air_time_variance = custom_rewards.feet_air_time_variance(self)

        feet_slide = custom_rewards.feet_slide(self)
        feet_landing_vel_l2 = custom_rewards.feet_landing_vel_l2(self)
        feet_edge_stance = custom_rewards.feet_edge_stance(self)
        feet_edge_swing = custom_rewards.feet_edge_swing(self)
        periodic_contact_suggestion = custom_rewards.periodic_contact_suggestion(self)
        stance_contact_suggestion = custom_rewards.stance_contact_suggestion(self)
        feet_min_stance_contacts = custom_rewards.feet_min_stance_contacts(self)
        feet_height_clearance_mujoco_aperiodic = custom_rewards.feet_height_clearance_mujoco_aperiodic(self)
        feet_height_clearance_mujoco_periodic = custom_rewards.feet_height_clearance_mujoco_periodic(self)
        feet_swing_trajectory_periodic = custom_rewards.feet_swing_trajectory_periodic(self)
        feet_swing_trajectory_aperiodic = custom_rewards.feet_swing_trajectory_aperiodic(self)
        feet_height_clearance_periodic = custom_rewards.feet_height_clearance_periodic(self)
        feet_height_clearance_aperiodic = custom_rewards.feet_height_clearance_aperiodic(self)
        feet_to_hip_distance_l2 = custom_rewards.feet_to_hip_distance_l2(self)
        feet_vertical_surface_contacts = custom_rewards.feet_vertical_surface_contacts(self)

        fmp_style = custom_rewards.fmp_style(self)

        rewards = {
            "track_height_exp": track_height_exp * self.cfg.rewards_cfg.height_reward_scale * self.step_dt,
            "track_lin_vel_xy_exp": track_lin_vel_xy_exp * self.cfg.rewards_cfg.lin_vel_reward_scale * self.step_dt,
            "track_lin_vel_z_l2": track_lin_vel_z_l2 * self.cfg.rewards_cfg.z_vel_reward_scale * self.step_dt,
            "track_orientation_l2": track_orientation_l2 * self.cfg.rewards_cfg.orientation_reward_scale * self.step_dt,
            "track_ang_vel_xy_l2": track_ang_vel_xy_l2 * self.cfg.rewards_cfg.ang_vel_reward_scale * self.step_dt,
            "track_ang_vel_z_exp": track_ang_vel_z_exp * self.cfg.rewards_cfg.yaw_rate_reward_scale * self.step_dt,

            "undesired_contacts": undesired_contacts * self.cfg.rewards_cfg.undersired_contact_reward_scale * self.step_dt,
            "action_rate_l2": action_rate_l2 * self.cfg.rewards_cfg.action_rate_reward_scale * self.step_dt,
            "action_smoothness_l2": action_smoothness_l2 * self.cfg.rewards_cfg.action_smoothness_reward_scale * self.step_dt,

            "joints_hip_pos_l2": joints_hip_pos_l2 * self.cfg.rewards_cfg.joints_hip_position_reward_scale * self.step_dt,
            "joints_thigh_pos_l2": joints_thigh_pos_l2 * self.cfg.rewards_cfg.joints_thigh_position_reward_scale * self.step_dt,
            "joints_calf_pos_l2": joints_calf_pos_l2 * self.cfg.rewards_cfg.joints_calf_position_reward_scale * self.step_dt,
            "joints_acc_l2": joints_acc_l2 * self.cfg.rewards_cfg.joints_accel_reward_scale * self.step_dt,
            "joints_torques_l2": joints_torques_l2 * self.cfg.rewards_cfg.joints_torque_reward_scale * self.step_dt,
            "joints_energy_l1": joints_energy_l1 * self.cfg.rewards_cfg.joints_energy_reward_scale * self.step_dt,

            "feet_air_time": feet_air_time * self.cfg.rewards_cfg.feet_air_time_reward_scale * self.step_dt,
            "feet_air_time_variance": feet_air_time_variance * self.cfg.rewards_cfg.feet_air_time_variance_reward_scale * self.step_dt,
            
            "feet_height_clearance_aperiodic": feet_height_clearance_aperiodic * self.cfg.rewards_cfg.feet_height_clearance_aperiodic_reward_scale * self.step_dt,
            "feet_height_clearance_periodic": feet_height_clearance_periodic * self.cfg.rewards_cfg.feet_height_clearance_periodic_reward_scale * self.step_dt,
            "feet_height_clearance_mujoco_aperiodic": feet_height_clearance_mujoco_aperiodic * self.cfg.rewards_cfg.feet_height_clearance_mujoco_aperiodic_reward_scale * self.step_dt,
            "feet_height_clearance_mujoco_periodic": feet_height_clearance_mujoco_periodic * self.cfg.rewards_cfg.feet_height_clearance_mujoco_periodic_reward_scale * self.step_dt,
            "feet_swing_trajectory_periodic": feet_swing_trajectory_periodic * self.cfg.rewards_cfg.feet_swing_trajectory_periodic_reward_scale * self.step_dt,
            "feet_swing_trajectory_aperiodic": feet_swing_trajectory_aperiodic * self.cfg.rewards_cfg.feet_swing_trajectory_aperiodic_reward_scale * self.step_dt,
            
            "feet_slide": feet_slide * self.cfg.rewards_cfg.feet_slide_reward_scale * self.step_dt,
            "feet_landing_vel_l2": feet_landing_vel_l2 * self.cfg.rewards_cfg.feet_landing_vel_reward_scale * self.step_dt,
            "feet_to_hip_distance_l2": feet_to_hip_distance_l2 * self.cfg.rewards_cfg.feet_to_hip_distance_reward_scale * self.step_dt,
            "feet_edge_stance": feet_edge_stance * self.cfg.rewards_cfg.feet_edge_stance_reward_scale * self.step_dt,
            "feet_edge_swing": feet_edge_swing * getattr(self.cfg.rewards_cfg, "feet_edge_swing_reward_scale", 0.0) * self.step_dt,
            "feet_vertical_surface_contacts": feet_vertical_surface_contacts * self.cfg.rewards_cfg.feet_vertical_surface_contacts_reward_scale * self.step_dt,

            "periodic_contact_suggestion": periodic_contact_suggestion * self.cfg.rewards_cfg.periodic_contact_suggestion_reward_scale * self.step_dt,
            "stance_contact_suggestion": stance_contact_suggestion * self.cfg.rewards_cfg.stance_contact_suggestion_reward_scale * self.step_dt,
            "feet_min_stance_contacts": feet_min_stance_contacts * getattr(self.cfg.rewards_cfg, "feet_min_stance_contacts_reward_scale", 0.0) * self.step_dt,

            "fmp_style": fmp_style * getattr(self.cfg.rewards_cfg, "fmp_style_reward_scale", 0.0) * self.step_dt,
        }
        reward = torch.sum(torch.stack(list(rewards.values())), dim=0)

        # Check for NaNs and Infs
        reward_terms = rewards
        if torch.isnan(reward).any() or torch.isinf(reward).any():
            print("NaN or Inf detected in reward computation. Setting reward to zero for affected environments.")
            breakpoint()  # For debugging purposes
            invalid = torch.isnan(reward) | torch.isinf(reward)
            reward = torch.where(invalid, torch.zeros_like(reward), reward)
            reward_terms = {key: torch.where(invalid, torch.zeros_like(value), value) for key, value in rewards.items()}

        # Reward terms, used by the reward decomposition of moe-rsl-rl (grouped into critics by
        # `moe_cfg.reward_decomposition_cfg`)
        self.extras["reward_terms"] = reward_terms

        # Logging
        for key, value in rewards.items():
            self._episode_sums[key] += value
        lin_vel_command_l1 = torch.sum(torch.abs(self._commands[:, :2]), dim=1)
        tracks_linear_command = lin_vel_command_l1 > 0.01
        lin_vel_l1_error = torch.sum(
            torch.abs(self._commands[:, :2] - self._robot.data.root_lin_vel_b[:, :2]), dim=1
        )
        self._lin_vel_l1_error_sum += lin_vel_l1_error * tracks_linear_command
        self._lin_vel_command_l1_sum += lin_vel_command_l1 * tracks_linear_command

        # Stored after the rewards, so that at the next step it holds the velocity before a possible touchdown
        self._last_feet_vz[:] = self._robot.data.body_lin_vel_w[:, self._feet_ids_robot, 2]
        return reward


    def _get_dones(self) -> tuple[torch.Tensor, torch.Tensor]:
        time_out = self.episode_length_buf >= self.max_episode_length - 1
        net_contact_forces = self._contact_sensor.data.net_forces_w_history
        died_check_base = torch.any(torch.max(torch.norm(net_contact_forces[:, :, self._base_contact_sensor_id], dim=-1), dim=1)[0] > 1.0, dim=1)
        died_check_hips = torch.any(torch.max(torch.norm(net_contact_forces[:, :, self._hip_contact_sensor_ids], dim=-1), dim=1)[0] > 1.0, dim=1) 
        died = torch.logical_or(died_check_base, died_check_hips)
        return died, time_out


    def _reset_idx(self, env_ids: torch.Tensor | None):
        # Isaac Lab 3.0 compat: ids may arrive (or _ALL_INDICES may be) warp arrays
        def _to_torch_ids(ids):
            if ids is not None and not torch.is_tensor(ids):
                import warp as wp
                ids = wp.to_torch(ids)
            return ids.to(dtype=torch.long) if ids is not None else ids

        env_ids = _to_torch_ids(env_ids)
        if env_ids is None or len(env_ids) == self.num_envs:
            env_ids = _to_torch_ids(self._robot._ALL_INDICES)

        lin_vel_command_l1_sum = self._lin_vel_command_l1_sum[env_ids]
        has_linear_velocity_commands = lin_vel_command_l1_sum > 0.0
        lin_vel_l1_error_percent = 100.0 * self._lin_vel_l1_error_sum[env_ids] / torch.clamp(
            lin_vel_command_l1_sum, min=1.0e-6
        )

        if(self._terrain.cfg.terrain_generator is not None and self._terrain.cfg.terrain_generator.curriculum == True):
            # The command changes during an episode, so displacement from the
            # origin is not a reliable measure of tracking quality. Use the
            # episode-level linear-velocity L1 error relative to the commands.
            move_up = torch.logical_and(
                has_linear_velocity_commands,
                lin_vel_l1_error_percent
                < getattr(self.cfg, "terrain_curriculum_move_up_error_percent", 20.0),
            )
            move_down = torch.logical_and(
                has_linear_velocity_commands,
                lin_vel_l1_error_percent
                > getattr(self.cfg, "terrain_curriculum_move_down_error_percent", 50.0),
            )
            # update terrain levels
            self._terrain.update_env_origins(env_ids, move_up, move_down)

        self._robot.reset(env_ids)
        super()._reset_idx(env_ids)
        if len(env_ids) == self.num_envs: 
            # Spread out the resets to avoid spikes in training when many environments reset at a similar time
            self.episode_length_buf[:] = torch.randint_like(self.episode_length_buf, high=int(self.max_episode_length))
        
        # Reset actions and action filtering
        self._actions[env_ids] = 0.0
        self._previous_actions[env_ids] = 0.0
        self._previous_previous_actions[env_ids] = 0.0
        self._filtered_actions[env_ids] = 0.0
        self._last_feet_vz[env_ids] = 0.0
        
        # Reset commands
        custom_events._get_new_random_commands(self, env_ids)

        # Reset swing peak
        self._swing_peak[env_ids] = torch.tensor([0.0, 0.0, 0.0, 0.0], device=self.device)
        self._swing_peak_periodic[env_ids] = torch.tensor([0.0, 0.0, 0.0, 0.0], device=self.device)
        self._swing_obstacle_top[env_ids] = -torch.inf
        self._swing_obstacle_top_periodic[env_ids] = -torch.inf
        
        # Reset contact periodic
        self._phase_signal[env_ids] = self._phase_offset[env_ids].clone()# + self.step_dt * self._step_freq * torch.rand(env_ids.shape[0], 1, device=self.device)*10.
        self._phase_signal[env_ids] = self._phase_signal[env_ids]  % 1.0

        # Reset observation history
        self._observation_history[env_ids] *= 0.0

        # New episode for the FMP style reward: history refilled at the next step, new noise
        if self._fmp_style is not None:
            self._fmp_style.reset(env_ids)

        # Resample the global height map bias
        if self.cfg.observation_noise_model:
            global_bias_std = self.cfg.observations_cfg.observation_noise_std["height_map_global"][1]
            self._height_map_global_bias[env_ids] = global_bias_std * torch.randn(len(env_ids), 1, device=self.device)

        # Reset obs and noise concurrent
        if(self.cfg.base_state_source == "concurrent_se"):
            self._observation_history_concurrent_state_est[env_ids] *= 0.0
            if self.cfg.observation_noise_model:
                self._observation_noise_model_concurrent_state_est.reset(env_ids)
        
        # Reset obs and noise rma
        if(self.cfg.use_rma):
            self._observation_history_rma[env_ids] *= 0.0
            if self.cfg.observation_noise_model:
                self._observation_noise_model_rma.reset(env_ids)

        # Reset robot state
        joint_pos = self._robot.data.default_joint_pos[env_ids]
        joint_pos += torch.zeros_like(joint_pos).uniform_(-0.2, 0.2)
        joint_vel = self._robot.data.default_joint_vel[env_ids]
        default_root_state = self._robot.data.default_root_state[env_ids]
        default_root_state[:, :3] += self._terrain.env_origins[env_ids]
        default_root_state[:, 3:7] = math_utils.random_yaw_orientation(env_ids.shape[0], device=self.device)
        self._robot.write_root_pose_to_sim(default_root_state[:, :7], env_ids)
        self._robot.write_root_velocity_to_sim(default_root_state[:, 7:], env_ids)
        self._robot.write_joint_state_to_sim(joint_pos, joint_vel, None, env_ids)
        
        # Logging
        extras = dict()
        for key in self._episode_sums.keys():
            episodic_sum_avg = torch.mean(self._episode_sums[key][env_ids])
            extras["Episode_Reward/" + key] = episodic_sum_avg / self.max_episode_length_s
            self._episode_sums[key][env_ids] = 0.0
        self.extras["log"] = dict()
        self.extras["log"].update(extras)
        extras = dict()
        extras["Episode_Metric/lin_vel_l1_error_percent"] = torch.sum(lin_vel_l1_error_percent) / torch.clamp(
            torch.count_nonzero(has_linear_velocity_commands), min=1
        )
        extras["Episode_Termination/base_contact"] = torch.count_nonzero(self.reset_terminated[env_ids]).item()
        extras["Episode_Termination/time_out"] = torch.count_nonzero(self.reset_time_outs[env_ids]).item()
        if self._fmp_style is not None:
            # Projection error of each feature group (last step, mean over the envs) and its frozen normalization
            group_errors = self._fmp_style.last_group_errors.mean(dim=0)
            for name, error in zip(FMP_FEATURE_GROUPS, group_errors):
                extras[f"FMP/error_{name}"] = error.item()
            extras["FMP/error_norm"] = self._fmp_style.error_norm
        
        if(self._terrain.cfg.terrain_generator is not None and self._terrain.cfg.terrain_generator.curriculum == True):
            extras["Episode_Curriculum/terrain_levels"] = torch.mean(self._terrain.terrain_levels.float())
        
        self.extras["log"].update(extras)

        self._lin_vel_l1_error_sum[env_ids] = 0.0
        self._lin_vel_command_l1_sum[env_ids] = 0.0


    def _set_debug_vis_impl(self, debug_vis: bool):
        custom_visualizations._set_debug_vis_impl(self, debug_vis)


    def _debug_vis_callback(self, event):
        custom_visualizations._debug_vis_callback(self, event)
