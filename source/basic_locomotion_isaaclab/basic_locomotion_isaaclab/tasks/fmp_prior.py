"""Flow-Matching Motion Prior (FMP), https://arxiv.org/abs/2611.38630

A flow-matching model is trained offline on short windows of reference motion (scripts/fmp/train_fmp_prior.py). During
the RL training it is frozen and gives a style reward: the last frames of the robot are noised, carried back to the data
manifold by integrating the learned flow, and the distance between the robot window and its projection is the style
error (no discriminator, no clip selection or time alignment). The prior is used only for training, the deployed policy
does not need it.

Windows are built by the same functions from the dataset and from the simulation, so that the features match exactly:
- a buffer of H + 1 frames (root position, root quaternion xyzw, joint positions) gives H frames of features, the
  extra frame is used by the finite-difference velocities;
- the canonical frame is the heading (yaw) frame of the last frame, with origin at its root position;
- features per frame: root position (3) and orientation (6D, 6) in the canonical frame, joint positions (J), root
  linear (3) and angular (3) velocity in the base frame of that frame.
The absolute height is not used, so the prior does not depend on the terrain (the dataset has no terrain).
"""

from __future__ import annotations

import math

import torch
import torch.nn as nn

FEATURE_GROUPS = ("position", "orientation", "joints", "lin_vel", "ang_vel")


# Quaternions are xyzw (Isaac Lab 3 and the AMP dataset) ---------------------------------------------------------------

def quat_to_matrix(q: torch.Tensor) -> torch.Tensor:
    x, y, z, w = q.unbind(-1)
    return torch.stack(
        [
            1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w),
            2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w),
            2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y),
        ],
        dim=-1,
    ).reshape(q.shape[:-1] + (3, 3))


def yaw_matrix(rot: torch.Tensor) -> torch.Tensor:
    """Rotation about z with the heading of rot (x-axis of the base projected on the ground)."""
    yaw = torch.atan2(rot[..., 1, 0], rot[..., 0, 0])
    c, s = torch.cos(yaw), torch.sin(yaw)
    zero, one = torch.zeros_like(yaw), torch.ones_like(yaw)
    return torch.stack([c, -s, zero, s, c, zero, zero, zero, one], dim=-1).reshape(yaw.shape + (3, 3))


def matrix_to_quat(rot: torch.Tensor) -> torch.Tensor:
    """Rotation matrix to quaternion xyzw (w >= 0)."""
    m = rot
    w = torch.sqrt((1 + m[..., 0, 0] + m[..., 1, 1] + m[..., 2, 2]).clamp(min=1e-12)) / 2
    x = torch.sqrt((1 + m[..., 0, 0] - m[..., 1, 1] - m[..., 2, 2]).clamp(min=1e-12)) / 2
    y = torch.sqrt((1 - m[..., 0, 0] + m[..., 1, 1] - m[..., 2, 2]).clamp(min=1e-12)) / 2
    z = torch.sqrt((1 - m[..., 0, 0] - m[..., 1, 1] + m[..., 2, 2]).clamp(min=1e-12)) / 2
    x = torch.copysign(x, m[..., 2, 1] - m[..., 1, 2])
    y = torch.copysign(y, m[..., 0, 2] - m[..., 2, 0])
    z = torch.copysign(z, m[..., 1, 0] - m[..., 0, 1])
    q = torch.stack([x, y, z, w], dim=-1)
    return q / q.norm(dim=-1, keepdim=True)


def rotation_from_6d(six_d: torch.Tensor) -> torch.Tensor:
    """Rotation matrix from the first two columns (Gram-Schmidt)."""
    c1 = six_d[..., :3] / six_d[..., :3].norm(dim=-1, keepdim=True).clamp(min=1e-6)
    c2 = six_d[..., 3:6] - (c1 * six_d[..., 3:6]).sum(-1, keepdim=True) * c1
    c2 = c2 / c2.norm(dim=-1, keepdim=True).clamp(min=1e-6)
    return torch.stack([c1, c2, torch.cross(c1, c2, dim=-1)], dim=-1)


