"""Left-right (sagittal) symmetry of the quadruped, for the RSL-RL data augmentation.

compute_symmetric_states is the data_augmentation_func of RslRlSymmetryCfg: it appends to the mini-batch the
reflection of every sample about the sagittal (xz) plane of the base.

Each observation term is mirrored with a permutation and a sign, mirrored = obs[perm] * sign:
- vectors (linear velocity, projected gravity) flip y, pseudo-vectors (angular velocity) flip x and z;
- the velocity commands flip vy and the yaw rate, the base pose commands flip the roll;
- the legs swap left and right (FL <-> FR, RL <-> RR) and the joints change sign as set by the env cfg
  symmetry_joint_signs (the hips of Go2, Aliengo, A2 and B2 change sign, the ones of HyQReal and Pegasus keep it);
- the per-foot terms (clock, contacts, air/contact time, ...) swap left and right;
- the height maps flip y.
The actions are offsets from the default joint positions and are mirrored as the joint positions.

The layouts below follow the order of LocomotionEnv._get_observations: keep them in sync when the observations change
(as agents/morphosymm_cfg.py).
"""

from __future__ import annotations

import torch
from tensordict import TensorDict

FEET = ("FL", "FR", "RL", "RR")
MIRROR_LEG = {"FL": "FR", "FR": "FL", "RL": "RR", "RR": "RL"}


# Terms: each one is a (perm, sign) pair, perm relative to the start of the term ---------------------------------------

def vector():
    return [0, 1, 2], [1.0, -1.0, 1.0]


def pseudo_vector():
    return [0, 1, 2], [-1.0, 1.0, -1.0]


def invariant(size: int = 1):
    return list(range(size)), [1.0] * size


def per_foot():
    """One value per foot (FL, FR, RL, RR): swap left and right."""
    return [FEET.index(MIRROR_LEG[foot]) for foot in FEET], [1.0] * len(FEET)


def joints(names: list[str], joint_signs: dict[str, float] | None):
    """Joint angles, velocities or actions (with joint_signs), or joint parameters such as gains (joint_signs None)."""
    mirrored = [MIRROR_LEG[name.split("_")[0]] + name[name.index("_"):] for name in names]
    perm = [names.index(name) for name in mirrored]
    sign = [joint_signs[name.split("_")[1]] if joint_signs else 1.0 for name in names]
    return perm, sign


def height_map(scanner_cfg):
    """Height map of a ray caster aligned with the base yaw: flip y."""
    pattern_cfg = scanner_cfg.pattern_cfg
    ray_starts, _ = pattern_cfg.func(pattern_cfg, "cpu")
    xy = ray_starts[:, :2].double()
    distance, perm = torch.cdist(xy * torch.tensor([1.0, -1.0], dtype=torch.float64), xy).min(dim=1)
    assert abs(scanner_cfg.offset.pos[1]) < 1e-6 and distance.max() < 1e-6, "Height map not symmetric about the xz plane"
    return perm.tolist(), [1.0] * len(perm)


# Layouts of the observation groups ------------------------------------------------------------------------------------

def proprioceptive_step(env):
    """One step of the proprioceptive history."""
    cfg = env.cfg
    names = list(cfg.desired_joints_order)
    terms = [
        vector(),  # base linear velocity (ground truth, concurrent SE prediction or zeroed IMU acceleration)
        pseudo_vector(),  # base angular velocity
        vector(),  # projected gravity
        ([0, 1, 2], [1.0, -1.0, -1.0]),  # velocity commands: vx, vy, yaw rate
    ]
    if env._use_base_pose_commands:
        terms += [([0, 1, 2], [1.0, -1.0, 1.0])]  # base pose commands: height offset, roll, pitch
    terms += [joints(names, cfg.symmetry_joint_signs)] * 3  # joint positions, joint velocities, last actions
    if cfg.use_clock_signal:
        terms += [per_foot()] * 2  # sin, cos of the phase of each foot
    return terms


def gains(env):
    """P and D gains, each one in the joint order of its actuator."""
    actuators = [list(env._robot.actuators[joint_type].joint_names) for joint_type in ("hip", "thigh", "calf")]
    return [joints(names, None) for names in actuators] * 2


