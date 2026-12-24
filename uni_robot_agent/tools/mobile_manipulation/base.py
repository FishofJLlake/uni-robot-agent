"""Shared wheeled mobile-base tool provider over the devices-2 protocol."""

from __future__ import annotations

import math
from typing import Any

from uni_robot_agent.context.prompt import PromptContribution
from uni_robot_agent.execution.scheduler import ToolExecutionPolicy
from uni_robot_agent.services.environment.contracts import RequestRejected
from uni_robot_agent.services.environment.device_contracts import (
    BodyVelocityTarget,
    CoordinatedControlStep,
    DeviceRequest,
    NavigationGoal,
)
from uni_robot_agent.tools.mobile_manipulation.common import (
    action_outcome_from_reply,
    attach_post_action_observation,
    devices_by_kind,
)
from uni_robot_agent.tools.toolkit import (
    ActionOutcome,
    ToolOutput,
    ToolProvider,
    ToolSpec,
    bind_tools,
    schema,
)


def tool_policies() -> dict[str, ToolExecutionPolicy]:
    return {
        "drive_relative": ToolExecutionPolicy(
            resource_key="episode",
            return_mode="background",
            concurrency="exclusive",
            mutates_world=True,
        ),
        "navigate_to": ToolExecutionPolicy(
            resource_key="episode",
            return_mode="background",
            concurrency="exclusive",
            mutates_world=True,
        ),
        "stop_base": ToolExecutionPolicy(
            resource_key="interrupt",
            return_mode="immediate",
            concurrency="parallel",
            mutates_world=False,
        ),
    }


