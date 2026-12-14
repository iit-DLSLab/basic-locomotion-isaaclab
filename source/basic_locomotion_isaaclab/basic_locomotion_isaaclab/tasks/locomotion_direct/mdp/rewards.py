from __future__ import annotations

import torch
import torch.nn.functional as F

import isaaclab.utils.math as math_utils


def _has_edge_map(self) -> bool:
    return hasattr(self, "_edge_height_scanner")


def _get_edge_grid_shape(self) -> tuple[float, int, int]:
    """Return the resolution and the number of x and y points of the edge height grid."""
    pattern_cfg = self._edge_height_scanner.cfg.pattern_cfg
    height_map_resolution = pattern_cfg.resolution
    height_map_x_points = int(round(pattern_cfg.size[0] / height_map_resolution)) + 1
    height_map_y_points = int(round(pattern_cfg.size[1] / height_map_resolution)) + 1
    return height_map_resolution, height_map_x_points, height_map_y_points


def _get_edge_height_grid(self) -> tuple[torch.Tensor, float, int, int]:
    height_data_scanner = self._edge_height_scanner.data.ray_hits_w[..., 2]
    height_data_scanner = torch.nan_to_num(height_data_scanner, nan=0.0, posinf=1.0, neginf=-1.0)
    height_data_scanner = torch.clip(height_data_scanner, min=-5, max=5)

    height_map_resolution, height_map_x_points, height_map_y_points = _get_edge_grid_shape(self)
    height_grid = height_data_scanner.reshape(self.num_envs, height_map_y_points, height_map_x_points)
    return height_grid, height_map_resolution, height_map_x_points, height_map_y_points


def _get_edge_grid_points_xy(self) -> torch.Tensor:
    """Return the (x, y) of the edge height grid points in the yaw frame of the edge height scanner, relative to it,
    with shape (y_points, x_points, 2)."""
    _, height_map_x_points, height_map_y_points = _get_edge_grid_shape(self)
    scanner_ray_starts = self._edge_height_scanner.ray_starts[0].to(device=self.device)
    return scanner_ray_starts[:, :2].reshape(height_map_y_points, height_map_x_points, 2)


def _get_feet_xy_edge_scanner(self) -> tuple[torch.Tensor, torch.Tensor]:
    """Return the (x, y) of the feet in the yaw frame of the edge height scanner, relative to it, with shape
    (num_envs, num_feet, 2), and whether each foot is inside the edge height grid."""
    feet_pos_w = self._robot.data.body_pos_w[:, self._feet_ids_robot, :3]
    feet_pos_scanner_w = feet_pos_w - self._edge_height_scanner.data.pos_w.unsqueeze(1)

    scanner_yaw_w = math_utils.yaw_quat(self._edge_height_scanner.data.quat_w.torch).unsqueeze(1).expand(
        -1, feet_pos_w.shape[1], -1
    )
    feet_xy = math_utils.quat_apply_inverse(scanner_yaw_w, feet_pos_scanner_w)[..., :2]

    grid_xy = _get_edge_grid_points_xy(self).to(dtype=feet_xy.dtype).reshape(-1, 2)
    grid_xy_min = torch.min(grid_xy, dim=0).values
    grid_xy_max = torch.max(grid_xy, dim=0).values
    feet_inside_scan = torch.all((feet_xy >= grid_xy_min) & (feet_xy <= grid_xy_max), dim=-1)
    return feet_xy, feet_inside_scan


def _get_edge_distance(self, points_xy: torch.Tensor) -> torch.Tensor:
    """Return the horizontal distance from each point to the closest terrain edge in the edge height grid (inf if there
    is none).

    An edge is a height jump larger than feet_edge_height_threshold between two neighboring grid points. It lies halfway
    between them and spans one grid cell in the other direction, so it is a segment of length height_map_resolution
    parallel to one of the grid axes. Measuring the distance to these segments instead of to the grid points keeps it
    continuous as the feet and the grid move.

    Args:
        points_xy: (num_envs, num_points, 2) points in the yaw frame of the edge height scanner, relative to it.
    """
    height_grid, height_map_resolution, _, _ = _get_edge_height_grid(self)
    grid_xy = _get_edge_grid_points_xy(self).to(dtype=points_xy.dtype)
    threshold = self.cfg.rewards_cfg.feet_edge_height_threshold

    # Jumps between neighbors along x are segments parallel to y, jumps between neighbors along y are parallel to x
    x_jumps = torch.abs(height_grid[:, :, 1:] - height_grid[:, :, :-1]) > threshold
    x_jumps_xy = 0.5 * (grid_xy[:, 1:] + grid_xy[:, :-1])
    y_jumps = torch.abs(height_grid[:, 1:, :] - height_grid[:, :-1, :]) > threshold
    y_jumps_xy = 0.5 * (grid_xy[1:, :] + grid_xy[:-1, :])

    def _distance_to_segments(segments_xy: torch.Tensor, active: torch.Tensor, along_axis: int) -> torch.Tensor:
        # (num_envs, num_points, num_segments) offsets from the segment centers, across and along the segments
        segments_xy = segments_xy.reshape(1, 1, -1, 2)
        across = points_xy[..., 1 - along_axis].unsqueeze(-1) - segments_xy[..., 1 - along_axis]
        along = torch.abs(points_xy[..., along_axis].unsqueeze(-1) - segments_xy[..., along_axis])
        along = torch.clamp(along - 0.5 * height_map_resolution, min=0.0)
        distance = torch.hypot(across, along).masked_fill(~active.reshape(active.shape[0], 1, -1), torch.inf)
        return torch.min(distance, dim=-1).values

    return torch.minimum(
        _distance_to_segments(x_jumps_xy, x_jumps, along_axis=1),
        _distance_to_segments(y_jumps_xy, y_jumps, along_axis=0),
    )


def _get_edge_stance_penalty(self, edge_distance: torch.Tensor) -> torch.Tensor:
    """Map the distance of a stance foot from the closest edge to the feet_edge_stance penalty: 0 once the foot is
    farther than foot_radius + feet_edge_stance_margin from the edge, 1 when the foot sphere starts to overhang it
    (distance = foot_radius), and growing linearly up to (foot_radius + margin) / margin with the foot center on the
    edge (distance = 0). It is not saturated at 1, so that moving an overhanging foot toward the tread always lowers
    the penalty."""
    margin = self.cfg.rewards_cfg.feet_edge_stance_margin
    return torch.clamp((self.cfg.rewards_cfg.foot_radius + margin - edge_distance) / margin, min=0.0)


