"""Build the reference initial states of a motion dataset (reference state initialization).

With rewards_cfg.reference_init_prob > 0 the env starts that fraction of the episodes from a random frame of this file
instead of the default standing pose, so that the policy sees the gait of the dataset from the start (with the FMP style
reward the gait otherwise has to be discovered by exploration). Per frame it stores:
- joint positions and velocities (finite differences);
- base orientation without the yaw (the env samples a random yaw), as a quaternion (x, y, z, w);
- base linear and angular velocity in the base frame (finite differences);
- base height above the lowest foot: the datasets have no terrain, so the height is taken from the forward kinematics
  of the MuJoCo model (lowest foot sphere touching the ground);
- velocity command (vx, vy, yaw rate): mean velocity in the heading frame around the frame.
Frames are mirrored left-right (as for the prior), unless --no_mirror.

    python scripts/fmp/make_reference_init.py --data_dir scripts/amp_rl/amp_dataset/crawl \
        --datasets perlin1 perlin2 perlin3 perlin4 perlin5 --robot_xml robot_model/go2/go2.xml \
        --output scripts/fmp/priors/go2_crawl_reference_init.npz
"""

import argparse
import importlib.util
import os
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("dataset_feet", Path(__file__).resolve().parent / "dataset_feet.py")
dataset_feet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dataset_feet)

parser = argparse.ArgumentParser()
parser.add_argument("--data_dir", type=str, required=True)
parser.add_argument("--datasets", type=str, nargs="+", required=True)
parser.add_argument("--robot_xml", type=str, required=True)
parser.add_argument("--foot_radius", type=float, default=0.022, help="Radius of the foot sphere of the sim model.")
parser.add_argument("--command_window", type=float, default=0.5, help="Window [s] of the mean velocity command.")
parser.add_argument("--no_mirror", action="store_true")
parser.add_argument("--output", type=str, required=True)
args = parser.parse_args()


def segments(root_quat: np.ndarray) -> list[tuple[int, int]]:
    """Continuous ranges of valid frames: unit quaternion and no jump between frames (as in train_fmp_prior.py)."""
    valid = np.abs(np.linalg.norm(root_quat, axis=1) - 1.0) < 0.05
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
    return bounds


def frames_of_segment(root_pos, root_quat, joint_pos, feet_pos_b, dt, half_window):
    rot = Rotation.from_quat(root_quat / np.linalg.norm(root_quat, axis=1, keepdims=True))  # (x, y, z, w)
    rot_mat = rot.as_matrix()
    lin_vel_w = np.gradient(root_pos, dt, axis=0)
    lin_vel_b = np.einsum("tji,tj->ti", rot_mat, lin_vel_w)
    # angular velocity in the base frame from the relative rotation of neighbouring frames (central differences)
    rotvec = np.zeros_like(root_pos)
    rotvec[1:-1] = (rot[:-2].inv() * rot[2:]).as_rotvec() / 2.0
    rotvec[0] = (rot[0].inv() * rot[1]).as_rotvec()
    rotvec[-1] = (rot[-2].inv() * rot[-1]).as_rotvec()
    ang_vel_b = rotvec / dt
    joint_vel = np.gradient(joint_pos, dt, axis=0)

    # orientation without the yaw: q = q_yaw * q_rp
    euler = rot.as_euler("ZYX")  # yaw, pitch, roll (intrinsic)
    yaw = euler[:, 0]
    quat_rp = Rotation.from_euler("ZYX", np.stack([np.zeros_like(yaw), euler[:, 1], euler[:, 2]], 1)).as_quat()

    # base height above the lowest foot
    feet_z = np.einsum("tij,tfj->tfi", Rotation.from_quat(quat_rp).as_matrix(), feet_pos_b)[..., 2]
    height = -feet_z.min(axis=1) + args.foot_radius

    # command: mean velocity in the heading frame around the frame
    cos, sin = np.cos(yaw), np.sin(yaw)
    v_heading = np.stack([cos * lin_vel_w[:, 0] + sin * lin_vel_w[:, 1], -sin * lin_vel_w[:, 0] + cos * lin_vel_w[:, 1]], 1)
    yaw_rate = np.gradient(np.unwrap(yaw), dt)
    cmd = np.concatenate([v_heading, yaw_rate[:, None]], 1)
    kernel = np.ones(2 * half_window + 1) / (2 * half_window + 1)
    cmd = np.stack([np.convolve(np.pad(c, half_window, mode="edge"), kernel, mode="valid") for c in cmd.T], 1)

    return dict(joint_pos=joint_pos, joint_vel=joint_vel, quat_rp=quat_rp, lin_vel_b=lin_vel_b, ang_vel_b=ang_vel_b,
                height=height, command=cmd)


