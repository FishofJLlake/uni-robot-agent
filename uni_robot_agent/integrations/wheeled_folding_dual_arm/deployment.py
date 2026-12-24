"""Lightweight deployment adapter for launching the wheeled folding dual-arm service."""

from __future__ import annotations

import sys

from uni_robot_agent.services.deployment.config import LaunchPlan, Recipe, Runtime


def recipe(_args) -> Recipe:
    return Recipe(
        name="wheeled_folding_dual_arm",
        package=__package__,
        resource="templates/robot_profile.example.json",
        settings={"name": "wheeled_folding_dual_arm", "packages": []},
        digest="builtin-mock-v1",
    )


def validate(args) -> None:
    if getattr(args, "profile", None):
        raise ValueError("wheeled_folding_dual_arm has no actor profile")


def verify(runtime: Runtime) -> dict:
    return {"python": runtime.python, "name": runtime.name}


def plan(args, runtime: Runtime, output, run_id: str) -> LaunchPlan:
    port = args.port or 18770
    host = args.host or "127.0.0.1"
    probe_host = "127.0.0.1" if host == "0.0.0.0" else host
    cmd = [
        sys.executable,
        "-m",
        "uni_robot_agent.integrations.wheeled_folding_dual_arm.environment.server",
        "--host",
        host,
        "--port",
        str(port),
        "--run-id",
        run_id,
        "--output-dir",
        str(output / "environment"),
    ]
    if getattr(args, "task", None):
        cmd.extend(["--task", args.task])
    if args.depth is False:
        cmd.append("--no-depth")
    return LaunchPlan(
        command=tuple(cmd),
        url=f"http://{probe_host}:{port}",
        expected={"integration": "wheeled_folding_dual_arm", "episode_id": run_id},
        cwd=output,
    )
