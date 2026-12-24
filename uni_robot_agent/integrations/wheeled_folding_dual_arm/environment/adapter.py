"""DeviceBackend adapter for the wheeled folding dual-arm robot."""

from __future__ import annotations

import threading
import time
from typing import Any

from uni_robot_agent.services.environment.contracts import CameraDescription, RequestRejected
from uni_robot_agent.services.environment.device_contracts import (
    CoordinatedControlStep,
    CoordinatedDeviceStep,
    DeviceDescription,
    DeviceEnvironmentDescription,
    DeviceOperation,
    DeviceState,
    JointSegment,
    NavigationGoal,
    PoseSegment,
)
from uni_robot_agent.services.environment.snapshots import CapturedObservation

from .bridge import MotionExecutionReport, RobotHardwareBridge
from ..config import RobotProfileConfig, load_calibration_template
from .safety import SafetyGuard
from .state import StateAggregator


class WheeledFoldingDualArmAdapter:
    """Adapt a RobotHardwareBridge into the shared devices-2 EnvironmentService contract."""

    def __init__(
        self,
        profile: RobotProfileConfig,
        bridge: RobotHardwareBridge,
        *,
        episode_id: str,
        calibration: dict[str, Any] | None = None,
        enable_depth: bool = True,
        enable_calibration: bool = True,
    ):
        self.profile = profile
        self.bridge = bridge
        self.episode_id = episode_id
        self.calibration = calibration if calibration is not None else load_calibration_template()
        self.enable_depth = enable_depth
        self.enable_calibration = enable_calibration
        if not self.enable_calibration and self.enable_depth:
            raise ValueError("Disabling camera calibration requires disabling depth")
        self.safety = SafetyGuard(profile)
        self.aggregator = StateAggregator(self.safety)
        self.state_version = 0
        self.completed_commands = 0
        self.finished = False
        self.description = self._build_description()

    def _build_description(self) -> DeviceEnvironmentDescription:
        base = self.profile.base
        torso = self.profile.torso
        base_caps = ["body_velocity"]
        if base.supports_navigation_goal:
            base_caps.append("navigation_goal")
        devices: list[DeviceDescription] = [
            DeviceDescription(
                name="base",
                kind="base",
                control_frame=base.control_frame,
                capabilities=base_caps,
                metadata={
                    "drive_type": base.drive_type,
                    "footprint_m": list(base.footprint_m),
                    "max_vx_m_s": base.max_vx_m_s,
                    "max_vy_m_s": base.max_vy_m_s,
                    "max_wz_rad_s": base.max_wz_rad_s,
                    "max_relative_distance_m": base.max_relative_distance_m,
                    "safe_travel_torso_height_m": self.profile.safety.safe_travel_torso_height_m,
                    "elevated_torso_max_vx_m_s": self.profile.safety.elevated_torso_max_vx_m_s,
                },
            ),
            DeviceDescription(
                name=torso.name,
                kind="body",
                control_frame=torso.control_frame,
                joint_names=[torso.lift_joint_name, torso.fold_joint_name, torso.waist_joint_name],
                joint_units={
                    torso.lift_joint_name: "m",
                    torso.fold_joint_name: "rad",
                    torso.waist_joint_name: "rad",
                },
                joint_limits=[
                    (torso.min_height_m, torso.max_height_m),
                    torso.fold_angle_limits_rad,
                    torso.waist_yaw_limits_rad,
                ],
                home=[torso.home_height_m, torso.unfolded_angle_rad, 0.0],
                capabilities=["body_height", "folding", "waist_yaw"],
                metadata={
                    "min_height_m": torso.min_height_m,
                    "max_height_m": torso.max_height_m,
                    "home_height_m": torso.home_height_m,
                    "folded_height_m": torso.folded_height_m,
                    "fold_joint_name": torso.fold_joint_name,
                    "waist_joint_name": torso.waist_joint_name,
                },
            ),
            DeviceDescription(
                name="assembly",
                kind="assembly",
                control_frame="base_link",
                capabilities=["coordinated_step", "home", "fold", "unfold", "hold"],
                metadata={
                    "members": [
                        "base",
                        torso.name,
                        *(arm.name for arm in self.profile.arms),
                        *(gripper.name for gripper in self.profile.grippers),
                    ],
                },
            ),
        ]
        for arm in self.profile.arms:
            devices.append(
                DeviceDescription(
                    name=arm.name,
                    kind="arm",
                    control_frame=arm.control_frame,
                    joint_names=list(arm.joint_names),
                    joint_units={name: "rad" for name in arm.joint_names},
                    joint_limits=list(arm.joint_limits_rad),
                    home=list(arm.home_joints_rad),
                    capabilities=["cartesian_pose", "joint_position"],
                    metadata={
                        "stow_joints_rad": list(arm.stow_joints_rad),
                        "workspace_min_m": list(arm.workspace_min_m),
                        "workspace_max_m": list(arm.workspace_max_m),
                        "rotation_radius_m": arm.rotation_radius_m,
                    },
                )
            )
        for gripper in self.profile.grippers:
            devices.append(
                DeviceDescription(
                    name=gripper.name,
                    kind="hand",
                    joint_names=list(gripper.joint_names),
                    joint_units={name: "m" for name in gripper.joint_names},
                    joint_limits=list(gripper.joint_limits),
                    capabilities=["opening_control"],
                    metadata={
                        "effector_type": gripper.effector_type,
                        "max_opening_m": gripper.max_opening_m,
                        "grasp_site_description": gripper.grasp_site_description,
                    },
                )
            )
        cameras = [
            CameraDescription(
                name=cam.name,
                role=cam.role,
                has_depth=self.enable_depth and cam.has_depth,
                has_calibration=self.enable_calibration and cam.has_calibration,
            )
            for cam in self.profile.cameras
        ]
        return DeviceEnvironmentDescription(
            world_frame=base.world_frame,
            devices=devices,
            cameras=cameras,
            metadata={
                "robot_id": self.profile.robot_id,
                "model_name": self.profile.model_name,
                "physical_hardware": self.profile.physical_hardware,
                "control_frequency_hz": base.control_frequency_hz,
                "max_segment_duration_s": base.max_segment_duration_s,
                "bridge_mode": self.profile.bridge.mode,
                "effector_types": [g.effector_type for g in self.profile.grippers],
                "robot_resources": [
                    {
                        "name": "robot_profile",
                        "description": "Wheeled folding dual-arm profile JSON (limits, joints, interlocks)",
                    },
                    {
                        "name": "camera_calibration",
                        "description": "Camera intrinsics and mount-to-optical calibration template JSON",
                    },
                ],
                "artifact_payloads": {
                    "robot_profile": self.profile.model_dump(mode="json"),
                    "camera_calibration": self.calibration,
                },
            },
        )

    def read_state(self) -> DeviceState:
        telemetry = self.bridge.read_telemetry()
        return self.aggregator.build_state(
            telemetry,
            state_version=self.state_version,
            completed_commands=self.completed_commands,
            ended=self.finished,
        )

    def validate_device(self, command: Any) -> None:
        if self.finished:
            raise RequestRejected("Episode has ended")
        telemetry = self.bridge.read_telemetry()
        if isinstance(command, CoordinatedControlStep):
            for name, vel in command.velocities.items():
                if name != "base":
                    raise RequestRejected(f"Unknown velocity target device: {name}")
                if vel.frame != self.profile.base.control_frame:
                    raise RequestRejected(
                        f"Base velocity must be expressed in '{self.profile.base.control_frame}'"
                    )
                vx, vy, vz = vel.linear_m_s
                rx, ry, wz = vel.angular_rad_s
                if abs(vz) > 1e-6 or abs(rx) > 1e-6 or abs(ry) > 1e-6:
                    raise RequestRejected("Planar wheeled base rejects vz, rx, and ry velocity components")
                self.safety.validate_base_velocity(
                    telemetry,
                    vx_m_s=vx,
                    vy_m_s=vy,
                    wz_rad_s=wz,
                    duration_s=command.duration_s,
                )
            height_m = None
            fold_angle = None
            waist_yaw = None
            if self.profile.torso.name in command.heights:
                height_m = command.heights[self.profile.torso.name].height_m
            torso_joints = command.joints.get(self.profile.torso.name, {})
            if self.profile.torso.fold_joint_name in torso_joints:
                fold_angle = torso_joints[self.profile.torso.fold_joint_name].position
            if self.profile.torso.waist_joint_name in torso_joints:
                waist_yaw = torso_joints[self.profile.torso.waist_joint_name].position
            if any(v is not None for v in (height_m, fold_angle, waist_yaw)):
                self.safety.validate_torso_targets(
                    telemetry,
                    height_m=height_m,
                    fold_angle_rad=fold_angle,
                    waist_yaw_rad=waist_yaw,
                )
            for name in command.joints:
                if name != self.profile.torso.name:
                    raise RequestRejected(f"Unsupported coordinated joint device: {name}")
            return

        if isinstance(command, NavigationGoal):
            if command.device != "base":
                raise RequestRejected("NavigationGoal must target device 'base'")
            self.safety.validate_navigation_goal(
                telemetry,
                max_linear_m_s=command.max_linear_m_s,
                max_angular_rad_s=command.max_angular_rad_s,
                timeout_s=command.timeout_s,
            )
            return

        if isinstance(command, CoordinatedDeviceStep):
            for arm_name, pose in command.poses.items():
                self.safety.validate_arm_pose(arm_name, list(pose.position), list(pose.quaternion))
            for dev_name, joint_map in command.joints.items():
                if dev_name in self.safety.grippers_by_name:
                    for value in joint_map.values():
                        self.safety.validate_gripper_opening(dev_name, float(value))
                else:
                    raise RequestRejected(f"Unsupported coordinated device joint target: {dev_name}")
            return

        if isinstance(command, JointSegment):
            if command.device in self.safety.arms_by_name:
                self.safety.validate_arm_joints(command.device, list(command.joint_positions_rad))
            elif command.device in self.safety.grippers_by_name:
                for value in command.joint_positions_rad:
                    self.safety.validate_gripper_opening(command.device, float(value))
            else:
                raise RequestRejected(f"Unsupported JointSegment device: {command.device}")
            return

        if isinstance(command, PoseSegment):
            if command.device not in self.safety.arms_by_name:
                raise RequestRejected(f"Unsupported PoseSegment device: {command.device}")
            if command.target is not None:
                self.safety.validate_arm_pose(
                    command.device,
                    list(command.target.position),
                    list(command.target.quaternion),
                )
            return

        if isinstance(command, DeviceOperation):
            if command.operation == "fold":
                self.safety.validate_fold_operation(telemetry)
            return

        raise RequestRejected(f"Unsupported device command type: {type(command).__name__}")

    def preview_device(self, command: Any) -> dict[str, Any]:
        self.safety.require_motion_allowed(self.bridge.read_telemetry())
        self.validate_device(command)
        return {"valid": True, "command_kind": command.kind, "device": command.device}

    def execute_device(self, command: Any, *, cancellation: threading.Event) -> dict[str, Any]:
        self.validate_device(command)
        telemetry = self.bridge.read_telemetry()
        if telemetry.safety.estop_active or telemetry.safety.operator_recovery_required:
            self.state_version += 1
            return {
                "execution_status": "rejected",
                "execution_outcome": "none",
                "stop_confirmed": True,
                "requires_operator_recovery": True,
                "stop_reason": (
                    "estop_active"
                    if telemetry.safety.estop_active
                    else "operator_recovery_required"
                ),
                "elapsed_s": 0.0,
                "measured_travel_m": 0.0,
                "measured_yaw_rad": 0.0,
                "error": "Hardware E-Stop or operator recovery latch is active",
                "diagnostics": {"fault_codes": list(telemetry.safety.fault_codes)},
            }
        report = self._dispatch(command, cancellation)
        self.state_version += 1
        if report.execution_status == "completed":
            self.completed_commands += 1
        return {
            "execution_status": report.execution_status,
            "execution_outcome": report.execution_outcome,
            "stop_confirmed": report.stop_confirmed,
            "requires_operator_recovery": report.requires_operator_recovery,
            "stop_reason": report.stop_reason,
            "elapsed_s": report.elapsed_s,
            "measured_travel_m": report.measured_travel_m,
            "measured_yaw_rad": report.measured_yaw_rad,
            **({"error": report.error} if report.error else {}),
            "diagnostics": report.diagnostics,
        }

    def _dispatch(self, command: Any, cancellation: threading.Event) -> MotionExecutionReport:
        if isinstance(command, CoordinatedControlStep):
            if "base" in command.velocities:
                vel = command.velocities["base"]
                return self.bridge.execute_base_velocity(
                    vx_m_s=vel.linear_m_s[0],
                    vy_m_s=vel.linear_m_s[1],
                    wz_rad_s=vel.angular_rad_s[2],
                    duration_s=command.duration_s,
                    cancel_event=cancellation,
                )
            height_m = (
                command.heights[self.profile.torso.name].height_m
                if self.profile.torso.name in command.heights
                else None
            )
            torso_joints = command.joints.get(self.profile.torso.name, {})
            fold_angle = (
                torso_joints[self.profile.torso.fold_joint_name].position
                if self.profile.torso.fold_joint_name in torso_joints
                else None
            )
            waist_yaw = (
                torso_joints[self.profile.torso.waist_joint_name].position
                if self.profile.torso.waist_joint_name in torso_joints
                else None
            )
            return self.bridge.execute_torso_targets(
                height_m=height_m,
                fold_angle_rad=fold_angle,
                waist_yaw_rad=waist_yaw,
                duration_s=command.duration_s,
                cancel_event=cancellation,
            )

        if isinstance(command, NavigationGoal):
            return self.bridge.execute_navigation_goal(
                frame=command.frame,
                x_m=command.x_m,
                y_m=command.y_m,
                yaw_rad=command.yaw_rad,
                max_linear_m_s=command.max_linear_m_s,
                max_angular_rad_s=command.max_angular_rad_s,
                timeout_s=command.timeout_s,
                cancel_event=cancellation,
            )

        if isinstance(command, CoordinatedDeviceStep):
            poses = {
                name: (list(pose.position), list(pose.quaternion))
                for name, pose in command.poses.items()
            }
            grippers = {
                name: float(next(iter(values.values())))
                for name, values in command.joints.items()
            }
            if poses:
                return self.bridge.execute_arm_poses(
                    poses=poses,
                    grippers=grippers,
                    cancel_event=cancellation,
                )
            return self.bridge.execute_grippers(
                openings=grippers,
                duration_s=1.0,
                cancel_event=cancellation,
            )

        if isinstance(command, JointSegment):
            if command.device in self.safety.arms_by_name:
                return self.bridge.execute_arm_joints(
                    arm_name=command.device,
                    joints_rad=list(command.joint_positions_rad),
                    duration_s=command.duration_s,
                    cancel_event=cancellation,
                )
            return self.bridge.execute_grippers(
                openings={command.device: float(command.joint_positions_rad[0])},
                duration_s=command.duration_s,
                cancel_event=cancellation,
            )

        if isinstance(command, PoseSegment):
            if command.target is None:
                telemetry = self.bridge.read_telemetry()
                arm = telemetry.arms[command.device]
                dx, dy, dz = command.translation_m or (0.0, 0.0, 0.0)
                pos = [arm.position_m[0] + dx, arm.position_m[1] + dy, arm.position_m[2] + dz]
                quat = list(arm.quaternion_wxyz)
                self.safety.validate_arm_pose(command.device, pos, quat)
            else:
                pos = list(command.target.position)
                quat = list(command.target.quaternion)
            return self.bridge.execute_arm_poses(
                poses={command.device: (pos, quat)},
                grippers={},
                cancel_event=cancellation,
            )

        if isinstance(command, DeviceOperation):
            return self.bridge.execute_operation(
                device=command.device,
                operation=command.operation,
                duration_s=command.duration_s,
                cancel_event=cancellation,
            )

        raise RequestRejected(f"Unsupported device command: {type(command).__name__}")

    def interrupt_device(self, device: str) -> dict[str, Any]:
        return self.bridge.emergency_stop(device)

    def capture(self, cameras: list[str] | None = None, *, high_resolution: bool = False) -> CapturedObservation:
        available = [cam.name for cam in self.profile.cameras]
        selected = available if cameras is None else cameras
        if not selected or not set(selected) <= set(available):
            raise RequestRejected(f"Unknown cameras requested: {selected}")
        frames = self.bridge.capture_frames(
            selected,
            calibration=self.calibration,
            include_depth=self.enable_depth,
            include_calibration=self.enable_calibration,
        )
        state = self.read_state()
        return CapturedObservation(
            episode_id=self.episode_id,
            state_version=state.state_version,
            captured_at=time.time(),
            state=state.model_dump(mode="json"),
            cameras=frames,
            terminated=self.finished,
        )

    def finish(self, reason: str, status: str | None = None) -> dict[str, Any]:
        self.finished = True
        self.bridge.emergency_stop("base")
        return {"task_success": None, "reason": reason, "status": status}

    def close(self) -> None:
        self.bridge.close()
