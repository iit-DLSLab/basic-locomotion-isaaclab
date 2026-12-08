import copy

from isaaclab.utils.configclass import configclass


@configclass
class MorphologycalSymmetriesCfg:
    """Configuration for using morphosymm-rsl-rl.

    The observation names, the joints order and the robot are filled automatically from the env cfg by
    build_morphologycal_symmetries_cfg (called in scripts/morphosymm_rl/train_symm.py and play_symm.py)."""

    class_name: str = "MorphologycalSymmetries"

    obs_space_names_actor = None
    obs_space_names_critic = None
    action_space_names = None
    joints_order = None
    robot_name = None

    state_dependent_std = False
    """Whether the actor emits its action covariance directly, instead of learning a fixed one."""

    small_init_output = True
    """Whether to start the actor mean and the critic value with small (near-zero) initial outputs."""

    symmetric_initialization = True
    """Whether to project the actor/critic initial weights onto the symmetry-equivariant subspace."""

    use_data_augmentation = False
    """Whether to augment the rollout storage with every symmetry-group replica of each collected transition
    (selects PPOSymmDataAugmented). If False, uses the plain equivariant PPO with no augmentation."""


morphologycal_symmetries_cfg = MorphologycalSymmetriesCfg()


def heightmap(scanner_cfg) -> str:
    """Morphosymm name of a height map, 'heightmap:<x points>x<y points>' (same ordering as the Isaac Lab grid)."""
    pattern = scanner_cfg.pattern_cfg
    x_points = int(round(pattern.size[0] / pattern.resolution)) + 1
    y_points = int(round(pattern.size[1] / pattern.resolution)) + 1
    return f"heightmap:{x_points}x{y_points}"


def build_morphologycal_symmetries_cfg(env_cfg, base_cfg=None):
    """Fill the morphosymm cfg from the env cfg. The names follow the order of LocomotionEnv._get_observations:
    keep them in sync when the observations change (as agents/rsl_rl_symmetry.py).

    Morphosymm names: base_lin_vel, gravity (3, vectors), base_ang_vel (3, pseudo-vector), des_base_lin_vel_xy (2),
    des_base_ang_vel_yaw (1), joints_pos, joints_vel (12), clock_data (4, one value per foot), invariant_scalar and
    reflection_sign_flipping_scalar (1), heightmap:<x>x<y>."""
    assert not env_cfg.use_rma, "The RMA prediction has no morphosymm representation"

    # One step of the proprioceptive history
    step = ["base_lin_vel", "base_ang_vel", "gravity", "des_base_lin_vel_xy", "des_base_ang_vel_yaw"]
    if env_cfg.commands_cfg.use_base_pose_commands:
        # height offset, roll, pitch: the roll flips sign under the left-right reflection
        step += ["invariant_scalar", "reflection_sign_flipping_scalar", "invariant_scalar"]
    step += ["joints_pos", "joints_vel", "joints_pos"]  # joint positions, joint velocities, last actions
    if env_cfg.observations_cfg.use_clock_signal:
        step += ["clock_data", "clock_data"]  # sin and cos of the phase of each foot

    # Actor: proprioceptive history + perceptive height map (vision)
    actor = step * env_cfg.observations_cfg.history_length
    if getattr(env_cfg, "perceptive_height_scanner", None) is not None:
        actor += [heightmap(env_cfg.perceptive_height_scanner)]

    # Critic: the actor observations + the privileged ones (custom_observations._get_privileged_observation_asymmetric)
    critic = list(actor)
    if env_cfg.observations_cfg.use_asymmetric_ppo:
        critic += ["clock_data"] * 6  # P and D gains (hip, thigh, calf of each foot)
        critic += ["base_lin_vel"]  # clean base linear velocity
        critic += ["invariant_scalar"] * 2  # height error, terrain pitch
        critic += ["clock_data"] * 4  # contacts, air time, contact time, foot height error
        critic += [heightmap(env_cfg.pose_height_scanner)]
        if getattr(env_cfg, "edge_height_scanner", None) is not None:
            critic += ["clock_data"]  # distance of each foot from the closest edge

    cfg = copy.deepcopy(base_cfg) if base_cfg is not None else MorphologycalSymmetriesCfg()
    cfg.obs_space_names_actor = actor
    cfg.obs_space_names_critic = critic
    cfg.action_space_names = ["joints_pos"]
    cfg.joints_order = list(env_cfg.desired_joints_order)
    # The hips of Pegasus and HyQReal keep their sign under the reflection (mirrored hip axes, symmetry_joint_signs),
    # the ones of Go2, Aliengo, A2 and B2 change it
    cfg.robot_name = "a1-mirrored-hip" if env_cfg.symmetry_joint_signs["hip"] == 1.0 else "a1"
    return cfg
