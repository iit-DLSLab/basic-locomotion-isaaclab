import sys
import os 
dir_path = os.path.dirname(os.path.realpath(__file__))
sys.path.append(dir_path+"/../")
sys.path.append(dir_path+"/../scripts/rsl_rl")

robot = 'go2'  # 'aliengo', 'go2', 'b2', 'hyqreal2' 
scene = 'scene_random_boxes'  # flat, random_boxes

# ----------------------------------------------------------------------------------------------------------------
if(robot == "aliengo"):
    Kp_walking = 25.0
    Kd_walking = 1.5

    Kp_stand_up_and_down = 50.
    Kd_stand_up_and_down = 5.

    policy_folder_path = dir_path + "/../logs/rsl_rl/<experiment_name>/<run>"  # TODO: a manager-based training run

elif(robot == "go2"):
    Kp_walking = 25.0
    Kd_walking = 1.5

    Kp_stand_up_and_down = 50.
    Kd_stand_up_and_down = 5.

    policy_folder_path = dir_path + "/../logs/rsl_rl/flat_manager/2026-12-14_20-27-46"

elif(robot == "b2"):
    Kp_walking = 120.
    Kd_walking = 6.

    Kp_stand_up_and_down = 50.
    Kd_stand_up_and_down = 5.

elif(robot == "a2"):
    Kp_walking = 50.
    Kd_walking = 3.

    Kp_stand_up_and_down = 50.
    Kd_stand_up_and_down = 5.

elif(robot == "hyqreal2"):
    Kp_walking = 175.
    Kd_walking = 20.

    Kp_stand_up_and_down = 175.
    Kd_stand_up_and_down = 20.

elif(robot == "pegasus"):
    Kp_walking = 100. #training with 120
    Kd_walking = 6.

    Kp_stand_up_and_down = 600.
    Kd_stand_up_and_down = 10.

    policy_folder_path = dir_path + "/../logs/rsl_rl/<experiment_name>/<run>"  # TODO: a manager-based training run

else:
    raise ValueError(f"Robot {robot} not supported")

# ----------------------------------------------------------------------------------------------------------------

concurrent_state_est_network = policy_folder_path + "/exported/concurrent_state_estimator.pth"
rma_network = policy_folder_path + "/exported/rma.pth"

# Load specific training parameters (env.yaml of a manager-based training run, tasks/locomotion_manager)
import yaml
with open(policy_folder_path + "/params/env.yaml", "r") as file:
    training_env = yaml.unsafe_load(file)

# Settings derived from the observation terms of the policy
_policy_obs = training_env["observations"]["policy"]
# base angular velocity and gravity from the IMU (imu_ang_vel, pva_projected_gravity) or from the ground truth
use_imu = str(_policy_obs["base_ang_vel"]["func"]).endswith(":imu_ang_vel")
# vision policies observe the height map of a ray caster of the scene (the perceptive height scanner)
use_vision = _policy_obs.get("height_map") is not None
height_scanner = training_env["scene"][_policy_obs["height_map"]["params"]["sensor_name"]] if use_vision else None
