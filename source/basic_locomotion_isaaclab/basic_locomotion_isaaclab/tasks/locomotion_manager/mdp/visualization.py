"""Debug visualizations of the manager-based env (not used in training).

The edge map is drawn by a command term without a command (EdgeMapVisualizationCommandCfg), only to use the debug
visualization of the command terms (the only manager with one). The callback runs only when a visualizer is active, so
it costs nothing in headless training; turn it off with the Hydra override ``env.commands.edge_map.debug_vis=false``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import torch

import isaaclab.sim as sim_utils
from isaaclab.managers import CommandTerm, CommandTermCfg
from isaaclab.markers import VisualizationMarkers, VisualizationMarkersCfg
from isaaclab.utils import configclass

from . import terrain_utils
from .commands import NO_TIME_RESAMPLING
from .utils import t

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


class EdgeMapVisualizer:
    """Edge map of a grid ray caster: a dot on each ray hit, black if the cell is on a terrain edge (a height jump
    above edge_height_threshold with a neighbor, as in terrain_utils.edge_distance), white otherwise."""

    def __init__(
        self,
        env: ManagerBasedRLEnv,
        edge_height_threshold: float,
        env_ids: Sequence[int] | None = None,
        scanner_name: str = "edge_height_scanner",
        dot_radius: float = 0.015,
        height_offset: float = 0.02,
    ):
        self.env = env
        self.scanner = env.scene.sensors[scanner_name]
        env_ids = range(env.num_envs) if env_ids is None else env_ids
        self.env_ids = torch.tensor([i for i in env_ids if 0 <= i < env.num_envs], dtype=torch.long, device=env.device)
        self.threshold = edge_height_threshold
        self.height_offset = height_offset
        self.markers = VisualizationMarkers(
            VisualizationMarkersCfg(
                prim_path="/Visuals/EdgeMap",
                markers={
                    "feasible": sim_utils.SphereCfg(
                        radius=dot_radius, visual_material=sim_utils.PreviewSurfaceCfg(diffuse_color=(1.0, 1.0, 1.0))
                    ),
                    "edge": sim_utils.SphereCfg(
                        radius=dot_radius, visual_material=sim_utils.PreviewSurfaceCfg(diffuse_color=(0.0, 0.0, 0.0))
                    ),
                },
            )
        )

    def set_visibility(self, visible: bool):
        self.markers.set_visibility(visible)

    def edge_map(self) -> torch.Tensor:
        """(num_envs, y_points, x_points) True on the cells at either side of a height jump above the threshold."""
        height_grid, _, _, _ = terrain_utils.edge_height_grid(self.env, self.scanner)
        edges = torch.zeros_like(height_grid, dtype=torch.bool)
        x_jumps = torch.abs(height_grid[:, :, 1:] - height_grid[:, :, :-1]) > self.threshold
        edges[:, :, :-1] |= x_jumps
        edges[:, :, 1:] |= x_jumps
        y_jumps = torch.abs(height_grid[:, 1:, :] - height_grid[:, :-1, :]) > self.threshold
        edges[:, :-1, :] |= y_jumps
        edges[:, 1:, :] |= y_jumps
        return edges

    def update(self):
        # The markers of all the envs, env-major (num_envs * rays): the visualizers then draw only the envs they show
        # and add their world offsets (a batch that is not a multiple of num_envs is drawn as global, without the
        # offsets). The envs not in env_ids and the invalid hits are hidden with a zero scale.
        if self.env_ids.numel() == 0:
            return
        hits = t(self.scanner.data.ray_hits_w)
        num_envs, num_rays = hits.shape[0], hits.shape[1]
        translations = hits.reshape(-1, 3).clone()
        valid = torch.isfinite(translations).all(dim=1)
        shown = torch.zeros(num_envs, dtype=torch.bool, device=translations.device)
        shown[self.env_ids.to(translations.device)] = True
        shown = shown.repeat_interleave(num_rays) & valid
        translations = torch.where(valid.unsqueeze(1), translations, torch.zeros_like(translations))
        translations[:, 2] += self.height_offset
        scales = shown.to(translations.dtype).unsqueeze(1).expand(-1, 3).contiguous()
        marker_indices = self.edge_map().reshape(-1).long()
        self.markers.visualize(translations=translations, scales=scales, marker_indices=marker_indices)


class EdgeMapVisualizationCommand(CommandTerm):
    """No command (shape (num_envs, 0)): only draws the edge map of the edge height scanner when debug_vis is on."""

    cfg: EdgeMapVisualizationCommandCfg

    def __init__(self, cfg: EdgeMapVisualizationCommandCfg, env: ManagerBasedRLEnv):
        self._visualizer = None
        self._command = torch.zeros(env.num_envs, 0, device=env.device)
        super().__init__(cfg, env)

    @property
    def command(self) -> torch.Tensor:
        return self._command

    def _update_metrics(self):
        pass

    def _resample_command(self, env_ids: Sequence[int]):
        pass

    def _update_command(self):
        pass

    def _set_debug_vis_impl(self, debug_vis: bool):
        if self.cfg.scanner_name not in self._env.scene.sensors:
            return  # no edge height scanner (e.g. a flat env): nothing to draw
        if debug_vis and self._visualizer is None:
            self._visualizer = EdgeMapVisualizer(
                self._env,
                edge_height_threshold=self.cfg.edge_height_threshold,
                env_ids=self.cfg.env_ids,
                scanner_name=self.cfg.scanner_name,
            )
        if self._visualizer is not None:
            self._visualizer.set_visibility(debug_vis)

    def _debug_vis_callback(self, event):
        if self._visualizer is not None:
            self._visualizer.update()


@configclass
class EdgeMapVisualizationCommandCfg(CommandTermCfg):
    """Configuration of :class:`EdgeMapVisualizationCommand`."""

    class_type: type = EdgeMapVisualizationCommand
    resampling_time_range: tuple[float, float] = NO_TIME_RESAMPLING
    debug_vis: bool = False

    edge_height_threshold: float = 0.05
    """Height jump between two cells that is an edge [m]: the same as the feet edge terms."""
    scanner_name: str = "edge_height_scanner"
    env_ids: list[int] | None = None
    """The envs whose edge map is drawn (None: all)."""
