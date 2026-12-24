"""Aggregate multi-subsystem robot telemetry into canonical devices-2 state."""

from __future__ import annotations

from typing import Any

from uni_robot_agent.services.environment.device_contracts import DeviceState

from .bridge import RobotTelemetrySnapshot
from .safety import SafetyGuard


class StateAggregator:
    """Convert raw bridge telemetry into a single canonical DeviceState snapshot."""

    def __init__(self, safety: SafetyGuard):
        self.safety = safety
        self.profile = safety.profile

    def build_state(
        self,
        telemetry: RobotTelemetrySnapshot,
        *,
        state_version: int,
        completed_commands: int,
        ended: bool = False,
    ) -> DeviceState:
        arms_stowed = self.safety.arms_stowed(telemetry)
        stationary = self.safety.base_stationary(telemetry)
        devices: dict[str, dict[str, Any]] = {
            "base": {
                "pose_2d": {
                    "x_m": round(telemetry.base.x_m, 5),
                    "y_m": round(telemetry.base.y_m, 5),
                    "yaw_rad": round(telemetry.base.yaw_rad, 5),
                    "frame": telemetry.base.frame,
                },
                "velocity": {
                    "vx_m_s": round(telemetry.base.vx_m_s, 5),
                    "vy_m_s": round(telemetry.base.vy_m_s, 5),
                    "wz_rad_s": round(telemetry.base.wz_rad_s, 5),
                },
                "stationary": stationary,
                "obstacle_stop_active": telemetry.safety.obstacle_stop_active,
                "estop_active": telemetry.safety.estop_active,
            },
            self.profile.torso.name: {
                "height_m": round(telemetry.torso.height_m, 5),
                "fold_angle_rad": round(telemetry.torso.fold_angle_rad, 5),
                "waist_yaw_rad": round(telemetry.torso.waist_yaw_rad, 5),
                "folded": telemetry.torso.folded,
                "safe_for_fast_travel": (
                    telemetry.torso.height_m <= self.profile.safety.safe_travel_torso_height_m
                ),
            },
            "assembly": {
                "arms_stowed": arms_stowed,
                "base_stationary": stationary,
                "folded": telemetry.torso.folded,
                "estop_active": telemetry.safety.estop_active,
                "obstacle_stop_active": telemetry.safety.obstacle_stop_active,
                "operator_recovery_required": telemetry.safety.operator_recovery_required,
                "battery_pct": round(telemetry.safety.battery_pct, 2),
                "fault_codes": list(telemetry.safety.fault_codes),
            },
        }
        for name, arm in telemetry.arms.items():
            devices[name] = {
                "frame": arm.frame,
                "control_pose": {
                    "position": [round(v, 5) for v in arm.position_m],
                    "quaternion": [round(v, 5) for v in arm.quaternion_wxyz],
                },
                "joints_rad": [round(v, 5) for v in arm.joints_rad],
            }
        for name, gripper in telemetry.grippers.items():
            devices[name] = {
                "opening": round(gripper.opening, 5),
                "opening_m": round(gripper.opening_m, 5),
                "effort_n": round(gripper.effort_n, 4),
            }
        return DeviceState(
            devices=devices,
            state_version=state_version,
            completed_commands=completed_commands,
            measured_at=telemetry.measured_at,
            ended=ended,
            metadata={
                "robot_id": self.profile.robot_id,
                "manipulation_frame": "base_link",
                "navigation_frame": self.profile.base.world_frame,
                "bridge_mode": self.profile.bridge.mode,
                "battery_pct": round(telemetry.safety.battery_pct, 2),
            },
        )
