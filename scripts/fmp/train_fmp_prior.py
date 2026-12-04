"""Train the Flow-Matching Motion Prior (FMP) on the AMP motion datasets. Pure PyTorch, no simulator.

python scripts/fmp/train_fmp_prior.py --datasets flat:1.0 boxes:1.0 stairs:1.0 --output scripts/fmp/priors/aliengo_fmp.pt
"""

import argparse
import importlib.util
import math
import os
import time
from pathlib import Path

import numpy as np
import torch

REPO = Path(__file__).resolve().parents[2]

# Load fmp_prior.py directly, without importing basic_locomotion_isaaclab.tasks (that needs Isaac Lab)
_spec = importlib.util.spec_from_file_location(
    "fmp_prior", REPO / "source/basic_locomotion_isaaclab/basic_locomotion_isaaclab/tasks/fmp_prior.py"
)
fmp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fmp)


parser = argparse.ArgumentParser(description="Train the Flow-Matching Motion Prior.")
parser.add_argument("--data_dir", type=str, default=str(REPO / "scripts/amp_rl/amp_dataset"))
parser.add_argument("--datasets", type=str, nargs="+", default=["flat:1.0", "boxes:1.0", "stairs:1.0"],
                    help="<name>:<sampling weight>, the file is <data_dir>/<name>.npy")
parser.add_argument("--output", type=str, default=str(REPO / "scripts/fmp/priors/aliengo_fmp.pt"))
parser.add_argument("--num_frames", type=int, default=10, help="Window length H.")
parser.add_argument("--condition", type=str, default="velocity", choices=["velocity", "none"],
                    help="velocity: conditioned on the mean base velocity (vx, vy, yaw rate), as the env commands.")
parser.add_argument("--no_mirror", action="store_true", help="Do not augment the data with the left-right mirror.")
parser.add_argument("--hip_sign", type=float, default=-1.0, help="Sign of the mirrored hip joints (-1 for Unitree).")
parser.add_argument("--iterations", type=int, default=20000)
parser.add_argument("--batch_size", type=int, default=1024)
parser.add_argument("--lr", type=float, default=3e-4)
parser.add_argument("--weight_decay", type=float, default=1e-4)
parser.add_argument("--width", type=int, default=128)
parser.add_argument("--depth", type=int, default=2)
parser.add_argument("--heads", type=int, default=4)
parser.add_argument("--val_fraction", type=float, default=0.1, help="Last part of every segment kept for validation.")
parser.add_argument("--device", type=str, default="cuda" if torch.cuda.is_available() else "cpu")
parser.add_argument("--seed", type=int, default=0)
args = parser.parse_args()


def load_segments(path: str):
    """Load a dataset and split it in segments of valid, continuous frames."""
    data = np.load(path, allow_pickle=True).item()
    root_pos = np.asarray(data["root_position"], dtype=np.float32)
    root_quat = np.asarray(data["root_quaternion"], dtype=np.float32)
    joint_pos = np.asarray(data["joint_positions"], dtype=np.float32)
    # Frames with a far from unit quaternion are corrupted (e.g. the last frame of flat.npy and boxes.npy). Small
    # deviations (~1e-3) are common in the datasets and are removed by the normalization in window_features
    valid = np.abs(np.linalg.norm(root_quat, axis=1) - 1.0) < 0.05
    # Cut where the rotation between two frames is not physical
    dot = np.abs(np.sum(root_quat[1:] * root_quat[:-1], axis=1))
    cut = np.zeros(len(root_quat), dtype=bool)
    cut[1:] = 2 * np.arccos(np.clip(dot, 0.0, 1.0)) > 0.5
    bounds, start = [], None
    for i in range(len(valid)):
        if not valid[i]:
            if start is not None:
                bounds.append((start, i))
            start = None
        elif start is None:
            start = i
        elif cut[i]:
            bounds.append((start, i))
            start = i
    if start is not None:
        bounds.append((start, len(valid)))
    segments = [(root_pos[a:b], root_quat[a:b], joint_pos[a:b]) for a, b in bounds]
    dropped = len(valid) - sum(len(s[0]) for s in segments)
    return segments, list(data["joints_list"]), float(data["fps"]), dropped