def rotation_exp(vec: torch.Tensor) -> torch.Tensor:
    """Rotation matrix of a rotation vector (Rodrigues)."""
    angle = vec.norm(dim=-1, keepdim=True).clamp(min=1e-9)
    axis = vec / angle
    x, y, z = axis.unbind(-1)
    zero = torch.zeros_like(x)
    k = torch.stack([zero, -z, y, z, zero, -x, -y, x, zero], dim=-1).reshape(vec.shape[:-1] + (3, 3))
    eye = torch.eye(3, device=vec.device).expand_as(k)
    s, c = torch.sin(angle).unsqueeze(-1), torch.cos(angle).unsqueeze(-1)
    return eye + s * k + (1 - c) * (k @ k)


def rotation_log(rot: torch.Tensor) -> torch.Tensor:
    """Rotation vector (axis * angle) of a rotation matrix."""
    cos = ((rot[..., 0, 0] + rot[..., 1, 1] + rot[..., 2, 2] - 1) / 2).clamp(-1.0 + 1e-6, 1.0 - 1e-6)
    angle = torch.acos(cos)
    axis = torch.stack(
        [rot[..., 2, 1] - rot[..., 1, 2], rot[..., 0, 2] - rot[..., 2, 0], rot[..., 1, 0] - rot[..., 0, 1]], dim=-1
    )
    # angle / (2 sin(angle)) -> 1/2 for small angles
    factor = torch.where(angle > 1e-4, angle / (2 * torch.sin(angle)), 0.5 + angle * angle / 12)
    return axis * factor.unsqueeze(-1)


# Features --------------------------------------------------------------------------------------------------------------

def num_features(num_joints: int) -> int:
    return 3 + 6 + num_joints + 3 + 3


def feature_slices(num_joints: int) -> dict[str, slice]:
    sizes = {"position": 3, "orientation": 6, "joints": num_joints, "lin_vel": 3, "ang_vel": 3}
    slices, start = {}, 0
    for name in FEATURE_GROUPS:
        slices[name] = slice(start, start + sizes[name])
        start += sizes[name]
    return slices


def window_features(
    root_pos: torch.Tensor, root_quat: torch.Tensor, joint_pos: torch.Tensor, dt: float
) -> torch.Tensor:
    """Features of a window, from a buffer of H + 1 frames.

    Args:
        root_pos: (N, H + 1, 3) root position in the world frame.
        root_quat: (N, H + 1, 4) root quaternion xyzw in the world frame.
        joint_pos: (N, H + 1, J) joint positions, in the joint order of the prior.
        dt: time between two frames.

    Returns:
        (N, H, F) features, see the module docstring.
    """
    rot = quat_to_matrix(root_quat / root_quat.norm(dim=-1, keepdim=True))  # (N, H + 1, 3, 3)
    heading = yaw_matrix(rot[:, -1])  # (N, 3, 3)
    heading_t = heading.transpose(-1, -2).unsqueeze(1)

    position = (heading_t @ (root_pos[:, 1:] - root_pos[:, -1:]).unsqueeze(-1)).squeeze(-1)
    rot_rel = heading_t @ rot[:, 1:]
    orientation = torch.cat([rot_rel[..., :, 0], rot_rel[..., :, 1]], dim=-1)

    rot_prev_t = rot[:, :-1].transpose(-1, -2)
    lin_vel = (rot_prev_t @ ((root_pos[:, 1:] - root_pos[:, :-1]) / dt).unsqueeze(-1)).squeeze(-1)
    ang_vel = rotation_log(rot_prev_t @ rot[:, 1:]) / dt

    return torch.cat([position, orientation, joint_pos[:, 1:], lin_vel, ang_vel], dim=-1)


