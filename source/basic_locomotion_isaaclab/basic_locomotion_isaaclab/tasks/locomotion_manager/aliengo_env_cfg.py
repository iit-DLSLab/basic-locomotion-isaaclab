"""Unitree Aliengo (crawl), manager-based env (ManagerBasedRLEnv). Scene, commands, actions,
observations, rewards, randomizations, terminations and terrain curriculum, written as manager terms (mdp/).

AliengoFlatEnvCfg: flat ground. AliengoRoughBlindEnvCfg: rough terrains, blind policy. AliengoRoughVisionEnvCfg: rough terrains,
the policy also observes a height map around the base.
"""

import isaaclab.sim as sim_utils
import isaaclab.terrains as terrain_gen
from isaaclab.assets import AssetBaseCfg
from isaaclab.envs import ManagerBasedRLEnvCfg
from isaaclab.managers import CurriculumTermCfg as CurrTerm
from isaaclab.managers import EventTermCfg as EventTerm
from isaaclab.managers import ObservationGroupCfg as ObsGroup
from isaaclab.managers import ObservationTermCfg as ObsTerm
from isaaclab.managers import RewardTermCfg as RewTerm
from isaaclab.managers import SceneEntityCfg
from isaaclab.managers import TerminationTermCfg as DoneTerm
from isaaclab.physics import PhysxAutoCfg
from isaaclab.scene import InteractiveSceneCfg
from isaaclab.sensors import ContactSensorCfg, ImuCfg, PvaCfg, RayCasterCfg, patterns
from isaaclab.utils import configclass
from isaaclab.utils.noise import GaussianNoiseCfg
from isaaclab_newton.physics import (
    KaminoPADMMSolverCfg,
    MJWarpSolverCfg,
    NewtonCfg,
    NewtonShapeCfg,
)
from isaaclab_ov.physics import OvPhysxCfg
from isaaclab_physx.physics import PhysxCfg
from isaaclab_tasks.utils import PresetCfg

from basic_locomotion_isaaclab.assets.aliengo_asset import ALIENGO_CFG

from . import mdp
from .mdp.utils import CALVES, FEET, HIPS, THIGHS

##
# Robot constants
##

# Order of the joints of the actions and of the joint observations
JOINT_ORDER = [
    "FL_hip_joint", "FR_hip_joint", "RL_hip_joint", "RR_hip_joint",
    "FL_thigh_joint", "FR_thigh_joint", "RL_thigh_joint", "RR_thigh_joint",
    "FL_calf_joint", "FR_calf_joint", "RL_calf_joint", "RR_calf_joint",
]

ROBOT_JOINTS = SceneEntityCfg("robot", joint_names=JOINT_ORDER, preserve_order=True)
ROBOT_FEET = SceneEntityCfg("robot", body_names=FEET, preserve_order=True)
CONTACT_FEET = SceneEntityCfg("contact_forces", body_names=FEET, preserve_order=True)

# Position of the IMU in the base frame [m]
IMU_POS = (0.0, 0.0, 0.0)

DESIRED_BASE_HEIGHT = 0.35  # [m] base height above the terrain under it
FOOT_RADIUS = 0.0265  # [m] radius of the foot collision sphere (the foot body is its center)
DESIRED_FEET_HEIGHT = 0.05  # [m] swing height of the foot bottom
EDGE_HEIGHT_THRESHOLD = 0.05  # [m] height jump between two cells of the edge height grid that counts as an edge

# Parameters of the swing height rewards (see mdp/rewards.py)
FEET_SWING_PARAMS = {
    "desired_feet_height": DESIRED_FEET_HEIGHT,
    "foot_radius": FOOT_RADIUS,
    "terrain_height_half_size": 0.05,  # [m] terrain under a foot = mean of the foot scanner rays within this distance
    "obstacle_clearance": True,  # raise the swing height by the obstacle ahead of the foot
    "obstacle_max_height": 0.18,  # [m] the highest obstacle of the rough terrains
}

# History of the proprioceptive observations
HISTORY_LENGTH = 5

##
# Physics
##


