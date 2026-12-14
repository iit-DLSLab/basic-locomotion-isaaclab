"""Left-right (sagittal) symmetry of the quadruped for the RSL-RL data augmentation, manager-based env.

compute_symmetric_states is the data_augmentation_func of RslRlSymmetryCfg: it appends to the mini-batch the
reflection of every sample about the sagittal (xz) plane of the base. Each observation term is mirrored with a
permutation and a sign, mirrored = obs[perm] * sign:
- vectors (linear velocity, projected gravity) flip y, pseudo-vectors (angular velocity) flip x and z;
- the velocity commands flip vy and the yaw rate, the base pose commands flip the roll;
- the legs swap left and right (FL <-> FR, RL <-> RR) and the joints change sign as set by the env cfg
  symmetry_joint_signs;
- the per-foot terms (clock, contacts, air/contact time, ...) swap left and right; the height maps flip y.
The actions are offsets from the default joint positions and are mirrored as the joint positions.

Same mirroring as locomotion_direct/agents/rsl_rl_symmetry.py, but the layout of each observation group is read from
the observation manager (active terms, their size and their history), so it follows the cfg without being kept in
sync by hand: each term name has a mirror (permutation, sign) of one step, repeated over its history.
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


def to_tensors(terms, device) -> tuple[torch.Tensor, torch.Tensor]:
    """Concatenate the terms into one permutation and one sign."""
    perm, sign = [], []
    for term_perm, term_sign in terms:
        perm += [len(sign) + p for p in term_perm]
        sign += term_sign
    return torch.tensor(perm, dtype=torch.long, device=device), torch.tensor(sign, device=device)


def mirror(data: torch.Tensor, perm: torch.Tensor, sign: torch.Tensor) -> torch.Tensor:
    return data[..., perm.to(data.device)] * sign.to(data.device, data.dtype)


# Layouts of the observation groups, read from the observation manager ---------------------------------------

def _joint_names(env, term_cfg) -> list[str]:
    asset_cfg = term_cfg.params["asset_cfg"]
    names = env.scene[asset_cfg.name].joint_names
    return [names[int(i)] for i in list(asset_cfg.joint_ids)]


def _gains(env, term_cfg):
    robot = env.scene[term_cfg.params["asset_cfg"].name]
    actuator_names = term_cfg.params.get("actuator_names", ("hip", "thigh", "calf"))
    return [joints(list(robot.actuators[name].joint_names), None) for name in actuator_names] * 2


def _rma(env, term_cfg):
    assert term_cfg.params.get("latent_size") is None, "The RMA latent (random projection) has no mirror"
    robot = env.scene[term_cfg.params["asset_cfg"].name]
    return _gains(env, term_cfg) + [joints(list(robot.joint_names), None)] * 2


def term_mirror(env, name: str, term_cfg) -> list:
    """Mirror of one step of a term, as a list of (perm, sign) pieces."""
    signs = env.cfg.symmetry_joint_signs
    if name in ("base_lin_vel", "projected_gravity", "base_lin_vel_true"):
        return [vector()]
    if name == "base_ang_vel":
        return [pseudo_vector()]
    if name == "velocity_commands":
        return [([0, 1, 2], [1.0, -1.0, -1.0])]  # vx, vy, yaw rate
    if name == "base_pose_commands":
        return [([0, 1, 2], [1.0, -1.0, 1.0])]  # height offset, roll, pitch
    if name in ("joint_pos", "joint_vel"):
        return [joints(_joint_names(env, term_cfg), signs)]
    if name == "actions":
        return [joints(list(env.action_manager.get_term(term_cfg.params["action_name"])._joint_names), signs)]
    if name == "clock":
        return [per_foot()] * 2  # sin, cos of the phase of each foot
    if name in ("height_map", "pose_height_map"):
        return [height_map(env.scene.sensors[term_cfg.params["sensor_name"]].cfg)]
    if name == "actuator_gains":
        return _gains(env, term_cfg)
    if name == "rma":
        return _rma(env, term_cfg)
    if name in ("base_height_error", "terrain_pitch"):
        return [invariant(1)]
    if name in ("feet_contacts", "feet_air_time", "feet_contact_time", "feet_height_error", "feet_edge_distance"):
        return [per_foot()]
    raise KeyError(f"No left-right mirror for the observation term '{name}': add it to agents/rsl_rl_symmetry.py")


def observation_group(env, group: str) -> list:
    manager = env.observation_manager
    pieces = []
    for name, term_cfg in zip(manager.active_terms[group], manager._group_obs_term_cfgs[group]):
        step = term_mirror(env, name, term_cfg)
        history = term_cfg.history_length if term_cfg.history_length > 0 else 1
        pieces += step * history
    return pieces


class SymmetrySpecs:
    def __init__(self, env):
        self.env = env
        self.observations = {}
        action_term = env.action_manager.get_term("joint_pos")
        self.actions = to_tensors([joints(list(action_term._joint_names), env.cfg.symmetry_joint_signs)], env.device)
        default_joint_pos = getattr(action_term._offset, "torch", action_term._offset)[0]
        assert torch.allclose(mirror(default_joint_pos, *self.actions), default_joint_pos, atol=1e-4), (
            f"The default joint positions are not symmetric: {default_joint_pos.tolist()}"
        )

    def observation(self, group: str, size: int):
        if group not in self.observations:
            self.observations[group] = to_tensors(observation_group(self.env, group), self.env.device)
            assert len(self.observations[group][0]) == size, (
                f"The symmetry layout of '{group}' has {len(self.observations[group][0])} entries, the env returns"
                f" {size}"
            )
        return self.observations[group]


@torch.no_grad()
def compute_symmetric_states(env, obs: TensorDict | None = None, actions: torch.Tensor | None = None):
    """Append the left-right mirror of the observations and of the actions to the batch (originals first)."""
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
