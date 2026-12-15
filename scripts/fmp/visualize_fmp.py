"""Visualize the Flow-Matching Motion Prior on the robot, kinematically (no policy, no physics step).

Modes:
- generate: the prior generates the motion by itself (autoregressively, in chunks of --chunk frames), conditioned on velocity
  commands that change every --command_duration seconds. Shows what the prior has learned.
- project: env 0 replays a dataset clip, perturbed with --joint_noise / --joint_offset; env 1 shows the last frame of
  its projection, the reference of the style reward. It runs the same code of the env (FMPStyleReward with the
  fmp_* parameters of the env cfg: frame buffer, episode-fixed noise, condition, kernel), so the projection and the
  printed errors are exactly the ones of the reward. The clean clip is projected too, as reference.

python scripts/fmp/visualize_fmp.py --mode generate --commands 0.4,0,0 0,0,0.8 -0.3,0,0 --visualizer newton
python scripts/fmp/visualize_fmp.py --mode project --dataset flat --joint_noise 0.1 --visualizer newton
"""

"""Parse command-line arguments first."""

import argparse
import sys
from pathlib import Path

from isaaclab.app import add_launcher_args, launch_simulation

REPO = Path(__file__).resolve().parents[2]

parser = argparse.ArgumentParser(description="Visualize the Flow-Matching Motion Prior.")
parser.add_argument("--task", type=str, default="Locomotion-Aliengo-Flat", help="Name of the task (robot and scene).")
parser.add_argument("--mode", type=str, default="generate", choices=["generate", "project"])
parser.add_argument("--prior", type=str, default=None, help="Prior file, default fmp_prior_path of the env cfg.")
parser.add_argument("--data_dir", type=str, default=str(REPO / "scripts/amp_rl/amp_dataset"))
parser.add_argument("--dataset", type=str, default="flat", help="Clip to replay (project) or to start from (generate).")
# generate
parser.add_argument("--commands", type=str, nargs="+", default=["0.4,0,0", "0,0,0.8", "-0.3,0,0", "0,0.2,0", "0,0,0"],
                    help="vx,vy,yaw_rate commands, used in a loop (generate).")
parser.add_argument("--command_duration", type=float, default=4.0, help="Seconds of each command (generate).")
parser.add_argument("--sampling_steps", type=int, default=20, help="Euler steps of the generation (generate).")
parser.add_argument("--chunk", type=int, default=7, help="Frames generated at once, < window length (generate).")
parser.add_argument("--tau0", type=float, default=0.5,
                    help="Start time of the generation from the extrapolated guess, 0 = pure noise (generate).")
parser.add_argument("--blend", type=int, default=3,
                    help="Joint frames blended with the extrapolation at the start of a chunk (generate).")
# project
parser.add_argument("--joint_noise", type=float, default=0.0,
                    help="Std [rad] of the white noise on the joints of the clip, at every frame (project). The clip "
                         "vibrates: it shows that the projection filters the noise.")
parser.add_argument("--joint_offset", type=float, default=0.0,
                    help="Constant offset [rad] on all the joints of the clip, a different posture (project).")
parser.add_argument("--command", type=str, default=None,
                    help="vx,vy,yaw_rate condition of the prior, as the velocity command of the env (project). Default: "
                         "the velocity of the clip, i.e. a robot that tracks its command exactly.")
parser.add_argument("--tau_s", type=float, default=None, help="Default fmp_tau_s of the env cfg (project).")
parser.add_argument("--num_steps", type=int, default=None, help="Default fmp_num_steps of the env cfg (project).")
parser.add_argument("--kappa", type=float, default=None, help="Default fmp_kappa of the env cfg (project).")
parser.add_argument("--side_offset", type=float, default=1.0,
                    help="The projection is shown at this offset [m] along the world y axis from the clip (project). "
                         "The offset is fixed in the world: rotating it with the robot would add a motion that is not "
                         "in the projection, and the feet would slide when the robot turns.")
parser.add_argument("--error_norm", type=float, default=None,
                    help="e_bar of the reward (project): FMP/error_norm of the training log, to print the same reward "
                         "of the training. Without it only the errors are printed (e_bar is estimated by the policy).")
add_launcher_args(parser)
args_cli, hydra_args = parser.parse_known_args()
sys.argv = [sys.argv[0]] + hydra_args


"""Rest everything follows."""

import gymnasium as gym
import numpy as np
import time
import torch

from isaaclab.envs import ManagerBasedRLEnvCfg

import isaaclab_tasks  # noqa: F401
from isaaclab_tasks.utils import resolve_task_config

import basic_locomotion_isaaclab.tasks  # noqa: F401
from basic_locomotion_isaaclab.tasks import fmp_prior as fmp


