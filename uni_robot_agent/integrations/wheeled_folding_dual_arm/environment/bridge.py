"""Abstract hardware communication bridge, deterministic Mock implementation, and ROS 2/SDK stubs."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np
from PIL import Image, ImageDraw

from uni_robot_agent.services.environment.snapshots import CameraFrame

from ..config import RobotProfileConfig


@dataclass
class BaseTelemetry:
    x_m: float = 0.0
    y_m: float = 0.0
    yaw_rad: float = 0.0
    vx_m_s: float = 0.0
    vy_m_s: float = 0.0
    wz_rad_s: float = 0.0
    frame: str = "map"


@dataclass
class TorsoTelemetry:
    height_m: float = 0.85
    fold_angle_rad: float = 0.0
    waist_yaw_rad: float = 0.0
    folded: bool = False


@dataclass
class ArmTelemetry:
    name: str
    position_m: list[float]
    quaternion_wxyz: list[float]
    joints_rad: list[float]
    frame: str = "base_link"


@dataclass
class GripperTelemetry:
    name: str
    opening: float = 1.0
    opening_m: float = 0.09
    effort_n: float = 0.0


@dataclass
class SafetyStatus:
    estop_active: bool = False
    obstacle_stop_active: bool = False
    operator_recovery_required: bool = False
    battery_pct: float = 92.0
    fault_codes: list[str] = field(default_factory=list)


@dataclass
class RobotTelemetrySnapshot:
    base: BaseTelemetry
    torso: TorsoTelemetry
    arms: dict[str, ArmTelemetry]
    grippers: dict[str, GripperTelemetry]
    safety: SafetyStatus
    measured_at: float


@dataclass
class MotionExecutionReport:
    execution_status: str
    execution_outcome: str
    stop_confirmed: bool
    requires_operator_recovery: bool
    stop_reason: str
    elapsed_s: float = 0.0
    measured_travel_m: float = 0.0
    measured_yaw_rad: float = 0.0
    error: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


class RobotHardwareBridge(Protocol):
    """Hardware-agnostic bridge between the adapter and real/mock robot controllers."""

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def read_telemetry(self) -> RobotTelemetrySnapshot: ...
    def execute_base_velocity(
        self,
        *,
        vx_m_s: float,
        vy_m_s: float,
        wz_rad_s: float,
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport: ...
    def execute_navigation_goal(
        self,
        *,
        frame: str,
        x_m: float,
        y_m: float,
        yaw_rad: float,
        max_linear_m_s: float,
        max_angular_rad_s: float,
        timeout_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport: ...
    def execute_torso_targets(
        self,
        *,
        height_m: float | None,
        fold_angle_rad: float | None,
        waist_yaw_rad: float | None,
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport: ...
    def execute_arm_poses(
        self,
        *,
        poses: dict[str, tuple[list[float], list[float]]],
        grippers: dict[str, float],
        cancel_event: threading.Event,
    ) -> MotionExecutionReport: ...
    def execute_arm_joints(
        self,
        *,
        arm_name: str,
        joints_rad: list[float],
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport: ...
    def execute_grippers(
        self,
        *,
        openings: dict[str, float],
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport: ...
    def execute_operation(
        self,
        *,
        device: str,
        operation: str,
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport: ...
    def emergency_stop(self, device: str) -> dict[str, Any]: ...
    def clear_estop(self) -> dict[str, Any]: ...
    def capture_frames(
        self,
        cameras: list[str],
        *,
        calibration: dict[str, Any],
        include_depth: bool,
        include_calibration: bool,
    ) -> dict[str, CameraFrame]: ...


def _wrap_angle(angle: float) -> float:
    return math.atan2(math.sin(angle), math.cos(angle))


def _default_arm_pose(name: str) -> tuple[list[float], list[float]]:
    y_sign = 1.0 if "left" in name else -1.0
    return [0.45, 0.25 * y_sign, 0.85], [1.0, 0.0, 0.0, 0.0]


class MockHardwareBridge:
    """Deterministic in-memory simulator for offline tests and live Web UI demos."""

    def __init__(self, profile: RobotProfileConfig):
        self.profile = profile
        self._lock = threading.RLock()
        self._connected = False
        self._base = BaseTelemetry(frame=profile.base.world_frame)
        self._torso = TorsoTelemetry(
            height_m=profile.torso.home_height_m,
            fold_angle_rad=profile.torso.unfolded_angle_rad,
            waist_yaw_rad=0.0,
            folded=False,
        )
        self._arms: dict[str, ArmTelemetry] = {}
        for arm in profile.arms:
            pos, quat = _default_arm_pose(arm.name)
            self._arms[arm.name] = ArmTelemetry(
                name=arm.name,
                position_m=pos,
                quaternion_wxyz=quat,
                joints_rad=list(arm.home_joints_rad),
                frame="base_link",
            )
        self._grippers: dict[str, GripperTelemetry] = {
            gripper.name: GripperTelemetry(
                name=gripper.name,
                opening=1.0,
                opening_m=gripper.max_opening_m,
            )
            for gripper in profile.grippers
        }
        self._safety = SafetyStatus()
        self._injected_fault: str | None = None

    def inject_fault(self, fault: str | None) -> None:
        """Test hook: inject 'obstacle_stop', 'estop', or 'stall' for the next motion command."""
        with self._lock:
            self._injected_fault = fault
            if fault == "estop":
                self._safety.estop_active = True
                self._safety.operator_recovery_required = True
                if "HW_ESTOP" not in self._safety.fault_codes:
                    self._safety.fault_codes.append("HW_ESTOP")

    def connect(self) -> None:
        with self._lock:
            self._connected = True

    def close(self) -> None:
        with self._lock:
            self._base.vx_m_s = 0.0
            self._base.vy_m_s = 0.0
            self._base.wz_rad_s = 0.0
            self._connected = False

    def read_telemetry(self) -> RobotTelemetrySnapshot:
        with self._lock:
            return RobotTelemetrySnapshot(
                base=BaseTelemetry(**vars(self._base)),
                torso=TorsoTelemetry(**vars(self._torso)),
                arms={
                    name: ArmTelemetry(
                        name=arm.name,
                        position_m=list(arm.position_m),
                        quaternion_wxyz=list(arm.quaternion_wxyz),
                        joints_rad=list(arm.joints_rad),
                        frame=arm.frame,
                    )
                    for name, arm in self._arms.items()
                },
                grippers={
                    name: GripperTelemetry(**vars(gripper))
                    for name, gripper in self._grippers.items()
                },
                safety=SafetyStatus(
                    estop_active=self._safety.estop_active,
                    obstacle_stop_active=self._safety.obstacle_stop_active,
                    operator_recovery_required=self._safety.operator_recovery_required,
                    battery_pct=self._safety.battery_pct,
                    fault_codes=list(self._safety.fault_codes),
                ),
                measured_at=time.time(),
            )

    def _consume_fault(self) -> str | None:
        fault = self._injected_fault
        if fault in {"obstacle_stop", "stall"}:
            self._injected_fault = None
        return fault

    def execute_base_velocity(
        self,
        *,
        vx_m_s: float,
        vy_m_s: float,
        wz_rad_s: float,
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport:
        with self._lock:
            if self._safety.estop_active:
                return MotionExecutionReport(
                    execution_status="rejected",
                    execution_outcome="none",
                    stop_confirmed=True,
                    requires_operator_recovery=True,
                    stop_reason="estop_active",
                    error="Hardware E-Stop is active",
                )
            fault = self._consume_fault()
            if cancel_event.is_set():
                return MotionExecutionReport(
                    execution_status="partial",
                    execution_outcome="none",
                    stop_confirmed=True,
                    requires_operator_recovery=False,
                    stop_reason="cancelled",
                )
            ratio = 0.4 if fault in {"obstacle_stop", "stall"} else 1.0
            dt = duration_s * ratio
            dx_local = vx_m_s * dt
            dy_local = vy_m_s * dt
            dyaw = wz_rad_s * dt
            cos_y = math.cos(self._base.yaw_rad)
            sin_y = math.sin(self._base.yaw_rad)
            self._base.x_m += dx_local * cos_y - dy_local * sin_y
            self._base.y_m += dx_local * sin_y + dy_local * cos_y
            self._base.yaw_rad = _wrap_angle(self._base.yaw_rad + dyaw)
            self._base.vx_m_s = 0.0
            self._base.vy_m_s = 0.0
            self._base.wz_rad_s = 0.0
            self._safety.battery_pct = max(5.0, round(self._safety.battery_pct - 0.05, 2))
            if fault == "obstacle_stop":
                self._safety.obstacle_stop_active = True
                return MotionExecutionReport(
                    execution_status="partial",
                    execution_outcome="partial",
                    stop_confirmed=True,
                    requires_operator_recovery=False,
                    stop_reason="obstacle_stop",
                    elapsed_s=dt,
                    measured_travel_m=math.hypot(dx_local, dy_local),
                    measured_yaw_rad=dyaw,
                    error="Simulated obstacle detected during velocity segment",
                )
            if fault == "stall":
                return MotionExecutionReport(
                    execution_status="partial",
                    execution_outcome="partial",
                    stop_confirmed=True,
                    requires_operator_recovery=False,
                    stop_reason="stalled",
                    elapsed_s=dt,
                    measured_travel_m=math.hypot(dx_local, dy_local),
                    measured_yaw_rad=dyaw,
                    error="Simulated wheel stall detected",
                )
            self._safety.obstacle_stop_active = False
            return MotionExecutionReport(
                execution_status="completed",
                execution_outcome="partial",
                stop_confirmed=True,
                requires_operator_recovery=False,
                stop_reason="reached",
                elapsed_s=dt,
                measured_travel_m=math.hypot(dx_local, dy_local),
                measured_yaw_rad=dyaw,
            )

    def execute_navigation_goal(
        self,
        *,
        frame: str,
        x_m: float,
        y_m: float,
        yaw_rad: float,
        max_linear_m_s: float,
        max_angular_rad_s: float,
        timeout_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport:
        with self._lock:
            if self._safety.estop_active:
                return MotionExecutionReport(
                    execution_status="rejected",
                    execution_outcome="none",
                    stop_confirmed=True,
                    requires_operator_recovery=True,
                    stop_reason="estop_active",
                    error="Hardware E-Stop is active",
                )
            fault = self._consume_fault()
            if cancel_event.is_set():
                return MotionExecutionReport(
                    execution_status="partial",
                    execution_outcome="none",
                    stop_confirmed=True,
                    requires_operator_recovery=False,
                    stop_reason="cancelled",
                )
            if frame == "base_link":
                cos_y = math.cos(self._base.yaw_rad)
                sin_y = math.sin(self._base.yaw_rad)
                target_x = self._base.x_m + x_m * cos_y - y_m * sin_y
                target_y = self._base.y_m + x_m * sin_y + y_m * cos_y
                target_yaw = _wrap_angle(self._base.yaw_rad + yaw_rad)
            else:
                target_x, target_y, target_yaw = x_m, y_m, _wrap_angle(yaw_rad)
            dx = target_x - self._base.x_m
            dy = target_y - self._base.y_m
            total_dist = math.hypot(dx, dy)
            ratio = 0.5 if fault == "obstacle_stop" else 1.0
            self._base.x_m += dx * ratio
            self._base.y_m += dy * ratio
            self._base.yaw_rad = target_yaw if ratio == 1.0 else _wrap_angle(
                self._base.yaw_rad + _wrap_angle(target_yaw - self._base.yaw_rad) * ratio
            )
            self._base.vx_m_s = 0.0
            self._base.vy_m_s = 0.0
            self._base.wz_rad_s = 0.0
            elapsed = min(timeout_s, max(0.2, (total_dist * ratio) / max(max_linear_m_s, 0.05)))
            self._safety.battery_pct = max(5.0, round(self._safety.battery_pct - 0.12, 2))
            if fault == "obstacle_stop":
                self._safety.obstacle_stop_active = True
                return MotionExecutionReport(
                    execution_status="partial",
                    execution_outcome="partial",
                    stop_confirmed=True,
                    requires_operator_recovery=False,
                    stop_reason="obstacle_stop",
                    elapsed_s=elapsed,
                    measured_travel_m=total_dist * ratio,
                    error="Navigation stopped midway due to simulated obstacle",
                    diagnostics={"frame": frame, "goal": [x_m, y_m, yaw_rad]},
                )
            self._safety.obstacle_stop_active = False
            return MotionExecutionReport(
                execution_status="completed",
                execution_outcome="partial",
                stop_confirmed=True,
                requires_operator_recovery=False,
                stop_reason="reached",
                elapsed_s=elapsed,
                measured_travel_m=total_dist,
                diagnostics={"frame": frame, "goal": [x_m, y_m, yaw_rad]},
            )

    def execute_torso_targets(
        self,
        *,
        height_m: float | None,
        fold_angle_rad: float | None,
        waist_yaw_rad: float | None,
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport:
        with self._lock:
            if height_m is not None:
                self._torso.height_m = float(height_m)
            if fold_angle_rad is not None:
                self._torso.fold_angle_rad = float(fold_angle_rad)
            if waist_yaw_rad is not None:
                self._torso.waist_yaw_rad = float(waist_yaw_rad)
            self._torso.folded = (
                abs(self._torso.fold_angle_rad - self.profile.torso.folded_angle_rad) < 0.15
                and self._torso.height_m <= self.profile.torso.folded_height_m + 0.08
            )
            return MotionExecutionReport(
                execution_status="completed",
                execution_outcome="partial",
                stop_confirmed=True,
                requires_operator_recovery=False,
                stop_reason="reached",
                elapsed_s=min(duration_s, 0.5),
            )

    def execute_arm_poses(
        self,
        *,
        poses: dict[str, tuple[list[float], list[float]]],
        grippers: dict[str, float],
        cancel_event: threading.Event,
    ) -> MotionExecutionReport:
        with self._lock:
            for name, (position, quaternion) in poses.items():
                arm = self._arms[name]
                arm.position_m = [float(v) for v in position]
                arm.quaternion_wxyz = [float(v) for v in quaternion]
                # Update joints deterministically away from stow pose so interlocks reflect motion.
                arm.joints_rad = [
                    round(0.25 * math.sin(i + position[0] + position[1] + position[2]), 5)
                    for i in range(len(arm.joints_rad))
                ]
            for name, opening in grippers.items():
                g = self._grippers[name]
                g.opening = float(opening)
                g.opening_m = round(g.opening * self._gripper_max_opening(name), 5)
            return MotionExecutionReport(
                execution_status="completed",
                execution_outcome="partial",
                stop_confirmed=True,
                requires_operator_recovery=False,
                stop_reason="reached",
                elapsed_s=0.35,
                diagnostics={"arms": list(poses), "grippers": list(grippers)},
            )

    def execute_arm_joints(
        self,
        *,
        arm_name: str,
        joints_rad: list[float],
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport:
        with self._lock:
            arm = self._arms[arm_name]
            arm.joints_rad = [float(v) for v in joints_rad]
            return MotionExecutionReport(
                execution_status="completed",
                execution_outcome="partial",
                stop_confirmed=True,
                requires_operator_recovery=False,
                stop_reason="reached",
                elapsed_s=min(duration_s, 0.35),
                diagnostics={"arm": arm_name},
            )

    def execute_grippers(
        self,
        *,
        openings: dict[str, float],
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport:
        with self._lock:
            for name, opening in openings.items():
                g = self._grippers[name]
                g.opening = float(opening)
                g.opening_m = round(g.opening * self._gripper_max_opening(name), 5)
            return MotionExecutionReport(
                execution_status="completed",
                execution_outcome="partial",
                stop_confirmed=True,
                requires_operator_recovery=False,
                stop_reason="reached",
                elapsed_s=min(duration_s, 0.25),
                diagnostics={"grippers": openings},
            )

    def execute_operation(
        self,
        *,
        device: str,
        operation: str,
        duration_s: float,
        cancel_event: threading.Event,
    ) -> MotionExecutionReport:
        with self._lock:
            if operation == "fold":
                self._torso.height_m = self.profile.torso.folded_height_m
                self._torso.fold_angle_rad = self.profile.torso.folded_angle_rad
                self._torso.folded = True
            elif operation == "unfold":
                self._torso.height_m = self.profile.torso.home_height_m
                self._torso.fold_angle_rad = self.profile.torso.unfolded_angle_rad
                self._torso.folded = False
            elif operation == "home":
                self._torso.height_m = self.profile.torso.home_height_m
                self._torso.fold_angle_rad = self.profile.torso.unfolded_angle_rad
                self._torso.waist_yaw_rad = 0.0
                self._torso.folded = False
                for arm_cfg in self.profile.arms:
                    pos, quat = _default_arm_pose(arm_cfg.name)
                    self._arms[arm_cfg.name].position_m = pos
                    self._arms[arm_cfg.name].quaternion_wxyz = quat
                    self._arms[arm_cfg.name].joints_rad = list(arm_cfg.home_joints_rad)
                for g in self._grippers.values():
                    g.opening = 1.0
                    g.opening_m = self._gripper_max_opening(g.name)
            return MotionExecutionReport(
                execution_status="completed",
                execution_outcome="partial",
                stop_confirmed=True,
                requires_operator_recovery=False,
                stop_reason=f"{operation}_completed",
                elapsed_s=min(duration_s, 0.3),
                diagnostics={"device": device, "operation": operation},
            )

    def emergency_stop(self, device: str) -> dict[str, Any]:
        with self._lock:
            self._base.vx_m_s = 0.0
            self._base.vy_m_s = 0.0
            self._base.wz_rad_s = 0.0
            return {
                "accepted": True,
                "device": device,
                "stop_confirmed": True,
                "estop_active": self._safety.estop_active,
            }

    def clear_estop(self) -> dict[str, Any]:
        with self._lock:
            self._safety.estop_active = False
            self._safety.operator_recovery_required = False
            self._safety.fault_codes = [c for c in self._safety.fault_codes if c != "HW_ESTOP"]
            return {"cleared": True}

    def _gripper_max_opening(self, name: str) -> float:
        for cfg in self.profile.grippers:
            if cfg.name == name:
                return cfg.max_opening_m
        return 0.09

    def capture_frames(
        self,
        cameras: list[str],
        *,
        calibration: dict[str, Any],
        include_depth: bool,
        include_calibration: bool,
    ) -> dict[str, CameraFrame]:
        snap = self.read_telemetry()
        cam_configs = {cam.name: cam for cam in self.profile.cameras}
        cal_cams = calibration.get("cameras", {})
        frames: dict[str, CameraFrame] = {}
        palette = {
            "head": (22, 34, 52),
            "front_nav": (24, 46, 40),
            "left_wrist": (44, 28, 52),
            "right_wrist": (52, 34, 24),
        }
        for name in cameras:
            cfg = cam_configs[name]
            bg = palette.get(name, (30, 34, 40))
            image = Image.new("RGB", (cfg.width, cfg.height), bg)
            draw = ImageDraw.Draw(image)
            # Subtle horizon grid so live updates are clearly visible in the Web viewer.
            for x in range(0, cfg.width, 64):
                draw.line([(x, 0), (x, cfg.height)], fill=(bg[0] + 18, bg[1] + 22, bg[2] + 28), width=1)
            for y in range(0, cfg.height, 64):
                draw.line([(0, y), (cfg.width, y)], fill=(bg[0] + 18, bg[1] + 22, bg[2] + 28), width=1)
            # Draw simple target markers representing robot base/workspace state.
            cx = int(cfg.width / 2 + max(-120, min(120, snap.base.y_m * 40)))
            cy = int(cfg.height / 2 + max(-90, min(90, (0.85 - snap.torso.height_m) * 140)))
            draw.ellipse((cx - 28, cy - 28, cx + 28, cy + 28), outline=(96, 165, 250), width=3)
            draw.text((20, 20), f"MOCK CAMERA: {name.upper()} ({cfg.role})", fill=(226, 232, 240))
            draw.text(
                (20, 48),
                f"Base: x={snap.base.x_m:.2f}m y={snap.base.y_m:.2f}m yaw={snap.base.yaw_rad:.2f}rad",
                fill=(148, 163, 184),
            )
            draw.text(
                (20, 72),
                f"Torso: h={snap.torso.height_m:.2f}m fold={snap.torso.fold_angle_rad:.2f}rad "
                f"({'FOLDED' if snap.torso.folded else 'OPEN'})",
                fill=(148, 163, 184),
            )
            draw.text(
                (20, 96),
                f"Safety: estop={snap.safety.estop_active} obstacle={snap.safety.obstacle_stop_active} "
                f"bat={snap.safety.battery_pct:.1f}%",
                fill=(248, 113, 113) if snap.safety.estop_active else (52, 211, 153),
            )
            rgb = np.asarray(image, dtype=np.uint8)
            depth = None
            if include_depth and cfg.has_depth:
                depth = np.full((cfg.height, cfg.width), 1.25, dtype=np.float32)
            intrinsic_k = None
            extrinsic = None
            if include_calibration and cfg.has_calibration:
                cal = cal_cams.get(name, {})
                raw_k = cfg.intrinsic_K or cal.get("intrinsic_K") or [
                    [600.0, 0.0, cfg.width / 2.0],
                    [0.0, 600.0, cfg.height / 2.0],
                    [0.0, 0.0, 1.0],
                ]
                raw_t = cfg.T_mount_from_optical or cal.get("T_parent_from_optical") or [
                    [0.0, 0.0, 1.0, 0.1],
                    [-1.0, 0.0, 0.0, 0.0],
                    [0.0, -1.0, 0.0, snap.torso.height_m],
                    [0.0, 0.0, 0.0, 1.0],
                ]
                intrinsic_k = np.asarray(raw_k, dtype=np.float64)
                extrinsic = np.asarray(raw_t, dtype=np.float64)
            frames[name] = CameraFrame(
                rgb=rgb,
                depth_m=depth,
                intrinsic_K=intrinsic_k,
                T_world_from_optical=extrinsic,
                calibration={"frame": "base_link", "source": "mock_placeholder"}
                if include_calibration and cfg.has_calibration
                else None,
            )
        return frames


class Ros2BridgeStub:
    """ROS 2 bridge skeleton for the real wheeled folding dual-arm robot.

    TODO (implement once robot ROS 2 interfaces are confirmed):
      - Subscribe: <ns>/odom (nav_msgs/Odometry), /tf, <ns>/joint_states (sensor_msgs/JointState),
        <ns>/safety_status (custom msg), and camera RGB/Depth/CameraInfo topics.
      - Publish: <ns>/cmd_vel (geometry_msgs/Twist) through a safety collision monitor + watchdog.
      - Action client: /navigate_to_pose (nav2_msgs/action/NavigateToPose).
      - Services/Actions: torso lift/fold controller, dual-arm trajectory/IK controller,
        gripper/hand controller, hardware E-Stop service.
    """

    def __init__(self, profile: RobotProfileConfig):
        self.profile = profile

    def _missing(self, operation: str) -> None:
        raise NotImplementedError(
            f"Ros2BridgeStub.{operation} requires real robot ROS 2 topics/actions/services. "
            "Use bridge mode 'mock' for offline/5880 testing, or complete the TODO items in "
            "docs/wheeled_folding_dual_arm_specs_checklist.md."
        )

    def connect(self) -> None:
        self._missing("connect")

    def close(self) -> None:
        pass

    def read_telemetry(self) -> RobotTelemetrySnapshot:
        self._missing("read_telemetry")
        raise AssertionError("unreachable")

    def execute_base_velocity(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_base_velocity")
        raise AssertionError("unreachable")

    def execute_navigation_goal(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_navigation_goal")
        raise AssertionError("unreachable")

    def execute_torso_targets(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_torso_targets")
        raise AssertionError("unreachable")

    def execute_arm_poses(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_arm_poses")
        raise AssertionError("unreachable")

    def execute_arm_joints(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_arm_joints")
        raise AssertionError("unreachable")

    def execute_grippers(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_grippers")
        raise AssertionError("unreachable")

    def execute_operation(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_operation")
        raise AssertionError("unreachable")

    def emergency_stop(self, device: str) -> dict[str, Any]:
        self._missing("emergency_stop")
        raise AssertionError("unreachable")

    def clear_estop(self) -> dict[str, Any]:
        self._missing("clear_estop")
        raise AssertionError("unreachable")

    def capture_frames(self, *args: Any, **kwargs: Any) -> dict[str, CameraFrame]:
        self._missing("capture_frames")
        raise AssertionError("unreachable")


class SdkBridgeStub:
    """Vendor SDK / WebSocket / gRPC bridge skeleton for the real robot.

    TODO (implement once vendor SDK protocol and payload schemas are supplied):
      - Establish authenticated control lease & heartbeat watchdog.
      - Map vendor telemetry frames to RobotTelemetrySnapshot.
      - Map bounded velocity, navigation, torso, dual-arm, gripper, and E-Stop RPCs.
    """

    def __init__(self, profile: RobotProfileConfig):
        self.profile = profile

    def _missing(self, operation: str) -> None:
        raise NotImplementedError(
            f"SdkBridgeStub.{operation} requires vendor SDK documentation and endpoint details. "
            "Use bridge mode 'mock' for offline/5880 testing, or complete the TODO items in "
            "docs/wheeled_folding_dual_arm_specs_checklist.md."
        )

    def connect(self) -> None:
        self._missing("connect")

    def close(self) -> None:
        pass

    def read_telemetry(self) -> RobotTelemetrySnapshot:
        self._missing("read_telemetry")
        raise AssertionError("unreachable")

    def execute_base_velocity(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_base_velocity")
        raise AssertionError("unreachable")

    def execute_navigation_goal(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_navigation_goal")
        raise AssertionError("unreachable")

    def execute_torso_targets(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_torso_targets")
        raise AssertionError("unreachable")

    def execute_arm_poses(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_arm_poses")
        raise AssertionError("unreachable")

    def execute_arm_joints(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_arm_joints")
        raise AssertionError("unreachable")

    def execute_grippers(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_grippers")
        raise AssertionError("unreachable")

    def execute_operation(self, **kwargs: Any) -> MotionExecutionReport:
        self._missing("execute_operation")
        raise AssertionError("unreachable")

    def emergency_stop(self, device: str) -> dict[str, Any]:
        self._missing("emergency_stop")
        raise AssertionError("unreachable")

    def clear_estop(self) -> dict[str, Any]:
        self._missing("clear_estop")
        raise AssertionError("unreachable")

    def capture_frames(self, *args: Any, **kwargs: Any) -> dict[str, CameraFrame]:
        self._missing("capture_frames")
        raise AssertionError("unreachable")


def build_bridge(profile: RobotProfileConfig) -> RobotHardwareBridge:
    """Instantiate the configured communication bridge without importing optional hardware SDKs."""
    if profile.bridge.mode == "mock":
        return MockHardwareBridge(profile)
    if profile.bridge.mode == "ros2":
        return Ros2BridgeStub(profile)
    if profile.bridge.mode == "sdk":
        return SdkBridgeStub(profile)
    raise ValueError(f"Unsupported bridge mode: {profile.bridge.mode!r}")
