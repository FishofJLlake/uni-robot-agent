"""Standalone EnvironmentService HTTP host for the wheeled folding dual-arm robot."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import uuid4

from uni_robot_agent.artifacts.store import ArtifactStore
from uni_robot_agent.services.environment.device_contracts import DeviceEpisodeInfo
from uni_robot_agent.services.environment.routes import build_router
from uni_robot_agent.services.environment.service import EnvironmentService
from uni_robot_agent.services.hosting import create_app, serve

from .adapter import WheeledFoldingDualArmAdapter
from .bridge import build_bridge
from ..config import default_robot_profile, load_calibration_template, load_robot_profile


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Wheeled folding dual-arm robot EnvironmentService (devices-2)"
    )
    parser.add_argument("--config", type=Path, help="Optional JSON robot profile overriding the template")
    parser.add_argument("--bridge", choices=("mock", "ros2", "sdk"), default="mock")
    parser.add_argument("--robot-id", default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--task", default="wheeled folding dual-arm interactive session")
    parser.add_argument("--effector", choices=("gripper", "dex_hand"), default="gripper")
    parser.add_argument("--depth", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--camera-calibration", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--max-vx", type=float, default=None)
    parser.add_argument("--max-wz", type=float, default=None)
    parser.add_argument("--torso-min-height", type=float, default=None)
    parser.add_argument("--torso-max-height", type=float, default=None)
    parser.add_argument("--output-dir", type=Path, default=Path("runs") / "wfda_env")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18770)
    return parser


def prepare_service(args: argparse.Namespace) -> tuple[EnvironmentService, Path]:
    profile = (
        load_robot_profile(args.config)
        if args.config
        else default_robot_profile(effector_type=args.effector)
    )
    base_updates = {}
    if args.max_vx is not None:
        base_updates["max_vx_m_s"] = args.max_vx
    if args.max_wz is not None:
        base_updates["max_wz_rad_s"] = args.max_wz
    torso_updates = {}
    if args.torso_min_height is not None:
        torso_updates["min_height_m"] = args.torso_min_height
    if args.torso_max_height is not None:
        torso_updates["max_height_m"] = args.torso_max_height
    updates = {"bridge": profile.bridge.model_copy(update={"mode": args.bridge})}
    if args.robot_id:
        updates["robot_id"] = args.robot_id
    if base_updates:
        updates["base"] = profile.base.model_copy(update=base_updates)
    if torso_updates:
        updates["torso"] = profile.torso.model_copy(update=torso_updates)
    profile = profile.model_copy(update=updates)

    if not args.camera_calibration and args.depth:
        raise ValueError("--no-camera-calibration requires --no-depth")

    run_id = args.run_id or f"wfda_{uuid4().hex[:10]}"
    output = Path(args.output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    (output / "config.json").write_text(
        json.dumps(profile.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )

    bridge = build_bridge(profile)
    bridge.connect()
    adapter = WheeledFoldingDualArmAdapter(
        profile,
        bridge,
        episode_id=run_id,
        calibration=load_calibration_template(),
        enable_depth=args.depth,
        enable_calibration=args.camera_calibration,
    )
    artifacts = ArtifactStore(output / "artifacts")
    info = DeviceEpisodeInfo(
        episode_id=run_id,
        task=args.task,
        integration="wheeled_folding_dual_arm",
        protocol_version="devices-2",
        tool_schema_version="devices-2",
        environment=adapter.description,
        capabilities=["coordinated_control", "published_observations", "navigation_goal"],
        metadata={
            "robot_id": profile.robot_id,
            "bridge_mode": profile.bridge.mode,
            "effector": args.effector,
        },
    )
    service = EnvironmentService(adapter, info, artifacts)
    service.initialize()
    return service, output


def main() -> None:
    args = build_parser().parse_args()
    service, output = prepare_service(args)
    print(
        f"Wheeled folding dual-arm service ready at http://{args.host}:{args.port} "
        f"(bridge={args.bridge}, run_id={service.info().episode_id}, output={output})",
        flush=True,
    )
    app = create_app(build_router(service), on_close=service.close)
    serve(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