def segment_windows(segment, num_frames: int, dt: float) -> torch.Tensor:
    root_pos, root_quat, joint_pos = (torch.from_numpy(x) for x in segment)
    n = len(root_pos) - num_frames
    if n <= 0:
        return torch.zeros(0)
    idx = torch.arange(n).unsqueeze(1) + torch.arange(num_frames + 1)
    return fmp.window_features(root_pos[idx], root_quat[idx], joint_pos[idx], dt)


def main():
    torch.manual_seed(args.seed)
    device = torch.device(args.device)
    H = args.num_frames

    train, val, weights = [], [], []
    joint_names, fps = None, None
    for item in args.datasets:
        name, weight = item.split(":") if ":" in item else (item, "1.0")
        segments, names, dataset_fps, dropped = load_segments(os.path.join(args.data_dir, f"{name}.npy"))
        if joint_names is None:
            joint_names, fps = names, dataset_fps
        assert names == joint_names and dataset_fps == fps, f"{name}: different joints or fps from the other datasets"
        train_d, val_d = [], []
        for segment in segments:
            split = int(len(segment[0]) * (1.0 - args.val_fraction))
            train_d.append(segment_windows(tuple(x[:split] for x in segment), H, 1.0 / fps))
            val_d.append(segment_windows(tuple(x[split:] for x in segment), H, 1.0 / fps))
        train_d = torch.cat([w for w in train_d if w.numel() > 0])
        val_d = torch.cat([w for w in val_d if w.numel() > 0])
        print(f"[INFO] {name}: {len(segments)} segments, {dropped} frames dropped, "
              f"{len(train_d)} train / {len(val_d)} val windows, weight {weight}")
        train.append(train_d)
        val.append(val_d)
        weights.append(float(weight))

    signs = {"hip": args.hip_sign, "thigh": 1.0, "calf": 1.0}
    if not args.no_mirror:
        train = [torch.cat([w, fmp.mirror_features(w, joint_names, signs)]) for w in train]
        val = [torch.cat([w, fmp.mirror_features(w, joint_names, signs)]) for w in val]

    # Each window is sampled with probability weight_d / num_windows_d
    sample_prob = torch.cat([torch.full((len(w),), wt / len(w)) for w, wt in zip(train, weights)])
    sample_prob /= sample_prob.sum()
    train = torch.cat(train)
    val = torch.cat(val)

    # Normalization to about [-1, 1] with the 1st / 99th percentiles of each (frame, feature)
    lo = torch.quantile(train.reshape(len(train), -1), 0.01, dim=0).reshape(H, -1)
    hi = torch.quantile(train.reshape(len(train), -1), 0.99, dim=0).reshape(H, -1)
    center, half_range = (hi + lo) / 2, ((hi - lo) / 2).clamp(min=1e-2)

    cond_dim = 3 if args.condition == "velocity" else 0
    train_cond = fmp.velocity_condition(train, len(joint_names))
    val_cond = fmp.velocity_condition(val, len(joint_names))
    print(f"[INFO] Velocity condition range (vx, vy, yaw rate): min {train_cond.min(0).values.numpy().round(2)}, "
          f"max {train_cond.max(0).values.numpy().round(2)}")

    meta = {
        "num_frames": H,
        "joint_names": joint_names,
        "cond_dim": cond_dim,
        "condition": args.condition,
        "dt": 1.0 / fps,
        "network": {"width": args.width, "depth": args.depth, "heads": args.heads},
        "datasets": args.datasets,
        "mirror": not args.no_mirror,
    }
    prior = fmp.FlowMatchingMotionPrior(meta)
    prior.feature_center.copy_(center)
    prior.feature_half_range.copy_(half_range)
    if cond_dim > 0:
        prior.cond_mean.copy_(train_cond.mean(0))
        prior.cond_std.copy_(train_cond.std(0).clamp(min=1e-3))
        prior.cond_min.copy_(train_cond.min(0).values)
        prior.cond_max.copy_(train_cond.max(0).values)
    prior.to(device)
    print(f"[INFO] Prior: {sum(p.numel() for p in prior.field.parameters()) / 1e6:.2f}M parameters, "
          f"{prior.num_features} features x {H} frames")

    x_train = prior.normalize(train.to(device))
    c_train = prior.normalize_condition(train_cond.to(device))
    x_val = prior.normalize(val.to(device))
    c_val = prior.normalize_condition(val_cond.to(device))
    sample_prob = sample_prob.to(device)

    optimizer = torch.optim.AdamW(prior.field.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    scheduler = torch.optim.lr_scheduler.LambdaLR(
        optimizer, lambda it: min(1.0, it / 1000) * 0.5 * (1 + math.cos(math.pi * it / args.iterations))
    )

    def flow_loss(x1, cond, noise=None, tau=None):
        noise = torch.randn_like(x1) if noise is None else noise
        tau = torch.rand(len(x1), device=device) if tau is None else tau
        x_tau = (1 - tau)[:, None, None] * noise + tau[:, None, None] * x1
        return (prior.field(x_tau, tau, cond) - (x1 - noise)).abs().mean()

    # Fixed noise and times for the validation loss (8 draws per window), so that checkpoints are comparable
    generator = torch.Generator(device=device).manual_seed(123)
    x_val_rep = x_val.repeat(8, 1, 1)
    c_val_rep = c_val.repeat(8, 1) if c_val is not None else None
    val_noise = torch.randn(x_val_rep.shape, device=device, generator=generator)
    val_tau = torch.rand(len(x_val_rep), device=device, generator=generator)

    # The datasets are small and the prior overfits: keep the weights with the lowest validation loss
    best_val, best_it, best_state = float("inf"), 0, None
    start = time.time()
    for it in range(1, args.iterations + 1):
        idx = torch.multinomial(sample_prob, args.batch_size, replacement=True)
        loss = flow_loss(x_train[idx], c_train[idx] if c_train is not None else None)
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(prior.field.parameters(), 1.0)
        optimizer.step()
        scheduler.step()
        if it % 1000 == 0 or it == args.iterations:
            with torch.no_grad():
                prior.field.eval()
                val_loss = flow_loss(x_val_rep, c_val_rep, val_noise, val_tau).item()
                prior.field.train()
            if val_loss < best_val:
                best_val, best_it = val_loss, it
                best_state = {k: v.detach().clone() for k, v in prior.field.state_dict().items()}
            print(f"[{it:6d}] train {loss.item():.4f}  val {val_loss:.4f}  ({time.time() - start:.0f}s)")

    prior.field.load_state_dict(best_state)
    print(f"[INFO] Best validation loss {best_val:.4f} at iteration {best_it}")
    prior.field.eval()
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    prior.cpu().save(args.output)
    print(f"[INFO] Saved the prior to {args.output}")

    # Sanity check: the projection error must be small on unseen data and grow with the distance from it
    prior.to(device)
    torch.manual_seed(1)
    slices = fmp.feature_slices(prior.num_joints)
    tests = {"validation windows": val.clone()}
    noisy = val.clone()
    noisy[..., slices["joints"]] += 0.1 * torch.randn_like(noisy[..., slices["joints"]])
    tests["validation + 0.1 rad joint noise"] = noisy
    shuffled = val.clone()
    shuffled[..., slices["joints"]] = val[torch.randperm(len(val))][..., slices["joints"]]
    tests["joints from other windows"] = shuffled
    print("[INFO] Projection error (tau_s = 0.5, 4 steps), mean over windows, per group "
          f"{list(fmp.FEATURE_GROUPS)}:")
    for name, features in tests.items():
        x1 = prior.normalize(features.to(device))
        noise = torch.randn_like(x1)
        projected = prior.project(x1, noise, c_val, 0.5, 4)
        errors = prior.group_errors(projected - x1)
        print(f"  {name:36s} total {errors.sum(-1).mean().item():.4f}  groups {errors.mean(0).cpu().numpy().round(4)}")


if __name__ == "__main__":
    main()
