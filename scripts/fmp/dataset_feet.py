"""Feet positions and contacts of a motion dataset, for the FMP priors with feet features.

If the dataset has them (keys "feet_positions_base" (T, 4, 3) and "feet_contacts" (T, 4), feet order FL FR RL RR, the
position is the center of the foot sphere in the base frame), they are used as they are. Otherwise they are computed:
- feet positions by forward kinematics of the MuJoCo model of the robot (bodies <leg>_foot, as in Isaac Lab);
- contacts from the speed of the feet in the world frame (a stance foot does not move), because the datasets have no
  terrain, so the height of the foot above the ground is unknown. Isolated single-frame flips are removed.
"""

import numpy as np

FEET = ("FL_foot", "FR_foot", "RL_foot", "RR_foot")


def _quat_xyzw_to_matrix(q: np.ndarray) -> np.ndarray:
    q = q / np.linalg.norm(q, axis=-1, keepdims=True)
    x, y, z, w = q[..., 0], q[..., 1], q[..., 2], q[..., 3]
    return np.stack(
        [
            1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w),
            2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w),
            2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y),
        ],
        axis=-1,
    ).reshape(q.shape[:-1] + (3, 3))


def feet_positions_base(xml_path: str, joint_names: list[str], joint_pos: np.ndarray) -> np.ndarray:
    """(T, 4, 3) feet positions in the base frame, by forward kinematics of the MuJoCo model."""
    import mujoco

    model = mujoco.MjModel.from_xml_path(xml_path)
    data = mujoco.MjData(model)
    qpos_adr = [model.jnt_qposadr[model.joint(name).id] for name in joint_names]
    feet_ids = [model.body(name).id for name in FEET]
    base_id = model.body("base").id
    out = np.zeros((len(joint_pos), 4, 3), dtype=np.float32)
    for t in range(len(joint_pos)):
        data.qpos[:] = model.qpos0
        data.qpos[qpos_adr] = joint_pos[t]
        mujoco.mj_kinematics(model, data)
        rot = data.xmat[base_id].reshape(3, 3)
        out[t] = (data.xpos[feet_ids] - data.xpos[base_id]) @ rot
    return out


def contacts_from_speed(
    root_pos: np.ndarray, root_quat: np.ndarray, feet_pos_b: np.ndarray, dt: float, speed_threshold: float
) -> np.ndarray:
    """(T, 4) bool contacts: speed of the foot in the world frame (central differences) below the threshold."""
    feet_w = root_pos[:, None] + np.einsum("tij,tfj->tfi", _quat_xyzw_to_matrix(root_quat), feet_pos_b)
    vel = np.gradient(feet_w, dt, axis=0)
    contacts = np.linalg.norm(vel, axis=-1) < speed_threshold
    # remove isolated single-frame flips (median filter of width 3)
    filtered = contacts.copy()
    filtered[1:-1] = (contacts[:-2].astype(int) + contacts[1:-1] + contacts[2:]) >= 2
    return filtered


def load_feet(data: dict, xml_path: str, speed_threshold: float = 0.1) -> tuple[np.ndarray, np.ndarray, str]:
    """Feet positions (T, 4, 3) and contacts (T, 4) of a dataset dict, and where they come from."""
    if "feet_positions_base" in data and "feet_contacts" in data:
        return (
            np.asarray(data["feet_positions_base"], dtype=np.float32),
            np.asarray(data["feet_contacts"]).astype(bool),
            "dataset",
        )
    joint_pos = np.asarray(data["joint_positions"], dtype=np.float32)
    feet_pos_b = feet_positions_base(xml_path, list(data["joints_list"]), joint_pos)
    contacts = contacts_from_speed(
        np.asarray(data["root_position"], dtype=np.float32),
        np.asarray(data["root_quaternion"], dtype=np.float32),
        feet_pos_b,
        1.0 / float(data["fps"]),
        speed_threshold,
    )
    return feet_pos_b, contacts, "forward kinematics + foot speed"
