"""RSL-RL PPO runners of the manager-based locomotion envs."""

from isaaclab.utils.configclass import configclass
from isaaclab_rl.rsl_rl import RslRlMLPModelCfg, RslRlOnPolicyRunnerCfg, RslRlPpoAlgorithmCfg, RslRlSymmetryCfg

from copy import deepcopy

from . import amp_cfg, moe_cfg, morphosymm_cfg
from . import rsl_rl_symmetry

# Left-right symmetry: every mini-batch also contains the mirror of its samples (see rsl_rl_symmetry.py)
SYMMETRY_CFG = RslRlSymmetryCfg(
    use_data_augmentation=True,
    use_mirror_loss=False,
    mirror_loss_coeff=0.0,
    data_augmentation_func=rsl_rl_symmetry.compute_symmetric_states,
)


@configclass
class FlatPPORunnerCfg(RslRlOnPolicyRunnerCfg):
    num_steps_per_env = 24
    max_iterations = 1000
    save_interval = 50
    experiment_name = "flat_manager"
    obs_groups = {"actor": ["policy"], "critic": ["critic"]}
    actor = RslRlMLPModelCfg(
        hidden_dims=[128, 128, 128],
        activation="elu",
        obs_normalization=False,
        distribution_cfg=RslRlMLPModelCfg.GaussianDistributionCfg(init_std=1.0),
    )
    critic = RslRlMLPModelCfg(hidden_dims=[128, 128, 128], activation="elu", obs_normalization=False)
    algorithm = RslRlPpoAlgorithmCfg(
        value_loss_coef=1.0,
        use_clipped_value_loss=True,
        clip_param=0.2,
        entropy_coef=0.005,
        num_learning_epochs=5,
        num_mini_batches=4,
        learning_rate=1.0e-3,
        schedule="adaptive",
        gamma=0.99,
        lam=0.95,
        desired_kl=0.01,
        max_grad_norm=1.0,
        symmetry_cfg=SYMMETRY_CFG,
    )

    # AMP (amp-rsl-rl, read only by scripts/amp_rl, which also adds the "amp" observation group to the env)
    dataset = deepcopy(amp_cfg.dataset)
    discriminator = deepcopy(amp_cfg.discriminator)

    # Morphosymm-rl (read only by scripts/morphosymm_rl, which fills it from the observation groups of the env)
    morphologycal_symmetries_cfg = morphosymm_cfg.morphologycal_symmetries_cfg

    # Mixture of Expert Stuff (moe-rsl-rl, read only by scripts/moe_rsl_rl). The reward decomposition needs the
    # per-term rewards, published by train_moe.py in extras["reward_terms"] (see PublishRewardTerms there)
    moe_cfg = moe_cfg.moe_cfg


@configclass
class RoughPPORunnerCfg(FlatPPORunnerCfg):
    max_iterations = 10000
    experiment_name = "rough_manager"
