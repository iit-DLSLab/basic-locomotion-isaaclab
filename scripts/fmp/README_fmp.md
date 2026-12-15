## Overview

Style reward from a [Flow-Matching Motion Prior](https://arxiv.org/abs/2611.38630) (FMP), adapted to quadrupeds.

A small flow-matching model (transformer, ~0.7M parameters) is trained offline on 10-frame windows (0.2 s at 50 Hz) of reference motion. During the RL training it is frozen: at every step the last 10 frames of the robot are noised to `fmp_tau_s`, carried back toward the data by integrating the learned flow for `fmp_num_steps` Euler steps, and the distance between the robot window and its projection gives the reward

```
r_style = prod_g exp(-kappa * w_g * e_g / e_bar)
```

with `e_g` the mean squared residual of each feature group (`position`, `orientation`, `joints`, `lin_vel`, `ang_vel`) and `e_bar` the mean total error, estimated in the first `fmp_error_norm_warmup_steps` env steps and then frozen.

Differences from AMP:
- no discriminator trained together with the policy, so no custom runner: it works with `rsl_rl`, `moe_rsl_rl` and `morphosymm_rl`;
- the prior is conditioned on the velocity commands, so the reference follows the commanded velocity;
- the prior is used only for training: nothing changes for the deploy.

Differences from the paper (humanoid G1): no key-body positions (the feet are determined by the joints), no absolute height (the datasets have no terrain), velocities from finite differences both for the dataset and in the simulation, so that the features match exactly. The generative state initialization of the paper is not implemented.

## Features

Per frame, with the canonical frame at the heading (yaw) frame and position of the last frame of the window:
root position (3), root orientation 6D (6), joint positions (12), root linear and angular velocity in the base frame (3 + 3). The condition is (vx, vy, yaw rate): the mean base velocity for the dataset windows, the velocity commands in the env (clamped to the range of the dataset).

## Train the prior

Uses the AMP datasets in [amp_dataset](../amp_rl/amp_dataset) (recorded on Aliengo, 50 Hz), with left-right mirroring. Pure PyTorch, no simulator, a few minutes on a GPU:

```bash
python scripts/fmp/train_fmp_prior.py --datasets flat:1.0 boxes:1.0 stairs:1.0 --output scripts/fmp/priors/aliengo_fmp.pt
```

Options: `--condition none` (unconditional prior), `--no_mirror`, `--num_frames`, `--iterations`. At the end it prints the projection error on validation windows and on perturbed ones: the perturbed ones must have a clearly higher error, otherwise the reward cannot tell good motions from bad ones.

The dataset fps must match the policy `step_dt` (Aliengo: 200 Hz physics, decimation 4 = 50 Hz), the env checks it.

## Train a policy with the style reward

Add the `fmp_style` term to the `RewardsCfg` of the env cfg (e.g. [aliengo_env_cfg.py](./../../source/basic_locomotion_isaaclab/basic_locomotion_isaaclab/tasks/locomotion_manager/aliengo_env_cfg.py)); with weight 0 the prior is not loaded:

```python
fmp_style = RewTerm(
    func=mdp.fmp_style,
    weight=1.0,
    params={
        "prior_path": ".../scripts/fmp/priors/aliengo_fmp.pt",
        "tau_s": 0.5,  # lower = stronger pull toward the dataset (paper: 0.4 - 0.8)
        "num_steps": 4,
        "kappa": 6.0,  # sharpness of the kernel (paper: 2 - 8)
        "group_weights": None,  # e.g. {"joints": 2.0}
        "error_norm_warmup_steps": 12000,  # 500 iterations with 24 steps
        "error_norm": None,  # fixed e_bar (skips the warmup), e.g. 2.0
    },
)
```

The term is `fmp_style` in the reward manager. It is used as any other reward with the standard scripts:

```bash
python scripts/rsl_rl/train.py --task=Locomotion-Aliengo-Flat --num_envs=4096
```

With the multi-critic of [moe_rsl_rl](../moe_rsl_rl/README_moe_rsl_rl.md) (as the paper), give the style its own critic and normalize the advantages, so that the group weights set the share of the style in the policy gradient. In [moe_cfg.py](./../../source/basic_locomotion_isaaclab/basic_locomotion_isaaclab/tasks/locomotion_manager/agents/moe_cfg.py):

```python
reward_decomposition_cfg = RewardDecompositionCfg(
    groups = {
        "style": RewardGroupCfg(terms=["fmp_style"], weight=0.7),
        "rest": RewardGroupCfg(terms=["*"], weight=1.0),
    },
    normalize_advantages = True,
),
```

```bash
python scripts/moe_rsl_rl/train_moe.py --task=Locomotion-Aliengo-Flat --num_envs=4096
```

TensorBoard logs `Episode_Reward/fmp_style`, the error of each group `FMP/error_<group>` and the normalization `FMP/error_norm`. If `fmp_style` stays near zero, increase `fmp_tau_s` or decrease `fmp_kappa`; if it is near one from the start, do the opposite.

Note: `e_bar` is estimated again at every start, also when resuming a training. Estimated from the early policy it can be large, so the kernel becomes lenient: the reward is high while the motion is still far from the dataset. In that case fix it with `fmp_error_norm`. Reference: the total error of the dataset itself at `fmp_tau_s = 0.5` is ~0.25 (flat), ~0.21 (stairs), ~0.50 (boxes); with `e_bar = 2.0` and `kappa = 6` the flat dataset gets exp(-6 * 0.25 / 2.0) ~ 0.47.

## Visualize the prior

Kinematic replay on the robot (no policy, no physics), as [replay_amp_dataset.py](../amp_rl/replay_amp_dataset.py):

```bash
# The prior generates the motion by itself, conditioned on velocity commands (vx,vy,yaw_rate) used in a loop
python scripts/fmp/visualize_fmp.py --mode generate --commands 0.4,0,0 0,0,0.8 -0.3,0,0 --command_duration 4 --visualizer newton

# A dataset clip (red) and, 1 m along the world y axis, its projection (green): the same computation of the reward (FMPStyleReward)
python scripts/fmp/visualize_fmp.py --mode project --dataset flat --joint_noise 0.1 --visualizer newton
```

- `generate`: autoregressive, in chunks of `--chunk` frames (inpainting of the last frames of the window, starting from a constant velocity guess noised to `--tau0`, `--sampling_steps` Euler steps; the first `--blend` frames of a chunk are blended with the previous ones). One frame at a time from pure noise (`--chunk 1 --tau0 0 --blend 0`) is jittery: every frame is an independent sample. Commands outside the range seen in the dataset (printed at the start) are clamped. The prior has no absolute height, so the base is shown at the start height.
- `project`: uses `fmp_tau_s` and `fmp_num_steps` of the env cfg (or `--tau_s`, `--num_steps`) and prints the style error, also relative to the error of the clean clip. With `--error_norm <FMP/error_norm of the training log>` (and `--kappa`) it prints the same reward of the training. Try `--joint_noise 0` to see the error of the data itself.