@configclass
class PhysicsCfg(PresetCfg):
    isaacsim_physx = PhysxCfg(gpu_max_rigid_patch_count=2**23)
    ovphysx = OvPhysxCfg(gpu_max_rigid_patch_count=2**23)
    physx = PhysxAutoCfg(
        isaacsim_physx=isaacsim_physx,
        ovphysx=ovphysx,
    )
    newton_mjwarp = NewtonCfg(
        solver_cfg=MJWarpSolverCfg(
            njmax=1000,
            nconmax=300,
            cone="pyramidal",
            impratio=1.0,
            integrator="implicitfast",
            use_mujoco_contacts=False,
        ),
        num_substeps=2,
        debug_mode=False,
        default_shape_cfg=NewtonShapeCfg(margin=0.0, ke=160000.0, kd=1100.0),
    )
    newton_kamino = NewtonCfg(solver_cfg=KaminoPADMMSolverCfg(max_contacts_per_world=64))
    default = newton_mjwarp


##
# Scene
##

@configclass
class SceneCfg(InteractiveSceneCfg):
    terrain = terrain_gen.TerrainImporterCfg(
        prim_path="/World/ground",
        terrain_type="plane",
        collision_group=-1,
        # "max" (not "multiply"): Newton/MJWarp ignores "multiply" and always uses max (IsaacLab PR #8877).
        # With max + low ground mu, effective mu = max(0.2, robot mu) -> spans the full randomized range on all
        # backends.
        physics_material=sim_utils.RigidBodyMaterialCfg(
            friction_combine_mode="max",
            restitution_combine_mode="multiply",
            static_friction=0.2,
            dynamic_friction=0.2,
            restitution=0.0,
        ),
        debug_vis=False,
    )
    robot = ALIENGO_CFG.replace(prim_path="{ENV_REGEX_NS}/Robot")
    contact_forces = ContactSensorCfg(
        prim_path="{ENV_REGEX_NS}/Robot/.*",
        history_length=3,
        track_air_time=True,
    )
    # IMU on the base (for now we can't use the sites of the xml) and the ideal projected gravity in its frame
    imu = ImuCfg(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base",
        offset=ImuCfg.OffsetCfg(pos=IMU_POS),
        debug_vis=False,
    )
    pva = PvaCfg(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base",
        offset=PvaCfg.OffsetCfg(pos=IMU_POS),
    )
    # base height and terrain pitch (rewards, privileged observations)
    pose_height_scanner = RayCasterCfg(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base",
        offset=RayCasterCfg.OffsetCfg(pos=(0.0, 0.0, 2.0)),
        ray_alignment="yaw",
        pattern_cfg=patterns.GridPatternCfg(resolution=0.2, size=[0.6, 0.6]),
        debug_vis=False,
        mesh_prim_paths=["/World/ground"],
        global_world_only=True,
    )
    # one small height map on each foot (swing height rewards)
    fl_foot_height_scanner = RayCasterCfg(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base/FL_hip/FL_thigh/FL_calf/FL_foot",
        offset=RayCasterCfg.OffsetCfg(pos=(0.0, 0.0, 2.0)),
        ray_alignment="yaw",
        pattern_cfg=patterns.GridPatternCfg(resolution=0.05, size=[0.3, 0.3]),
        debug_vis=False,
        mesh_prim_paths=["/World/ground"],
        global_world_only=True,
    )
    fr_foot_height_scanner = fl_foot_height_scanner.replace(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base/FR_hip/FR_thigh/FR_calf/FR_foot",
    )
    rl_foot_height_scanner = fl_foot_height_scanner.replace(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base/RL_hip/RL_thigh/RL_calf/RL_foot",
    )
    rr_foot_height_scanner = fl_foot_height_scanner.replace(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base/RR_hip/RR_thigh/RR_calf/RR_foot",
    )
    # fine height grid for the feet edge rewards and the privileged distance of the feet from the closest edge
    # (no edges on flat ground)
    edge_height_scanner = RayCasterCfg(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base",
        offset=RayCasterCfg.OffsetCfg(pos=(0.0, 0.0, 2.0)),
        ray_alignment="yaw",
        pattern_cfg=patterns.GridPatternCfg(resolution=0.05, size=[1.2, 1.2]),
        debug_vis=False,
        mesh_prim_paths=["/World/ground"],
        global_world_only=True,
    )
    # height map in front of the base, observed only by the vision envs
    perceptive_height_scanner = RayCasterCfg(
        prim_path="{ENV_REGEX_NS}/Robot/Geometry/base",
        offset=RayCasterCfg.OffsetCfg(pos=(0.4, 0.0, 2.0)),
        ray_alignment="yaw",
        pattern_cfg=patterns.GridPatternCfg(resolution=0.1, size=[0.6, 0.8]),
        debug_vis=False,
        mesh_prim_paths=["/World/ground"],
        global_world_only=True,
    )

    light = AssetBaseCfg(
        prim_path="/World/Light",
        spawn=sim_utils.DomeLightCfg(intensity=2000.0, color=(0.75, 0.75, 0.75)),
    )


