# Description: Wrapper of the locomotion policy
#
# The policy is trained with the manager-based env (tasks/locomotion_manager): the settings are read from the
# env.yaml of the training run (config.training_env).

# Authors:
# Giulio Turrisi

import copy
import numpy as np
np.set_printoptions(precision=3, suppress=True)

import mujoco
import onnxruntime as ort
from scipy.spatial.transform import Rotation

import config

import os


def load_supervised_network(checkpoint_path):
    """Load a supervised network (concurrent state estimator, RMA) as a function obs -> prediction.

    Uses the ONNX export saved next to the checkpoint (same name, .onnx) with onnxruntime.
    """
    onnx_path = os.path.splitext(checkpoint_path)[0] + ".onnx"
    options = ort.SessionOptions()
    # Small network called once per step: one thread, no worker threads spinning between the calls
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = ort.InferenceSession(onnx_path, sess_options=options, providers=["CPUExecutionProvider"])
    input_name = session.get_inputs()[0].name
    print(f"Network loaded from {onnx_path}")
    return lambda obs: session.run(None, {input_name: np.asarray(obs, dtype=np.float32).reshape(1, -1)})[0].squeeze()


class LocomotionPolicyWrapper:
    def __init__(self, mjModel):

        self.policy = ort.InferenceSession(config.policy_folder_path + "/exported/policy.onnx")
        self.Kp_walking = config.Kp_walking
        self.Kd_walking = config.Kd_walking
        self.Kp_stand_up_and_down = config.Kp_stand_up_and_down
        self.Kd_stand_up_and_down = config.Kd_stand_up_and_down

        self.RL_FREQ = 1./(config.training_env["sim"]["dt"]*config.training_env["decimation"])  # Hz, frequency of the RL controller

        # Observation terms of the policy (observations.policy of the env cfg)
        policy_obs_cfg = config.training_env["observations"]["policy"]

        # Max change of the velocity command per second (m/s^2 and rad/s^2), so a step from keyboard or joystick becomes a ramp
        self.max_cmd_acc = 1.0
        self.filtered_cmd = np.zeros(3)  # vx, vy in the heading frame and yaw rate

        # Base pose commands (height offset from the desired base height [m], roll [rad], pitch [rad]), see the
        # base_pose command of the env cfg. As in training they are active only while standing, and zero while walking.
        # ref_base_pose can be set from outside (e.g. the console) or passed to compute_control
        base_pose_cfg = config.training_env["commands"].get("base_pose")
        self.use_base_pose_commands = base_pose_cfg is not None
        self.ref_base_pose = np.zeros(3)
        self.filtered_base_pose = np.zeros(3)
        if(self.use_base_pose_commands):
            self.base_pose_range = np.array([
                base_pose_cfg["height_range"],
                base_pose_cfg["roll_range"],
                base_pose_cfg["pitch_range"],
            ])
        else:
            self.base_pose_range = np.zeros(3)
        # Max change of the base pose command per second (m/s, rad/s, rad/s), so a step becomes a ramp
        self.max_base_pose_rate = np.array([0.1, 0.5, 0.5])


        # RL controller initialization -------------------------------------------------------------
        actions_cfg = config.training_env["actions"]["joint_pos"]
        self.action_scale = actions_cfg["scale"]
        self.past_rl_actions = np.zeros(12)
        # The policy joint order is hips, thighs, calves (each FL, FR, RL, RR): see the reordering at the end of
        # compute_control
        policy_joint_names = [f"{leg}_{joint}_joint" for joint in ("hip", "thigh", "calf") for leg in ("FL", "FR", "RL", "RR")]
        assert list(actions_cfg["joint_names"]) == policy_joint_names, "Unexpected joint order of the policy"

        keyframe_id = mujoco.mj_name2id(mjModel, mujoco.mjtObj.mjOBJ_KEY, "home")
        standUp_qpos = mjModel.key_qpos[keyframe_id]
        self.default_joint_pos_leg = standUp_qpos[7:19]

        # Observation space initialization -------------------------------------------------------
        self.use_clock_signal = policy_obs_cfg.get("clock") is not None

        # Step frequency ramps linearly with the commanded xy linear velocity norm, from
        # step_freq (at/below step_freq_vel_norm_low) up to step_freq_max (at/above step_freq_vel_norm_high).
        # See the gait command of the env cfg and compute_control().
        gait_cfg = config.training_env["commands"]["gait"]
        self.desired_step_freq = gait_cfg["step_freq"]
        self.desired_step_freq_max = gait_cfg["step_freq_max"]
        self.step_freq_vel_norm_low = gait_cfg["step_freq_vel_norm_low"]
        self.step_freq_vel_norm_high = gait_cfg["step_freq_vel_norm_high"]
        self.step_freq = self.desired_step_freq
        self.duty_factor = gait_cfg["duty_factor"]
        self.phase_offset = np.array(gait_cfg["phase_offset"]) % 1.0
        self.phase_signal = self.phase_offset.copy()

        self.desired_clip_actions = actions_cfg["raw_action_clip"]

        self.use_filter_actions = actions_cfg["filter_alpha"] is not None
        self.action_filter_alpha = actions_cfg["filter_alpha"]
        self.filtered_rl_actions = np.zeros(12)

        # Single observation (one step), in the order of the terms of the policy: name and size of each term
        self.observation_terms = [
            ("base_lin_vel", 3),
            ("base_ang_vel", 3),
            ("projected_gravity", 3),
            ("velocity_commands", 3),
        ]
        if(self.use_base_pose_commands):
            self.observation_terms.append(("base_pose_commands", 3))
        self.observation_terms += [("joint_pos", 12), ("joint_vel", 12), ("actions", 12)]
        if(self.use_clock_signal):
            self.observation_terms.append(("clock", 8))  # sin and cos of the phase of each leg
        # Check that the policy has these terms, in this order, then optionally height_map and rma
        policy_terms = [name for name, term in policy_obs_cfg.items() if isinstance(term, dict) and "func" in term]
        supported_terms = [name for name, _ in self.observation_terms] + ["height_map", "rma"]
        assert policy_terms == [name for name in supported_terms if name in policy_terms] and all(
            name in policy_terms for name, _ in self.observation_terms
        ), f"Policy terms {policy_terms} not supported by the deploy"

        # Each term has its own history (same length for all the terms)
        self.history_length = int(policy_obs_cfg["joint_pos"].get("history_length", 0))
        self.use_observation_history = self.history_length > 0
        assert all(int(policy_obs_cfg[name].get("history_length", 0)) == self.history_length for name, _ in self.observation_terms)
        self._observation_history = None  # filled with the first observation, as in training

        # Base state: IMU (angular velocity and projected gravity from the imu and pva sensors) or ground truth
        self.use_imu = config.use_imu

        # vision policies are the ones trained with the perceptive height scanner
        self.use_vision = config.use_vision
        if(self.use_vision):
            self.height_map_offset = policy_obs_cfg["height_map"]["params"].get("offset", 0.5)

        # RMA
        self.use_rma = policy_obs_cfg.get("rma") is not None
        if(self.use_rma):
            self._rma_network = load_supervised_network(config.rma_network)
            self.rma_history_length = int(policy_obs_cfg["rma"]["params"].get("history_length", 5))
            self._observation_history_rma = None

        # Learned State Estimator
        base_lin_vel_cfg = policy_obs_cfg["base_lin_vel"]
        self.use_concurrent_se = str(base_lin_vel_cfg["func"]).endswith(":concurrent_state_estimation")
        if(self.use_concurrent_se):
            self._concurrent_state_est_network = load_supervised_network(config.concurrent_state_est_network)
            self.concurrent_state_est_history_length = int(base_lin_vel_cfg["params"].get("history_length", 5))
            self._observation_history_concurrent_state_est = None


        # Desired joint vector
        self.desired_joint_pos = np.zeros(12)


    def _get_projected_gravity(self, quat_wxyz):
        # Get the projected gravity in the base frame: the unit gravity vector rotated by the inverse of quat_wxyz
        # (same formula as quat_rotate_inverse of Isaac Lab)
        v = np.array([0.0, 0.0, -1.0])
        q_w = float(quat_wxyz[0])
        q_vec = np.asarray(quat_wxyz[1:], dtype=np.float64)
        a = v * (2.0 * q_w**2 - 1.0)
        b = np.cross(q_vec, v) * q_w * 2.0
        c = q_vec * np.dot(q_vec, v) * 2.0
        return a - b + c


    def compute_control(self,
            base_pos,
            base_ori_euler_xyz,
            base_quat_wxyz,
            base_lin_vel,
            base_ang_vel,
            heading_orientation_SO3,
            joints_pos_leg,
            joints_vel_leg,
            ref_base_lin_vel,
            ref_base_ang_vel,
            imu_linear_acceleration=None,
            imu_angular_velocity=None,
            imu_orientation=None,
            heightmap_data=None,
            ref_base_pose=None):

        # Update Observation ----------------------
        if(self.use_imu):
            if(config.robot == "pegasus"):
                # The Pegasus IMU is mounted rotated by -90 deg around z w.r.t. the base (see the "imu" site in
                # pegasus.xml), while the policy is trained with the IMU aligned to the base: bring the readings
                # into the base frame.
                base_to_imu_rotation = Rotation.from_euler("z", -90.0, degrees=True)
                imu_angular_velocity = base_to_imu_rotation.apply(imu_angular_velocity)
                base_rotation = Rotation.from_quat(np.roll(imu_orientation, -1)) * base_to_imu_rotation.inv()
                imu_orientation = np.roll(base_rotation.as_quat(), 1)

            base_projected_gravity = self._get_projected_gravity(imu_orientation)
            base_ang_vel = imu_angular_velocity
        else:
            base_projected_gravity = self._get_projected_gravity(base_quat_wxyz)
            base_ang_vel = base_ang_vel


        # Get the reference base velocity in the world frame
        ref_base_lin_vel_h = heading_orientation_SO3.T@ref_base_lin_vel

        # Rate limit the command
        target_cmd = np.array([ref_base_lin_vel_h[0], ref_base_lin_vel_h[1], ref_base_ang_vel[2]])
        max_delta = self.max_cmd_acc / self.RL_FREQ
        self.filtered_cmd += np.clip(target_cmd - self.filtered_cmd, -max_delta, max_delta)
        ref_base_lin_vel_h[0:2] = self.filtered_cmd[0:2]
        ref_base_ang_vel = np.array([ref_base_ang_vel[0], ref_base_ang_vel[1], self.filtered_cmd[2]])

        # Base pose command (height offset, roll, pitch): clipped to the training range, active only while standing
        # (as in training, standing means a zero velocity command), and rate limited
        if(ref_base_pose is not None):
            self.ref_base_pose = np.asarray(ref_base_pose, dtype=np.float64).copy()
        target_base_pose = np.clip(self.ref_base_pose, -self.base_pose_range, self.base_pose_range)
        if(np.linalg.norm(self.filtered_cmd) > 0.01):
            # In training the pose command drops to zero as soon as the robot walks, never seen non-zero while walking
            self.filtered_base_pose[:] = 0.0
        else:
            max_pose_delta = self.max_base_pose_rate / self.RL_FREQ
            self.filtered_base_pose += np.clip(target_base_pose - self.filtered_base_pose, -max_pose_delta, max_pose_delta)
        base_pose_cmd = self.filtered_base_pose.copy() if self.use_base_pose_commands else np.zeros(0)


        # Fill the observation vector
        joints_pos_delta = joints_pos_leg - self.default_joint_pos_leg
        joints_pos_delta_FL = joints_pos_delta[0:3]
        joints_pos_delta_FR = joints_pos_delta[3:6]
        joints_pos_delta_RL = joints_pos_delta[6:9]
        joints_pos_delta_RR = joints_pos_delta[9:12]

        joints_vel_FL = joints_vel_leg[0:3]
        joints_vel_FR = joints_vel_leg[3:6]
        joints_vel_RL = joints_vel_leg[6:9]
        joints_vel_RR = joints_vel_leg[9:12]

        # Proprioception without the base linear velocity: also the input of the concurrent state estimator and of RMA
        obs_proprioception = np.concatenate([
            base_ang_vel, # imu angular velocity if use_imu, else the ground truth
            base_projected_gravity,
            ref_base_lin_vel_h[0:2],
            [ref_base_ang_vel[2]],
            base_pose_cmd,
            [joints_pos_delta_FL[0]], [joints_pos_delta_FR[0]], [joints_pos_delta_RL[0]], [joints_pos_delta_RR[0]],
            [joints_pos_delta_FL[1]], [joints_pos_delta_FR[1]], [joints_pos_delta_RL[1]], [joints_pos_delta_RR[1]],
            [joints_pos_delta_FL[2]], [joints_pos_delta_FR[2]], [joints_pos_delta_RL[2]], [joints_pos_delta_RR[2]],

            [joints_vel_FL[0]],
            [joints_vel_FR[0]],
            [joints_vel_RL[0]],
            [joints_vel_RR[0]],

            [joints_vel_FL[1]],
            [joints_vel_FR[1]],
            [joints_vel_RL[1]],
            [joints_vel_RR[1]],

            [joints_vel_FL[2]],
            [joints_vel_FR[2]],
            [joints_vel_RL[2]],
            [joints_vel_RR[2]],

            self.past_rl_actions.copy(),
        ])


        # Learned State Estimator
        if(self.use_concurrent_se):
            # history zero at the start, as in training; the bottom element is the newest observation!!
            if(self._observation_history_concurrent_state_est is None):
                self._observation_history_concurrent_state_est = np.zeros(
                    (self.concurrent_state_est_history_length, obs_proprioception.shape[0]), dtype=np.float32)
            past_concurrent_state_est = self._observation_history_concurrent_state_est[1:,:]
            self._observation_history_concurrent_state_est = np.vstack((past_concurrent_state_est, copy.deepcopy(obs_proprioception)))
            obs_concurrent_state_est = self._observation_history_concurrent_state_est.flatten()

            # QUERY THE NETOWRK
            base_linear = self._concurrent_state_est_network(obs_concurrent_state_est)
        else:
            base_linear = base_lin_vel

        obs = np.concatenate((base_linear, obs_proprioception), axis=0)


        # Phase Signal
        if(self.use_clock_signal):
            # Ramp the step frequency linearly with the commanded xy linear velocity norm:
            # step_freq below step_freq_vel_norm_low, step_freq_max above step_freq_vel_norm_high, linear in between.
            ref_lin_vel_xy_norm = np.linalg.norm(ref_base_lin_vel_h[0:2])
            ramp = (ref_lin_vel_xy_norm - self.step_freq_vel_norm_low) / (
                self.step_freq_vel_norm_high - self.step_freq_vel_norm_low
            )
            ramp = np.clip(ramp, 0.0, 1.0)
            self.step_freq = self.desired_step_freq + ramp * (self.desired_step_freq_max - self.desired_step_freq)

            self.phase_signal += self.step_freq * (1 / (self.RL_FREQ))
            self.phase_signal = self.phase_signal % 1.0
            # While standing the phase is held at the phase offset, as in training
            commands = np.array([ref_base_lin_vel_h[0], ref_base_lin_vel_h[1], ref_base_ang_vel[2]], dtype=np.float32)
            if(np.linalg.norm(commands) <= 0.01):
                self.phase_signal = self.phase_offset.copy()
            clock_data = np.concatenate((np.sin(2.0 * np.pi * self.phase_signal), np.cos(2.0 * np.pi * self.phase_signal)))
            obs = np.concatenate((obs, clock_data), axis=0)


        if(self.use_rma):
            # history zero at the start, as in training; the bottom element is the newest observation!!
            if(self._observation_history_rma is None):
                self._observation_history_rma = np.zeros((self.rma_history_length, obs_proprioception.shape[0]), dtype=np.float32)
            past_rma = self._observation_history_rma[1:,:]
            self._observation_history_rma = np.vstack((past_rma, copy.deepcopy(obs_proprioception)))
            obs_rma = self._observation_history_rma.flatten()
            obs_rma = self._rma_network(obs_rma)


        if(self.use_observation_history):
            # filled with the first observation at the start, as in training; the bottom element is the newest observation!!
            if(self._observation_history is None):
                self._observation_history = np.tile(obs, (self.history_length, 1)).astype(np.float32)
            past = self._observation_history[1:,:]
            self._observation_history = np.vstack((past, copy.deepcopy(obs)))
            # Each term with its own history (oldest first), one term after the other, as the observation manager
            obs_terms = []
            start = 0
            for _, size in self.observation_terms:
                obs_terms.append(self._observation_history[:, start:start+size].flatten())
                start += size
            obs = np.concatenate(obs_terms, axis=0)

        if(self.use_vision):
            # Flatten heightmap with bottom-right at [0], then points going upward
            heightmap_2d = heightmap_data[..., 2][:, :, 0]  # Remove the last dimension

            # Flip vertically (so bottom row becomes first) and horizontally (so rightmost becomes first)
            heightmap_flipped = np.flip(heightmap_2d, axis=(0, 1))

            # Flatten column-wise so bottom-right is [0], then element above it is [1], etc.
            heightmap_data_isaac_convention = heightmap_flipped.flatten(order='F')

            height_data = (base_pos[2] - heightmap_data_isaac_convention - self.height_map_offset)
            height_data = height_data.clip(-1.0, 1.0)
            obs = np.concatenate((obs, height_data), axis=0)

        if(self.use_rma):
            obs = np.concatenate((obs, obs_rma), axis=0)


        # RL Prediction
        obs = obs.reshape(1, -1)
        obs = obs.astype(np.float32)
        rl_action_temp = self.policy.run(None, {'obs': obs})[0][0]
        rl_action_temp = np.clip(rl_action_temp, -self.desired_clip_actions, self.desired_clip_actions)
        self.past_rl_actions = rl_action_temp.copy()


        # Action Filtering
        if(self.use_filter_actions):
            # Exponential moving average, as in training
            alpha = self.action_filter_alpha
            self.filtered_rl_actions = alpha * rl_action_temp + (1-alpha) * self.filtered_rl_actions
            rl_action_temp = self.filtered_rl_actions.copy()


        rl_actions = np.array([
            rl_action_temp[0], rl_action_temp[4], rl_action_temp[8],
            rl_action_temp[1], rl_action_temp[5], rl_action_temp[9],
            rl_action_temp[2], rl_action_temp[6], rl_action_temp[10],
            rl_action_temp[3], rl_action_temp[7], rl_action_temp[11],
        ])


        # Impedence Loop
        self.desired_joint_pos = self.default_joint_pos_leg + rl_actions*self.action_scale


        return self.desired_joint_pos