def privileged(env):
    """custom_observations._get_privileged_observation_asymmetric."""
    terms = gains(env)
    terms += [vector()]  # clean base linear velocity
    terms += [invariant(2)]  # height error, terrain pitch
    terms += [per_foot()] * 4  # contacts, air time, contact time, foot height error
    terms += [height_map(env.cfg.pose_height_scanner)]
    if getattr(env.cfg, "use_privileged_feet_edge_distance", False) and hasattr(env, "_edge_height_scanner"):
        terms += [per_foot()]  # distance of each foot from the closest terrain edge
    return terms


def rma(env):
    """custom_observations._get_privileged_observation_rma."""
    assert not env.cfg.rma_use_latent_space, "The RMA latent (random projection) has no mirror: disable the symmetry"
    names = list(env._robot.joint_names)  # the friction coefficients are in the articulation joint order
    return gains(env) + [joints(names, None)] * 2  # gains, static friction, viscous friction


def observation_group(env, group: str):
    cfg = env.cfg
    terms = proprioceptive_step(env) * cfg.history_length
    if group == "common":
        return terms
    if getattr(cfg, "perceptive_height_scanner", None) is not None:
        terms += [height_map(cfg.perceptive_height_scanner)]
    if group == "critic" and cfg.use_asymmetric_ppo:
        terms += privileged(env)
    if group == "policy" and cfg.use_rma:
        terms += rma(env)
    return terms


# Mirroring ------------------------------------------------------------------------------------------------------------

def to_tensors(terms, device) -> tuple[torch.Tensor, torch.Tensor]:
    """Concatenate the terms into one permutation and one sign."""
    perm, sign = [], []
    for term_perm, term_sign in terms:
        perm += [len(sign) + p for p in term_perm]
        sign += term_sign
    return torch.tensor(perm, dtype=torch.long, device=device), torch.tensor(sign, device=device)


def mirror(data: torch.Tensor, perm: torch.Tensor, sign: torch.Tensor) -> torch.Tensor:
    return data[..., perm.to(data.device)] * sign.to(data.device, data.dtype)


class SymmetrySpecs:
    """Permutations and signs of the observation groups and of the actions, built once per env."""

    def __init__(self, env):
        self.env = env
        self.observations = {}
        self.actions = to_tensors([joints(list(env.cfg.desired_joints_order), env.cfg.symmetry_joint_signs)], env.device)

        # The observations and the actions are offsets from the default joint positions, so these must be symmetric
        default_joint_pos = env._robot.data.default_joint_pos
        default_joint_pos = getattr(default_joint_pos, "torch", default_joint_pos)[0, env._ids_joints_order]
        assert torch.allclose(mirror(default_joint_pos, *self.actions), default_joint_pos, atol=1e-4), (
            f"The default joint positions are not symmetric: {default_joint_pos.tolist()}"
        )

    def observation(self, group: str, size: int):
        if group not in self.observations:
            self.observations[group] = to_tensors(observation_group(self.env, group), self.env.device)
            assert len(self.observations[group][0]) == size, (
                f"The symmetry layout of '{group}' has {len(self.observations[group][0])} terms, the env returns"
                f" {size}: update agents/rsl_rl_symmetry.py"
            )
        return self.observations[group]


@torch.no_grad()
def compute_symmetric_states(env, obs: TensorDict | None = None, actions: torch.Tensor | None = None):
    """Append the left-right mirror of the observations and of the actions to the batch (originals first, then the
    mirrored ones, batch size 2 * batch). Returns None for an input that is None."""
    env = env.unwrapped
    if not hasattr(env, "_symmetry_specs"):
        env._symmetry_specs = SymmetrySpecs(env)
    specs = env._symmetry_specs

    obs_aug = None
    if obs is not None:
        obs_aug = TensorDict(
            {
                group: torch.cat((data, mirror(data, *specs.observation(group, data.shape[-1]))), dim=0)
                for group, data in obs.items()
            },
            batch_size=[2 * obs.batch_size[0]],
            device=obs.device,
        )

    actions_aug = None
    if actions is not None:
        actions_aug = torch.cat((actions, mirror(actions, *specs.actions)), dim=0)

    return obs_aug, actions_aug