def load_clip(device):
    data = np.load(Path(args_cli.data_dir) / f"{args_cli.dataset}.npy", allow_pickle=True).item()
    root_pos = np.asarray(data["root_position"], dtype=np.float32)
    root_quat = np.asarray(data["root_quaternion"], dtype=np.float32)
    joint_pos = np.asarray(data["joint_positions"], dtype=np.float32)
    # drop the corrupted frames (far from unit quaternion), see train_fmp_prior.py
    valid = np.abs(np.linalg.norm(root_quat, axis=1) - 1.0) < 0.05
    end = int(np.argmin(valid)) if not valid.all() else len(valid)
    to_torch = lambda x: torch.from_numpy(x[:end]).to(device)
    return to_torch(root_pos), to_torch(root_quat), to_torch(joint_pos), list(data["joints_list"])


def color_robots(robot, colors: list[tuple[float, float, float]], device) -> bool:
    """Color all the bodies of the robot of each env (Newton physics only)."""
    try:
        from isaaclab_newton.physics import NewtonManager

        writer = NewtonManager.create_visual_shape_color_writer(robot, tuple(robot.body_names))
        rgb = torch.tensor(colors, device=writer.device).unsqueeze(1).repeat(1, writer.body_count, 1)
        writer(rgb.contiguous(), torch.arange(len(colors), dtype=torch.int32, device=writer.device))
        return True
    except Exception as error:  # PhysX or no Newton model
        print(f"[WARN] Cannot color the robots ({error}), only Newton physics is supported", flush=True)
        return False


CLIP_COLOR = (0.85, 0.15, 0.15)  # red
PROJECTION_COLOR = (0.15, 0.75, 0.25)  # green