def _get_riser_grid(self) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, float]:
    """Return the riser tops of the edge height grid (the high side of an edge), the height of each cell, the height
    of the floor at its base and the grid resolution. The grids have shape (num_envs, y_points, x_points)."""
    height_grid, height_map_resolution, _, _ = _get_edge_height_grid(self)

    # Riser tops: cells higher than one of their neighbors by more than the edge threshold
    riser_top = torch.zeros_like(height_grid, dtype=torch.bool)
    x_steps = height_grid[:, :, 1:] - height_grid[:, :, :-1]
    riser_top[:, :, 1:] |= x_steps > self.cfg.rewards_cfg.feet_edge_height_threshold
    riser_top[:, :, :-1] |= -x_steps > self.cfg.rewards_cfg.feet_edge_height_threshold
    y_steps = height_grid[:, 1:, :] - height_grid[:, :-1, :]
    riser_top[:, 1:, :] |= y_steps > self.cfg.rewards_cfg.feet_edge_height_threshold
    riser_top[:, :-1, :] |= -y_steps > self.cfg.rewards_cfg.feet_edge_height_threshold

    # Riser bases: the lowest neighbor of each cell, i.e. the floor in front of the riser face
    padded_grid = F.pad(height_grid.unsqueeze(1), (1, 1, 1, 1), mode="replicate").squeeze(1)
    riser_base_height = torch.minimum(
        torch.minimum(padded_grid[:, 1:-1, :-2], padded_grid[:, 1:-1, 2:]),
        torch.minimum(padded_grid[:, :-2, 1:-1], padded_grid[:, 2:, 1:-1]),
    )
    return riser_top, height_grid, riser_base_height, height_map_resolution


def _get_feet_riser_proximity(self) -> tuple[torch.Tensor, torch.Tensor]:
    """Return, for each foot, the horizontal distance from the foot center to the closest riser face (the high side
    of an edge) that the foot bottom is below (inf if there is none), and whether the foot is touching a riser face
    above the floor at its base. This only depends on the terrain geometry, not on the contact force direction, so
    it does not change with the friction coefficient."""
    riser_top, riser_top_height, riser_base_height, height_map_resolution = _get_riser_grid(self)
    riser_top_flat = riser_top.reshape(self.num_envs, 1, -1)
    riser_top_height = riser_top_height.reshape(self.num_envs, 1, -1)
    riser_base_height = riser_base_height.reshape(self.num_envs, 1, -1)

    feet_pos_w = self._robot.data.body_pos_w[:, self._feet_ids_robot, :3]
    feet_pos_scanner_w = feet_pos_w - self._edge_height_scanner.data.pos_w.unsqueeze(1)
    scanner_yaw_w = math_utils.yaw_quat(self._edge_height_scanner.data.quat_w.torch).unsqueeze(1).expand(
        -1, feet_pos_w.shape[1], -1
    )
    feet_xy_scanner = math_utils.quat_apply_inverse(scanner_yaw_w, feet_pos_scanner_w)[..., :2]

    # Horizontal distance from the foot center to the riser face, which lies half a cell from the riser top center
    grid_xy = self._edge_height_scanner.ray_starts[0, :, :2].to(device=self.device, dtype=feet_xy_scanner.dtype)
    feet_to_riser_distance = torch.clamp(
        torch.linalg.norm(feet_xy_scanner.unsqueeze(2) - grid_xy.unsqueeze(0).unsqueeze(0), dim=-1)
        - 0.5 * height_map_resolution,
        min=0.0,
    )

    # The foot body is the center of the foot sphere, so its bottom is foot_radius below it
    feet_bottom_z = feet_pos_w[..., 2].unsqueeze(2) - self.cfg.rewards_cfg.foot_radius
    height_margin = getattr(self.cfg.rewards_cfg, "feet_edge_swing_height_margin", 0.01)
    below_riser_top = riser_top_flat & (feet_bottom_z < riser_top_height - height_margin)
    # A foot resting on the floor in the corner of a riser is not touching the riser face
    above_riser_base = feet_bottom_z > riser_base_height + height_margin

    feet_riser_distance = torch.min(
        torch.where(below_riser_top, feet_to_riser_distance, torch.inf), dim=2
    ).values
    raised_feet_riser_distance = torch.min(
        torch.where(below_riser_top & above_riser_base, feet_to_riser_distance, torch.inf), dim=2
    ).values

    # The riser face is only known within half a cell, so a foot in contact this close to it is touching it
    contacts_foot = (
        torch.linalg.norm(self._contact_sensor.data.net_forces_w[:, self._feet_contact_sensor_ids, :], dim=-1) > 1.0
    )
    feet_riser_contacts = contacts_foot & (
        raised_feet_riser_distance <= self.cfg.rewards_cfg.foot_radius + 0.5 * height_map_resolution
    )
    return feet_riser_distance, feet_riser_contacts


def _get_foot_scanner_hits(self) -> torch.Tensor:
    """Return the ray hits of the foot height scanners, with shape (num_envs, num_feet, num_rays, 3)."""
    hits = torch.stack([scanner.data.ray_hits_w[..., :3] for scanner in self._foot_height_scanners], dim=1)
    hits = torch.nan_to_num(hits, nan=0.0, posinf=1.0, neginf=-1.0)
    return torch.clip(hits, min=-5, max=5)


def _get_foot_scanner_under_foot_mask(self) -> torch.Tensor:
    """Return the rays of the foot height scanner that measure the terrain under the foot: the ones within
    feet_terrain_height_half_size of the foot along both axes of the scanner (all of them for the default 0.1 x 0.1
    scanner). The foot height scanner can then be larger, to look for obstacles around the foot, without changing the
    terrain height under it."""
    if not hasattr(self, "_foot_scanner_under_foot_mask"):
        ray_starts = self._foot_height_scanners[0].ray_starts
        ray_starts = ray_starts.torch if hasattr(ray_starts, "torch") else ray_starts
        ray_starts_xy = ray_starts[0, :, :2].to(self.device)
        ray_starts_xy = ray_starts_xy - ray_starts_xy.mean(dim=0)
        half_size = getattr(self.cfg.rewards_cfg, "feet_terrain_height_half_size", 0.05)
        self._foot_scanner_under_foot_mask = torch.all(torch.abs(ray_starts_xy) <= half_size + 1.0e-4, dim=-1)
    return self._foot_scanner_under_foot_mask


