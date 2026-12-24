"""Reusable mobile-manipulation tool family for wheeled, folding, dual-arm robots."""

from uni_robot_agent.integrations.composition import ToolModule
from uni_robot_agent.integrations.episode_tools import EPISODE_MODULE, SCENE_MODULE, SKILLS_MODULE

from . import arms, base, torso
from .arms import DualArmDeviceTools
from .base import MobileBaseTools
from .torso import FoldingTorsoTools

MOBILE_BASE_MODULE = ToolModule(
    "mobile_base",
    lambda session: MobileBaseTools(session.episode),
    base.tool_policies(),
)
FOLDING_TORSO_MODULE = ToolModule(
    "folding_torso",
    lambda session: FoldingTorsoTools(session.episode),
    torso.tool_policies(),
)
DUAL_ARM_DEVICE_MODULE = ToolModule(
    "dual_arm_device",
    lambda session: DualArmDeviceTools(session.episode),
    arms.tool_policies(),
)

MOBILE_MANIPULATION_TOOLS = (
    SKILLS_MODULE,
    SCENE_MODULE,
    MOBILE_BASE_MODULE,
    FOLDING_TORSO_MODULE,
    DUAL_ARM_DEVICE_MODULE,
    EPISODE_MODULE,
)
MOBILE_MANIPULATION_ONLY_TOOLS = (
    SKILLS_MODULE,
    SCENE_MODULE,
    FOLDING_TORSO_MODULE,
    DUAL_ARM_DEVICE_MODULE,
    EPISODE_MODULE,
)
MOBILE_NAV_ONLY_TOOLS = (
    SKILLS_MODULE,
    SCENE_MODULE,
    MOBILE_BASE_MODULE,
    EPISODE_MODULE,
)
MOBILE_READONLY_TOOLS = (
    SKILLS_MODULE,
    SCENE_MODULE,
    EPISODE_MODULE,
)

__all__ = [
    "DualArmDeviceTools",
    "FoldingTorsoTools",
    "MobileBaseTools",
    "DUAL_ARM_DEVICE_MODULE",
    "FOLDING_TORSO_MODULE",
    "MOBILE_BASE_MODULE",
    "MOBILE_MANIPULATION_ONLY_TOOLS",
    "MOBILE_MANIPULATION_TOOLS",
    "MOBILE_NAV_ONLY_TOOLS",
    "MOBILE_READONLY_TOOLS",
]