##
# MDP
##


@configclass
class CommandsCfg:
    """base_velocity must come first: base_pose and gait read it."""

    base_velocity = mdp.LocomotionVelocityCommandCfg(
        # each command is sampled uniformly in [-max, max]
        lin_vel_x_max=0.6,  # [m/s]
        lin_vel_y_max=0.3,  # [m/s]
        ang_vel_z_max=0.5,  # [rad/s], also the clip of the yaw rate of the heading commands
        # the first num_standing_envs envs always get a zero command (not recorded by SGS)
        num_standing_envs=500,
        # fraction of the commands whose yaw rate tracks a desired heading: wz = stiffness * heading error
        heading_envs_fraction=0.5,
        heading_stiffness=0.5,  # [1/s]
    )
    # Base pose while standing (height offset, roll, pitch): mdp.BasePoseCommandCfg() to use it, and add the term
    # base_pose_commands = ObsTerm(func=mdp.generated_commands, params={"command_name": "base_pose"},
    # noise=mdp.additive_bias_noise(0.01, 0.01)) after
    # velocity_commands in the policy and in the critic
    base_pose: mdp.BasePoseCommandCfg | None = None
    # Crawl: one leg at a time. The step frequency grows from step_freq to step_freq_max with the norm of the
    # velocity command, from step_freq_vel_norm_low to step_freq_vel_norm_high [m/s].
    # Trot (diagonal legs together): step_freq=1.4, step_freq_max=2.0, duty_factor=0.65, phase_offset=[0.0, 0.5, 0.5, 0.0]
    gait = mdp.GaitCommandCfg(
        step_freq=1.0,  # [Hz]
        step_freq_max=1.2,  # [Hz]
        step_freq_vel_norm_low=0.0,
        step_freq_vel_norm_high=0.6,
        duty_factor=0.8,  # fraction of the step in stance
        phase_offset=[0.5, 1.0, 0.75, 1.25],  # FL, FR, RL, RR
    )


@configclass
class ActionsCfg:
    joint_pos = mdp.LocomotionJointPositionActionCfg(
        asset_name="robot",
        joint_names=JOINT_ORDER,
        preserve_order=True,
        scale=0.5,
        use_default_offset=True,
        raw_action_clip=3.0,
        filter_alpha=0.8,
        noise_model=mdp.additive_bias_noise(0.05, 0.015),
    )


