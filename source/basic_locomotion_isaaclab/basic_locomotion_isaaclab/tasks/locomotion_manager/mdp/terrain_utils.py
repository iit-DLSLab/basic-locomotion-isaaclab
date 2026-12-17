"""Terrain geometry around the robot, from the ray casters of the scene: terrain under and ahead of each foot (foot
height scanners), terrain edges and riser faces (edge height scanner), terrain pitch and height under the base (pose
height scanner). Shared by the rewards and the privileged observations.

The sensors are passed explicitly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import torch
import torch.nn.functional as F

import isaaclab.utils.math as math_utils

from .utils import FOOT_SCANNERS, t

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


def grid_shape(scanner) -> tuple[float, int, int]:
    """Resolution and number of x and y points of the grid pattern of a ray caster."""
    pattern_cfg = scanner.cfg.pattern_cfg
    resolution = pattern_cfg.resolution
    x_points = int(round(pattern_cfg.size[0] / resolution)) + 1
    y_points = int(round(pattern_cfg.size[1] / resolution)) + 1
    return resolution, x_points, y_points


def clean_hits_z(scanner) -> torch.Tensor:
    hits = t(scanner.data.ray_hits_w)[..., 2]
    hits = torch.nan_to_num(hits, nan=0.0, posinf=1.0, neginf=-1.0)
    return torch.clip(hits, min=-5, max=5)


# Base -----------------------------------------------------------------------------------------------------------------


# rays of the pose height scanner deeper than this below its highest ray are in a hole (the 1 m deep gaps of the stepping
# stones) and are left out of the terrain height and pitch under the base: the base stands on the stones around them.
# Above the largest height difference seen by the scanner on the other terrains (stairs seen diagonally, ~0.55 m)
HOLE_DEPTH_THRESHOLD = 0.6  # [m]


def _pose_hits_outside_holes(scanner, hole_depth_threshold: float) -> tuple[torch.Tensor, torch.Tensor]:
    """Heights of the pose height scanner rays and the mask of the rays outside the holes (always some: the highest)."""
    heights = clean_hits_z(scanner)
    highest = torch.max(heights, dim=1, keepdim=True).values
    return heights, heights > highest - hole_depth_threshold


def _masked_mean(values: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    """Mean over the last dim of the values where mask (zero where none)."""
    return torch.sum(values * mask, dim=-1) / torch.clamp(torch.sum(mask, dim=-1), min=1)


def terrain_height_under_base(scanner, hole_depth_threshold: float = HOLE_DEPTH_THRESHOLD) -> torch.Tensor:
    """Mean terrain height measured by the pose height scanner, without the rays in holes."""
    heights, valid = _pose_hits_outside_holes(scanner, hole_depth_threshold)
    return _masked_mean(heights, valid)


def terrain_pitch(scanner, device, hole_depth_threshold: float = HOLE_DEPTH_THRESHOLD) -> torch.Tensor:
    """Terrain pitch under the base, from the front and back halves of the pose height scanner, without the rays in
    holes. Zero when all the rays of one half are in holes."""
    heights, valid = _pose_hits_outside_holes(scanner, hole_depth_threshold)
    resolution, x_points, _ = grid_shape(scanner)
    distance_between_front_and_back = (x_points / 2) * resolution
    half = int(x_points / 2)
    cols_back = (torch.arange(0, heights.shape[1], x_points).unsqueeze(1) + torch.arange(half)).flatten().to(device)
    cols_front = (torch.arange(half, heights.shape[1], x_points).unsqueeze(1) + torch.arange(half)).flatten().to(device)
    valid_front, valid_back = valid[:, cols_front], valid[:, cols_back]
    delta_z = _masked_mean(heights[:, cols_front], valid_front) - _masked_mean(heights[:, cols_back], valid_back)
    delta_z = torch.where(valid_front.any(dim=1) & valid_back.any(dim=1), delta_z, torch.zeros_like(delta_z))
    return -torch.atan2(delta_z, torch.tensor(distance_between_front_and_back, device=device))


# Feet: terrain under and ahead of each foot ---------------------------------------------------------------------------


def foot_scanner_hits(env: ManagerBasedRLEnv, scanner_names=FOOT_SCANNERS) -> torch.Tensor:
    """Ray hits of the foot height scanners, shape (num_envs, num_feet, num_rays, 3)."""
    hits = torch.stack([t(env.scene.sensors[name].data.ray_hits_w)[..., :3] for name in scanner_names], dim=1)
    hits = torch.nan_to_num(hits, nan=0.0, posinf=1.0, neginf=-1.0)
    return torch.clip(hits, min=-5, max=5)


def foot_scanner_under_foot_mask(env: ManagerBasedRLEnv, half_size: float, scanner_names=FOOT_SCANNERS) -> torch.Tensor:
    """Rays of the foot height scanner within half_size of the foot along both axes."""
    starts_xy = t(env.scene.sensors[scanner_names[0]].ray_starts).to(env.device)[0, :, :2]
    starts_xy = starts_xy - starts_xy.mean(dim=0)
    return torch.all(torch.abs(starts_xy) <= half_size + 1.0e-4, dim=-1)


def feet_terrain_heights(
    env: ManagerBasedRLEnv, half_size: float, scanner_names=FOOT_SCANNERS,
    hole_depth_threshold: float = HOLE_DEPTH_THRESHOLD,
) -> torch.Tensor:
    """Mean terrain height under each foot (the foot scanner rays within half_size of the foot along both axes),
    shape (num_envs, num_feet). The rays deeper than hole_depth_threshold below the highest ray of the foot scanner
    are in a hole (the gaps of the stepping stones) and are left out; above a hole wider than the rays under the foot,
    the mean of the rays outside the holes of the whole foot scanner (the stones around)."""
    heights = foot_scanner_hits(env, scanner_names)[..., 2]
    highest = torch.max(heights, dim=-1, keepdim=True).values
    valid = heights > highest - hole_depth_threshold
    under_foot = foot_scanner_under_foot_mask(env, half_size, scanner_names)
    valid_under_foot = valid[..., under_foot]
    under_foot_height = _masked_mean(heights[..., under_foot], valid_under_foot)
    around_height = _masked_mean(heights, valid)
    return torch.where(valid_under_foot.any(dim=-1), under_foot_height, around_height)


def feet_obstacle_heights(
    env: ManagerBasedRLEnv, robot, feet_ids, feet_terrain_height: torch.Tensor, max_height: float,
    scanner_names=FOOT_SCANNERS,
) -> torch.Tensor:
    """How much the terrain ahead of each foot rises above the terrain under it, clamped to [0, max_height]. Ahead = along the horizontal foot velocity, or the commanded velocity when
    the foot is almost still, or all around the foot without a direction of travel."""
    hits = foot_scanner_hits(env, scanner_names)
    feet_xy = t(robot.data.body_pos_w)[:, feet_ids, :2]
    rel_xy = hits[..., :2] - feet_xy.unsqueeze(2)

    feet_vel_xy = t(robot.data.body_lin_vel_w)[:, feet_ids, :2]
    command = env.command_manager.get_command("base_velocity")
    cmd_vel_w = math_utils.quat_apply_yaw(
        t(robot.data.root_quat_w), torch.cat((command[:, :2], torch.zeros_like(command[:, :1])), dim=1)
    )[:, :2]
    feet_fast = torch.norm(feet_vel_xy, dim=-1, keepdim=True) > 0.1
    direction = torch.where(feet_fast, feet_vel_xy, cmd_vel_w.unsqueeze(1).expand_as(feet_vel_xy))
    direction_norm = torch.norm(direction, dim=-1, keepdim=True)
    has_direction = direction_norm > 0.05
    direction = direction / direction_norm.clamp(min=1.0e-6)

    ahead = (torch.sum(rel_xy * direction.unsqueeze(2), dim=-1) >= 0.0) | ~has_direction
    ahead_z = torch.where(ahead, hits[..., 2], torch.full_like(hits[..., 2], -torch.inf))
    highest = torch.argmax(ahead_z, dim=-1)
    max_ahead = torch.gather(hits[..., 2], 2, highest.unsqueeze(-1)).squeeze(-1)
    max_ahead = torch.where(torch.any(ahead, dim=-1), max_ahead, feet_terrain_height)
    return torch.clamp(max_ahead - feet_terrain_height, 0.0, max_height)


def feet_clearance_obstacle(
    env, robot, feet_ids, feet_terrain_height, obstacle_clearance: bool, obstacle_max_height: float,
    scanner_names=FOOT_SCANNERS,
) -> torch.Tensor:
    """Obstacle height added to the desired swing height with obstacle_clearance, zero otherwise."""
    if obstacle_clearance:
        return feet_obstacle_heights(env, robot, feet_ids, feet_terrain_height, obstacle_max_height, scanner_names)
    return torch.zeros_like(feet_terrain_height)


def feet_swing_reference(
    env, robot, feet_ids, feet_terrain_height, swing_progress, desired_feet_height: float, obstacle_clearance: bool,
    obstacle_max_height: float, scanner_names=FOOT_SCANNERS,
):
    """Swing height reference of the foot bottom above the terrain under the foot and its tolerance: raised cosine of
    height desired_feet_height, plus the obstacle ahead with a half sine (obstacle_clearance)."""
    feet_z_ref = 0.5 * desired_feet_height * (1.0 - torch.cos(2.0 * torch.pi * swing_progress))
    if obstacle_clearance:
        obstacle = feet_obstacle_heights(env, robot, feet_ids, feet_terrain_height, obstacle_max_height, scanner_names)
        feet_z_ref = feet_z_ref + obstacle * torch.sin(torch.pi * swing_progress)
    return feet_z_ref, torch.full_like(feet_z_ref, 0.5 * desired_feet_height)


# Edges and riser faces (edge height scanner) --------------------------------------------------------------------------


def edge_height_grid(env: ManagerBasedRLEnv, scanner):
    resolution, x_points, y_points = grid_shape(scanner)
    return clean_hits_z(scanner).reshape(env.num_envs, y_points, x_points), resolution, x_points, y_points


def edge_grid_points_xy(env: ManagerBasedRLEnv, scanner) -> torch.Tensor:
    """(x, y) of the grid points in the yaw frame of the scanner, relative to it, shape (y_points, x_points, 2)."""
    _, x_points, y_points = grid_shape(scanner)
    return t(scanner.ray_starts).to(env.device)[0, :, :2].reshape(y_points, x_points, 2)


def feet_xy_in_scanner(env: ManagerBasedRLEnv, robot, feet_ids, scanner):
    """(x, y) of the feet in the yaw frame of the scanner, relative to it, and whether each is inside the grid."""
    return points_xy_in_scanner(env, t(robot.data.body_pos_w)[:, feet_ids, :3], scanner)


def points_xy_in_scanner(env: ManagerBasedRLEnv, points_w: torch.Tensor, scanner):
    """(x, y) of world points (num_envs, N, 3) in the yaw frame of the scanner, relative to it, and whether each is
    inside the grid."""
    points_scanner_w = points_w - t(scanner.data.pos_w).unsqueeze(1)
    scanner_yaw_w = math_utils.yaw_quat(t(scanner.data.quat_w)).unsqueeze(1).expand(-1, points_w.shape[1], -1)
    points_xy = math_utils.quat_apply_inverse(scanner_yaw_w, points_scanner_w)[..., :2]

    grid_xy = edge_grid_points_xy(env, scanner).to(dtype=points_xy.dtype).reshape(-1, 2)
    inside = torch.all((points_xy >= grid_xy.min(dim=0).values) & (points_xy <= grid_xy.max(dim=0).values), dim=-1)
    return points_xy, inside


def edge_distance(env: ManagerBasedRLEnv, scanner, points_xy: torch.Tensor, threshold: float) -> torch.Tensor:
    """Horizontal distance from each point to the closest terrain edge of the grid (inf if there is none). An edge is
    a height jump larger than threshold between two neighbors: a segment of one cell between them."""
    height_grid, resolution, _, _ = edge_height_grid(env, scanner)
    grid_xy = edge_grid_points_xy(env, scanner).to(dtype=points_xy.dtype)

    x_jumps = torch.abs(height_grid[:, :, 1:] - height_grid[:, :, :-1]) > threshold
    x_jumps_xy = 0.5 * (grid_xy[:, 1:] + grid_xy[:, :-1])
    y_jumps = torch.abs(height_grid[:, 1:, :] - height_grid[:, :-1, :]) > threshold
    y_jumps_xy = 0.5 * (grid_xy[1:, :] + grid_xy[:-1, :])

    def _distance_to_segments(segments_xy, active, along_axis: int):
        segments_xy = segments_xy.reshape(1, 1, -1, 2)
        across = points_xy[..., 1 - along_axis].unsqueeze(-1) - segments_xy[..., 1 - along_axis]
        along = torch.abs(points_xy[..., along_axis].unsqueeze(-1) - segments_xy[..., along_axis])
        along = torch.clamp(along - 0.5 * resolution, min=0.0)
        distance = torch.hypot(across, along).masked_fill(~active.reshape(active.shape[0], 1, -1), torch.inf)
        return torch.min(distance, dim=-1).values

    return torch.minimum(
        _distance_to_segments(x_jumps_xy, x_jumps, along_axis=1),
        _distance_to_segments(y_jumps_xy, y_jumps, along_axis=0),
    )


def riser_grid(env: ManagerBasedRLEnv, scanner, threshold: float):
    """Riser tops (high side of an edge higher than threshold), height of each cell, floor height at its base and the
    grid resolution."""
    height_grid, resolution, _, _ = edge_height_grid(env, scanner)
    riser_top = torch.zeros_like(height_grid, dtype=torch.bool)
    x_steps = height_grid[:, :, 1:] - height_grid[:, :, :-1]
    riser_top[:, :, 1:] |= x_steps > threshold
    riser_top[:, :, :-1] |= -x_steps > threshold
    y_steps = height_grid[:, 1:, :] - height_grid[:, :-1, :]
    riser_top[:, 1:, :] |= y_steps > threshold
    riser_top[:, :-1, :] |= -y_steps > threshold

    padded = F.pad(height_grid.unsqueeze(1), (1, 1, 1, 1), mode="replicate").squeeze(1)
    riser_base_height = torch.minimum(
        torch.minimum(padded[:, 1:-1, :-2], padded[:, 1:-1, 2:]),
        torch.minimum(padded[:, :-2, 1:-1], padded[:, 2:, 1:-1]),
    )
    return riser_top, height_grid, riser_base_height, resolution


def feet_riser_proximity(
    env: ManagerBasedRLEnv, robot, feet_ids, contact_sensor, sensor_feet_ids, scanner, foot_radius: float,
    edge_height_threshold: float, height_margin: float = 0.01,
):
    """For each foot, the horizontal distance to the closest riser face whose top is above the foot bottom (inf if
    none), and whether the foot is touching a riser face above the floor at its base (geometry, not force direction)."""
    riser_top, riser_top_height, riser_base_height, resolution = riser_grid(env, scanner, edge_height_threshold)
    riser_top_flat = riser_top.reshape(env.num_envs, 1, -1)
    riser_top_height = riser_top_height.reshape(env.num_envs, 1, -1)
    riser_base_height = riser_base_height.reshape(env.num_envs, 1, -1)

    feet_pos_w = t(robot.data.body_pos_w)[:, feet_ids, :3]
    feet_pos_scanner_w = feet_pos_w - t(scanner.data.pos_w).unsqueeze(1)
    scanner_yaw_w = math_utils.yaw_quat(t(scanner.data.quat_w)).unsqueeze(1).expand(-1, feet_pos_w.shape[1], -1)
    feet_xy_scanner = math_utils.quat_apply_inverse(scanner_yaw_w, feet_pos_scanner_w)[..., :2]

    grid_xy = t(scanner.ray_starts).to(env.device)[0, :, :2].to(dtype=feet_xy_scanner.dtype)
    feet_to_riser_distance = torch.clamp(
        torch.linalg.norm(feet_xy_scanner.unsqueeze(2) - grid_xy.unsqueeze(0).unsqueeze(0), dim=-1) - 0.5 * resolution,
        min=0.0,
    )

    feet_bottom_z = feet_pos_w[..., 2].unsqueeze(2) - foot_radius
    below_riser_top = riser_top_flat & (feet_bottom_z < riser_top_height - height_margin)
    above_riser_base = feet_bottom_z > riser_base_height + height_margin

    feet_riser_distance = torch.min(torch.where(below_riser_top, feet_to_riser_distance, torch.inf), dim=2).values
    raised_feet_riser_distance = torch.min(
        torch.where(below_riser_top & above_riser_base, feet_to_riser_distance, torch.inf), dim=2
    ).values

    contacts_foot = torch.linalg.norm(t(contact_sensor.data.net_forces_w)[:, sensor_feet_ids, :], dim=-1) > 1.0
    feet_riser_contacts = contacts_foot & (raised_feet_riser_distance <= foot_radius + 0.5 * resolution)
    return feet_riser_distance, feet_riser_contacts