def _get_feet_terrain_heights(self) -> torch.Tensor:
    """Return the mean terrain height from the local height map around each foot."""
    foot_height_maps = _get_foot_scanner_hits(self)[..., 2]
    return torch.mean(foot_height_maps[..., _get_foot_scanner_under_foot_mask(self)], dim=-1)


def _get_feet_obstacle_scan(self, feet_terrain_height: torch.Tensor):
    """Return the foot height scanner hits (num_envs, num_feet, num_rays, 3), the mask of the hits ahead of each foot
    (num_envs, num_feet, num_rays) and the index of the highest of them (num_envs, num_feet), -1 when there is none.

    Ahead means along the horizontal foot velocity, or the commanded base velocity when the foot is almost still, or
    all around the foot when the robot should stand still."""
    hits = _get_foot_scanner_hits(self)
    feet_xy = self._robot.data.body_pos_w[:, self._feet_ids_robot, :2]
    rel_xy = hits[..., :2] - feet_xy.unsqueeze(2)

    # Direction of travel of each foot: its horizontal velocity, or the commanded velocity when it is slow
    feet_vel_xy = self._robot.data.body_lin_vel_w[:, self._feet_ids_robot, :2]
    cmd_vel_w = math_utils.quat_apply_yaw(
        self._robot.data.root_quat_w.torch,
        torch.cat((self._commands[:, :2], torch.zeros_like(self._commands[:, :1])), dim=1),
    )[:, :2]
    feet_fast = torch.norm(feet_vel_xy, dim=-1, keepdim=True) > 0.1
    direction = torch.where(feet_fast, feet_vel_xy, cmd_vel_w.unsqueeze(1).expand_as(feet_vel_xy))
    direction_norm = torch.norm(direction, dim=-1, keepdim=True)
    has_direction = direction_norm > 0.05
    direction = direction / direction_norm.clamp(min=1.0e-6)

    # Points ahead of the foot (all of them without a direction of travel)
    ahead = torch.sum(rel_xy * direction.unsqueeze(2), dim=-1) >= 0.0
    ahead = ahead | ~has_direction
    ahead_z = torch.where(ahead, hits[..., 2], torch.full_like(hits[..., 2], -torch.inf))
    highest = torch.argmax(ahead_z, dim=-1)
    highest = torch.where(torch.any(ahead, dim=-1), highest, torch.full_like(highest, -1))
    return hits, ahead, highest


def _get_feet_obstacle_heights(self, feet_terrain_height: torch.Tensor) -> torch.Tensor:
    """Return how much the terrain ahead of each foot rises above the terrain under it, with shape
    (num_envs, num_feet): the highest point of the foot height scanner ahead of the foot (see _get_feet_obstacle_scan)
    minus the terrain height under the foot, clamped to [0, feet_swing_obstacle_max_height]."""
    hits, _, highest = _get_feet_obstacle_scan(self, feet_terrain_height)
    max_ahead = torch.gather(hits[..., 2], 2, highest.clamp(min=0).unsqueeze(-1)).squeeze(-1)
    max_ahead = torch.where(highest >= 0, max_ahead, feet_terrain_height)

    max_height = getattr(self.cfg.rewards_cfg, "feet_swing_obstacle_max_height", 0.2)
    return torch.clamp(max_ahead - feet_terrain_height, 0.0, max_height)


def _get_feet_clearance_obstacle(self, feet_terrain_height: torch.Tensor) -> torch.Tensor:
    """Return the height of the obstacle ahead of each foot above the terrain under it with
    feet_swing_obstacle_clearance, zero otherwise. Added to desired_feet_height by the feet height clearance rewards."""
    if getattr(self.cfg.rewards_cfg, "feet_swing_obstacle_clearance", False):
        return _get_feet_obstacle_heights(self, feet_terrain_height)
    return torch.zeros_like(feet_terrain_height)


def _get_feet_swing_reference(self, feet_terrain_height: torch.Tensor, swing_progress: torch.Tensor):
    """Return the swing height reference of the foot bottom above the terrain under the foot and its tolerance.

    Raised cosine of height desired_feet_height: zero height and zero vertical velocity at liftoff and touchdown, peak
    at mid swing. With feet_swing_obstacle_clearance, the height of the obstacle ahead of the foot is added with a
    half sine, so that the foot is lifted above it before reaching it and still lands on the terrain under it."""
    feet_z_ref = 0.5 * self.cfg.rewards_cfg.desired_feet_height * (1.0 - torch.cos(2.0 * torch.pi * swing_progress))
    if getattr(self.cfg.rewards_cfg, "feet_swing_obstacle_clearance", False):
        obstacle = _get_feet_obstacle_heights(self, feet_terrain_height)
        feet_z_ref = feet_z_ref + obstacle * torch.sin(torch.pi * swing_progress)
    # Fixed tolerance (an error of half desired_feet_height gives exp(-1)). It does not grow with the obstacle, otherwise
    # staying a few cm below the reference over an obstacle would cost almost nothing
    return feet_z_ref, torch.full_like(feet_z_ref, 0.5 * self.cfg.rewards_cfg.desired_feet_height)


def track_height_exp(self) -> torch.Tensor:
    height_data_scanner = self._pose_height_scanner.data.ray_hits_w[..., 2]
    height_data_scanner = torch.nan_to_num(height_data_scanner, nan=0.0, posinf=1.0, neginf=-1.0)
    height_data_scanner = torch.clip(height_data_scanner, min=-5, max=5)
    mean_height_ray = torch.mean(height_data_scanner, dim=1)

    # The base pose command adds a height offset (zero while walking or with cfg.commands_cfg.use_base_pose_commands False)
    desired_base_height = self.cfg.rewards_cfg.desired_base_height + self._base_pose_commands[:, 0]
    height_error = torch.square(desired_base_height + mean_height_ray - self._robot.data.root_state_w[:, 2])
    height_error_mapped = torch.exp(-height_error / 0.01)
    return height_error_mapped