@configclass
class ObservationsCfg:
    @configclass
    class PolicyCfg(ObsGroup):
        """Proprioception with history, from the sensors of the robot: IMU angular velocity, gravity at the IMU and
        base linear velocity of the concurrent state estimator (mdp.base_lin_vel, mdp.base_ang_vel and
        mdp.projected_gravity for the ground truth)."""

        base_lin_vel = ObsTerm(
            func=mdp.concurrent_state_estimation,
            params={
                "joint_cfg": ROBOT_JOINTS,
                "input_noise_group": "policy",  # input noise: the one of the policy terms
                "history_length": 5,
                "network_type": "tcn",
                "ep_saving_start": 6000,  # [iterations] ground truth before, then blended to the estimate
                "ep_saving_interval": 1000,  # [iterations] training and saving interval
            },
            noise=mdp.additive_bias_noise(0.05, 0.01),
            history_length=HISTORY_LENGTH,
        )
        base_ang_vel = ObsTerm(
            func=mdp.imu_ang_vel,
            noise=mdp.additive_bias_noise(0.05, 0.01),
            history_length=HISTORY_LENGTH,
        )
        projected_gravity = ObsTerm(
            func=mdp.pva_projected_gravity,
            noise=mdp.additive_bias_noise(0.05, 0.01),
            history_length=HISTORY_LENGTH,
        )
        velocity_commands = ObsTerm(
            func=mdp.generated_commands,
            params={"command_name": "base_velocity"},
            noise=mdp.additive_bias_noise(0.01, 0.01),
            history_length=HISTORY_LENGTH,
        )
        joint_pos = ObsTerm(
            func=mdp.joint_pos_rel,
            params={"asset_cfg": ROBOT_JOINTS},
            noise=mdp.additive_bias_noise(0.01, 0.01),
            history_length=HISTORY_LENGTH,
        )
        joint_vel = ObsTerm(
            func=mdp.joint_vel,
            params={"asset_cfg": ROBOT_JOINTS},
            noise=mdp.additive_bias_noise(0.1, 0.01),
            history_length=HISTORY_LENGTH,
        )
        actions = ObsTerm(
            func=mdp.last_clipped_action,
            params={"action_name": "joint_pos"},
            noise=mdp.additive_bias_noise(0.01, 0.01),
            history_length=HISTORY_LENGTH,
        )
        # clock of the gait (sin and cos of the phase of each leg)
        clock = ObsTerm(
            func=mdp.generated_commands,
            params={"command_name": "gait"},
            noise=mdp.additive_bias_noise(0.01, 0.01),
            history_length=HISTORY_LENGTH,
        )
        # perceptive height map (vision envs)
        height_map: ObsTerm | None = None
        # Rapid Motor Adaptation estimate of the gains and frictions from the proprioceptive history: to use it,
        # ObsTerm(func=mdp.rma_estimation, params={"joint_cfg": ROBOT_JOINTS,
        # "input_noise_group": "policy"}, noise=mdp.additive_bias_noise(0.02, 0.01))
        rma: ObsTerm | None = None

        enable_corruption = True

    @configclass
    class CriticCfg(PolicyCfg):
        """The observations of the policy, without noise (enable_corruption=False), and the privileged terms."""

        # the last estimate of the concurrent state estimator of the policy (not run twice)
        base_lin_vel = ObsTerm(
            func=mdp.estimator_output,
            params={"estimator": "concurrent_state_estimation"},
            history_length=HISTORY_LENGTH,
        )
        # not a second RMA term, which would train another network: with RMA in the policy, the critic can observe its
        # estimate with ObsTerm(func=mdp.estimator_output, params={"estimator": "rma_estimation"})
        rma: ObsTerm | None = None

        # privileged
        actuator_gains = ObsTerm(
            func=mdp.actuator_gains,
        )
        base_lin_vel_true = ObsTerm(
            func=mdp.base_lin_vel,
        )
        base_height_error = ObsTerm(
            func=mdp.base_height_error,
            params={"desired_base_height": DESIRED_BASE_HEIGHT},
        )
        terrain_pitch = ObsTerm(
            func=mdp.terrain_pitch_obs,
        )
        feet_contacts = ObsTerm(
            func=mdp.feet_contact_state,
            params={"sensor_cfg": CONTACT_FEET},
        )
        feet_air_time = ObsTerm(
            func=mdp.feet_current_air_time,
            params={"sensor_cfg": CONTACT_FEET},
        )
        feet_contact_time = ObsTerm(
            func=mdp.feet_current_contact_time,
            params={"sensor_cfg": CONTACT_FEET},
        )
        feet_height_error = ObsTerm(
            func=mdp.feet_height_error,
            params={
                "asset_cfg": ROBOT_FEET,
                "desired_feet_height": DESIRED_FEET_HEIGHT,
                "foot_radius": FOOT_RADIUS,
                "terrain_height_half_size": FEET_SWING_PARAMS["terrain_height_half_size"],
            },
        )
        pose_height_map = ObsTerm(
            func=mdp.height_map,
            params={"sensor_name": "pose_height_scanner"},
        )
        # distance of the feet from the closest terrain edge (max_distance on flat ground)
        feet_edge_distance = ObsTerm(
            func=mdp.feet_edge_distance,
            params={"asset_cfg": ROBOT_FEET, "edge_height_threshold": EDGE_HEIGHT_THRESHOLD, "max_distance": 0.3},
        )

        enable_corruption = False

    policy: PolicyCfg = PolicyCfg()
    critic: CriticCfg = CriticCfg()