def main(env_cfg: ManagerBasedRLEnvCfg):
    num_envs = 2 if args_cli.mode == "project" else 1
    env_cfg.scene.num_envs = num_envs
    # params of the fmp_style reward term of the env cfg (if any); the env must not load the prior by itself
    fmp_params = env_cfg.rewards.fmp_style.params if env_cfg.rewards.fmp_style is not None else {}
    env_cfg.rewards.fmp_style = None

    env = gym.make(args_cli.task, cfg=env_cfg)
    robot = env.unwrapped.scene["robot"]
    sim = env.unwrapped.sim
    device = env.unwrapped.device
    env_origins = env.unwrapped.scene.env_origins

    prior_path = args_cli.prior or fmp_params.get("prior_path")
    assert prior_path is not None, "No fmp_style reward term in the env cfg: pass --prior"
    prior = fmp.FlowMatchingMotionPrior.load(prior_path, device)
    H, dt = prior.num_frames, prior.dt
    joint_ids = robot.find_joints(prior.joint_names, preserve_order=True)[0]
    clip_pos, clip_quat, clip_joints, clip_joint_names = load_clip(device)
    assert clip_joint_names == prior.joint_names, "The dataset and the prior have different joints"
    # the clip starts on the ground of the env
    clip_pos = clip_pos - torch.tensor([clip_pos[0, 0], clip_pos[0, 1], 0.0], device=device)

    zero_root_vel = torch.zeros(num_envs, 6, device=device)
    zero_joint_vel = torch.zeros(num_envs, len(joint_ids), device=device)

    def write(root_pos, root_quat, joint_pos):
        root_pose = torch.cat([root_pos + env_origins, root_quat], dim=-1)
        robot.write_root_pose_to_sim_index(root_pose=root_pose)
        robot.write_root_velocity_to_sim_index(root_velocity=zero_root_vel)
        robot.write_joint_position_to_sim_index(position=joint_pos, joint_ids=joint_ids)
        robot.write_joint_velocity_to_sim_index(velocity=zero_joint_vel, joint_ids=joint_ids)
        sim.forward()
        sim.render()

    if args_cli.mode == "generate":
        commands = [torch.tensor([[float(v) for v in c.split(",")]], device=device) for c in args_cli.commands]
        frames_per_command = int(round(args_cli.command_duration / dt))
        print(f"[INFO] Generating with commands (vx, vy, yaw rate) {args_cli.commands}, "
              f"{args_cli.command_duration} s each. The prior saw (min, max): "
              f"{prior.cond_min.cpu().numpy().round(2)}, {prior.cond_max.cpu().numpy().round(2)}", flush=True)
        # start from the first H frames of the clip
        pos, quat, joints = clip_pos[None, :H].clone(), clip_quat[None, :H].clone(), clip_joints[None, :H].clone()
        start_height = clip_pos[H - 1, 2].item()
        queue = []  # generated frames still to show
    else:
        tau_s = args_cli.tau_s if args_cli.tau_s is not None else fmp_params.get("tau_s", 0.5)
        num_steps = args_cli.num_steps if args_cli.num_steps is not None else fmp_params.get("num_steps", 4)
        kappa = args_cli.kappa if args_cli.kappa is not None else fmp_params.get("kappa", 6.0)
        # The reward of the env: style env 0 = perturbed clip (shown), style env 1 = clean clip (reference)
        style = fmp.FMPStyleReward(
            prior_path, 2, device, tau_s=tau_s, num_steps=num_steps, kappa=kappa,
            group_weights=fmp_params.get("group_weights"), error_norm_warmup_steps=0,
        )
        style.error_norm = args_cli.error_norm if args_cli.error_norm is not None else 1.0
        perturbed_joints = clip_joints + args_cli.joint_offset + args_cli.joint_noise * torch.randn_like(clip_joints)
        fixed_command = None
        if args_cli.command is not None:
            fixed_command = torch.tensor([[float(v) for v in args_cli.command.split(",")]], device=device).repeat(2, 1)
        print(f"[INFO] Style reward with tau_s {tau_s}, {num_steps} steps, kappa {kappa}, condition "
              f"{args_cli.command or 'velocity of the clip'}. Env 0: clip with joint noise {args_cli.joint_noise} rad "
              f"and offset {args_cli.joint_offset} rad; {args_cli.side_offset} m along world y: its projection (last frame of "
              f"the window)", flush=True)
        print(f"[INFO] Errors per group {list(fmp.FEATURE_GROUPS)}", flush=True)
        error_sums, error_count = torch.zeros(2, len(fmp.FEATURE_GROUPS), device=device), 0
        if color_robots(robot, [CLIP_COLOR, PROJECTION_COLOR], device):
            print("[INFO] Red: clip, green: projection", flush=True)

    frame = 0
    while sim.is_running():
        start_time = time.time()
        with torch.inference_mode():
            if args_cli.mode == "generate":
                cond = commands[(frame // frames_per_command) % len(commands)]
                if len(queue) == 0:
                    chunk_pos, chunk_quat, chunk_joints = fmp.generate_frames(
                        prior, pos, quat, joints, cond, num_new=args_cli.chunk, num_steps=args_cli.sampling_steps,
                        tau0=args_cli.tau0, blend=args_cli.blend,
                    )
                    pos = torch.cat([pos, chunk_pos], dim=1)[:, -H:]
                    quat = torch.cat([quat, chunk_quat], dim=1)[:, -H:]
                    joints = torch.cat([joints, chunk_joints], dim=1)[:, -H:]
                    queue = [(chunk_pos[:, k], chunk_quat[:, k], chunk_joints[:, k]) for k in range(args_cli.chunk)]
                new_pos, new_quat, new_joints = queue.pop(0)
                # the prior has no absolute height: the integrated z drifts, show it at the start height
                display_pos = new_pos.clone()
                display_pos[:, 2] = start_height
                write(display_pos, new_quat, new_joints)
                if frame % frames_per_command == 0:
                    print(f"[INFO] Command {cond[0].cpu().numpy().round(2)}", flush=True)
            else:
                t = frame % len(clip_pos)
                if t == 0:
                    style.reset(torch.arange(2, device=device))  # new episode: buffer refilled, new noise
                style.push(
                    clip_pos[t].repeat(2, 1), clip_quat[t].repeat(2, 1), torch.stack([perturbed_joints[t], clip_joints[t]])
                )
                if fixed_command is not None:
                    cond = fixed_command
                else:
                    window = fmp.window_features(style.root_pos, style.root_quat, style.joint_pos, dt)
                    cond = fmp.velocity_condition(window, prior.num_joints)
                reward = style.compute(cond)
                proj_pos, proj_quat, proj_joints = fmp.projected_last_frame(
                    prior, style.last_projected[:1], clip_pos[t][None], clip_quat[t][None]
                )
                # side by side, with an offset fixed in the world, both in the frame of env 0
                side = torch.tensor([0.0, args_cli.side_offset, 0.0], device=device)
                write(
                    torch.cat([clip_pos[t][None], proj_pos + side + env_origins[0] - env_origins[1]]),
                    torch.cat([clip_quat[t][None], proj_quat]),
                    torch.cat([perturbed_joints[t][None], proj_joints]),
                )
                if t >= H:  # skip the first frames of the episode, the buffer is still filled with the first frame
                    error_sums += style.last_group_errors
                    error_count += 1
                if frame % 25 == 0 and error_count > 0:
                    mean = error_sums / error_count
                    line = (f"[frame {t:5d}] mean error: perturbed {mean[0].sum():.4f} {mean[0].cpu().numpy().round(3)}"
                            f" | clean {mean[1].sum():.4f} | ratio {mean[0].sum() / mean[1].sum():.1f}x")
                    if args_cli.error_norm is not None:
                        line += f" | reward now: perturbed {reward[0]:.3f}, clean {reward[1]:.3f}"
                    print(line, flush=True)
        frame += 1

        sleep_time = dt - (time.time() - start_time)
        if sleep_time > 0:
            time.sleep(sleep_time)

    env.close()


if __name__ == "__main__":
    env_cfg, _ = resolve_task_config(args_cli.task, "rsl_rl_cfg_entry_point")
    with launch_simulation(env_cfg, args_cli):
        main(env_cfg)
