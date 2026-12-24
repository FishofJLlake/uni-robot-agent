"""Integration registration for the company wheeled folding dual-arm robot."""

from __future__ import annotations

from uni_robot_agent.integrations.base import IntegrationOptions, IntegrationSpec


class WheeledFoldingDualArmOptions(IntegrationOptions):
    robot_id: str | None = None
    run_id: str | None = None
    task: str | None = None


def add_cli_args(parser) -> None:
    group = parser.add_argument_group("Wheeled folding dual-arm identity")
    group.add_argument("--robot-id", help="Expected physical robot identity")
    group.add_argument("--run-id", help="Expected prepared episode identity")
    group.add_argument("--task", help="Expected prepared task name")


def get_integration_spec() -> IntegrationSpec:
    from uni_robot_agent.tools.mobile_manipulation import (
        MOBILE_MANIPULATION_ONLY_TOOLS,
        MOBILE_MANIPULATION_TOOLS,
        MOBILE_NAV_ONLY_TOOLS,
        MOBILE_READONLY_TOOLS,
    )

    from . import prompt  # noqa: F401 - register prompt builder without hardware drivers.
    from .session import create_session

    return IntegrationSpec(
        name="wheeled_folding_dual_arm",
        create_session=create_session,
        add_cli_args=add_cli_args,
        config_model=WheeledFoldingDualArmOptions,
        tool_profiles={
            "direct": MOBILE_MANIPULATION_TOOLS,
            "manipulation_only": MOBILE_MANIPULATION_ONLY_TOOLS,
            "nav_only": MOBILE_NAV_ONLY_TOOLS,
            "readonly": MOBILE_READONLY_TOOLS,
        },
        default_tool_profile="direct",
        execution_mode="replanning",
        allow_automatic_retry=False,
        deployment_module="uni_robot_agent.integrations.wheeled_folding_dual_arm.deployment",
    )