def track_lin_vel_xy_exp(self) -> torch.Tensor:
    lin_vel_error = torch.sum(torch.square(self._commands[:, :2] - self._robot.data.root_lin_vel_b[:, :2]), dim=1)
    lin_vel_error_mapped = torch.exp(-lin_vel_error / 0.1)
    return lin_vel_error_mapped


def track_lin_vel_z_l2(self) -> torch.Tensor:
    z_vel_error = torch.square(self._robot.data.root_lin_vel_b[:, 2])
    return z_vel_error


def track_orientation_l2(self) -> torch.Tensor:
    height_data_scanner = self._pose_height_scanner.data.ray_hits_w[..., 2]
    height_data_scanner = torch.nan_to_num(height_data_scanner, nan=0.0, posinf=1.0, neginf=-1.0)
    height_data_scanner = torch.clip(height_data_scanner, min=-5, max=5)

    height_map_resolution = self._pose_height_scanner.cfg.pattern_cfg.resolution
    height_map_x_points = int(round(self._pose_height_scanner.cfg.pattern_cfg.size[0] / height_map_resolution)) + 1
    distance_between_front_and_back = (height_map_x_points / 2) * height_map_resolution

    cols_back = torch.arange(0, height_data_scanner.shape[1], height_map_x_points).unsqueeze(1) + torch.arange(
        int(height_map_x_points / 2)
    )
    cols_back = cols_back.flatten().to(height_data_scanner.device)
    selected_height_data_back = height_data_scanner[:, cols_back]

    cols_front = torch.arange(int(height_map_x_points / 2), height_data_scanner.shape[1], height_map_x_points).unsqueeze(
        1
    ) + torch.arange(int(height_map_x_points / 2))
    cols_front = cols_front.flatten().to(height_data_scanner.device)
    selected_height_data_front = height_data_scanner[:, cols_front]

    mean_height_ray_front = torch.mean(selected_height_data_front, dim=1)
    mean_height_ray_back = torch.mean(selected_height_data_back, dim=1)
    delta_z = mean_height_ray_front - mean_height_ray_back
    delta_s = torch.tensor(distance_between_front_and_back).to(self.device)
    terrain_pitch = -torch.atan2(delta_z, delta_s)
    terrain_roll = torch.zeros_like(terrain_pitch)

    root_roll_w, root_pitch_w, _ = math_utils.euler_xyz_from_quat(self._robot.data.root_quat_w.torch)
    root_roll_w = torch.atan2(torch.sin(root_roll_w), torch.cos(root_roll_w))
    root_pitch_w = torch.atan2(torch.sin(root_pitch_w), torch.cos(root_pitch_w))

    # The base pose command adds a roll and pitch offset (zero while walking or with cfg.commands_cfg.use_base_pose_commands False)
    desired_roll = terrain_roll + self._base_pose_commands[:, 1]
    desired_pitch = terrain_pitch + self._base_pose_commands[:, 2]
    base_orientation = torch.square(desired_pitch - root_pitch_w) + torch.square(desired_roll - root_roll_w)
    return base_orientation


def track_ang_vel_xy_l2(self) -> torch.Tensor:
    ang_vel_error = torch.sum(torch.square(self._robot.data.root_ang_vel_b[:, :2]), dim=1)
    return ang_vel_error


def track_ang_vel_z_exp(self) -> torch.Tensor:
    yaw_rate_error = torch.square(self._commands[:, 2] - self._robot.data.root_ang_vel_b[:, 2])
    yaw_rate_error_mapped = torch.exp(-yaw_rate_error / 0.1)
    return yaw_rate_error_mapped


def undesired_contacts(self) -> torch.Tensor:
    net_contact_forces = self._contact_sensor.data.net_forces_w_history
    is_contact = torch.max(torch.norm(net_contact_forces[:, :, self._undesired_contact_body_ids], dim=-1), dim=1)[
        0
    ] > 1.0
    contacts = torch.sum(is_contact, dim=1)
    return contacts


def action_rate_l2(self) -> torch.Tensor:
    action_rate = torch.sum(torch.square(self._actions - self._previous_actions), dim=1)
    return action_rate


def action_smoothness_l2(self) -> torch.Tensor:
    action_smoothness = torch.sum(
        torch.square(self._actions - 2 * self._previous_actions + self._previous_previous_actions), dim=1
    )
    return action_smoothness


def joints_hip_pos_l2(self) -> torch.Tensor:
    joint_pos = self._robot.data.joint_pos[:, self._ids_joints_order]
    default_joint_pos = self._robot.data.default_joint_pos[:, self._ids_joints_order]

    hip_joints_position = joint_pos[:, 0:4]
    hip_joints_position_error = torch.square(hip_joints_position - default_joint_pos[:, 0:4])
    hip_joints_position_reward = torch.sum(hip_joints_position_error, dim=1)
    return hip_joints_position_reward


def joints_thigh_pos_l2(self) -> torch.Tensor:
    joint_pos = self._robot.data.joint_pos[:, self._ids_joints_order]
    default_joint_pos = self._robot.data.default_joint_pos[:, self._ids_joints_order]

    thigh_joints_position = joint_pos[:, 4:8]
    thigh_joints_position_error = torch.square(thigh_joints_position - default_joint_pos[:, 4:8])
    thigh_joints_position_reward = torch.sum(thigh_joints_position_error, dim=1)
    return thigh_joints_position_reward


def joints_calf_pos_l2(self) -> torch.Tensor:
    joint_pos = self._robot.data.joint_pos[:, self._ids_joints_order]
    default_joint_pos = self._robot.data.default_joint_pos[:, self._ids_joints_order]

    calf_joints_position = joint_pos[:, 8:12]
    calf_joints_position_error = torch.square(calf_joints_position - default_joint_pos[:, 8:12])
    calf_joints_position_reward = torch.sum(calf_joints_position_error, dim=1)
    return calf_joints_position_reward


