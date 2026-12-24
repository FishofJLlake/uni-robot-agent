"""Shared dual-arm and gripper/hand tool provider over the devices-2 protocol."""

from __future__ import annotations

from typing import Any

from uni_robot_agent.context.prompt import PromptContribution
from uni_robot_agent.execution.scheduler import ToolExecutionPolicy
from uni_robot_agent.services.environment.contracts import Pose, RequestRejected
from uni_robot_agent.services.environment.device_contracts import (
    CoordinatedDeviceStep,
    DeviceOperation,
    DeviceRequest,
    JointSegment,
)
from uni_robot_agent.tools.gripper.pose import rpy_to_quaternion
from uni_robot_agent.tools.mobile_manipulation.common import (
    action_outcome_from_reply,
    attach_post_action_observation,
    devices_by_kind,
    find_assembly_device,
    find_device,
)
from uni_robot_agent.tools.toolkit import (
    ToolOutput,
    ToolProvider,
    ToolSpec,
    bind_tools,
    schema,
)

POSE6 = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 6,
    "maxItems": 6,
    "description": "Target grasp-site pose [x,y,z,roll,pitch,yaw] in metres and fixed-axis XYZ radians.",
}


def tool_policies() -> dict[str, ToolExecutionPolicy]:
    return {
        name: ToolExecutionPolicy(
            resource_key="episode",
            return_mode="background",
            concurrency="exclusive",
            mutates_world=True,
        )
        for name in ("move_arms", "set_arm_joints", "set_grippers", "home_robot")
    }


