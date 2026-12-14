"""Noise models of the locomotion observations."""

from __future__ import annotations

from collections.abc import Sequence

import torch

from isaaclab.utils import configclass
from isaaclab.utils.noise import GaussianNoiseCfg, NoiseModelWithAdditiveBias, NoiseModelWithAdditiveBiasCfg


class HeightMapNoiseModel(NoiseModelWithAdditiveBias):
    """Noise of the perceptive height map: per-cell gaussian noise and bias (as NoiseModelWithAdditiveBias) plus an
    offset shared by all the cells of an env, the sum of a bias sampled at reset and of a noise sampled every step."""

    def __init__(self, noise_model_cfg: HeightMapNoiseModelCfg, num_envs: int, device: str):
        super().__init__(noise_model_cfg, num_envs, device)
        self._global_bias = torch.zeros(num_envs, 1, device=device)

    def reset(self, env_ids: Sequence[int] | None = None):
        super().reset(env_ids)
        ids = slice(None) if env_ids is None else env_ids
        num = self._global_bias[ids].shape[0]
        self._global_bias[ids] = self._noise_model_cfg.global_bias_std * torch.randn(num, 1, device=self._device)

    def __call__(self, data: torch.Tensor) -> torch.Tensor:
        global_offset = self._global_bias + self._noise_model_cfg.global_noise_std * torch.randn_like(self._global_bias)
        return super().__call__(data) + global_offset


@configclass
class HeightMapNoiseModelCfg(NoiseModelWithAdditiveBiasCfg):
    """Configuration of :class:`HeightMapNoiseModel`."""

    class_type: type = HeightMapNoiseModel
    global_noise_std: float = 0.02
    global_bias_std: float = 0.02


def additive_bias_noise(noise_std: float, bias_std: float) -> NoiseModelWithAdditiveBiasCfg:
    """Gaussian noise every step plus a gaussian bias sampled at reset (one per observation component)."""
    return NoiseModelWithAdditiveBiasCfg(
        noise_cfg=GaussianNoiseCfg(mean=0.0, std=noise_std, operation="add"),
        bias_noise_cfg=GaussianNoiseCfg(mean=0.0, std=bias_std, operation="abs"),
        sample_bias_per_component=True,
    )


def height_map_noise(noise_std: float, bias_std: float, global_noise_std: float, global_bias_std: float):
    return HeightMapNoiseModelCfg(
        noise_cfg=GaussianNoiseCfg(mean=0.0, std=noise_std, operation="add"),
        bias_noise_cfg=GaussianNoiseCfg(mean=0.0, std=bias_std, operation="abs"),
        sample_bias_per_component=True,
        global_noise_std=global_noise_std,
        global_bias_std=global_bias_std,
    )
