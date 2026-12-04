# Description: Wrapper of the locomotion policy

# Authors:
# Giulio Turrisi

import time
import copy
import numpy as np
np.set_printoptions(precision=3, suppress=True)

from tqdm import tqdm
import mujoco
import onnxruntime as ort
from scipy.spatial.transform import Rotation

import config

import sys
import os
dir_path = os.path.dirname(os.path.realpath(__file__))
sys.path.append(dir_path+"/../")
sys.path.append(dir_path+"/../source/basic_locomotion_isaaclab/basic_locomotion_isaaclab/tasks/")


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

        # Max change of the velocity command per second (m/s^2 and rad/s^2), so a step from keyboard or joystick becomes a ramp
        self.max_cmd_acc = 1.0
        self.filtered_cmd = np.zeros(3)  # vx, vy in the heading frame and yaw rate

        # Base pose commands (height offset from desired_base_height [m], roll [rad], pitch [rad]), see
        # use_base_pose_commands in the env cfg. As in training they are active only while standing, and zero while walking.
        # ref_base_pose can be set from outside (e.g. the console) or passed to compute_control
        self.use_base_pose_commands = config.training_env["commands_cfg"].get("use_base_pose_commands", False)
        self.base_pose_commands_size = 3 if self.use_base_pose_commands else 0
        self.ref_base_pose = np.zeros(3)
        self.filtered_base_pose = np.zeros(3)
        if(self.use_base_pose_commands):
            self.base_pose_range = np.array([
                config.training_env["commands_cfg"]["base_pose_commands_height_range"],
                config.training_env["commands_cfg"]["base_pose_commands_roll_range"],
                config.training_env["commands_cfg"]["base_pose_commands_pitch_range"],
            ])
        else:
            self.base_pose_range = np.zeros(3)
        # Max change of the base pose command per second (m/s, rad/s, rad/s), so a step becomes a ramp
        self.max_base_pose_rate = np.array([0.1, 0.5, 0.5])


        # RL controller initialization -------------------------------------------------------------
        self.action_scale = config.training_env["actions_cfg"]["action_scale"]
        self.past_rl_actions = np.zeros(12)

        keyframe_id = mujoco.mj_name2id(mjModel, mujoco.mjtObj.mjOBJ_KEY, "home")
        standUp_qpos = mjModel.key_qpos[keyframe_id]
        self.default_joint_pos_leg = standUp_qpos[7:19]

        # Observation space initialization -------------------------------------------------------
        self.observation_space = config.training_env["observations_cfg"]["single_observation_space"]

        self.use_clock_signal = config.training_env["observations_cfg"]["use_clock_signal"]
        # The clock is either the raw phase of each leg (4 values, older policies) or its sin and cos (8 values).
        # The proprioceptive part of the observation is 48 values (+3 with the base pose commands), the clock takes the rest.
        self.clock_size = (
            int(config.training_env["observations_cfg"]["single_observation_space"]) - 48 - self.base_pose_commands_size
            if self.use_clock_signal else 0
        )


        # Step frequency ramps linearly with the commanded xy linear velocity norm, from
        # desired_step_freq (at/below step_freq_vel_norm_low) up to desired_step_freq_max
        # (at/above step_freq_vel_norm_high). Falls back to a fixed 1.4 Hz step frequency
        # (no ramp) for policies exported before these fields existed. See compute_control().
        self.desired_step_freq = config.training_env["rewards_cfg"].get("desired_step_freq", 1.4)
        self.desired_step_freq_max = config.training_env["rewards_cfg"].get("desired_step_freq_max", self.desired_step_freq)
        self.step_freq_vel_norm_low = config.training_env["rewards_cfg"].get("step_freq_vel_norm_low", 0.0)
        self.step_freq_vel_norm_high = config.training_env["rewards_cfg"].get("step_freq_vel_norm_high", 1.0)
        self.step_freq = self.desired_step_freq
        self.duty_factor = config.training_env["rewards_cfg"]["desired_duty_factor"]
        self.phase_offset = np.array(config.training_env["rewards_cfg"]["desired_phase_offset"])
        self.phase_signal = self.phase_offset.copy()

        # When walking starts the clock jumps from the standing value (-1) to the phase, and the policy answers with
        # a jolt of the joint targets. Blend the clock from -1 to the phase over this time (s) after a start.
        self.clock_blend_time = 0.3
        self.time_since_start = 0.0

        self.desired_clip_actions = config.training_env["actions_cfg"]["desired_clip_actions"]

        self.use_filter_actions = config.training_env["actions_cfg"]["use_filter_actions"]
        # Policies exported before action_filter_alpha existed use the old 2-tap filter on the raw actions
        self.action_filter_alpha = config.training_env["actions_cfg"].get("action_filter_alpha", None)
        self.filtered_rl_actions = np.zeros(12)


        self.use_observation_history = config.training_env["observations_cfg"]["use_observation_history"]
        self.history_length = config.training_env["observations_cfg"]["history_length"]
        if(self.use_observation_history):
            self.observation_space = self.observation_space * self.history_length
        single_observation_space = int(config.training_env["observations_cfg"]["single_observation_space"])
        self._observation_history = np.zeros((self.history_length, single_observation_space), dtype=np.float32)

        # vision policies are the ones trained with the perceptive height scanner
        self.use_vision = config.training_env.get("perceptive_height_scanner") is not None

        # RMA
        if(config.training_env["use_rma"] == True):
            self._rma_network = load_supervised_network(getattr(config, "rma_network_path", config.rma_network))
            self.rma_history_length = int(config.training_env["rma_cfg"]["rma_history_length"])
            single_rma_observation_space = int(config.training_env["rma_cfg"]["single_rma_observation_space"])
            self._observation_history_rma = np.zeros((self.rma_history_length, single_rma_observation_space), dtype=np.float32)

        # Learned State Estimator
        if(config.training_env["base_state_source"] == "concurrent_se"):
            self._concurrent_state_est_network = load_supervised_network(config.concurrent_state_est_network)
            single_concurrent_state_est_observation_space = int(config.training_env["concurrent_state_est_cfg"]["single_concurrent_state_est_observation_space"])
            concurrent_state_est_history_length = int(config.training_env["concurrent_state_est_cfg"].get("concurrent_state_est_history_length", self.history_length))
            self._observation_history_concurrent_state_est = np.zeros((concurrent_state_est_history_length, single_concurrent_state_est_observation_space), dtype=np.float32)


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
        if(config.training_env["base_state_source"] != "ground_truth"):
            if(config.robot == "pegasus"):
                # The Pegasus IMU is mounted rotated by -90 deg around z w.r.t. the base (see the "imu" site in
                # pegasus.xml), while the policy is trained with the IMU aligned to the base: bring the readings
                # into the base frame.
                base_to_imu_rotation = Rotation.from_euler("z", -90.0, degrees=True)
                imu_linear_acceleration = base_to_imu_rotation.apply(imu_linear_acceleration)
                imu_angular_velocity = base_to_imu_rotation.apply(imu_angular_velocity)
                base_rotation = Rotation.from_quat(np.roll(imu_orientation, -1)) * base_to_imu_rotation.inv()
                imu_orientation = np.roll(base_rotation.as_quat(), 1)

            base_projected_gravity = self._get_projected_gravity(imu_orientation)
            if(config.training_env["base_state_source"] == "imu"):
                # In training the IMU linear acceleration is zeroed (see locomotion_env.py), so do the same here
                base_linear = np.zeros(3)
            else:
                base_linear = imu_linear_acceleration
            base_ang_vel = imu_angular_velocity
        else:
            base_projected_gravity = self._get_projected_gravity(base_quat_wxyz)
            base_linear = base_lin_vel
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
        obs = np.concatenate([
            base_linear, # this could be imu linear acc if base_state_source is "imu" or linear vel from state est
            base_ang_vel, # this could be imu angular vel if base_state_source is "imu" or angular vel from state est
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


        # Phase Signal
        if(self.use_clock_signal):
            # Ramp the step frequency linearly with the commanded xy linear velocity norm:
            # desired_step_freq below step_freq_vel_norm_low, desired_step_freq_max above
            # step_freq_vel_norm_high, linear in between.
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
            if(np.linalg.norm(commands) < 0.01):
                self.phase_signal = self.phase_offset.copy()
            if(self.clock_size == 8):
                clock_data = np.concatenate((np.sin(2.0 * np.pi * self.phase_signal), np.cos(2.0 * np.pi * self.phase_signal)))
            else:
                clock_data = self.phase_signal
            obs = np.concatenate((obs, clock_data), axis=0)

            # While standing the clock is the one of the phase offset (all feet in stance), as in training,
            # so there is no jump of the clock when walking starts

            # OLD: clock set to -1 while standing, blended to the phase after a start
            #if(np.linalg.norm(commands) < 0.01):
            #    obs[48:48+self.clock_size] = -1.0
            #    # When walking starts the clock jumps from the standing value (-1) to the phase, and the policy answers with
            #    # a jolt of the joint targets. Blend the clock from -1 to the phase over this time (s) after a start.
            #    # This does not happen in training, but it is a good idea to avoid the jolt in deployment.
            #    self.time_since_start = 0.0
            #else:
            #    self.time_since_start += 1.0 / self.RL_FREQ
            #    blend = min(1.0, self.time_since_start / max(self.clock_blend_time, 1e-6))
            #    obs[48:48+self.clock_size] = blend * obs[48:48+self.clock_size] - (1.0 - blend)


        if(config.training_env["base_state_source"] == "concurrent_se"):

            obs_concurrent_state_est = np.concatenate([
                #base_linear, # this could be imu linear acc if base_state_source is "imu" or linear vel from state est
                base_ang_vel, # this could be imu angular vel if base_state_source is "imu" or angular vel from state est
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
            #the bottom element is the newest observation!!
            past_concurrent_state_est = self._observation_history_concurrent_state_est[1:,:]
            self._observation_history_concurrent_state_est = np.vstack((past_concurrent_state_est, copy.deepcopy(obs_concurrent_state_est)))
            obs_concurrent_state_est = self._observation_history_concurrent_state_est.flatten()
            
            # QUERY THE NETOWRK
            base_lin_vel_predicted = self._concurrent_state_est_network(obs_concurrent_state_est)
            obs[0:3] = base_lin_vel_predicted
            
        if(config.training_env["use_rma"] == True):
            obs_rma = np.concatenate([
                #base_linear,
                base_ang_vel,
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
            past_rma = self._observation_history_rma[1:,:]
            self._observation_history_rma = np.vstack((past_rma, copy.deepcopy(obs_rma)))
            obs_rma = self._observation_history_rma.flatten()
            obs_rma = self._rma_network(obs_rma)
            
            
        if(self.use_observation_history):
            #the bottom element is the newest observation!!
            past = self._observation_history[1:,:]
            self._observation_history = np.vstack((past, copy.deepcopy(obs)))
            obs = self._observation_history.flatten()

        if(config.training_env["use_rma"] == True):
            obs = np.concatenate((obs, obs_rma), axis=0)
        
        if(self.use_vision):
            # Flatten heightmap with bottom-right at [0], then points going upward
            heightmap_2d = heightmap_data[..., 2][:, :, 0]  # Remove the last dimension
            
            # Flip vertically (so bottom row becomes first) and horizontally (so rightmost becomes first)
            heightmap_flipped = np.flip(heightmap_2d, axis=(0, 1))
            
            # Flatten column-wise so bottom-right is [0], then element above it is [1], etc.
            heightmap_data_isaac_convention = heightmap_flipped.flatten(order='F')

            height_data = (base_pos[2] - heightmap_data_isaac_convention - 0.5)
            height_data = height_data.clip(-1.0, 1.0)
            obs = np.concatenate((obs, height_data), axis=0)
            
            
        # RL Prediction
        obs = obs.reshape(1, -1)
        obs = obs.astype(np.float32)
        rl_action_temp = self.policy.run(None, {'obs': obs})[0][0]
        rl_action_temp = np.clip(rl_action_temp, -self.desired_clip_actions, self.desired_clip_actions)
        

        # Action Filtering
        if(self.use_filter_actions and self.action_filter_alpha is not None):
            # Exponential moving average, as in training
            alpha = self.action_filter_alpha
            self.past_rl_actions = rl_action_temp.copy()
            self.filtered_rl_actions = alpha * rl_action_temp + (1-alpha) * self.filtered_rl_actions
            rl_action_temp = self.filtered_rl_actions.copy()
        elif(self.use_filter_actions):
            alpha = 0.8
            past_rl_actions_temp = self.past_rl_actions.copy()
            self.past_rl_actions = rl_action_temp.copy()
            rl_action_temp = alpha * rl_action_temp + (1-alpha) * past_rl_actions_temp
        else:
            self.past_rl_actions = rl_action_temp.copy()


        rl_actions = np.array([
            rl_action_temp[0], rl_action_temp[4], rl_action_temp[8],
            rl_action_temp[1], rl_action_temp[5], rl_action_temp[9],
            rl_action_temp[2], rl_action_temp[6], rl_action_temp[10],
            rl_action_temp[3], rl_action_temp[7], rl_action_temp[11],
        ])


        # Impedence Loop
        self.desired_joint_pos = self.default_joint_pos_leg + rl_actions*self.action_scale

        
        return self.desired_joint_pos
