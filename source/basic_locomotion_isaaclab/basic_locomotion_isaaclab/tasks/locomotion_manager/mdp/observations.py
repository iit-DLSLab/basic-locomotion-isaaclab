"""Observation terms of the locomotion env (same observations as locomotion_direct/locomotion_env.py), on top of
the Isaac Lab ones (base_lin_vel, imu_ang_vel, pva_projected_gravity, joint_pos_rel, joint_vel, generated_commands).

- the last action after the noise and the clip, and the perceptive height map;
- networks trained alongside the policy: the concurrent state estimator of the base linear velocity and RMA;
- privileged terms of the critic.
"""

from __future__ import annotations

import copy
import os
from typing import TYPE_CHECKING

import torch

from isaaclab.managers import ManagerTermBase, ObservationTermCfg, SceneEntityCfg
from isaaclab.utils.noise import GaussianNoiseCfg, NoiseModelWithAdditiveBiasCfg

from . import terrain_utils
from .utils import base_pose_command, feet_contacts, t

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


# Proprioception -------------------------------------------------------------------------------------------------------


def last_clipped_action(env: ManagerBasedRLEnv, action_name: str = "joint_pos") -> torch.Tensor:
    """Last action of the policy after the noise and the clip (what the action rate rewards see)."""
    return env.action_manager.get_term(action_name).raw_actions


def height_map(env: ManagerBasedRLEnv, sensor_name: str, offset: float = 0.5) -> torch.Tensor:
    """Height of the scanner above the hits, minus offset, clipped to [-1, 1]."""
    scanner = env.scene.sensors[sensor_name]
    heights = t(scanner.data.pos_w)[:, 2].unsqueeze(1) - t(scanner.data.ray_hits_w)[..., 2] - offset
    heights = torch.nan_to_num(heights, nan=0.0, posinf=1.0, neginf=-1.0)
    return heights.clip(-1.0, 1.0)


def proprioceptive_estimator_input(
    env: ManagerBasedRLEnv, joint_cfg: SceneEntityCfg, action_name: str = "joint_pos"
) -> torch.Tensor:
    """One step of the input of the concurrent state estimator and of RMA: IMU angular velocity, projected gravity,
    velocity command, base pose command (if any), joint positions and velocities, last action."""
    terms = [
        t(env.scene.sensors["imu"].data.ang_vel_b),
        t(env.scene.sensors["pva"].data.projected_gravity_b),
        env.command_manager.get_command("base_velocity"),
    ]
    if "base_pose" in env.command_manager.active_terms:
        terms.append(base_pose_command(env))
    robot = env.scene[joint_cfg.name]
    terms += [
        t(robot.data.joint_pos)[:, joint_cfg.joint_ids] - t(robot.data.default_joint_pos)[:, joint_cfg.joint_ids],
        t(robot.data.joint_vel)[:, joint_cfg.joint_ids],
        last_clipped_action(env, action_name),
    ]
    return torch.cat(terms, dim=-1)


def _estimator_input_noise(env: ManagerBasedRLEnv, group: str, num_joints: int, history_length: int):
    """(noise std, bias std) of each component of the flattened input history, in the order of
    proprioceptive_estimator_input: the ones of the terms with the same name in the observation group ``group``."""
    group_cfg = getattr(env.cfg.observations, group)
    sizes = [("base_ang_vel", 3), ("projected_gravity", 3), ("velocity_commands", 3)]
    if "base_pose" in env.command_manager.active_terms:
        sizes.append(("base_pose_commands", 3))
    sizes += [("joint_pos", num_joints), ("joint_vel", num_joints), ("actions", num_joints)]
    std = {}
    for name, _ in sizes:
        term_cfg = getattr(group_cfg, name, None)
        assert term_cfg is not None and term_cfg.noise is not None, f"No noisy term {name} in the group {group}"
        std[name] = (term_cfg.noise.noise_cfg.std, term_cfg.noise.bias_noise_cfg.std)
    terms = sizes * history_length
    noise = [std[name][0] for name, size in terms for _ in range(size)]
    bias = [std[name][1] for name, size in terms for _ in range(size)]
    return noise, bias


