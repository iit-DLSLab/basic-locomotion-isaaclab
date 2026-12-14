"""Event terms of the locomotion env, besides the Isaac Lab ones.

The robot reset places the robot at the origin of its terrain tile with the yaw chosen by the terrain curriculum (SGS)
or a random one. The actuator randomizations are the ones of the actuator models of the repo (Pace delay, hydraulic
delay filters): the gains, joint friction and armature use the Isaac Lab events.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import torch

import isaaclab.utils.math as math_utils
from isaaclab.envs.mdp.events import _randomize_prop_by_op
from isaaclab.managers import SceneEntityCfg

from .utils import resolve_env_ids, t

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


def curriculum_term(env: ManagerBasedRLEnv, name: str):
    """The instance of the class-based curriculum term ``name``, None if the env has no such term."""
    manager = getattr(env, "curriculum_manager", None)
    if manager is None or name not in manager.active_terms:
        return None
    return manager._term_cfgs[manager.active_terms.index(name)].func


def reset_root_state_locomotion(
    env: ManagerBasedRLEnv,
    env_ids: torch.Tensor,
    asset_cfg: SceneEntityCfg = SceneEntityCfg("robot"),
    curriculum_term_name: str = "terrain_levels",
):
    """Default root state at the env origin with zero velocity. The yaw is the one of the travel direction sampled by
    SGS when the terrain curriculum term has one (``spawn_yaw``), otherwise uniform."""
    asset = env.scene[asset_cfg.name]
    ids = resolve_env_ids(env, env_ids)
    root_pose = t(asset.data.default_root_pose)[ids].clone()
    root_vel = t(asset.data.default_root_vel)[ids].clone()
    root_pose[:, :3] += env.scene.env_origins[ids]

    terrain_curriculum = curriculum_term(env, curriculum_term_name)
    spawn_yaw = getattr(terrain_curriculum, "spawn_yaw", None)
    yaw = spawn_yaw(ids) if spawn_yaw is not None else None
    if yaw is None:
        root_pose[:, 3:7] = math_utils.random_yaw_orientation(len(ids), device=env.device)
    else:
        root_pose[:, 3:7] = math_utils.quat_from_euler_xyz(torch.zeros_like(yaw), torch.zeros_like(yaw), yaw)

    asset.write_root_pose_to_sim_index(root_pose=root_pose, env_ids=ids)
    asset.write_root_velocity_to_sim_index(root_velocity=root_vel, env_ids=ids)


def randomize_pace_actuator_delay(
    env: ManagerBasedRLEnv,
    env_ids: torch.Tensor | None,
    asset_cfg: SceneEntityCfg,
    min_delay: int = 0,
    max_delay: int | None = None,
):
    """Delay of the Pace actuators (actuators/pace_actuator.py), an integer number of physics steps in
    [min_delay, max_delay] sampled per env. max_delay None: the largest max_delay of the actuator cfgs of the asset.
    The Pace actuators do not resample their delay at reset by themselves."""
    if min_delay < 0:
        raise ValueError(f"min_delay must be >= 0, got {min_delay}.")
    asset = env.scene[asset_cfg.name]
    if max_delay is None:
        max_delay = max(
            [int(getattr(actuator.cfg, "max_delay", 0) or 0) for actuator in asset.actuators.values()], default=0
        )
    if max_delay < min_delay:
        raise ValueError(f"max_delay must be >= min_delay, got [{min_delay}, {max_delay}].")

    env_ids = resolve_env_ids(env, env_ids)
    if len(env_ids) == 0:
        return
    delays = torch.randint(min_delay, max_delay + 1, (len(env_ids),), dtype=torch.int, device=asset.device)
    for actuator in asset.actuators.values():
        if hasattr(actuator, "update_time_lags"):
            actuator.update_time_lags(delays, env_ids)


def randomize_joint_delay_model(
    env: ManagerBasedRLEnv,
    env_ids: torch.Tensor | None,
    asset_cfg: SceneEntityCfg,
    first_order_delay_filter_distribution_params: tuple[float, float] | None = None,
    second_order_delay_filter_distribution_params: tuple[float, float] | None = None,
    operation: Literal["add", "scale", "abs"] = "abs",
    distribution: Literal["uniform", "log_uniform", "gaussian"] = "uniform",
):
    """First and second order delay filters of the hydraulic actuators (actuators/actuator_hydraulic.py)."""
    asset = env.scene[asset_cfg.name]
    env_ids = resolve_env_ids(env, env_ids)
    if asset_cfg.joint_ids == slice(None):
        joint_ids = slice(None)
    else:
        joint_ids = torch.tensor(asset_cfg.joint_ids, dtype=torch.int, device=asset.device)

    for name, distribution_params in (
        ("first_order_delay_filter", first_order_delay_filter_distribution_params),
        ("second_order_delay_filter", second_order_delay_filter_distribution_params),
    ):
        if distribution_params is None:
            continue
        for actuator in asset.actuators.values():
            actuator_joint_ids = [joint_id in joint_ids for joint_id in actuator.joint_indices]
            if sum(actuator_joint_ids) == 0:
                continue
            value = getattr(actuator, name).to(asset.device).clone()
            value = _randomize_prop_by_op(
                value,
                distribution_params,
                env_ids,
                torch.arange(value.shape[1]),
                operation=operation,
                distribution=distribution,
            )[env_ids][:, actuator_joint_ids]
            getattr(actuator, name)[env_ids[:, None], actuator_joint_ids] = value