def mirror(frames: dict, joint_names: list[str]) -> dict:
    """Left-right mirror: swap the legs, negate the hip joints, roll, vy, wx, wz."""
    index = {n: i for i, n in enumerate(joint_names)}
    swap = {"FL": "FR", "FR": "FL", "RL": "RR", "RR": "RL"}
    perm = [index[swap[n[:2]] + n[2:]] for n in joint_names]
    sign = np.array([-1.0 if "hip" in n else 1.0 for n in joint_names])
    out = dict(frames)
    out["joint_pos"] = frames["joint_pos"][:, perm] * sign
    out["joint_vel"] = frames["joint_vel"][:, perm] * sign
    q = frames["quat_rp"].copy()  # mirror about the x-z plane: (x, y, z, w) -> (-x, y, -z, w)
    q[:, 0] *= -1.0
    q[:, 2] *= -1.0
    out["quat_rp"] = q
    out["lin_vel_b"] = frames["lin_vel_b"] * np.array([1.0, -1.0, 1.0])
    out["ang_vel_b"] = frames["ang_vel_b"] * np.array([-1.0, 1.0, -1.0])
    out["command"] = frames["command"] * np.array([1.0, -1.0, -1.0])
    return out


robot_xml = args.robot_xml if os.path.isabs(args.robot_xml) else str(REPO / args.robot_xml)
data_dir = args.data_dir if os.path.isabs(args.data_dir) else str(REPO / args.data_dir)
all_frames, joint_names = [], None
for name in args.datasets:
    data = np.load(os.path.join(data_dir, name + ".npy"), allow_pickle=True).item()
    names = list(data["joints_list"])
    if joint_names is None:
        joint_names = names
    assert names == joint_names, f"{name}: different joint order"
    dt = 1.0 / float(data["fps"])
    root_pos = np.asarray(data["root_position"], dtype=np.float64)
    root_quat = np.asarray(data["root_quaternion"], dtype=np.float64)
    joint_pos = np.asarray(data["joint_positions"], dtype=np.float64)
    feet_pos_b = dataset_feet.feet_positions_base(robot_xml, names, joint_pos.astype(np.float32)).astype(np.float64)
    for a, b in segments(root_quat):
        if b - a < 10:
            continue
        f = frames_of_segment(root_pos[a:b], root_quat[a:b], joint_pos[a:b], feet_pos_b[a:b], dt,
                              int(round(args.command_window / 2 / dt)))
        # drop the first and last 2 frames: one-sided finite differences
        all_frames.append({k: v[2:-2] for k, v in f.items()})
    print(f"[INFO] {name}: {len(root_pos)} frames")

frames = {k: np.concatenate([f[k] for f in all_frames]) for k in all_frames[0]}
if not args.no_mirror:
    m = mirror(frames, joint_names)
    frames = {k: np.concatenate([frames[k], m[k]]) for k in frames}
print(f"[INFO] {len(frames['height'])} frames, height pct 5/50/95 {np.percentile(frames['height'], [5, 50, 95]).round(3)}, "
      f"command |v| pct 50/90 {np.percentile(np.linalg.norm(frames['command'][:, :2], axis=1), [50, 90]).round(3)}")
out = args.output if os.path.isabs(args.output) else str(REPO / args.output)
np.savez(out, joint_names=np.array(joint_names), dt=dt, **{k: v.astype(np.float32) for k, v in frames.items()})
print(f"[INFO] saved {out}")
