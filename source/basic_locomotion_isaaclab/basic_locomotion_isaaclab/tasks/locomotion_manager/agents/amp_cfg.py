"""AMP (amp-rsl-rl, scripts/amp_rl) configuration of the manager-based locomotion envs: discriminator, dataset and the
"amp" observation group read by the AMPOnPolicyRunner."""

from dataclasses import MISSING
from pathlib import Path

from isaaclab.managers import ObservationGroupCfg as ObsGroup
from isaaclab.managers import ObservationTermCfg as ObsTerm
from isaaclab.utils.configclass import configclass

from .. import mdp


@configclass
class DiscriminatorCfg:
    """Configuration for the discriminator network."""

    class_name: str = "Discriminator"
    """The discriminator class name. Default is Discriminator."""

    hidden_dims: list[int] = MISSING
    """The hidden dimensions of the discriminator network."""

    reward_scale: float = MISSING
    """The reward coefficient."""

    loss_type: str = "BCEWithLogits"
    """The type of loss to use for training the discriminator. Default is BCEWithLogits."""

    empirical_normalization: bool = False
    """Whether to use empirical normalization for the discriminator inputs. Default is False."""


# AMP dataset configuration consumed by AMPOnPolicyRunner
dataset = {
    "amp_data_path": str(Path(__file__).resolve().parents[6] / "scripts" / "amp_rl" / "amp_dataset"),
    "datasets": {
        "flat": 1.0,
        "boxes": 1.0,
        "stairs": 1.0,
    },
    "slow_down_factor": 1.0,
    "amp_joint_names": [
        "FL_hip_joint", "FR_hip_joint", "RL_hip_joint", "RR_hip_joint",
        "FL_thigh_joint", "FR_thigh_joint", "RL_thigh_joint", "RR_thigh_joint",
        "FL_calf_joint", "FR_calf_joint", "RL_calf_joint", "RR_calf_joint",
    ],
    "velocity_representation": "body_fixed",
}

discriminator = DiscriminatorCfg(
    hidden_dims=[512, 256],
    reward_scale=1.0,
    loss_type="BCEWithLogits",
    empirical_normalization=False,
)


@configclass
class AmpObservationsCfg(ObsGroup):
    """Input of the discriminator: joint positions and velocities (absolute, in the order of the
    joints of the policy), base linear and angular velocities in the base frame. No noise, no history."""

    joint_pos = ObsTerm(func=mdp.joint_pos)
    joint_vel = ObsTerm(func=mdp.joint_vel)
    base_lin_vel = ObsTerm(func=mdp.base_lin_vel)
    base_ang_vel = ObsTerm(func=mdp.base_ang_vel)


def add_amp_observations(env_cfg) -> None:
    """Add the "amp" observation group to the env cfg (called by scripts/amp_rl/train_amp.py and play_amp.py)."""
    joints = env_cfg.observations.policy.joint_pos.params["asset_cfg"]
    amp = AmpObservationsCfg()
    amp.joint_pos.params = {"asset_cfg": joints}
    amp.joint_vel.params = {"asset_cfg": joints}
    env_cfg.observations.amp = amp