def velocity_condition(features: torch.Tensor, num_joints: int) -> torch.Tensor:
    """Condition of a dataset window: mean base velocity (vx, vy, yaw rate), the same quantities of the velocity
    commands of the env."""
    slices = feature_slices(num_joints)
    lin_vel = features[..., slices["lin_vel"]].mean(dim=1)
    ang_vel = features[..., slices["ang_vel"]].mean(dim=1)
    return torch.stack([lin_vel[:, 0], lin_vel[:, 1], ang_vel[:, 2]], dim=-1)


def mirror_features(features: torch.Tensor, joint_names: list[str], joint_signs: dict[str, float]) -> torch.Tensor:
    """Reflection about the sagittal (xz) plane, same convention of agents/rsl_rl_symmetry.py."""
    mirror_leg = {"FL": "FR", "FR": "FL", "RL": "RR", "RR": "RL"}
    num_joints = len(joint_names)
    slices = feature_slices(num_joints)
    out = features.clone()
    vector = torch.tensor([1.0, -1.0, 1.0], device=features.device)
    pseudo_vector = torch.tensor([-1.0, 1.0, -1.0], device=features.device)
    out[..., slices["position"]] = features[..., slices["position"]] * vector
    # M R M with M = diag(1, -1, 1): first column -> M c1, second column -> -M c2
    out[..., slices["orientation"]] = features[..., slices["orientation"]] * torch.cat([vector, -vector])
    joints = features[..., slices["joints"]]
    mirrored_names = [mirror_leg[name.split("_")[0]] + name[name.index("_"):] for name in joint_names]
    perm = [joint_names.index(name) for name in mirrored_names]
    signs = torch.tensor([joint_signs[name.split("_")[1]] for name in joint_names], device=features.device)
    out[..., slices["joints"]] = joints[..., perm] * signs
    out[..., slices["lin_vel"]] = features[..., slices["lin_vel"]] * vector
    out[..., slices["ang_vel"]] = features[..., slices["ang_vel"]] * pseudo_vector
    return out


# Velocity field --------------------------------------------------------------------------------------------------------

def sinusoidal_embedding(x: torch.Tensor, dim: int, max_period: float = 10000.0) -> torch.Tensor:
    half = dim // 2
    freqs = torch.exp(-math.log(max_period) * torch.arange(half, device=x.device, dtype=torch.float32) / half)
    args = x.float().unsqueeze(-1) * freqs
    return torch.cat([torch.cos(args), torch.sin(args)], dim=-1)


class AdaLNBlock(nn.Module):
    """Transformer block with adaptive LayerNorm (shift, scale and gate from the time + condition embedding)."""

    def __init__(self, width: int, heads: int):
        super().__init__()
        self.norm1 = nn.LayerNorm(width, elementwise_affine=False)
        self.attn = nn.MultiheadAttention(width, heads, batch_first=True)
        self.norm2 = nn.LayerNorm(width, elementwise_affine=False)
        self.mlp = nn.Sequential(nn.Linear(width, 4 * width), nn.GELU(), nn.Linear(4 * width, width))
        self.modulation = nn.Sequential(nn.SiLU(), nn.Linear(width, 6 * width))
        nn.init.zeros_(self.modulation[-1].weight)
        nn.init.zeros_(self.modulation[-1].bias)

    def forward(self, x: torch.Tensor, emb: torch.Tensor) -> torch.Tensor:
        shift1, scale1, gate1, shift2, scale2, gate2 = self.modulation(emb).unsqueeze(1).chunk(6, dim=-1)
        h = self.norm1(x) * (1 + scale1) + shift1
        x = x + gate1 * self.attn(h, h, h, need_weights=False)[0]
        h = self.norm2(x) * (1 + scale2) + shift2
        return x + gate2 * self.mlp(h)