def joints_acc_l2(self) -> torch.Tensor:
    joints_accel = torch.sum(torch.square(self._robot.data.joint_acc), dim=1)
    return joints_accel


def joints_torques_l2(self) -> torch.Tensor:
    joints_torques = torch.sum(torch.square(self._robot.data.applied_torque), dim=1)
    return joints_torques


def joints_energy_l1(self) -> torch.Tensor:
    joints_energy = torch.sum(torch.abs(self._robot.data.applied_torque * self._robot.data.joint_vel), dim=1)
    return joints_energy


def feet_air_time(self) -> torch.Tensor:
    # Derived from the (possibly per-env, velocity-ramped) step frequency and duty factor:
    # contact_time = duty_factor / step_freq, air_time = (1 - duty_factor) / step_freq.
    step_period = 1.0 / self._step_freq
    desired_contact_time = self._duty_factor * step_period
    desired_air_time = (1.0 - self._duty_factor) * step_period

    current_air_time = self._contact_sensor.data.current_air_time[
        :, self._feet_contact_sensor_ids
    ]
    current_contact_time = self._contact_sensor.data.current_contact_time[
        :, self._feet_contact_sensor_ids
    ]

    in_contact = current_contact_time > 0.0

    current_time = torch.where(
        in_contact,
        current_contact_time,
        current_air_time,
    )

    desired_time = torch.where(
        in_contact,
        desired_contact_time.expand_as(current_time),
        desired_air_time.expand_as(current_time),
    )

    # From 0 to 1 until reach the target
    bounded_reward = torch.clamp(
        current_time / desired_time,
        max=1.0,
    )

    # After reaching the target, apply a penalty for exceeding the desired time
    #excess_penalty = torch.clamp(
    #    (current_time - desired_time) / desired_time,
    #    min=0.0,
    #)

    # Normalized excess time: 0 at target, 1 at twice the target time
    excess_ratio = torch.clamp(
        (current_time - desired_time) / desired_time,
        min=0.0,
    )

    # Increasingly steep penalty
    alpha = 1.0  # penalty magnitude
    beta = 2.0   # steepness

    excess_penalty = alpha * torch.expm1(
        torch.clamp(beta * excess_ratio, max=20.0)
    )


    feet_reward_per_leg = bounded_reward - excess_penalty

    # Limite inferiore opzionale per evitare penalità enormi.
    feet_reward_per_leg = torch.clamp(
        feet_reward_per_leg,
        min=-1.0,
        max=1.0,
    )

    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01

    return torch.sum(feet_reward_per_leg, dim=1) * should_move


def feet_air_time_variance(self):

    last_air_time = torch.clip(self._contact_sensor.data.last_air_time[:, self._feet_contact_sensor_ids], max=0.5)
    last_contact_time = torch.clip(self._contact_sensor.data.last_contact_time[:, self._feet_contact_sensor_ids], max=0.5)
    variance_denominator = (4.0 - 1.0)#.clamp(min=1.0)

    mean_air_time = torch.sum(last_air_time, dim=1) / 4.
    mean_contact_time = torch.sum(last_contact_time, dim=1) / 4.
    air_time_variance = torch.sum(torch.square(last_air_time - mean_air_time.unsqueeze(1)), dim=1)
    contact_time_variance = torch.sum(torch.square(last_contact_time - mean_contact_time.unsqueeze(1)), dim=1)
    feet_air_time_variance = (air_time_variance + contact_time_variance) / variance_denominator

    return feet_air_time_variance


def feet_height_clearance_aperiodic(self) -> torch.Tensor:
    feet_terrain_height = _get_feet_terrain_heights(self)
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01

    # Desired swing height, raised by the obstacle ahead of the foot with feet_swing_obstacle_clearance
    feet_z_desired = self.cfg.rewards_cfg.desired_feet_height + _get_feet_clearance_obstacle(self, feet_terrain_height)
    feet_z_target_error = (
        feet_z_desired
        + feet_terrain_height
        # The foot body is the center of the foot sphere: the target is for the foot bottom, foot_radius below it
        + self.cfg.rewards_cfg.foot_radius
        - self._robot.data.body_pos_w[:, self._feet_ids_robot, 2]
    )
    feet_z_target_error = torch.where(feet_z_target_error < 0.0, feet_z_target_error * 0.2, feet_z_target_error)
    feet_z_target_error = torch.abs(feet_z_target_error)
    feet_z_target_error = torch.minimum(feet_z_target_error, feet_z_desired)

    foot_velocity_tanh = torch.tanh(2.0 * torch.norm(self._robot.data.body_lin_vel_w[:, self._feet_ids_robot, :2], dim=2))
    feet_height_clearance = torch.exp(-torch.sum(feet_z_target_error * foot_velocity_tanh, dim=1) / 0.01) * should_move
    return feet_height_clearance


def feet_height_clearance_periodic(self) -> torch.Tensor:
    feet_terrain_height = _get_feet_terrain_heights(self)
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01
    contact_periodic_on = self._phase_signal < self._duty_factor

    # Desired swing height, raised by the obstacle ahead of the foot with feet_swing_obstacle_clearance
    feet_z_desired = self.cfg.rewards_cfg.desired_feet_height + _get_feet_clearance_obstacle(self, feet_terrain_height)
    feet_z_target_error = (
        feet_z_desired
        + feet_terrain_height
        # The foot body is the center of the foot sphere: the target is for the foot bottom, foot_radius below it
        + self.cfg.rewards_cfg.foot_radius
        - self._robot.data.body_pos_w[:, self._feet_ids_robot, 2]
    )
    feet_z_target_error = torch.where(feet_z_target_error < 0.0, feet_z_target_error * 0.2, feet_z_target_error)
    feet_z_target_error = torch.abs(feet_z_target_error)
    feet_z_target_error = torch.minimum(feet_z_target_error, feet_z_desired)

    feet_height_clearance_periodic_fl = torch.exp(-feet_z_target_error[:, 0] / 0.01) * should_move * ~contact_periodic_on[
        :, 0
    ]
    feet_height_clearance_periodic_fr = torch.exp(-feet_z_target_error[:, 1] / 0.01) * should_move * ~contact_periodic_on[
        :, 1
    ]
    feet_height_clearance_periodic_rl = torch.exp(-feet_z_target_error[:, 2] / 0.01) * should_move * ~contact_periodic_on[
        :, 2
    ]
    feet_height_clearance_periodic_rr = torch.exp(-feet_z_target_error[:, 3] / 0.01) * should_move * ~contact_periodic_on[
        :, 3
    ]
    feet_height_clearance_periodic = feet_height_clearance_periodic_fl + feet_height_clearance_periodic_fr
    feet_height_clearance_periodic += feet_height_clearance_periodic_rl + feet_height_clearance_periodic_rr
    return feet_height_clearance_periodic


