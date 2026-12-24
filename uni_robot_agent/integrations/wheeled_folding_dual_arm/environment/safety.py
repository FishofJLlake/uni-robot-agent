"""Physical safety checks and interlock enforcement before hardware dispatch."""

from __future__ import annotations

import math

from uni_robot_agent.services.environment.contracts import RequestRejected

from .bridge import RobotTelemetrySnapshot
from ..config import RobotProfileConfig


class SafetyGuard:
    """Validate motion commands against configured bounds and folding/travel interlocks."""

    def __init__(self, profile: RobotProfileConfig):
        self.profile = profile
        self.arms_by_name = {arm.name: arm for arm in profile.arms}
        self.grippers_by_name = {gripper.name: gripper for gripper in profile.grippers}

    def require_motion_allowed(self, telemetry: RobotTelemetrySnapshot) -> None:
        if telemetry.safety.estop_active:
            raise RequestRejected("Hardware E-Stop is active; operator recovery is required")
        if telemetry.safety.operator_recovery_required:
            raise RequestRejected("Robot requires operator recovery before accepting motion")

    def arms_stowed(self, telemetry: RobotTelemetrySnapshot) -> bool:
        tol = self.profile.safety.arm_stow_tolerance_rad
        for arm_cfg in self.profile.arms:
            measured = telemetry.arms.get(arm_cfg.name)
            if measured is None or len(measured.joints_rad) != len(arm_cfg.stow_joints_rad):
                return False
            if any(abs(a - b) > tol for a, b in zip(measured.joints_rad, arm_cfg.stow_joints_rad)):
                return False
        return True

    def base_stationary(self, telemetry: RobotTelemetrySnapshot) -> bool:
        return (
            abs(telemetry.base.vx_m_s) <= self.profile.safety.base_stationary_vx_tol_m_s
            and abs(telemetry.base.vy_m_s) <= self.profile.safety.base_stationary_vx_tol_m_s
            and abs(telemetry.base.wz_rad_s) <= self.profile.safety.base_stationary_wz_tol_rad_s
        )

    def validate_base_velocity(
        self,
        telemetry: RobotTelemetrySnapshot,
        *,
        vx_m_s: float,
        vy_m_s: float,
        wz_rad_s: float,
        duration_s: float,
    ) -> None:
        limits = self.profile.base
        if not (0.0 < duration_s <= limits.max_segment_duration_s):
            raise RequestRejected(
                f"Velocity segment duration {duration_s:g}s exceeds limit (0, {limits.max_segment_duration_s:g}]"
            )
        if abs(vx_m_s) > limits.max_vx_m_s + 1e-9:
            raise RequestRejected(f"vx {vx_m_s:g} m/s exceeds max_vx_m_s={limits.max_vx_m_s:g}")
        if abs(vy_m_s) > limits.max_vy_m_s + 1e-9:
            raise RequestRejected(f"vy {vy_m_s:g} m/s exceeds max_vy_m_s={limits.max_vy_m_s:g}")
        if abs(wz_rad_s) > limits.max_wz_rad_s + 1e-9:
            raise RequestRejected(f"wz {wz_rad_s:g} rad/s exceeds max_wz_rad_s={limits.max_wz_rad_s:g}")
        elevated = telemetry.torso.height_m > self.profile.safety.safe_travel_torso_height_m
        if elevated:
            if abs(vx_m_s) > self.profile.safety.elevated_torso_max_vx_m_s + 1e-9:
                raise RequestRejected(
                    f"Torso height {telemetry.torso.height_m:.2f}m exceeds safe travel threshold "
                    f"{self.profile.safety.safe_travel_torso_height_m:.2f}m; base linear speed limited to "
                    f"{self.profile.safety.elevated_torso_max_vx_m_s:g} m/s"
                )
            if abs(wz_rad_s) > self.profile.safety.elevated_torso_max_wz_rad_s + 1e-9:
                raise RequestRejected(
                    f"Torso height {telemetry.torso.height_m:.2f}m exceeds safe travel threshold; "
                    f"base angular speed limited to {self.profile.safety.elevated_torso_max_wz_rad_s:g} rad/s"
                )

    def validate_navigation_goal(
        self,
        telemetry: RobotTelemetrySnapshot,
        *,
        max_linear_m_s: float,
        max_angular_rad_s: float,
        timeout_s: float,
    ) -> None:
        if not self.profile.base.supports_navigation_goal:
            raise RequestRejected("Navigation goals are disabled in this robot profile")
        if max_linear_m_s > self.profile.base.max_vx_m_s + 1e-9:
            raise RequestRejected("Navigation linear speed exceeds base max_vx_m_s")
        if max_angular_rad_s > self.profile.base.max_wz_rad_s + 1e-9:
            raise RequestRejected("Navigation angular speed exceeds base max_wz_rad_s")
        if timeout_s <= 0.0:
            raise RequestRejected("Navigation timeout must be positive")
        if telemetry.torso.height_m > self.profile.safety.safe_travel_torso_height_m:
            if max_linear_m_s > self.profile.safety.elevated_torso_max_vx_m_s + 1e-9:
                raise RequestRejected(
                    "Lower torso below safe_travel_torso_height_m or reduce max_linear_m_s before navigating"
                )

    def validate_torso_targets(
        self,
        telemetry: RobotTelemetrySnapshot,
        *,
        height_m: float | None,
        fold_angle_rad: float | None,
        waist_yaw_rad: float | None,
    ) -> None:
        cfg = self.profile.torso
        if height_m is not None and not (cfg.min_height_m - 1e-9 <= height_m <= cfg.max_height_m + 1e-9):
            raise RequestRejected(
                f"Torso height {height_m:g}m out of bounds [{cfg.min_height_m:g}, {cfg.max_height_m:g}]"
            )
        if fold_angle_rad is not None:
            lo, hi = cfg.fold_angle_limits_rad
            if not (lo - 1e-9 <= fold_angle_rad <= hi + 1e-9):
                raise RequestRejected(f"Fold angle {fold_angle_rad:g} rad out of bounds [{lo:g}, {hi:g}]")
            if fold_angle_rad > 0.5 and self.profile.safety.require_arms_stowed_for_fold:
                if not self.arms_stowed(telemetry):
                    raise RequestRejected("Interlock: stow both arms before folding torso")
        if waist_yaw_rad is not None:
            lo, hi = cfg.waist_yaw_limits_rad
            if not (lo - 1e-9 <= waist_yaw_rad <= hi + 1e-9):
                raise RequestRejected(f"Waist yaw {waist_yaw_rad:g} rad out of bounds [{lo:g}, {hi:g}]")

    def validate_fold_operation(self, telemetry: RobotTelemetrySnapshot) -> None:
        if self.profile.safety.require_base_stationary_for_fold and not self.base_stationary(telemetry):
            raise RequestRejected("Interlock: base must be stationary before folding")
        if self.profile.safety.require_arms_stowed_for_fold and not self.arms_stowed(telemetry):
            raise RequestRejected("Interlock: both arms must be moved to stow_joints_rad before folding")

    def validate_arm_pose(self, arm_name: str, position: list[float], quaternion: list[float]) -> None:
        cfg = self.arms_by_name.get(arm_name)
        if cfg is None:
            raise RequestRejected(f"Unknown arm device: {arm_name}")
        norm = math.sqrt(sum(v * v for v in quaternion))
        if not math.isfinite(norm) or norm < 1e-6:
            raise RequestRejected(f"Invalid quaternion for arm '{arm_name}'")
        for axis, value, lo, hi in zip(
            ("x", "y", "z"),
            position,
            cfg.workspace_min_m,
            cfg.workspace_max_m,
        ):
            if not (lo - 1e-9 <= value <= hi + 1e-9):
                raise RequestRejected(
                    f"Arm '{arm_name}' target {axis}={value:.3f}m out of workspace bounds [{lo:.3f}, {hi:.3f}]"
                )

    def validate_arm_joints(self, arm_name: str, joints_rad: list[float]) -> None:
        cfg = self.arms_by_name.get(arm_name)
        if cfg is None:
            raise RequestRejected(f"Unknown arm device: {arm_name}")
        if len(joints_rad) != len(cfg.joint_names):
            raise RequestRejected(
                f"Arm '{arm_name}' expects {len(cfg.joint_names)} joints, got {len(joints_rad)}"
            )
        for name, value, (lo, hi) in zip(cfg.joint_names, joints_rad, cfg.joint_limits_rad):
            if not (lo - 1e-9 <= value <= hi + 1e-9):
                raise RequestRejected(
                    f"Joint '{name}' target {value:.3f} rad out of limits [{lo:.3f}, {hi:.3f}]"
                )

    def validate_gripper_opening(self, gripper_name: str, opening: float) -> None:
        if gripper_name not in self.grippers_by_name:
            raise RequestRejected(f"Unknown gripper device: {gripper_name}")
        if not (0.0 <= opening <= 1.0):
            raise RequestRejected(f"Gripper '{gripper_name}' opening {opening:g} must be in [0, 1]")