class _SupervisedEstimator(ManagerTermBase):
    """Base of the networks trained alongside the policy (concurrent state estimator, RMA) on the history of
    :func:`proprioceptive_estimator_input`, noisy with the noise of the terms of the observation group
    ``input_noise_group`` (None for no noise): it keeps the history and the noise of the input, adds a sample to the
    dataset every step, trains the network every ``ep_saving_interval`` iterations from ``ep_saving_start`` and saves
    it next to the exported policy (``<log_dir>/exported/<filename>``)."""

    filename: str = ""

    def __init__(self, cfg: ObservationTermCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        from basic_locomotion_isaaclab.tasks.supervised_learning_networks import create_supervised_network

        p = cfg.params
        # last output of each estimator, read by the critic (estimator_output)
        if not hasattr(env, "estimator_outputs"):
            env.estimator_outputs = {}
        single_input = proprioceptive_estimator_input(env, p["joint_cfg"], p["action_name"])
        self.history_length = p["history_length"]
        self.history = torch.zeros(env.num_envs, self.history_length, single_input.shape[1], device=env.device)
        self.network = create_supervised_network(
            single_input.shape[1] * self.history_length,
            self.output_size(env, p),
            network_type=p["network_type"],
            sequence_length=self.history_length,
        )
        self.network.to(env.device)

        self.noise_model = None
        if p["input_noise_group"] is not None:
            noise, bias = _estimator_input_noise(
                env, p["input_noise_group"], len(p["joint_cfg"].joint_ids), self.history_length
            )
            noise_cfg = NoiseModelWithAdditiveBiasCfg(
                noise_cfg=GaussianNoiseCfg(mean=0.0, std=torch.tensor(noise, device=env.device), operation="add"),
                bias_noise_cfg=GaussianNoiseCfg(mean=0.0, std=torch.tensor(bias, device=env.device), operation="abs"),
            )
            self.noise_model = noise_cfg.class_type(noise_cfg, num_envs=env.num_envs, device=env.device)
            # A first call sizes the bias to the input
            self.noise_model(torch.zeros(env.num_envs, len(noise), device=env.device))

    def output_size(self, env, p) -> int:
        raise NotImplementedError

    def reset(self, env_ids=None):
        ids = slice(None) if env_ids is None else env_ids
        self.history[ids] = 0.0
        if self.noise_model is not None:
            self.noise_model.reset(env_ids)

    def _input(self, env, joint_cfg, action_name) -> torch.Tensor:
        # The newest observation is the last one of the history
        step = proprioceptive_estimator_input(env, joint_cfg, action_name)
        self.history = torch.cat((self.history[:, 1:, :], step.unsqueeze(1)), dim=1)
        obs = torch.flatten(self.history, start_dim=1)
        if self.noise_model is not None:
            obs = self.noise_model(obs.clone())
        return obs

    def _iterations(self, env) -> float:
        # Learning iterations (24 env steps each, as in the direct env)
        return env.common_step_counter / 24.0

    def _maybe_train(self, env, batch_size, train_epochs, lr, ep_saving_start, ep_saving_interval):
        iterations = self._iterations(env)
        if (
            iterations % ep_saving_interval == 0
            and iterations > ep_saving_start - 1
            and iterations < 8000.0 - 500
        ):
            self.network.train_network(batch_size=batch_size, epochs=train_epochs, learning_rate=lr, device=env.device)
            log_dir = getattr(env.cfg, "log_dir", None)
            path = self.filename if log_dir is None else os.path.join(log_dir, "exported", self.filename)
            self.network.save_network(path, env.device)


class concurrent_state_estimation(_SupervisedEstimator):
    """Base linear velocity predicted by the concurrent state estimator (ground truth before ``ep_saving_start``,
    then optionally blended from the ground truth to the prediction over ``ep_saving_interval`` iterations)."""

    filename = "concurrent_state_estimator.pth"

    def output_size(self, env, p) -> int:
        return 3

    def __call__(
        self,
        env: ManagerBasedRLEnv,
        joint_cfg: SceneEntityCfg,
        asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
        action_name: str = "joint_pos",
        history_length: int = 5,
        network_type: str = "tcn",
        input_noise_group: str | None = None,
        batch_size: int = 512,
        train_epochs: int = 1000,
        lr: float = 1e-3,
        ep_saving_start: int = 6000,
        ep_saving_interval: int = 1000,
        blend_transition: bool = True,
    ) -> torch.Tensor:
        obs = self._input(env, joint_cfg, action_name)
        ground_truth = t(env.scene[asset_cfg.name].data.root_lin_vel_b)
        self.network.dataset.add_sample(obs, ground_truth)

        iterations = self._iterations(env)
        if iterations > ep_saving_start:
            with torch.no_grad():
                lin_vel = self.network(obs)[:, :3]
            if blend_transition:
                alpha = max(0.0, 1.0 - (iterations - ep_saving_start) / ep_saving_interval)
                if alpha > 0.0:
                    lin_vel = alpha * ground_truth + (1.0 - alpha) * lin_vel
        else:
            lin_vel = ground_truth

        self._maybe_train(env, batch_size, train_epochs, lr, ep_saving_start, ep_saving_interval)
        env.estimator_outputs["concurrent_state_estimation"] = lin_vel
        return lin_vel


class rma_estimation(_SupervisedEstimator):
    """Rapid Motor Adaptation: estimate of the privileged parameters (normalized P and D gains, joint static and
    viscous friction), or of their random latent projection, from the proprioceptive history. The target itself
    before ``ep_saving_start``."""

    filename = "rma.pth"

    def __init__(self, cfg: ObservationTermCfg, env: ManagerBasedRLEnv):
        self.gains = actuator_gains(_term_cfg_copy(cfg, {"asset_cfg": cfg.params["asset_cfg"],
                                                         "actuator_names": cfg.params["actuator_names"]}), env)
        robot = env.scene[cfg.params["asset_cfg"].name]
        self.nominal_static_friction = t(robot.data.joint_friction_coeff).clone()
        self.nominal_viscous_friction = t(robot.data.joint_viscous_friction_coeff).clone()
        super().__init__(cfg, env)
        self.latent_encoder = None
        p = cfg.params
        if p["latent_size"] is not None:
            from basic_locomotion_isaaclab.tasks.supervised_learning_networks import FrozenRandomMlpEncoder

            self.latent_encoder = FrozenRandomMlpEncoder(
                self._privileged(env, p["asset_cfg"], p["actuator_names"]).shape[1],
                p["latent_size"],
                hidden_features=p["latent_encoder_hidden_features"],
                seed=p["latent_encoder_seed"],
            )
            self.latent_encoder.to(env.device)

    def output_size(self, env, p) -> int:
        if p["latent_size"] is not None:
            return p["latent_size"]
        return self._privileged(env, p["asset_cfg"], p["actuator_names"]).shape[1]

    def _privileged(self, env, asset_cfg, actuator_names) -> torch.Tensor:
        robot = env.scene[asset_cfg.name]
        return torch.cat(
            (
                self.gains(env, asset_cfg, actuator_names),
                _normalize(t(robot.data.joint_friction_coeff), self.nominal_static_friction),
                _normalize(t(robot.data.joint_viscous_friction_coeff), self.nominal_viscous_friction),
            ),
            dim=-1,
        )

    def __call__(
        self,
        env: ManagerBasedRLEnv,
        joint_cfg: SceneEntityCfg,
        asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
        actuator_names: tuple[str, ...] = ("hip", "thigh", "calf"),
        action_name: str = "joint_pos",
        history_length: int = 5,
        network_type: str = "mlp",
        input_noise_group: str | None = None,
        latent_size: int | None = 8,
        latent_encoder_hidden_features: int = 128,
        latent_encoder_seed: int = 0,
        batch_size: int = 512,
        train_epochs: int = 1000,
        lr: float = 1e-3,
        ep_saving_start: int = 6000,
        ep_saving_interval: int = 1000,
    ) -> torch.Tensor:
        obs = self._input(env, joint_cfg, action_name)
        target = self._privileged(env, asset_cfg, actuator_names)
        if self.latent_encoder is not None:
            with torch.no_grad():
                target = self.latent_encoder.encode(target)
        self.network.dataset.add_sample(obs, target)

        if self._iterations(env) > ep_saving_start:
            with torch.no_grad():
                output = self.network(obs)
        else:
            output = target

        self._maybe_train(env, batch_size, train_epochs, lr, ep_saving_start, ep_saving_interval)
        env.estimator_outputs["rma_estimation"] = output
        return output


def estimator_output(env: ManagerBasedRLEnv, estimator: str) -> torch.Tensor:
    """Last output of a network trained alongside the policy ("concurrent_state_estimation" or "rma_estimation"),
    computed by the policy group (computed before the critic): the critic observes it without running and training
    the network a second time."""
    return env.estimator_outputs[estimator]


# Privileged (critic) --------------------------------------------------------------------------------------------------


def _normalize(value: torch.Tensor, nominal: torch.Tensor) -> torch.Tensor:
    """value / nominal, 0 where the nominal value is 0."""
    valid = nominal.abs() > torch.finfo(nominal.dtype).eps
    return torch.where(valid, value / torch.where(valid, nominal, torch.ones_like(nominal)), torch.zeros_like(value))


def _term_cfg_copy(cfg, params_):
    cfg = copy.copy(cfg)
    cfg.params = params_
    return cfg


class actuator_gains(ManagerTermBase):
    """P and D gains of the actuators (hip, thigh, calf, each in its joint order), normalized by the nominal ones.

    The nominal gains are read when the observation manager is created, before any reset event randomizes them
    (asset.data.default_joint_stiffness reads 0 for explicit actuators such as the Pace ones)."""

    def __init__(self, cfg: ObservationTermCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        robot = env.scene[cfg.params["asset_cfg"].name]
        names = cfg.params.get("actuator_names", ("hip", "thigh", "calf"))
        self.nominal_stiffness = {name: robot.actuators[name].stiffness.clone() for name in names}
        self.nominal_damping = {name: robot.actuators[name].damping.clone() for name in names}

    def __call__(
        self,
        env: ManagerBasedRLEnv,
        asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
        actuator_names: tuple[str, ...] = ("hip", "thigh", "calf"),
    ) -> torch.Tensor:
        actuators = env.scene[asset_cfg.name].actuators
        stiffness = [_normalize(actuators[name].stiffness, self.nominal_stiffness[name]) for name in actuator_names]
        damping = [_normalize(actuators[name].damping, self.nominal_damping[name]) for name in actuator_names]
        return torch.cat(stiffness + damping, dim=-1)


def base_height_error(
    env: ManagerBasedRLEnv, desired_base_height: float, asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
    sensor_name: str = "pose_height_scanner",
) -> torch.Tensor:
    """|desired_base_height (plus the base pose command) + terrain under the base - base height|."""
    terrain_height = terrain_utils.terrain_height_under_base(env.scene.sensors[sensor_name])
    desired = desired_base_height + base_pose_command(env)[:, 0]
    return torch.abs(desired + terrain_height - t(env.scene[asset_cfg.name].data.root_pos_w)[:, 2]).unsqueeze(1)


def terrain_pitch_obs(env: ManagerBasedRLEnv, sensor_name: str = "pose_height_scanner") -> torch.Tensor:
    return terrain_utils.terrain_pitch(env.scene.sensors[sensor_name], env.device).unsqueeze(1)


def feet_contact_state(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg) -> torch.Tensor:
    return feet_contacts(env.scene.sensors[sensor_cfg.name], sensor_cfg.body_ids).float()


def feet_current_air_time(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg) -> torch.Tensor:
    return torch.clip(t(env.scene.sensors[sensor_cfg.name].data.current_air_time)[:, sensor_cfg.body_ids], max=1.0)


def feet_current_contact_time(env: ManagerBasedRLEnv, sensor_cfg: SceneEntityCfg) -> torch.Tensor:
    return torch.clip(t(env.scene.sensors[sensor_cfg.name].data.current_contact_time)[:, sensor_cfg.body_ids], max=1.0)


def feet_height_error(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    desired_feet_height: float,
    foot_radius: float,
    terrain_height_half_size: float,
) -> torch.Tensor:
    """|desired_feet_height + terrain under the foot - foot bottom| of each foot (see rewards.py for the parameters)."""
    feet_terrain_height = terrain_utils.feet_terrain_heights(env, terrain_height_half_size)
    feet_z = t(env.scene[asset_cfg.name].data.body_pos_w)[:, asset_cfg.body_ids, 2]
    return torch.abs(desired_feet_height + feet_terrain_height + foot_radius - feet_z)


def feet_edge_distance(
    env: ManagerBasedRLEnv,
    asset_cfg: SceneEntityCfg,
    edge_height_threshold: float,
    max_distance: float = 0.3,
    scanner_name: str = "edge_height_scanner",
) -> torch.Tensor:
    """Horizontal distance of each foot from the closest terrain edge (a height jump above edge_height_threshold) of
    the edge height grid, clipped to max_distance (also the value outside the grid or without an edge nearby)."""
    scanner = env.scene.sensors[scanner_name]
    feet_xy, inside = terrain_utils.feet_xy_in_scanner(env, env.scene[asset_cfg.name], asset_cfg.body_ids, scanner)
    distance = terrain_utils.edge_distance(env, scanner, feet_xy, edge_height_threshold)
    distance = torch.where(inside, distance, torch.full_like(distance, max_distance))
    return torch.clamp(distance, max=max_distance)