@configclass
class EventCfg:
    physics_material = EventTerm(
        func=mdp.randomize_rigid_body_material,
        mode="startup",
        params={
            "asset_cfg": SceneEntityCfg("robot", body_names=".*"),
            "static_friction_range": (0.2, 1.25),
            "dynamic_friction_range": (0.2, 1.25),
            "restitution_range": (0.0, 0.1),
            "num_buckets": 64,
        },
    )
    add_base_mass = EventTerm(
        func=mdp.randomize_rigid_body_mass,
        mode="startup",
        params={
            "asset_cfg": SceneEntityCfg("robot", body_names="base"),
            "mass_distribution_params": (-5.0, 5.0),
            "operation": "add",
        },
    )
    base_com = EventTerm(
        func=mdp.randomize_rigid_body_com,
        mode="startup",
        params={
            "asset_cfg": SceneEntityCfg("robot", body_names="base"),
            "com_range": {"x": (-0.02, 0.02), "y": (-0.02, 0.02), "z": (-0.02, 0.02)},
        },
    )
    scale_all_link_masses = EventTerm(
        func=mdp.randomize_rigid_body_mass,
        mode="startup",
        params={
            "asset_cfg": SceneEntityCfg("robot", body_names=".*"),
            "mass_distribution_params": (0.9, 1.1),
            "operation": "scale",
        },
    )
    base_external_force_torque = EventTerm(
        func=mdp.apply_external_force_torque,
        mode="reset",
        params={
            "asset_cfg": SceneEntityCfg("robot", body_names="base"),
            "force_range": (-5.0, 5.0),
            "torque_range": (-5.0, 5.0),
        },
    )
    randomize_joint_parameters = EventTerm(
        func=mdp.randomize_joint_parameters,
        mode="reset",
        params={
            "asset_cfg": SceneEntityCfg("robot", joint_names=[".*"]),
            "friction_distribution_params": (0.8, 1.2),
            "armature_distribution_params": (0.8, 1.2),
            "operation": "scale",
            "distribution": "uniform",
        },
    )
    actuator_gains = EventTerm(
        func=mdp.randomize_actuator_gains,
        mode="reset",
        params={
            "asset_cfg": SceneEntityCfg("robot", joint_names=".*"),
            "stiffness_distribution_params": (0.8, 1.2),
            "damping_distribution_params": (0.8, 1.2),
            "operation": "scale",
            "distribution": "uniform",
        },
    )
    randomize_pace_actuator_delay = EventTerm(
        func=mdp.randomize_pace_actuator_delay,
        mode="reset",
        params={"asset_cfg": SceneEntityCfg("robot", joint_names=[".*"]), "min_delay": 0},
    )
    reset_base = EventTerm(
        func=mdp.reset_root_state_locomotion,
        mode="reset",
        params={"curriculum_term_name": "terrain_levels"},
    )
    reset_robot_joints = EventTerm(
        func=mdp.reset_joints_by_offset,
        mode="reset",
        params={"position_range": (-0.2, 0.2), "velocity_range": (0.0, 0.0)},
    )
    push_robot = EventTerm(
        func=mdp.push_by_setting_velocity,
        mode="interval",
        interval_range_s=(10.0, 15.0),
        # the timer keeps running across the resets
        resample_interval_on_reset=False,
        params={
            "velocity_range": {
                "x": (-0.5, 0.5), "y": (-0.5, 0.5), "z": (-0.5, 0.5),
                "roll": (-0.5, 0.5), "pitch": (-0.5, 0.5), "yaw": (-0.5, 0.5),
            }
        },
    )


