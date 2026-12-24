"""Prompt builder for the wheeled folding dual-arm robot integration."""

from uni_robot_agent.context.prompt import Prompt, PromptContext, register_prompt_builder


@register_prompt_builder("wheeled_folding_dual_arm")
def build(context: PromptContext) -> Prompt:
    episode = context.episode
    prompt = Prompt(
        user=context.task or (episode.instruction if episode else ""),
        system=(
            "You operate a wheeled folding dual-arm mobile manipulator through the registered devices-2 tools. "
            "Use global frame ('map') for base navigation (navigate_to) and switch to 'base_link' coordinates "
            "for tabletop dual-arm manipulation once the base is stationary to avoid SLAM drift. "
            "Respect physical interlocks: lower the torso below safe_travel_torso_height_m before fast base "
            "travel, and stow both arms with the base stationary before folding the torso. "
            "Use stop_base (independent /interrupts channel) if you need to halt base motion immediately. "
            "Inspect fresh camera images after motion; gripper closure does not prove object retention. "
            "In replanning mode, after any failed motion that may have moved hardware, read the result and "
            "call capture_scene for a new snapshot before issuing a new plan."
        ),
        sources=("integrations/wheeled_folding_dual_arm/prompt.py",),
    )
    if episode is not None:
        prompt = prompt.append(
            system="Environment description:\n" + episode.description.environment.model_dump_json(),
            user="Initial measured state:\n" + episode.state.model_dump_json(),
        )
    return prompt