class FlowVelocityField(nn.Module):
    """v(x_tau, tau, c): one token per frame, time and condition injected by adaptive LayerNorm."""

    def __init__(self, num_frames: int, num_features: int, cond_dim: int, width: int = 128, depth: int = 2, heads: int = 4):
        super().__init__()
        self.width = width
        self.input = nn.Linear(num_features, width)
        self.register_buffer("positional", sinusoidal_embedding(torch.arange(num_frames), width).unsqueeze(0))
        self.time_mlp = nn.Sequential(nn.Linear(width, width), nn.SiLU(), nn.Linear(width, width))
        self.cond_mlp = nn.Sequential(nn.Linear(cond_dim, width), nn.SiLU(), nn.Linear(width, width)) if cond_dim > 0 else None
        self.blocks = nn.ModuleList([AdaLNBlock(width, heads) for _ in range(depth)])
        self.final_norm = nn.LayerNorm(width, elementwise_affine=False)
        self.final_modulation = nn.Sequential(nn.SiLU(), nn.Linear(width, 2 * width))
        self.output = nn.Linear(width, num_features)
        nn.init.zeros_(self.final_modulation[-1].weight)
        nn.init.zeros_(self.final_modulation[-1].bias)

    def forward(self, x: torch.Tensor, tau: torch.Tensor, cond: torch.Tensor | None = None) -> torch.Tensor:
        emb = self.time_mlp(sinusoidal_embedding(tau * 1000.0, self.width))
        if self.cond_mlp is not None:
            emb = emb + self.cond_mlp(cond)
        h = self.input(x) + self.positional
        for block in self.blocks:
            h = block(h, emb)
        shift, scale = self.final_modulation(emb).unsqueeze(1).chunk(2, dim=-1)
        return self.output(self.final_norm(h) * (1 + scale) + shift)


# Prior -----------------------------------------------------------------------------------------------------------------

class FlowMatchingMotionPrior(nn.Module):
    """Velocity field + normalization + metadata, saved and loaded as a single file."""

    def __init__(self, meta: dict):
        super().__init__()
        self.meta = meta
        self.num_frames = meta["num_frames"]
        self.joint_names = list(meta["joint_names"])
        self.num_joints = len(self.joint_names)
        self.num_features = num_features(self.num_joints)
        self.cond_dim = meta["cond_dim"]
        self.dt = meta["dt"]
        self.field = FlowVelocityField(self.num_frames, self.num_features, self.cond_dim, **meta["network"])
        self.register_buffer("feature_center", torch.zeros(self.num_frames, self.num_features))
        self.register_buffer("feature_half_range", torch.ones(self.num_frames, self.num_features))
        self.register_buffer("cond_mean", torch.zeros(max(self.cond_dim, 1)))
        self.register_buffer("cond_std", torch.ones(max(self.cond_dim, 1)))
        # Range of the condition in the dataset: outside it the prior would extrapolate
        self.register_buffer("cond_min", torch.full((max(self.cond_dim, 1),), -torch.inf))
        self.register_buffer("cond_max", torch.full((max(self.cond_dim, 1),), torch.inf))

    def normalize(self, features: torch.Tensor) -> torch.Tensor:
        return (features - self.feature_center) / self.feature_half_range

    def normalize_condition(self, cond: torch.Tensor | None) -> torch.Tensor | None:
        if self.cond_dim == 0 or cond is None:
            return None
        k = self.cond_dim
        cond = torch.maximum(torch.minimum(cond, self.cond_max[:k]), self.cond_min[:k])
        return (cond - self.cond_mean[:k]) / self.cond_std[:k]

    @torch.no_grad()
    def project(self, x1: torch.Tensor, noise: torch.Tensor, cond: torch.Tensor | None, tau_s: float, num_steps: int) -> torch.Tensor:
        """Noise the normalized window x1 to tau_s and integrate the flow back to tau = 1 (Euler)."""
        x = (1.0 - tau_s) * noise + tau_s * x1
        step = (1.0 - tau_s) / num_steps
        tau = torch.full((x.shape[0],), tau_s, device=x.device)
        for _ in range(num_steps):
            x = x + step * self.field(x, tau, cond)
            tau = tau + step
        return x

    @torch.no_grad()
    def sample(self, num_samples: int, cond: torch.Tensor | None, num_steps: int = 20) -> torch.Tensor:
        """Generate normalized windows from pure noise (used to check the prior)."""
        noise = torch.randn(num_samples, self.num_frames, self.num_features, device=self.feature_center.device)
        return self.project(noise, noise, cond, 0.0, num_steps)

    @torch.no_grad()
    def inpaint(
        self, x_known: torch.Tensor, known: torch.Tensor, cond: torch.Tensor | None, num_steps: int = 20, tau0: float = 0.0
    ) -> torch.Tensor:
        """Generate the frames where known is False, keeping the others (replacement method): at every step the known
        frames are set to their noised value at the current time.

        Args:
            x_known: (N, H, F) normalized window: the known frames, and a guess of the others (used with tau0 > 0).
            known: (H,) bool, frames to keep.
            tau0: start time. With tau0 > 0 the generation starts from the guess noised to tau0, instead of pure noise.
        """
        noise = torch.randn_like(x_known)
        mask = known.view(1, -1, 1).to(x_known.dtype)
        x = (1.0 - tau0) * noise + tau0 * x_known
        step = (1.0 - tau0) / num_steps
        for i in range(num_steps):
            tau_value = tau0 + i * step
            x = mask * ((1.0 - tau_value) * noise + tau_value * x_known) + (1.0 - mask) * x
            tau = torch.full((x.shape[0],), tau_value, device=x.device)
            x = x + step * self.field(x, tau, cond)
        return mask * x_known + (1.0 - mask) * x

    def denormalize(self, x: torch.Tensor) -> torch.Tensor:
        return x * self.feature_half_range + self.feature_center

    def group_errors(self, residual: torch.Tensor) -> torch.Tensor:
        """Mean squared residual of each feature group, (N, num_groups)."""
        slices = feature_slices(self.num_joints)
        return torch.stack([residual[..., slices[name]].square().mean(dim=(1, 2)) for name in FEATURE_GROUPS], dim=-1)

    def save(self, path: str):
        torch.save({"meta": self.meta, "state_dict": self.state_dict()}, path)

    @classmethod
    def load(cls, path: str, device: str | torch.device = "cpu") -> "FlowMatchingMotionPrior":
        checkpoint = torch.load(path, map_location=device, weights_only=False)
        prior = cls(checkpoint["meta"])
        prior.load_state_dict(checkpoint["state_dict"])
        return prior.to(device).eval().requires_grad_(False)


