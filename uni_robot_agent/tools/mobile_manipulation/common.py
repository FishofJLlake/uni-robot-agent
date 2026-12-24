"""Shared helpers for device-protocol mobile manipulation tool providers."""

from __future__ import annotations

from typing import Any

from uni_robot_agent.tools.presentation import state_for_model
from uni_robot_agent.tools.scene.perception import snapshot_images, snapshot_metadata
from uni_robot_agent.tools.toolkit import ActionOutcome, ImageAttachment


def devices_by_kind(episode: Any, kind: str) -> list[Any]:
    """Return all declared device descriptors matching ``kind``."""
    return [device for device in episode.description.environment.devices if device.kind == kind]


def find_device(episode: Any, name_or_kind: str) -> Any | None:
    """Resolve a device descriptor by exact name first, then by kind."""
    devices = episode.description.environment.devices
    for device in devices:
        if device.name == name_or_kind:
            return device
    for device in devices:
        if device.kind == name_or_kind:
            return device
    return None


def find_assembly_device(episode: Any) -> Any | None:
    """Return the first declared assembly device, if any."""
    assemblies = devices_by_kind(episode, "assembly")
    return assemblies[0] if assemblies else None


def action_outcome_from_reply(episode: Any, reply: Any) -> ActionOutcome:
    """Translate a device reply and receipt facts into executor replanning semantics."""
    feedback = reply.feedback if isinstance(reply.feedback, dict) else {}
    status = reply.execution_status
    physical = bool(episode.description.environment.metadata.get("physical_hardware", False))
    operator_required = bool(feedback.get("requires_operator_recovery", False))

    if status == "completed" and not operator_required:
        return ActionOutcome(
            complete=True,
            executed="some",
            stopped=True if feedback.get("stop_confirmed") is True else (None if physical else True),
            operator_required=False,
        )

    raw_outcome = feedback.get("execution_outcome")
    if raw_outcome in ("none", "partial", "unknown"):
        executed = "some" if raw_outcome == "partial" else raw_outcome
    elif status == "rejected":
        executed = "none"
    elif status == "partial":
        executed = "some"
    elif status == "unknown":
        executed = "unknown"
    else:
        executed = "unknown"

    stop_confirmed = feedback.get("stop_confirmed")
    if stop_confirmed is True:
        stopped: bool | None = True
    elif stop_confirmed is False:
        stopped = False
    elif physical or executed == "unknown":
        stopped = None
    elif executed == "none":
        stopped = True
    else:
        stopped = None

    return ActionOutcome(
        complete=False,
        executed=executed,
        stopped=stopped,
        operator_required=operator_required,
    )


def attach_post_action_observation(
    episode: Any,
    reply: Any,
    cameras: list[str] | None = None,
) -> tuple[dict[str, Any], list[ImageAttachment]]:
    """Attach the post-action snapshot and RGB images without replaying motion on error."""
    available_cameras = [camera.name for camera in episode.description.environment.cameras]
    selected = cameras if cameras is not None else available_cameras
    selected = [name for name in selected if name in available_cameras]
    extra: dict[str, Any] = {
        "state": state_for_model(reply.state_after.model_dump(mode="json")),
        "state_version": reply.state_after.state_version,
        "completed_commands": reply.state_after.completed_commands,
        "execution_status": reply.execution_status,
        "feedback": reply.feedback,
    }
    if reply.artifact_error:
        extra["artifact_error"] = reply.artifact_error
    if not selected:
        return extra, []
    try:
        snapshot = reply.snapshot
        if snapshot is None or snapshot.get("state_version") != reply.state_after.state_version:
            snapshot = episode.observation(selected)
        else:
            episode.artifact_mirror.mirror_ref(snapshot["manifest"])
        images = snapshot_images(episode.env, snapshot, selected, mirror=episode.artifact_mirror)
        image_names = [image.name for image in images if image.name]
        extra["snapshot_id"] = snapshot["snapshot_id"]
        extra["image_cameras"] = image_names
        extra.update(snapshot_metadata(snapshot, image_names, mirror=episode.artifact_mirror))
        return extra, images
    except Exception as error:
        extra["artifact_error"] = f"{type(error).__name__}: {error}"
        if reply.snapshot and reply.snapshot.get("snapshot_id"):
            extra["snapshot_id"] = reply.snapshot["snapshot_id"]
        return extra, []