def feet_height_clearance_mujoco_aperiodic(self) -> torch.Tensor:
    feet_terrain_height = _get_feet_terrain_heights(self)
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01

    net_contact_forces = self._contact_sensor.data.net_forces_w_history
    is_contact = torch.max(torch.norm(net_contact_forces[:, :, self._feet_contact_sensor_ids], dim=-1), dim=1)[0] > 1.0

    self._swing_peak *= ~is_contact
    self._swing_peak = torch.max(self._swing_peak, self._robot.data.body_pos_w[:, self._feet_ids_robot, 2].clone())
    # Highest obstacle top met ahead of the foot during the swing (terrain under the foot in stance), so that the swing
    # peak is compared with the obstacle it had to clear and not only with the terrain where the foot is now
    obstacle_top = feet_terrain_height + _get_feet_clearance_obstacle(self, feet_terrain_height)
    self._swing_obstacle_top = torch.where(is_contact, obstacle_top, torch.max(self._swing_obstacle_top, obstacle_top))
    feet_z_desired = self.cfg.rewards_cfg.desired_feet_height + torch.clamp(self._swing_obstacle_top - feet_terrain_height, min=0.0)
    feet_z_target_error_mujoco = feet_z_desired + feet_terrain_height + self.cfg.rewards_cfg.foot_radius - self._swing_peak
    feet_z_target_error_mujoco = torch.where(
        feet_z_target_error_mujoco < 0.0, feet_z_target_error_mujoco * 0.2, feet_z_target_error_mujoco
    )
    feet_z_target_error_mujoco = torch.abs(feet_z_target_error_mujoco)
    feet_z_target_error_mujoco = torch.minimum(feet_z_target_error_mujoco, feet_z_desired)

    feet_height_clearance_mujoco_fl = torch.exp(-feet_z_target_error_mujoco[:, 0] / 0.01) * should_move
    feet_height_clearance_mujoco_fr = torch.exp(-feet_z_target_error_mujoco[:, 1] / 0.01) * should_move
    feet_height_clearance_mujoco_rl = torch.exp(-feet_z_target_error_mujoco[:, 2] / 0.01) * should_move
    feet_height_clearance_mujoco_rr = torch.exp(-feet_z_target_error_mujoco[:, 3] / 0.01) * should_move
    feet_height_clearance_mujoco = feet_height_clearance_mujoco_fl + feet_height_clearance_mujoco_fr
    feet_height_clearance_mujoco += feet_height_clearance_mujoco_rl + feet_height_clearance_mujoco_rr
    return feet_height_clearance_mujoco


def feet_height_clearance_mujoco_periodic(self) -> torch.Tensor:
    feet_terrain_height = _get_feet_terrain_heights(self)
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01
    contact_periodic_on = self._phase_signal < self._duty_factor

    self._swing_peak_periodic *= ~contact_periodic_on
    self._swing_peak_periodic = torch.max(
        self._swing_peak_periodic, self._robot.data.body_pos_w[:, self._feet_ids_robot, 2].clone()
    )
    # Highest obstacle top met ahead of the foot during the swing phase, as in feet_height_clearance_mujoco_aperiodic
    obstacle_top = feet_terrain_height + _get_feet_clearance_obstacle(self, feet_terrain_height)
    self._swing_obstacle_top_periodic = torch.where(
        contact_periodic_on, obstacle_top, torch.max(self._swing_obstacle_top_periodic, obstacle_top)
    )
    feet_z_desired = self.cfg.rewards_cfg.desired_feet_height + torch.clamp(
        self._swing_obstacle_top_periodic - feet_terrain_height, min=0.0
    )
    feet_z_target_error_mujoco_periodic = (
        feet_z_desired + feet_terrain_height + self.cfg.rewards_cfg.foot_radius - self._swing_peak_periodic
    )
    feet_z_target_error_mujoco_periodic = torch.where(
        feet_z_target_error_mujoco_periodic < 0.0,
        feet_z_target_error_mujoco_periodic * 0.2,
        feet_z_target_error_mujoco_periodic,
    )
    feet_z_target_error_mujoco_periodic = torch.abs(feet_z_target_error_mujoco_periodic)
    feet_z_target_error_mujoco_periodic = torch.minimum(feet_z_target_error_mujoco_periodic, feet_z_desired)

    feet_height_clearance_mujoco_periodic_fl = (
        torch.exp(-feet_z_target_error_mujoco_periodic[:, 0] / 0.01) * should_move * ~contact_periodic_on[:, 0]
    )
    feet_height_clearance_mujoco_periodic_fr = (
        torch.exp(-feet_z_target_error_mujoco_periodic[:, 1] / 0.01) * should_move * ~contact_periodic_on[:, 1]
    )
    feet_height_clearance_mujoco_periodic_rl = (
        torch.exp(-feet_z_target_error_mujoco_periodic[:, 2] / 0.01) * should_move * ~contact_periodic_on[:, 2]
    )
    feet_height_clearance_mujoco_periodic_rr = (
        torch.exp(-feet_z_target_error_mujoco_periodic[:, 3] / 0.01) * should_move * ~contact_periodic_on[:, 3]
    )
    feet_height_clearance_mujoco_periodic = (
        feet_height_clearance_mujoco_periodic_fl + feet_height_clearance_mujoco_periodic_fr
    )
    feet_height_clearance_mujoco_periodic += (
        feet_height_clearance_mujoco_periodic_rl + feet_height_clearance_mujoco_periodic_rr
    )
    return feet_height_clearance_mujoco_periodic


