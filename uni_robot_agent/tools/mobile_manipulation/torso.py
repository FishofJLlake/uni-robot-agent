"""Shared folding/lifting torso tool provider over the devices-2 protocol."""

from __future__ import annotations

from typing import Any

from uni_robot_agent.context.prompt import PromptContribution
from uni_robot_agent.execution.scheduler import ToolExecutionPolicy
from uni_robot_agent.services.environment.contracts import RequestRejected
from uni_robot_agent.services.environment.device_contracts import (
    BodyHeightTarget,
    CoordinatedControlStep,
    DeviceOperation,
    DeviceRequest,
    JointPositionTarget,
)
from uni_robot_agent.tools.mobile_manipulation.common import (
    action_outcome_from_reply,
    attach_post_action_observation,
    devices_by_kind,
)
from uni_robot_agent.tools.toolkit import (
    ToolOutput,
    ToolProvider,
    ToolSpec,
    bind_tools,
    schema,
)


def tool_policies() -> dict[str, ToolExecutionPolicy]:
    return {
        "set_torso_posture": ToolExecutionPolicy(
            resource_key="episode",
            return_mode="background",
            concurrency="exclusive",
            mutates_world=True,
        ),
    }


class FoldingTorsoTools(ToolProvider):
    """Control lifting height, folding joint, waist yaw, and fold/unfold/home presets."""

    provider_id = "folding_torso"

    def __init__(self, episode: Any):
        self.episode = episode
        bodies = devices_by_kind(episode, "body")
        if not bodies:
            raise ValueError("FoldingTorsoTools requires a declared device with kind='body'")
        self.body = bodies[0]
        meta = self.body.metadata
        self.height_min = float(meta.get("min_height_m", 0.35))
        self.height_max = float(meta.get("max_height_m", 1.25))
        self.joint_limits = dict(zip(self.body.joint_names, self.body.joint_limits))
        self.fold_joint = meta.get("fold_joint_name")
        self.waist_joint = meta.get("waist_joint_name")

    def _specs(self) -> list[ToolSpec]:
        properties: dict[str, Any] = {
            "height_m": {
                "type": "number",
                "minimum": self.height_min,
                "maximum": self.height_max,
                "description": "Target torso lift height in metres.",
            },
            "preset": {
                "type": "string",
                "enum": ["home", "fold", "unfold", "hold"],
                "description": "Named posture operation; do not combine with explicit numeric targets.",
            },
            "duration_s": {
                "type": "number",
                "exclusiveMinimum": 0.0,
                "maximum": 20.0,
                "default": 2.0,
            },
        }
        if self.fold_joint and self.fold_joint in self.joint_limits:
            lo, hi = self.joint_limits[self.fold_joint]
            properties["fold_angle_rad"] = {
                "type": "number",
                "minimum": lo,
                "maximum": hi,
                "description": f"Target angle (rad) for folding joint '{self.fold_joint}'.",
            }
        if self.waist_joint and self.waist_joint in self.joint_limits:
            lo, hi = self.joint_limits[self.waist_joint]
            properties["waist_yaw_rad"] = {
                "type": "number",
                "minimum": lo,
                "maximum": hi,
                "description": f"Target yaw angle (rad) for waist joint '{self.waist_joint}'.",
            }
        return [
            ToolSpec(
                "set_torso_posture",
                (
                    "Adjust the folding/lifting torso height, folding joint, waist yaw, or invoke a named "
                    "posture preset ('home', 'fold', 'unfold', 'hold'). Hardware interlocks require the base "
                    "to be stationary and dual arms stowed before folding."
                ),
                schema(properties, ()),
            )
        ]

    @property
    def prompt_contributions(self) -> tuple[PromptContribution, ...]:
        return (
            PromptContribution(
                system=(
                    "Torso operation label: set_torso_posture. "
                    f"Lift height range: [{self.height_min:g}, {self.height_max:g}] m. "
                    "Stow both arms and stop the base before requesting preset='fold'."
                ),
                source="tools/mobile_manipulation/torso",
            ),
        )

    def get_tools(self):
        return bind_tools(
            self._specs(),
            provider_id=self.provider_id,
            handlers={"set_torso_posture": self.set_torso_posture},
            invoke=self.episode.invoke,
        )

    def set_torso_posture(
        self,
        height_m: float | None = None,
        fold_angle_rad: float | None = None,
        waist_yaw_rad: float | None = None,
        preset: str | None = None,
        duration_s: float = 2.0,
    ) -> ToolOutput:
        self.episode.require_active()
        has_numeric = any(value is not None for value in (height_m, fold_angle_rad, waist_yaw_rad))
        if preset is not None and has_numeric:
            raise RequestRejected("Supply either preset or explicit torso targets, not both")
        if preset is None and not has_numeric:
            raise RequestRejected("Provide preset or at least one torso target")

        if preset is not None:
            command = DeviceOperation(device=self.body.name, operation=preset, duration_s=duration_s)
        else:
            heights = {}
            joints: dict[str, dict[str, JointPositionTarget]] = {}
            if height_m is not None:
                heights[self.body.name] = BodyHeightTarget(
                    frame=self.body.control_frame or "base_link",
                    height_m=height_m,
                )
            joint_targets: dict[str, JointPositionTarget] = {}
            if fold_angle_rad is not None:
                if not self.fold_joint:
                    raise RequestRejected("Body device does not declare a fold_joint_name")
                unit = self.body.joint_units.get(self.fold_joint, "rad")
                joint_targets[self.fold_joint] = JointPositionTarget(position=fold_angle_rad, unit=unit)
            if waist_yaw_rad is not None:
                if not self.waist_joint:
                    raise RequestRejected("Body device does not declare a waist_joint_name")
                unit = self.body.joint_units.get(self.waist_joint, "rad")
                joint_targets[self.waist_joint] = JointPositionTarget(position=waist_yaw_rad, unit=unit)
            if joint_targets:
                joints[self.body.name] = joint_targets
            command = CoordinatedControlStep(
                device=self.body.name,
                duration_s=duration_s,
                heights=heights,
                joints=joints,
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