class MobileBaseTools(ToolProvider):
    """Expose bounded wheeled-base locomotion, navigation goals, and independent stop."""

    provider_id = "mobile_base"

    def __init__(self, episode: Any):
        self.episode = episode
        bases = devices_by_kind(episode, "base")
        if not bases:
            raise ValueError("MobileBaseTools requires a declared device with kind='base'")
        self.base = bases[0]
        meta = self.base.metadata
        self.max_vx = float(meta.get("max_vx_m_s", 0.5))
        self.max_vy = float(meta.get("max_vy_m_s", 0.0))
        self.max_wz = float(meta.get("max_wz_rad_s", 0.8))
        self.max_segment_s = float(
            episode.description.environment.metadata.get("max_segment_duration_s", 2.0)
        )
        self.max_distance_m = float(meta.get("max_relative_distance_m", 5.0))
        self.capabilities = set(self.base.capabilities)

    def _specs(self) -> list[ToolSpec]:
        specs = [
            ToolSpec(
                "drive_relative",
                (
                    "Drive the wheeled mobile base by a bounded relative displacement in the base frame "
                    f"({self.base.control_frame or 'base_link'}). Sends bounded velocity segments sequentially, "
                    "checking progress and stopping early on obstacle stop, stall, or cancellation. "
                    f"Hardware limits: |vx| <= {self.max_vx:g} m/s, |vy| <= {self.max_vy:g} m/s, "
                    f"|wz| <= {self.max_wz:g} rad/s. Returns measured displacement, stop reason, "
                    "stop_confirmed, and fresh RGB observations."
                ),
                schema(
                    {
                        "forward_m": {
                            "type": "number",
                            "minimum": -self.max_distance_m,
                            "maximum": self.max_distance_m,
                            "default": 0.0,
                        },
                        "lateral_m": {
                            "type": "number",
                            "minimum": -self.max_distance_m if self.max_vy > 0 else 0.0,
                            "maximum": self.max_distance_m if self.max_vy > 0 else 0.0,
                            "default": 0.0,
                        },
                        "yaw_rad": {
                            "type": "number",
                            "minimum": -math.pi * 2,
                            "maximum": math.pi * 2,
                            "default": 0.0,
                        },
                        "max_speed_m_s": {
                            "type": "number",
                            "exclusiveMinimum": 0.0,
                            "maximum": self.max_vx,
                            "default": min(0.3, self.max_vx),
                        },
                        "max_yaw_rate_rad_s": {
                            "type": "number",
                            "exclusiveMinimum": 0.0,
                            "maximum": self.max_wz,
                            "default": min(0.5, self.max_wz),
                        },
                    },
                    (),
                ),
            ),
            ToolSpec(
                "stop_base",
                (
                    "Issue an immediate base stop through the independent /interrupts channel without "
                    "waiting behind the active motion queue. Does not clear a hardware E-Stop latch."
                ),
                schema({}, ()),
                readonly=False,
            ),
        ]
        if "navigation_goal" in self.capabilities:
            specs.insert(
                1,
                ToolSpec(
                    "navigate_to",
                    (
                        "Delegate a planar navigation goal (x_m, y_m, yaw_rad) to the robot's onboard "
                        "navigation and obstacle-avoidance stack. Prefer frame='map' for global navigation "
                        "before switching to base_link manipulation coordinates once stationary."
                    ),
                    schema(
                        {
                            "x_m": {"type": "number"},
                            "y_m": {"type": "number"},
                            "yaw_rad": {"type": "number", "default": 0.0},
                            "frame": {
                                "type": "string",
                                "enum": ["map", "odom", "base_link"],
                                "default": "map",
                            },
                            "max_linear_m_s": {
                                "type": "number",
                                "exclusiveMinimum": 0.0,
                                "maximum": self.max_vx,
                                "default": min(0.4, self.max_vx),
                            },
                            "max_angular_rad_s": {
                                "type": "number",
                                "exclusiveMinimum": 0.0,
                                "maximum": self.max_wz,
                                "default": min(0.6, self.max_wz),
                            },
                            "timeout_s": {
                                "type": "number",
                                "exclusiveMinimum": 0.0,
                                "maximum": 180.0,
                                "default": 30.0,
                            },
                        },
                        ("x_m", "y_m"),
                    ),
                ),
            )
        return specs

    @property
    def prompt_contributions(self) -> tuple[PromptContribution, ...]:
        names = [spec.name for spec in self._specs()]
        return (
            PromptContribution(
                system=(
                    "Mobile base operation labels (not fixed callable names): "
                    + ", ".join(names)
                    + ". Wait for navigation completion and inspect fresh observations before arm manipulation. "
                    "stop_base uses the independent interrupt path; a software stop is not a hardware E-Stop."
                ),
                source="tools/mobile_manipulation/base",
            ),
        )

    def get_tools(self):
        return bind_tools(
            self._specs(),
            provider_id=self.provider_id,
            handlers={
                "drive_relative": self.drive_relative,
                "navigate_to": self.navigate_to,
                "stop_base": self.stop_base,
            },
            invoke=self.episode.invoke,
        )

    def _velocity_segment(self, vx: float, vy: float, wz: float, duration_s: float):
        command = CoordinatedControlStep(
            device=self.base.name,
            duration_s=duration_s,
            velocities={
                self.base.name: BodyVelocityTarget(
                    frame=self.base.control_frame or "base_link",
                    linear_m_s=[vx, vy, 0.0],
                    angular_rad_s=[0.0, 0.0, wz],
                )
            },
        )
        return self.episode.env.device_step(
            DeviceRequest(
                command=command,
                expected_state_version=self.episode.state.state_version,
            )
        )

    def drive_relative(
        self,
        forward_m: float = 0.0,
        lateral_m: float = 0.0,
        yaw_rad: float = 0.0,
        max_speed_m_s: float | None = None,
        max_yaw_rate_rad_s: float | None = None,
    ) -> ToolOutput:
        self.episode.require_active()
        if abs(lateral_m) > 1e-9 and self.max_vy <= 0.0:
            raise RequestRejected("This wheeled base does not support lateral (holonomic) motion")
        distance = math.hypot(forward_m, lateral_m)
        if distance < 1e-6 and abs(yaw_rad) < 1e-6:
            return ToolOutput(
                extra={"segments_executed": 0, "stop_reason": "zero_displacement", "completed": True},
                action=ActionOutcome(complete=True, executed="none", stopped=True),
            )
        speed = min(self.max_vx, max_speed_m_s if max_speed_m_s is not None else min(0.3, self.max_vx))
        yaw_rate = min(
            self.max_wz,
            max_yaw_rate_rad_s if max_yaw_rate_rad_s is not None else min(0.5, self.max_wz),
        )
        segments: list[tuple[float, float, float, float]] = []
        if abs(yaw_rad) >= 1e-6:
            total_turn_s = abs(yaw_rad) / yaw_rate
            remaining = total_turn_s
            wz = math.copysign(yaw_rate, yaw_rad)
            while remaining > 1e-6:
                dt = min(self.max_segment_s, remaining)
                segments.append((0.0, 0.0, wz, dt))
                remaining -= dt
        if distance >= 1e-6:
            total_drive_s = distance / speed
            vx = (forward_m / distance) * speed
            vy = (lateral_m / distance) * speed
            remaining = total_drive_s
            while remaining > 1e-6:
                dt = min(self.max_segment_s, remaining)
                segments.append((vx, vy, 0.0, dt))
                remaining -= dt

        last_reply = None
        total_travel_m = 0.0
        total_yaw_rad = 0.0
        executed_segments = 0
        for vx, vy, wz, dt in segments:
            reply = self._velocity_segment(vx, vy, wz, dt)
            self.episode.publish(reply)
            last_reply = reply
            executed_segments += 1
            fb = reply.feedback
            total_travel_m += float(fb.get("measured_travel_m", 0.0))
            total_yaw_rad += float(fb.get("measured_yaw_rad", 0.0))
            if reply.execution_status != "completed" or fb.get("requires_operator_recovery"):
                break

        assert last_reply is not None
        outcome = action_outcome_from_reply(self.episode, last_reply)
        extra, images = attach_post_action_observation(self.episode, last_reply)
        extra.update(
            {
                "segments_executed": executed_segments,
                "segments_planned": len(segments),
                "measured_travel_m": round(total_travel_m, 5),
                "measured_yaw_rad": round(total_yaw_rad, 5),
                "stop_reason": last_reply.feedback.get("stop_reason", last_reply.execution_status),
            }
        )
        ok = outcome.complete and not outcome.operator_required
        return ToolOutput(
            success=ok,
            error=None if ok else str(last_reply.feedback.get("error") or extra["stop_reason"]),
            extra=extra,
            images=images,
            action=outcome,
        )

    def navigate_to(
        self,
        x_m: float,
        y_m: float,
        yaw_rad: float = 0.0,
        frame: str = "map",
        max_linear_m_s: float | None = None,
        max_angular_rad_s: float | None = None,
        timeout_s: float = 30.0,
    ) -> ToolOutput:
        self.episode.require_active()
        command = NavigationGoal(
            device=self.base.name,
            frame=frame,
            x_m=x_m,
            y_m=y_m,
            yaw_rad=yaw_rad,
            max_linear_m_s=max_linear_m_s if max_linear_m_s is not None else min(0.4, self.max_vx),
            max_angular_rad_s=max_angular_rad_s if max_angular_rad_s is not None else min(0.6, self.max_wz),
            timeout_s=timeout_s,
        )
        reply = self.episode.env.device_step(
            DeviceRequest(
                command=command,
                expected_state_version=self.episode.state.state_version,
            )
        )
        self.episode.publish(reply)
        outcome = action_outcome_from_reply(self.episode, reply)
        extra, images = attach_post_action_observation(self.episode, reply)
        extra["stop_reason"] = reply.feedback.get("stop_reason", reply.execution_status)
        ok = outcome.complete and not outcome.operator_required
        return ToolOutput(
            success=ok,
            error=None if ok else str(reply.feedback.get("error") or extra["stop_reason"]),
            extra=extra,
            images=images,
            action=outcome,
        )

    def stop_base(self) -> ToolOutput:
        receipt = self.episode.env.interrupt_device(self.base.name)
        feedback = receipt.get("feedback", {})
        stop_confirmed = feedback.get("stop_confirmed")
        return ToolOutput(
            success=receipt.get("status") == "completed",
            extra={
                "interrupt_receipt": receipt,
                "stop_confirmed": stop_confirmed,
            },
        )
