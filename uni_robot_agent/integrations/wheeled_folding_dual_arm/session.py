"""Session assembly and validation for the wheeled folding dual-arm robot."""

from __future__ import annotations

from uni_robot_agent.integrations.prepared_episode import PreparedEpisodeSession
from uni_robot_agent.services.environment.device_contracts import DeviceEpisodeInfo


def validate_episode(session: PreparedEpisodeSession) -> None:
    info = session.episode.description
    if not isinstance(info, DeviceEpisodeInfo) or info.integration != "wheeled_folding_dual_arm":
        raise ValueError("Expected a prepared wheeled_folding_dual_arm device episode")
    if info.protocol_version != "devices-2":
        raise ValueError("wheeled_folding_dual_arm requires protocol_version='devices-2'")
    expected_robot = getattr(session.args, "robot_id", None)
    actual_robot = info.metadata.get("robot_id") or info.environment.metadata.get("robot_id")
    if expected_robot is not None and expected_robot != actual_robot:
        raise ValueError(
            f"Robot identity mismatch: expected {expected_robot!r}, service reports {actual_robot!r}"
        )


def create_session(context) -> PreparedEpisodeSession:
    return PreparedEpisodeSession(context, validate_episode=validate_episode)
