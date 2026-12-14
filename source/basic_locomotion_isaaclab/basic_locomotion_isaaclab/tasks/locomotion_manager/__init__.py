"""Manager-based locomotion environments (ManagerBasedRLEnv), port of locomotion_direct.

Registered as Locomotion-Manager-<Robot>-{Flat, Rough-Blind, Rough-Vision}.
"""

import gymnasium as gym

from . import agents
from .a2_env_cfg import A2FlatEnvCfg, A2RoughBlindEnvCfg, A2RoughVisionEnvCfg
from .aliengo_env_cfg import AliengoFlatEnvCfg, AliengoRoughBlindEnvCfg, AliengoRoughVisionEnvCfg
from .b2_env_cfg import B2FlatEnvCfg, B2RoughBlindEnvCfg, B2RoughVisionEnvCfg
from .go2_env_cfg import Go2FlatEnvCfg, Go2RoughBlindEnvCfg, Go2RoughVisionEnvCfg
from .hyqreal_env_cfg import HyQRealFlatEnvCfg, HyQRealRoughBlindEnvCfg, HyQRealRoughVisionEnvCfg
from .pegasus_env_cfg import PegasusFlatEnvCfg, PegasusRoughBlindEnvCfg, PegasusRoughVisionEnvCfg

_ENVS = {
    "Aliengo": (AliengoFlatEnvCfg, AliengoRoughBlindEnvCfg, AliengoRoughVisionEnvCfg),
    "Go2": (Go2FlatEnvCfg, Go2RoughBlindEnvCfg, Go2RoughVisionEnvCfg),
    "A2": (A2FlatEnvCfg, A2RoughBlindEnvCfg, A2RoughVisionEnvCfg),
    "B2": (B2FlatEnvCfg, B2RoughBlindEnvCfg, B2RoughVisionEnvCfg),
    "HyQReal": (HyQRealFlatEnvCfg, HyQRealRoughBlindEnvCfg, HyQRealRoughVisionEnvCfg),
    "Pegasus": (PegasusFlatEnvCfg, PegasusRoughBlindEnvCfg, PegasusRoughVisionEnvCfg),
}

for _robot, (_flat, _rough_blind, _rough_vision) in _ENVS.items():
    for _variant, _cfg, _runner in (
        ("Flat", _flat, "FlatPPORunnerCfg"),
        ("Rough-Blind", _rough_blind, "RoughPPORunnerCfg"),
        ("Rough-Vision", _rough_vision, "RoughPPORunnerCfg"),
    ):
        gym.register(
            id=f"Locomotion-Manager-{_robot}-{_variant}",
            entry_point="isaaclab.envs:ManagerBasedRLEnv",
            disable_env_checker=True,
            kwargs={
                "env_cfg_entry_point": _cfg,
                "rsl_rl_cfg_entry_point": f"{agents.__name__}.rsl_rl_ppo_cfg:{_runner}",
            },
        )