@configclass
class RewardsCfg:
    """Terms with weight 0 are commented out: uncomment one and set its weight to use it."""

    # Tracking
    track_height_exp = RewTerm(
        func=mdp.track_height_exp,
        weight=1.0,
        params={"desired_base_height": DESIRED_BASE_HEIGHT},
    )
    track_lin_vel_xy_exp = RewTerm(
        func=mdp.track_lin_vel_xy_exp,
        weight=2.0,
    )
    lin_vel_z_l2 = RewTerm(
        func=mdp.lin_vel_z_l2,
        weight=-2.0,
    )
    track_orientation_l2 = RewTerm(
        func=mdp.track_orientation_l2,
        weight=-10.0,
    )
    ang_vel_xy_l2 = RewTerm(
        func=mdp.ang_vel_xy_l2,
        weight=-0.25,
    )
    track_ang_vel_z_exp = RewTerm(
        func=mdp.track_ang_vel_z_exp,
        weight=0.5,
    )

    # Contacts and actions
    undesired_contacts = RewTerm(
        func=mdp.undesired_contacts,
        weight=-1.0,
        params={"sensor_cfg": SceneEntityCfg("contact_forces", body_names=["base"] + HIPS + THIGHS + CALVES)},
    )
    action_rate_l2 = RewTerm(
        func=mdp.action_rate_l2,
        weight=-0.01,
    )
    action_smoothness_l2 = RewTerm(
        func=mdp.action_smoothness_l2,
        weight=-0.001,
    )

    # Joints
    # joint_deviation_hip_l2 = RewTerm(
    #     func=mdp.joint_deviation_l2,
    #     weight=0.0,
    #     params={"asset_cfg": SceneEntityCfg("robot", joint_names=".*_hip_joint")},
    # )
    # joint_deviation_thigh_l2 = RewTerm(
    #     func=mdp.joint_deviation_l2,
    #     weight=0.0,
    #     params={"asset_cfg": SceneEntityCfg("robot", joint_names=".*_thigh_joint")},
    # )
    # joint_deviation_calf_l2 = RewTerm(
    #     func=mdp.joint_deviation_l2,
    #     weight=0.0,
    #     params={"asset_cfg": SceneEntityCfg("robot", joint_names=".*_calf_joint")},
    # )
    joint_acc_l2 = RewTerm(
        func=mdp.joint_acc_l2,
        weight=-2.5e-7,
    )
    joint_torques_l2 = RewTerm(
        func=mdp.joint_torques_l2,
        weight=-2.5e-6,
    )
    joint_energy_l1 = RewTerm(
        func=mdp.joint_energy_l1,
        weight=-1e-4,
    )

    # Feet timing
    feet_air_time = RewTerm(
        func=mdp.feet_air_time,
        weight=0.25,
        params={"sensor_cfg": CONTACT_FEET},
    )
    # feet_air_time_variance = RewTerm(
    #     func=mdp.feet_air_time_variance,
    #     weight=0.0,
    #     params={"sensor_cfg": CONTACT_FEET},
    # )
    # periodic_contact_suggestion = RewTerm(
    #     func=mdp.periodic_contact_suggestion,
    #     weight=0.0,
    #     params={"sensor_cfg": CONTACT_FEET},
    # )
    stance_contact_suggestion = RewTerm(
        func=mdp.stance_contact_suggestion,
        weight=1.0,
        params={"sensor_cfg": CONTACT_FEET},
    )
    # Maximum number of feet in the air at the same time: every foot beyond it is penalized. A crawl keeps at least
    # 3 feet on the ground (1 in the air), a trot at least the stance diagonal (2 in the air). grace [s]: air time
    # before a foot counts as lifted (ignores the swing hand-over overlaps of a crawl)
    # feet_min_stance_contacts = RewTerm(
    #     func=mdp.feet_min_stance_contacts,
    #     weight=0.0,
    #     params={"sensor_cfg": CONTACT_FEET, "max_feet_in_air": 1, "grace": 0.05},
    # )

    # Feet swing height
    # feet_height_clearance_periodic = RewTerm(
    #     func=mdp.feet_height_clearance_periodic,
    #     weight=0.0,
    #     params={"asset_cfg": ROBOT_FEET, **FEET_SWING_PARAMS},
    # )
    # feet_height_clearance_aperiodic = RewTerm(
    #     func=mdp.feet_height_clearance_aperiodic,
    #     weight=0.0,
    #     params={"asset_cfg": ROBOT_FEET, **FEET_SWING_PARAMS},
    # )
    # feet_height_clearance_mujoco_periodic = RewTerm(
    #     func=mdp.feet_height_clearance_mujoco,
    #     weight=0.0,
    #     params={"asset_cfg": ROBOT_FEET, "sensor_cfg": CONTACT_FEET, "periodic": True, **FEET_SWING_PARAMS},
    # )
    feet_height_clearance_mujoco_aperiodic = RewTerm(
        func=mdp.feet_height_clearance_mujoco,
        weight=0.25,
        params={"asset_cfg": ROBOT_FEET, "sensor_cfg": CONTACT_FEET, "periodic": False, **FEET_SWING_PARAMS},
    )
    # feet_swing_trajectory_periodic = RewTerm(
    #     func=mdp.feet_swing_trajectory_periodic,
    #     weight=0.0,
    #     params={"asset_cfg": ROBOT_FEET, **FEET_SWING_PARAMS},
    # )
    # feet_swing_trajectory_aperiodic = RewTerm(
    #     func=mdp.feet_swing_trajectory_aperiodic,
    #     weight=0.0,
    #     params={"asset_cfg": ROBOT_FEET, "sensor_cfg": CONTACT_FEET, **FEET_SWING_PARAMS},
    # )

    # Feet contacts and placement
    feet_slide = RewTerm(
        func=mdp.feet_slide,
        weight=-0.25,
        params={"asset_cfg": ROBOT_FEET, "sensor_cfg": CONTACT_FEET},
    )
    feet_landing_vel_l2 = RewTerm(
        func=mdp.feet_landing_vel_l2,
        weight=-0.5,
        params={"asset_cfg": ROBOT_FEET, "sensor_cfg": CONTACT_FEET},
    )
    # feet_to_hip_distance_l2 = RewTerm(
    #     func=mdp.feet_to_hip_distance_l2,
    #     weight=0.0,
    #     params={
    #         "asset_cfg": ROBOT_FEET,
    #         "hip_cfg": SceneEntityCfg("robot", body_names=HIPS, preserve_order=True),
    #         "desired_hip_offset_x": 0.0,
    #         "desired_hip_offset_y": 0.083,
    #     },
    # )
    # Feet edge terms: zero without the edge height scanner (flat env)
    # feet_edge_stance = RewTerm(
    #     func=mdp.feet_edge_stance,
    #     weight=0.0,
    #     params={
    #         "asset_cfg": ROBOT_FEET,
    #         "sensor_cfg": CONTACT_FEET,
    #         "foot_radius": FOOT_RADIUS,
    #         "edge_height_threshold": EDGE_HEIGHT_THRESHOLD,
    #         "margin": 0.04,
    #     },
    # )
    # feet_edge_swing = RewTerm(
    #     func=mdp.feet_edge_swing,
    #     weight=0.0,
    #     params={
    #         "asset_cfg": ROBOT_FEET,
    #         "sensor_cfg": CONTACT_FEET,
    #         "foot_radius": FOOT_RADIUS,
    #         "edge_height_threshold": EDGE_HEIGHT_THRESHOLD,
    #         "margin": 0.04,
    #         "height_margin": 0.01,
    #     },
    # )
    feet_vertical_surface_contacts = RewTerm(
        func=mdp.feet_vertical_surface_contacts,
        weight=-1.5,
        params={
            "asset_cfg": ROBOT_FEET,
            "sensor_cfg": CONTACT_FEET,
            "foot_radius": FOOT_RADIUS,
            "edge_height_threshold": EDGE_HEIGHT_THRESHOLD,
            "height_margin": 0.01,
        },
    )

    # Style (Flow-Matching Motion Prior, scripts/fmp/README_fmp.md), disabled (weight 0): set a weight to use it
    # fmp_style = RewTerm(
    #     func=mdp.fmp_style,
    #     weight=0.0,
    #     params={
    #         # Flow-Matching Motion Prior of the crawl (needs from pathlib import Path)
    #         "prior_path": str(
    #             Path(__file__).resolve().parents[5] / "scripts" / "fmp" / "priors" / "aliengo_fmp_crawl.pt"
    #         ),
    #         "tau_s": 0.5,
    #         "num_steps": 4,
    #         "kappa": 6.0,
    #         "group_weights": {"joints": 3.0},
    #         "error_norm_warmup_steps": 1200,
    #         "error_norm": None,
    #     },
    # )