def feet_swing_trajectory_periodic(self) -> torch.Tensor:
    """Dense tracking of a phase-based swing height reference, shaping the whole swing and not only its peak."""
    feet_terrain_height = _get_feet_terrain_heights(self)
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01
    in_swing = self._phase_signal >= self._duty_factor

    # Swing progress from 0 (liftoff) to 1 (touchdown)
    swing_progress = torch.clamp((self._phase_signal - self._duty_factor) / (1.0 - self._duty_factor), 0.0, 1.0)

    feet_z_ref, feet_z_std = _get_feet_swing_reference(self, feet_terrain_height, swing_progress)

    # The foot body is the center of the foot sphere, so it sits foot_radius above the terrain in stance
    feet_z = self._robot.data.body_pos_w[:, self._feet_ids_robot, 2] - feet_terrain_height - self.cfg.rewards_cfg.foot_radius
    feet_z_target_error = feet_z_ref - feet_z
    # Stepping higher than the reference is penalized less than stepping lower, as in the feet height clearance rewards
    feet_z_target_error = torch.where(feet_z_target_error < 0.0, feet_z_target_error * 0.2, feet_z_target_error)
    feet_z_error = torch.square(feet_z_target_error)

    feet_swing_trajectory = torch.exp(-feet_z_error / feet_z_std**2) * in_swing
    return torch.sum(feet_swing_trajectory, dim=1) * should_move


def feet_swing_trajectory_aperiodic(self) -> torch.Tensor:
    """Same swing height reference as feet_swing_trajectory_periodic, but the swing progress comes from the
    measured air time of each foot instead of the phase signal, so liftoff timing is left free."""
    feet_terrain_height = _get_feet_terrain_heights(self)
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01

    current_air_time = self._contact_sensor.data.current_air_time[:, self._feet_contact_sensor_ids]

    # Nominal swing duration, as in feet_air_time: (1 - duty_factor) / step_freq
    desired_air_time = (1.0 - self._duty_factor) / self._step_freq

    # Rewarded only up to the nominal touchdown, otherwise hovering just above the ground keeps paying.
    # Longer swings are left to the excess penalty in feet_air_time.
    in_swing = (current_air_time > 0.0) & (current_air_time < desired_air_time)

    # Swing progress from 0 (liftoff) to 1 (nominal touchdown)
    swing_progress = torch.clamp(current_air_time / desired_air_time, 0.0, 1.0)

    feet_z_ref, feet_z_std = _get_feet_swing_reference(self, feet_terrain_height, swing_progress)

    # The foot body is the center of the foot sphere, so it sits foot_radius above the terrain in stance
    feet_z = self._robot.data.body_pos_w[:, self._feet_ids_robot, 2] - feet_terrain_height - self.cfg.rewards_cfg.foot_radius
    feet_z_target_error = feet_z_ref - feet_z
    # Stepping higher than the reference is penalized less than stepping lower, as in the feet height clearance rewards
    feet_z_target_error = torch.where(feet_z_target_error < 0.0, feet_z_target_error * 0.2, feet_z_target_error)
    feet_z_error = torch.square(feet_z_target_error)

    feet_swing_trajectory = torch.exp(-feet_z_error / feet_z_std**2) * in_swing
    return torch.sum(feet_swing_trajectory, dim=1) * should_move


def feet_slide(self) -> torch.Tensor:
    contacts_foot = (
        self._contact_sensor.data.net_forces_w_history[:, :, self._feet_contact_sensor_ids, :].norm(dim=-1).max(dim=1)[0]
        > 1.0
    )
    body_vel = self._robot.data.body_lin_vel_w[:, self._feet_ids_robot, :2]
    feet_slide = torch.sum(body_vel.norm(dim=-1) * contacts_foot, dim=1)
    return feet_slide


def feet_landing_vel_l2(self) -> torch.Tensor:
    """Penalize the downward foot velocity at touchdown, to get softer (less noisy) impacts."""
    first_contact = self._contact_sensor.compute_first_contact(self.step_dt)[:, self._feet_contact_sensor_ids]

    # At touchdown the foot is already stopped, so the velocity stored at the previous step (still in the air) is used.
    # Only the downward velocity counts, liftoff is left free
    feet_vz_down = torch.clamp(self._last_feet_vz, max=0.0)
    feet_landing_vel = torch.sum(torch.square(feet_vz_down) * first_contact, dim=1)
    return feet_landing_vel


def feet_to_hip_distance_l2(self) -> torch.Tensor:
    rot_w2h = math_utils.matrix_from_quat(math_utils.yaw_quat(self._robot.data.root_quat_w.torch))
    feet_to_base_w = self._robot.data.body_pos_w[:, self._feet_ids_robot, :3] - self._robot.data.root_state_w[
        :, :3
    ].unsqueeze(1)
    feet_to_base_h = torch.matmul(rot_w2h.transpose(1, 2), feet_to_base_w.transpose(1, 2))

    hip_to_base_w = self._robot.data.body_pos_w[:, self._hip_ids_robot, :3] - self._robot.data.root_state_w[
        :, :3
    ].unsqueeze(1)
    hip_to_base_h = torch.matmul(rot_w2h.transpose(1, 2), hip_to_base_w.transpose(1, 2))

    desired_hip_offset_y = self._desired_hip_offset_y
    desired_hip_offset_x = self._desired_hip_offset_x
    feet_to_hip_distance_x = torch.square(feet_to_base_h[:, 0] + desired_hip_offset_x.unsqueeze(0) - hip_to_base_h[:, 0])
    feet_to_hip_distance_y = torch.square(feet_to_base_h[:, 1] + desired_hip_offset_y.unsqueeze(0) - hip_to_base_h[:, 1])
    feet_to_hip_distance_per_foot = torch.sqrt(feet_to_hip_distance_x + feet_to_hip_distance_y)

    feet_to_hip_distance = torch.sum(feet_to_hip_distance_per_foot, dim=1) / 4.0
    # While walking only the feet in commanded stance count, otherwise the reward fights the stride during swing.
    # While standing all feet count.
    #should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01
    #in_stance = (self._phase_signal < self._duty_factor) | ~should_move.unsqueeze(1)
    #feet_to_hip_distance = torch.sum(feet_to_hip_distance_per_foot * in_stance, dim=1) / torch.clamp(
    #    torch.sum(in_stance, dim=1), min=1
    #)
    #feet_to_hip_distance = feet_to_hip_distance * torch.where(
    #    should_move, torch.ones_like(feet_to_hip_distance), torch.full_like(feet_to_hip_distance, 3.0)
    #)
    return feet_to_hip_distance