class DualArmDeviceTools(ToolProvider):
    """Coordinate dual arms, grippers/hands, and posture operations over devices-2."""

    provider_id = "dual_arm_device"

    def __init__(self, episode: Any):
        self.episode = episode
        self.arms = devices_by_kind(episode, "arm")
        if not self.arms:
            raise ValueError("DualArmDeviceTools requires at least one declared device with kind='arm'")
        self.hands = devices_by_kind(episode, "hand")
        self.assembly = find_assembly_device(episode)
        self.arm_by_name = {arm.name: arm for arm in self.arms}
        self.hand_by_name = {hand.name: hand for hand in self.hands}
        self.all_names = [device.name for device in episode.description.environment.devices]

    def _specs(self) -> list[ToolSpec]:
        arm_names = list(self.arm_by_name)
        target_props: dict[str, Any] = {
            "arm": {"type": "string", "enum": arm_names},
            "pose": POSE6,
        }
        if self.hands:
            target_props["gripper"] = {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "description": "Optional normalized opening (0=closed, 1=open) for the matching arm gripper.",
            }
        specs = [
            ToolSpec(
                "move_arms",
                (
                    "Move one or more arms simultaneously to Cartesian poses [x,y,z,roll,pitch,yaw] "
                    "in metres and fixed-axis XYZ radians (converted internally to wxyz quaternions). "
                    "When manipulating at a table with a stationary base, poses are expressed in base_link "
                    "to avoid SLAM drift."
                ),
                schema(
                    {
                        "targets": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": len(arm_names),
                            "items": schema(target_props, ("arm", "pose")),
                        },
                        "max_step_m": {
                            "type": "number",
                            "exclusiveMinimum": 0.0,
                            "maximum": 0.2,
                            "default": 0.02,
                        },
                    },
                    ("targets",),
                ),
            ),
            ToolSpec(
                "set_arm_joints",
                (
                    "Command one arm directly in joint space (radians). Useful for stowing, unfolding, "
                    "or recovering near workspace boundaries."
                ),
                schema(
                    {
                        "arm": {"type": "string", "enum": arm_names},
                        "joints": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 1,
                        },
                        "duration_s": {
                            "type": "number",
                            "exclusiveMinimum": 0.0,
                            "maximum": 20.0,
                            "default": 2.0,
                        },
                    },
                    ("arm", "joints"),
                ),
            ),
            ToolSpec(
                "home_robot",
                (
                    "Run a named device operation ('home', 'fold', 'unfold', 'hold') on a declared device "
                    "or the full robot assembly."
                ),
                schema(
                    {
                        "device": {
                            "type": "string",
                            "enum": self.all_names,
                            "default": self.assembly.name if self.assembly else arm_names[0],
                        },
                        "operation": {
                            "type": "string",
                            "enum": ["home", "fold", "unfold", "hold"],
                            "default": "home",
                        },
                        "duration_s": {
                            "type": "number",
                            "exclusiveMinimum": 0.0,
                            "maximum": 20.0,
                            "default": 2.0,
                        },
                    },
                    (),
                ),
            ),
        ]
        if self.hands:
            specs.insert(
                2,
                ToolSpec(
                    "set_grippers",
                    (
                        "Set normalized opening (0=closed, 1=open) for one or more declared grippers or "
                        "end-effectors simultaneously."
                    ),
                    schema(
                        {
                            "targets": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": len(self.hands),
                                "items": schema(
                                    {
                                        "gripper": {"type": "string", "enum": list(self.hand_by_name)},
                                        "opening": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                                    },
                                    ("gripper", "opening"),
                                ),
                            },
                            "duration_s": {
                                "type": "number",
                                "exclusiveMinimum": 0.0,
                                "maximum": 10.0,
                                "default": 1.0,
                            },
                        },
                        ("targets",),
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
                    "Dual-arm device operation labels (not fixed callable names): "
                    + ", ".join(names)
                    + ". Pose inputs use [x,y,z,roll,pitch,yaw] (metres, fixed-axis XYZ radians). "
                    "Closure of a gripper does not prove object retention; inspect fresh camera images."
                ),
                source="tools/mobile_manipulation/arms",
            ),
        )

    def get_tools(self):
        return bind_tools(
            self._specs(),
            provider_id=self.provider_id,
            handlers={
                "move_arms": self.move_arms,
                "set_arm_joints": self.set_arm_joints,
                "set_grippers": self.set_grippers,
                "home_robot": self.home_robot,
            },
            invoke=self.episode.invoke,
        )

    def _finish_reply(self, reply: Any) -> ToolOutput:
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

    def _matching_hand_name(self, arm_name: str) -> str | None:
        prefix = arm_name.removesuffix("_arm")
        for candidate in (f"{prefix}_gripper", f"{prefix}_hand"):
            if candidate in self.hand_by_name:
                return candidate
        return None

    def move_arms(self, targets: list[dict[str, Any]], max_step_m: float = 0.02) -> ToolOutput:
        self.episode.require_active()
        seen = set()
        poses: dict[str, Pose] = {}
        joints: dict[str, dict[str, float]] = {}
        for item in targets:
            arm_name = item["arm"]
            if arm_name in seen:
                raise RequestRejected(f"Duplicate arm target: {arm_name}")
            seen.add(arm_name)
            raw = item["pose"]
            quat = rpy_to_quaternion(raw[3:6])
            poses[arm_name] = Pose(
                position=[float(raw[0]), float(raw[1]), float(raw[2])],
                quaternion=[float(q) for q in quat],
            )
            if "gripper" in item:
                hand_name = self._matching_hand_name(arm_name)
                if hand_name is None:
                    raise RequestRejected(f"Arm '{arm_name}' has no matching gripper device")
                hand_desc = self.hand_by_name[hand_name]
                if not hand_desc.joint_names:
                    raise RequestRejected(f"Gripper '{hand_name}' declares no joint_names")
                joints[hand_name] = {hand_desc.joint_names[0]: float(item["gripper"])}

        routing_device = self.assembly.name if self.assembly else next(iter(poses))
        command = CoordinatedDeviceStep(device=routing_device, poses=poses, joints=joints)
        reply = self.episode.env.device_step(
            DeviceRequest(
                command=command,
                expected_state_version=self.episode.state.state_version,
            )
        )
        return self._finish_reply(reply)

    def set_arm_joints(self, arm: str, joints: list[float], duration_s: float = 2.0) -> ToolOutput:
        self.episode.require_active()
        desc = self.arm_by_name.get(arm)
        if desc is None:
            raise RequestRejected(f"Unknown arm device: {arm}")
        if len(joints) != len(desc.joint_names):
            raise RequestRejected(
                f"Arm '{arm}' expects {len(desc.joint_names)} joint values, received {len(joints)}"
            )
        command = JointSegment(
            device=arm,
            joint_names=list(desc.joint_names),
            joint_positions_rad=[float(v) for v in joints],
            duration_s=duration_s,
        )
        reply = self.episode.env.device_step(
            DeviceRequest(
                command=command,
                expected_state_version=self.episode.state.state_version,
            )
        )
        return self._finish_reply(reply)

    def set_grippers(self, targets: list[dict[str, Any]], duration_s: float = 1.0) -> ToolOutput:
        self.episode.require_active()
        seen = set()
        joints: dict[str, dict[str, float]] = {}
        for item in targets:
            name = item["gripper"]
            if name in seen:
                raise RequestRejected(f"Duplicate gripper target: {name}")
            seen.add(name)
            desc = self.hand_by_name.get(name)
            if desc is None or not desc.joint_names:
                raise RequestRejected(f"Gripper '{name}' is unavailable or declares no joint_names")
            joints[name] = {desc.joint_names[0]: float(item["opening"])}

        if len(joints) == 1 and self.assembly is None:
            name, values = next(iter(joints.items()))
            joint_name, value = next(iter(values.items()))
            command = JointSegment(
                device=name,
                joint_names=[joint_name],
                joint_positions_rad=[value],
                duration_s=duration_s,
            )
        else:
            routing_device = self.assembly.name if self.assembly else next(iter(joints))
            command = CoordinatedDeviceStep(device=routing_device, joints=joints)
        reply = self.episode.env.device_step(
            DeviceRequest(
                command=command,
                expected_state_version=self.episode.state.state_version,
            )
        )
        return self._finish_reply(reply)

    def home_robot(
        self,
        device: str | None = None,
        operation: str = "home",
        duration_s: float = 2.0,
    ) -> ToolOutput:
        self.episode.require_active()
        target = device or (self.assembly.name if self.assembly else self.arms[0].name)
        if find_device(self.episode, target) is None:
            raise RequestRejected(f"Unknown device: {target}")
        command = DeviceOperation(device=target, operation=operation, duration_s=duration_s)
        reply = self.episode.env.device_step(
            DeviceRequest(
                command=command,
                expected_state_version=self.episode.state.state_version,
            )
        )
        return self._finish_reply(reply)