@configclass
class TerminationsCfg:
    time_out = DoneTerm(
        func=mdp.time_out_before_max_length,
        time_out=True,
    )
    base_contact = DoneTerm(
        func=mdp.illegal_contact_any,
        params={"sensor_cfg": SceneEntityCfg("contact_forces", body_names=["base"] + HIPS), "threshold": 1.0},
    )


@configclass
class CurriculumCfg:
    # Terrain curriculum of the rough envs, none by default. Velocity error based:
    #   CurrTerm(func=mdp.terrain_curriculum, params={"mode": "velocity", "sgs_cfg": mdp.SgsCfg()})
    # Success-Guided Sampling:
    #   CurrTerm(func=mdp.terrain_curriculum, params={"mode": "sgs", "sgs_cfg": mdp.SgsCfg()})
    terrain_levels: CurrTerm | None = None


##
# Environments
##


@configclass
class AliengoFlatEnvCfg(ManagerBasedRLEnvCfg):
    scene: SceneCfg = SceneCfg(num_envs=4096, env_spacing=4.0, replicate_physics=True)
    observations: ObservationsCfg = ObservationsCfg()
    actions: ActionsCfg = ActionsCfg()
    commands: CommandsCfg = CommandsCfg()
    rewards: RewardsCfg = RewardsCfg()
    terminations: TerminationsCfg = TerminationsCfg()
    events: EventCfg = EventCfg()
    curriculum: CurriculumCfg = CurriculumCfg()

    # Sign of each joint type after the left-right reflection (agents/rsl_rl_symmetry.py), from the MJCF kinematics:
    # the hip axes are along +x on both sides, so the hips change sign
    symmetry_joint_signs: dict = {"hip": -1.0, "thigh": 1.0, "calf": 1.0}

    def __post_init__(self):
        # general settings
        self.decimation = 4
        self.episode_length_s = 20.0
        # simulation settings
        self.sim.dt = 1 / 200
        self.sim.render_interval = self.decimation
        self.sim.physics_material = self.scene.terrain.physics_material
        self.sim.physics = PhysicsCfg()
        self.sim.use_newton_actuators = False
        # the contact sensor updates at the physics rate
        self.scene.contact_forces.update_period = self.sim.dt
        # the tiles of the terrain generator are laid out by difficulty only with a terrain curriculum
        if self.scene.terrain.terrain_generator is not None:
            self.scene.terrain.terrain_generator.curriculum = self.curriculum.terrain_levels is not None