def feet_edge_stance(self) -> torch.Tensor:
    """Penalize stance feet that are horizontally closer than foot_radius + feet_edge_stance_margin to a terrain edge
    (the lip of a step or the base of a riser), so that they are placed on the treads away from the edges. Each foot
    adds (foot_radius + margin) / margin with its center on the edge, 1 when its sphere starts to overhang it
    (distance = foot_radius), decreasing linearly to 0 once feet_edge_stance_margin farther from it (see
    _get_edge_stance_penalty)."""
    if not _has_edge_map(self):
        return torch.zeros(self.num_envs, dtype=torch.float, device=self.device)

    contacts_foot = (
        self._contact_sensor.data.net_forces_w_history[:, :, self._feet_contact_sensor_ids, :].norm(dim=-1).max(dim=1)[0]
        > 1.0
    )

    feet_xy, feet_inside_scan = _get_feet_xy_edge_scanner(self)
    feet_edge_penalty = _get_edge_stance_penalty(self, _get_edge_distance(self, feet_xy))

    feet_edge_stance = torch.sum(feet_edge_penalty * (contacts_foot & feet_inside_scan), dim=1)
    return feet_edge_stance


def feet_edge_swing(self) -> torch.Tensor:
    """Penalize swing feet that are horizontally closer than feet_edge_swing_margin to a riser face (the high side
    of an edge) while still below its top, so that the feet move back or up to clear it instead of hitting it."""
    if not _has_edge_map(self):
        return torch.zeros(self.num_envs, dtype=torch.float, device=self.device)

    feet_riser_distance, feet_riser_contacts = _get_feet_riser_proximity(self)

    # Stance is a contact with the floor. A foot touching a riser face is still considered in swing.
    contacts_foot = (
        torch.linalg.norm(self._contact_sensor.data.net_forces_w[:, self._feet_contact_sensor_ids, :], dim=-1) > 1.0
    )
    in_stance = contacts_foot & ~feet_riser_contacts

    # 1 when touching the riser face, 0 once feet_edge_swing_margin away from it
    margin = getattr(self.cfg.rewards_cfg, "feet_edge_swing_margin", 0.04)
    too_close = torch.clamp((self.cfg.rewards_cfg.foot_radius + margin - feet_riser_distance) / margin, 0.0, 1.0)

    feet_edge_swing = torch.sum(too_close * ~in_stance, dim=1)
    return feet_edge_swing


def feet_vertical_surface_contacts(self) -> torch.Tensor:
    """Penalize feet touching a riser face above the floor at its base, detected from the terrain geometry so that a
    foot scraping along a riser is caught whatever the friction coefficient."""
    if not _has_edge_map(self):
        return torch.zeros(self.num_envs, dtype=torch.float, device=self.device)

    _, feet_riser_contacts = _get_feet_riser_proximity(self)
    feet_vertical_surface_contacts = torch.any(feet_riser_contacts, dim=1).float()
    feet_vertical_surface_contacts *= torch.clamp(-self._robot.data.projected_gravity_b[:, 2], 0, 0.7) / 0.7
    return feet_vertical_surface_contacts


def periodic_contact_suggestion(self) -> torch.Tensor:
    contacts_foot = (
        self._contact_sensor.data.net_forces_w_history[:, :, self._feet_contact_sensor_ids, :].norm(dim=-1).max(dim=1)[0]
        > 1.0
    )
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01
    contact_periodic_on = self._phase_signal < self._duty_factor
    periodic_contact_suggestion = (
        torch.sum(contact_periodic_on * contacts_foot, dim=1) + torch.sum(~contact_periodic_on * ~contacts_foot, dim=1)
    ) * should_move / 4.0
    return periodic_contact_suggestion


def stance_contact_suggestion(self) -> torch.Tensor:
    contacts_foot = (
        self._contact_sensor.data.net_forces_w_history[:, :, self._feet_contact_sensor_ids, :].norm(dim=-1).max(dim=1)[0]
        > 1.0
    )
    should_move = torch.norm(self._commands[:, :3], dim=1) > 0.01
    stance_contact_suggestion = torch.sum(contacts_foot, dim=1) * ~should_move / 4.0
    return stance_contact_suggestion


def feet_min_stance_contacts(self) -> torch.Tensor:
    """Number of feet in the air beyond max_feet_in_air (1 for a crawl, 2 for a trot). With the crawl a trot step
    costs 1 and a flight phase up to 3, with the trot only a flight phase is penalized (up to 2).
    A penalty and not a reward, so standing on 4 feet earns nothing.
    A foot counts as in the air only after `feet_min_stance_contacts_grace` seconds, so the short overlaps at the swing
    hand-over of a crawl are not penalized, while a trot swing (~0.2 s) still is."""
    grace = getattr(self.cfg.rewards_cfg, "feet_min_stance_contacts_grace", 0.05)
    air_time = self._contact_sensor.data.current_air_time[:, self._feet_contact_sensor_ids]
    num_feet_in_air = torch.sum(air_time > grace, dim=1)
    max_feet_in_air = getattr(self.cfg.rewards_cfg, "max_feet_in_air", 1)
    return torch.clamp(num_feet_in_air - max_feet_in_air, min=0).float()


def fmp_style(self) -> torch.Tensor:
    """Style reward of the Flow-Matching Motion Prior (tasks/fmp_prior.py), in (0, 1]. Zero if the prior is not used.

    The prior is conditioned on the velocity commands, so the robot window is projected on the motions of the dataset
    at the commanded velocity.
    """
    if self._fmp_style is None:
        return torch.zeros(self.num_envs, device=self.device)
    data = self._robot.data
    self._fmp_style.push(
        data.root_pos_w.torch,
        data.root_quat_w.torch,
        data.joint_pos.torch[:, self._fmp_joint_ids],
    )
    return self._fmp_style.compute(self._commands[:, :3])