class FMPStyleReward:
    """Style reward of a batch of envs: buffer of the last H + 1 frames, episode-fixed noise, projection and kernel.

    r_style = prod_g exp(-kappa * w_g * e_g / e_bar), e_bar is the running mean of the total error, accumulated in the
    first `error_norm_warmup_steps` calls and then frozen.
    """

    def __init__(
        self,
        prior_path: str,
        num_envs: int,
        device: str | torch.device,
        tau_s: float = 0.5,
        num_steps: int = 4,
        kappa: float = 6.0,
        group_weights: dict[str, float] | None = None,
        error_norm_warmup_steps: int = 1200,
        error_norm: float | None = None,
    ):
        self.prior = FlowMatchingMotionPrior.load(prior_path, device)
        self.num_envs = num_envs
        self.device = device
        self.tau_s = tau_s
        self.num_steps = num_steps
        self.kappa = kappa
        weights = group_weights or {}
        self.group_weights = torch.tensor([weights.get(name, 1.0) for name in FEATURE_GROUPS], device=device)
        self.error_norm_warmup_steps = error_norm_warmup_steps

        frames = self.prior.num_frames + 1
        self.root_pos = torch.zeros(num_envs, frames, 3, device=device)
        self.root_quat = torch.zeros(num_envs, frames, 4, device=device)
        self.root_quat[..., 3] = 1.0
        self.joint_pos = torch.zeros(num_envs, frames, self.prior.num_joints, device=device)
        self.needs_init = torch.ones(num_envs, dtype=torch.bool, device=device)
        self.noise = torch.randn(num_envs, self.prior.num_frames, self.prior.num_features, device=device)

        self.error_sum = 0.0
        self.error_count = 0
        # Fixed e_bar if given, otherwise estimated in the warmup
        self.fixed_error_norm = error_norm is not None
        self.error_norm = float(error_norm) if error_norm is not None else 1.0
        self.last_group_errors = torch.zeros(num_envs, len(FEATURE_GROUPS), device=device)

    def reset(self, env_ids: torch.Tensor):
        """New episode: the buffer is refilled at the next push and the noise is resampled."""
        self.needs_init[env_ids] = True
        self.noise[env_ids] = torch.randn(len(env_ids), self.prior.num_frames, self.prior.num_features, device=self.device)

    def push(self, root_pos: torch.Tensor, root_quat: torch.Tensor, joint_pos: torch.Tensor):
        """Append the current frame. After a reset, the whole buffer is filled with it (window at rest)."""
        self.root_pos = torch.roll(self.root_pos, -1, dims=1)
        self.root_quat = torch.roll(self.root_quat, -1, dims=1)
        self.joint_pos = torch.roll(self.joint_pos, -1, dims=1)
        self.root_pos[:, -1] = root_pos
        self.root_quat[:, -1] = root_quat
        self.joint_pos[:, -1] = joint_pos
        ids = self.needs_init.nonzero(as_tuple=False).squeeze(-1)
        if len(ids) > 0:
            self.root_pos[ids] = root_pos[ids].unsqueeze(1)
            self.root_quat[ids] = root_quat[ids].unsqueeze(1)
            self.joint_pos[ids] = joint_pos[ids].unsqueeze(1)
            self.needs_init[ids] = False

    @torch.no_grad()
    def compute(self, cond: torch.Tensor | None) -> torch.Tensor:
        prior = self.prior
        features = window_features(self.root_pos, self.root_quat, self.joint_pos, prior.dt)
        x1 = prior.normalize(features)
        # bf16 halves the cost of the projection, the errors change by ~0.5% (median over envs)
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=x1.is_cuda):
            projected = prior.project(x1, self.noise, prior.normalize_condition(cond), self.tau_s, self.num_steps)
        errors = prior.group_errors(projected.float() - x1)
        # kept for the visualization (scripts/fmp/visualize_fmp.py)
        self.last_window = x1
        self.last_projected = projected.float()
        self.last_group_errors = errors
        total = (errors * self.group_weights).sum(dim=-1)

        if not self.fixed_error_norm and self.error_count < self.error_norm_warmup_steps:
            self.error_sum += total.mean().item()
            self.error_count += 1
            self.error_norm = max(self.error_sum / self.error_count, 1e-6)

        return torch.exp(-self.kappa * total / self.error_norm)


