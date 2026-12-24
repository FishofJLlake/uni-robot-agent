"""Configuration schemas and template loader for the wheeled folding dual-arm robot."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)


class BaseLimitsConfig(_ConfigModel):
    drive_type: Literal["differential", "mecanum", "ackermann"] = "differential"
    control_frame: str = "base_link"
    world_frame: str = "map"
    footprint_m: tuple[float, float] = (0.72, 0.56)
    max_vx_m_s: float = Field(default=0.6, gt=0)
    max_vy_m_s: float = Field(default=0.0, ge=0)
    max_wz_rad_s: float = Field(default=0.9, gt=0)
    max_linear_accel_m_s2: float = Field(default=0.8, gt=0)
    max_angular_accel_rad_s2: float = Field(default=1.5, gt=0)
    max_relative_distance_m: float = Field(default=5.0, gt=0)
    max_segment_duration_s: float = Field(default=2.0, gt=0)
    control_frequency_hz: float = Field(default=20.0, gt=0)
    supports_navigation_goal: bool = True


class TorsoConfig(_ConfigModel):
    name: str = "torso"
    control_frame: str = "torso_link"
    lift_joint_name: str = "torso_lift_joint"
    fold_joint_name: str = "torso_fold_joint"
    waist_joint_name: str = "waist_yaw_joint"
    min_height_m: float = Field(default=0.42, gt=0)
    max_height_m: float = Field(default=1.28, gt=0)
    home_height_m: float = Field(default=0.85, gt=0)
    folded_height_m: float = Field(default=0.48, gt=0)
    fold_angle_limits_rad: tuple[float, float] = (0.0, 1.45)
    waist_yaw_limits_rad: tuple[float, float] = (-1.57, 1.57)
    folded_angle_rad: float = 1.35
    unfolded_angle_rad: float = 0.0
    max_lift_speed_m_s: float = Field(default=0.12, gt=0)


class ArmConfig(_ConfigModel):
    name: str
    control_frame: str
    joint_names: list[str]
    joint_limits_rad: list[tuple[float, float]]
    home_joints_rad: list[float]
    stow_joints_rad: list[float]
    workspace_min_m: tuple[float, float, float] = (0.10, -0.75, 0.25)
    workspace_max_m: tuple[float, float, float] = (0.95, 0.75, 1.65)
    rotation_radius_m: float = Field(default=0.12, gt=0)


class GripperConfig(_ConfigModel):
    name: str
    effector_type: Literal["gripper", "dex_hand"] = "gripper"
    joint_names: list[str]
    joint_limits: list[tuple[float, float]] = Field(default_factory=lambda: [(0.0, 1.0)])
    max_opening_m: float = Field(default=0.09, gt=0)
    grasp_site_description: str = "Normalized opening (0=closed, 1=open)."


class CameraConfig(_ConfigModel):
    name: str
    role: str = "scene"
    width: int = Field(default=640, gt=0)
    height: int = Field(default=480, gt=0)
    has_depth: bool = True
    has_calibration: bool = True
    mount_frame: str = "base_link"
    intrinsic_K: list[list[float]] | None = None
    T_mount_from_optical: list[list[float]] | None = None


class SafetyInterlockConfig(_ConfigModel):
    safe_travel_torso_height_m: float = Field(default=0.95, gt=0)
    elevated_torso_max_vx_m_s: float = Field(default=0.2, gt=0)
    elevated_torso_max_wz_rad_s: float = Field(default=0.4, gt=0)
    require_arms_stowed_for_fold: bool = True
    require_base_stationary_for_fold: bool = True
    arm_stow_tolerance_rad: float = Field(default=0.12, gt=0)
    base_stationary_vx_tol_m_s: float = Field(default=0.02, gt=0)
    base_stationary_wz_tol_rad_s: float = Field(default=0.04, gt=0)
    watchdog_timeout_s: float = Field(default=0.5, gt=0)


class BridgeConfig(_ConfigModel):
    mode: Literal["mock", "ros2", "sdk"] = "mock"
    ros2_namespace: str = "/robot"
    sdk_endpoint: str = "tcp://127.0.0.1:5000"
    command_timeout_s: float = Field(default=10.0, gt=0)


class RobotProfileConfig(_ConfigModel):
    robot_id: str = "wfda-proto-01"
    model_name: str = "wheeled_folding_dual_arm"
    physical_hardware: bool = True
    urdf_path: str | None = None
    base: BaseLimitsConfig = Field(default_factory=BaseLimitsConfig)
    torso: TorsoConfig = Field(default_factory=TorsoConfig)
    arms: list[ArmConfig] = Field(default_factory=list)
    grippers: list[GripperConfig] = Field(default_factory=list)
    cameras: list[CameraConfig] = Field(default_factory=list)
    safety: SafetyInterlockConfig = Field(default_factory=SafetyInterlockConfig)
    bridge: BridgeConfig = Field(default_factory=BridgeConfig)
    metadata: dict[str, Any] = Field(default_factory=dict)


TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def default_robot_profile(*, effector_type: Literal["gripper", "dex_hand"] = "gripper") -> RobotProfileConfig:
    """Load the packaged template profile and apply the requested effector mode."""
    template_path = TEMPLATES_DIR / "robot_profile.example.json"
    profile = load_robot_profile(template_path)
    if effector_type == "dex_hand":
        updated_grippers = [
            item.model_copy(
                update={
                    "name": item.name.replace("_gripper", "_hand"),
                    "effector_type": "dex_hand",
                    "joint_names": [f"{item.name.removesuffix('_gripper')}_hand_synergy_joint"],
                    "grasp_site_description": (
                        "Placeholder multi-finger hand synergy opening (0=closed, 1=open). "
                        "TODO: replace with real dexterous hand joint schema once hardware specs arrive."
                    ),
                }
            )
            for item in profile.grippers
        ]
        profile = profile.model_copy(update={"grippers": updated_grippers})
    return profile


def load_robot_profile(path: str | Path) -> RobotProfileConfig:
    """Load and validate a JSON robot profile."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Robot profile must be a JSON object: {path}")
    return RobotProfileConfig.model_validate(raw)


def load_calibration_template() -> dict[str, Any]:
    """Read the packaged camera and hand-eye calibration template."""
    return json.loads((TEMPLATES_DIR / "calibration.example.json").read_text(encoding="utf-8"))