@configclass
class AliengoRoughBlindEnvCfg(AliengoFlatEnvCfg):
    def __post_init__(self):
        # the rough terrains instead of the flat ground (before super().__post_init__(), which lays out the tiles for
        # the terrain curriculum)
        self.scene.terrain = terrain_gen.TerrainImporterCfg(
            prim_path="/World/ground",
            terrain_type="generator",
            terrain_generator=terrain_gen.TerrainGeneratorCfg(
                # set by super().__post_init__(): with a terrain curriculum the tiles are laid out by difficulty
                # (rows) and type (cols, by proportion), otherwise randomly
                curriculum=False,
                size=(8.0, 8.0),
                border_width=20.0,
                num_rows=10,
                num_cols=20,
                horizontal_scale=0.1,
                vertical_scale=0.005,
                slope_threshold=0.75,
                use_cache=False,
                sub_terrains={
                    "flat": terrain_gen.MeshPlaneTerrainCfg(proportion=0.2),
                    "boxes": terrain_gen.MeshRandomGridTerrainCfg(
                        proportion=0.1,
                        grid_width=0.45,
                        grid_height_range=(0.05, 0.10),
                        platform_width=2.0,
                    ),
                    "star": terrain_gen.MeshStarTerrainCfg(
                        proportion=0.1,
                        num_bars=10,
                        bar_width_range=(0.15, 0.20),
                        bar_height_range=(0.05, 0.15),
                        platform_width=2.0,
                    ),
                    "random_rough": terrain_gen.HfRandomUniformTerrainCfg(
                        proportion=0.1,
                        noise_range=(0.02, 0.06),
                        noise_step=0.02,
                        border_width=0.25,
                    ),
                    "hf_pyramid_slope": terrain_gen.HfPyramidSlopedTerrainCfg(
                        proportion=0.1,
                        slope_range=(0.2, 0.4),
                        platform_width=2.0,
                        border_width=0.25,
                    ),
                    "hf_pyramid_slope_inv": terrain_gen.HfInvertedPyramidSlopedTerrainCfg(
                        proportion=0.1,
                        slope_range=(0.2, 0.4),
                        platform_width=2.0,
                        border_width=0.25,
                    ),
                    "pyramid_stairs": terrain_gen.MeshPyramidStairsTerrainCfg(
                        proportion=0.15,
                        step_height_range=(0.05, 0.18),
                        step_width=0.3,
                        platform_width=3.0,
                        border_width=1.0,
                        holes=False,
                    ),
                    "pyramid_stairs_inv": terrain_gen.MeshInvertedPyramidStairsTerrainCfg(
                        proportion=0.15,
                        step_height_range=(0.05, 0.18),
                        step_width=0.3,
                        platform_width=3.0,
                        border_width=1.0,
                        holes=False,
                    ),
                },
            ),
            max_init_terrain_level=10,
            collision_group=-1,
            physics_material=self.scene.terrain.physics_material,
            visual_material=sim_utils.MdlFileCfg(
                mdl_path="{NVIDIA_NUCLEUS_DIR}/Materials/Base/Architecture/Shingles_01.mdl",
                project_uvw=True,
            ),
            debug_vis=False,
        )
        super().__post_init__()


@configclass
class AliengoRoughVisionEnvCfg(AliengoRoughBlindEnvCfg):
    def __post_init__(self):
        super().__post_init__()
        self.observations.policy.height_map = ObsTerm(
            func=mdp.height_map,
            params={"sensor_name": "perceptive_height_scanner"},
            noise=mdp.HeightMapNoiseModelCfg(
                noise_cfg=GaussianNoiseCfg(mean=0.0, std=0.02, operation="add"),  # every step, per cell
                bias_noise_cfg=GaussianNoiseCfg(mean=0.0, std=0.01, operation="abs"),  # sampled at reset, per cell
                sample_bias_per_component=True,
                global_noise_std=0.01,  # every step, shared by all the cells
                global_bias_std=0.02,  # sampled at reset, shared by all the cells
            ),
        )
        self.observations.critic.height_map = ObsTerm(
            func=mdp.height_map,
            params={"sensor_name": "perceptive_height_scanner"},
        )