# Autoregressive generation (visualization of the prior) ---------------------------------------------------------------

@torch.no_grad()
def generate_frames(
    prior: FlowMatchingMotionPrior,
    root_pos: torch.Tensor,
    root_quat: torch.Tensor,
    joint_pos: torch.Tensor,
    cond: torch.Tensor | None,
    num_new: int = 7,
    num_steps: int = 20,
    tau0: float = 0.5,
    refine: int = 1,
    blend: int = 3,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Generate the next num_new frames after the last H frames (N, H, ...) in the world frame.

    The features are relative to the last frame of the window, which is generated: the new frames are guessed with a
    constant velocity extrapolation, the window is canonicalized on the guess, the new frames are inpainted keeping the
    known ones (starting from the guess noised to tau0), and the guess is replaced by the generated frames `refine`
    times. The new poses integrate the generated velocities (position, yaw), roll and pitch come from the generated
    orientation. Generating one frame at a time from pure noise is jittery (independent samples at every frame): chunks
    and tau0 > 0 make it smooth inside a chunk, and the first `blend` joint positions of a chunk are blended with the
    linear extrapolation of the previous frames to smooth the seam between chunks.

    Returns:
        (N, num_new, 3) root positions, (N, num_new, 4) root quaternions xyzw, (N, num_new, J) joint positions.
    """
    dt = prior.dt
    H = prior.num_frames
    assert 1 <= num_new < H, "num_new must leave at least one known frame in the window"
    slices = feature_slices(prior.num_joints)
    rot = quat_to_matrix(root_quat / root_quat.norm(dim=-1, keepdim=True))

    # constant velocity guess
    lin_vel = (rot[:, -2].transpose(-1, -2) @ ((root_pos[:, -1] - root_pos[:, -2]) / dt).unsqueeze(-1)).squeeze(-1)
    ang_vel = rotation_log(rot[:, -2].transpose(-1, -2) @ rot[:, -1]) / dt
    new_pos, new_rot, new_joints = [], [], []
    pos, r = root_pos[:, -1], rot[:, -1]
    for _ in range(num_new):
        pos = pos + (r @ (lin_vel * dt).unsqueeze(-1)).squeeze(-1)
        r = r @ rotation_exp(ang_vel * dt)
        new_pos.append(pos)
        new_rot.append(r)
        new_joints.append(joint_pos[:, -1])

    known = torch.ones(H, dtype=torch.bool, device=root_pos.device)
    known[H - num_new:] = False
    context = H + 1 - num_new  # known frames in the buffer, one more for the velocities
    for _ in range(refine + 1):
        buffer_pos = torch.cat([root_pos[:, -context:], torch.stack(new_pos, 1)], dim=1)
        buffer_quat = torch.cat([root_quat[:, -context:], matrix_to_quat(torch.stack(new_rot, 1))], dim=1)
        buffer_joints = torch.cat([joint_pos[:, -context:], torch.stack(new_joints, 1)], dim=1)
        x = prior.normalize(window_features(buffer_pos, buffer_quat, buffer_joints, dt))
        frames = prior.denormalize(prior.inpaint(x, known, prior.normalize_condition(cond), num_steps, tau0))[:, H - num_new:]

        new_pos, new_rot, new_joints = [], [], []
        pos, r = root_pos[:, -1], rot[:, -1]
        for k in range(num_new):
            frame = frames[:, k]
            pos = pos + (r @ (frame[:, slices["lin_vel"]] * dt).unsqueeze(-1)).squeeze(-1)
            # yaw from the integrated angular velocity, roll and pitch (tilt) from the generated orientation
            yaw_rot = yaw_matrix(r @ rotation_exp(frame[:, slices["ang_vel"]] * dt))
            tilt = rotation_from_6d(frame[:, slices["orientation"]])
            r = yaw_rot @ (yaw_matrix(tilt).transpose(-1, -2) @ tilt)
            new_pos.append(pos)
            new_rot.append(r)
            new_joints.append(frame[:, slices["joints"]])

    joints = torch.stack(new_joints, 1)
    joint_vel = joint_pos[:, -1] - joint_pos[:, -2]
    for k in range(min(blend, num_new)):
        alpha = 1.0 - (k + 1) / (blend + 1)
        joints[:, k] = alpha * (joint_pos[:, -1] + (k + 1) * joint_vel) + (1.0 - alpha) * joints[:, k]
    return torch.stack(new_pos, 1), matrix_to_quat(torch.stack(new_rot, 1)), joints


def projected_last_frame(
    prior: FlowMatchingMotionPrior, projected: torch.Tensor, root_pos: torch.Tensor, root_quat: torch.Tensor
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Pose of the last frame of a projected (normalized) window, placed at the root position and heading of the
    robot: the projection gives the tilt (roll, pitch) and the joint positions."""
    slices = feature_slices(prior.num_joints)
    frame = prior.denormalize(projected)[:, -1]
    tilt = rotation_from_6d(frame[:, slices["orientation"]])
    heading = yaw_matrix(quat_to_matrix(root_quat / root_quat.norm(dim=-1, keepdim=True)))
    return root_pos, matrix_to_quat(heading @ tilt), frame[:, slices["joints"]]
