"""Managed service process lifecycle, health probes, and persisted configuration."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from uni_robot_agent.artifacts.run import write_json_atomic
from uni_robot_agent.services.deployment.process import OwnedProcess, require_free_port

_SECRET_TOKENS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY")


class _StrictConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    host: str = Field(default="0.0.0.0", min_length=1)
    port: int = Field(default=18770, ge=1, le=65535)


class WheeledFoldingEnvConfig(_StrictConfig):
    port: int = Field(default=18770, ge=1, le=65535)
    bridge_mode: Literal["mock", "ros2", "sdk"] = "mock"
    robot_id: str = Field(default="wfda-proto-01", min_length=1)
    run_id: str = ""
    task: str = "wheeled folding dual-arm interactive session"
    effector_type: Literal["gripper", "dex_hand"] = "gripper"
    enable_depth: bool = True
    enable_calibration: bool = True
    max_vx_m_s: float = Field(default=0.6, gt=0, le=5.0)
    max_wz_rad_s: float = Field(default=0.9, gt=0, le=5.0)
    torso_min_height_m: float = Field(default=0.42, gt=0, le=2.0)
    torso_max_height_m: float = Field(default=1.28, gt=0, le=3.0)
    output_dir: str = "runs/wfda_env"
    config_path: str = ""

    @model_validator(mode="after")
    def validate_bounds(self):
        if self.torso_max_height_m <= self.torso_min_height_m:
            raise ValueError("torso_max_height_m must be greater than torso_min_height_m")
        if not self.enable_calibration and self.enable_depth:
            raise ValueError("Disabling camera calibration requires disabling depth")
        return self


class PerceptionSam3Config(_StrictConfig):
    port: int = Field(default=8114, ge=1, le=65535)
    checkpoint: str = ""
    cuda_device: int = Field(default=0, ge=0, le=15)
    max_batch_size: int = Field(default=2, ge=1, le=64)
    max_wait_ms: float = Field(default=5.0, ge=0, le=5000.0)
    max_queue_size: int = Field(default=64, ge=1, le=4096)
    config_path: str = ""

    @model_validator(mode="after")
    def queue_holds_batch(self):
        if self.max_queue_size < self.max_batch_size:
            raise ValueError("max_queue_size must be at least max_batch_size")
        return self


class ActorServiceConfig(_StrictConfig):
    port: int = Field(default=8601, ge=1, le=65535)
    backend: Literal["openpi", "gr00t", "navila", "xpolicylab"] = "openpi"
    profile: str = ""
    checkpoint: str = ""
    checkpoint_sha256: str = ""
    native_root: str = ""
    cuda_device: int = Field(default=0, ge=0, le=15)
    max_batch_size: int = Field(default=2, ge=1, le=64)
    max_wait_ms: float = Field(default=5.0, ge=0, le=5000.0)
    max_queue_size: int = Field(default=64, ge=1, le=4096)
    config_path: str = ""

    @model_validator(mode="after")
    def queue_holds_batch(self):
        if self.max_queue_size < self.max_batch_size:
            raise ValueError("max_queue_size must be at least max_batch_size")
        return self


class DeploymentEnvConfig(_StrictConfig):
    port: int = Field(default=18760, ge=1, le=65535)
    integration: str = Field(default="wheeled_folding_dual_arm", min_length=1)
    task: str = ""
    runtime_profile: str = ""
    deploy_gpu: int = Field(default=0, ge=0, le=15)
    depth: bool = True
    startup_timeout_s: float = Field(default=120.0, gt=0, le=3600.0)
    output_dir: str = "runs"


@dataclass(frozen=True)
class FieldSchema:
    name: str
    label: str
    group: str
    type: Literal["text", "number", "boolean", "select"]
    description: str = ""
    required: bool = False
    min: float | None = None
    max: float | None = None
    step: float | None = None
    choices: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "group": self.group,
            "type": self.type,
            "description": self.description,
            "required": self.required,
            "min": self.min,
            "max": self.max,
            "step": self.step,
            "choices": list(self.choices),
        }


@dataclass(frozen=True)
class ServiceDefinition:
    service_id: str
    title: str
    category: str
    description: str
    config_model: type[_StrictConfig]
    fields: tuple[FieldSchema, ...]
    build_command: Callable[[_StrictConfig], list[str]]
    health_path: str = "/info"
    startup_check: Callable[[_StrictConfig], None] | None = None
    layer: Literal["robot_env", "shared_service"] = "robot_env"


def _build_wfda_cmd(cfg: _StrictConfig) -> list[str]:
    assert isinstance(cfg, WheeledFoldingEnvConfig)
    cmd = [
        sys.executable,
        "-m",
        "uni_robot_agent.integrations.wheeled_folding_dual_arm.environment.server",
        "--host",
        cfg.host,
        "--port",
        str(cfg.port),
        "--bridge",
        cfg.bridge_mode,
        "--robot-id",
        cfg.robot_id,
        "--task",
        cfg.task,
        "--effector",
        cfg.effector_type,
        "--max-vx",
        str(cfg.max_vx_m_s),
        "--max-wz",
        str(cfg.max_wz_rad_s),
        "--torso-min-height",
        str(cfg.torso_min_height_m),
        "--torso-max-height",
        str(cfg.torso_max_height_m),
        "--output-dir",
        cfg.output_dir,
    ]
    cmd.append("--depth" if cfg.enable_depth else "--no-depth")
    cmd.append("--camera-calibration" if cfg.enable_calibration else "--no-camera-calibration")
    if cfg.run_id.strip():
        cmd.extend(["--run-id", cfg.run_id.strip()])
    if cfg.config_path.strip():
        cmd.extend(["--config", cfg.config_path.strip()])
    return cmd


def _build_sam3_cmd(cfg: _StrictConfig) -> list[str]:
    assert isinstance(cfg, PerceptionSam3Config)
    cmd = [
        sys.executable,
        "-m",
        "uni_robot_agent.services.perception.server",
        "--host",
        cfg.host,
        "--port",
        str(cfg.port),
        "--cuda-device",
        str(cfg.cuda_device),
        "--max-batch-size",
        str(cfg.max_batch_size),
        "--batch-wait-ms",
        str(cfg.max_wait_ms),
        "--max-queue-size",
        str(cfg.max_queue_size),
    ]
    if cfg.config_path.strip():
        cmd.extend(["--config", cfg.config_path.strip()])
    if cfg.checkpoint.strip():
        cmd.extend(["--checkpoint", cfg.checkpoint.strip()])
    return cmd


def _check_sam3_start(cfg: _StrictConfig) -> None:
    assert isinstance(cfg, PerceptionSam3Config)
    if not cfg.checkpoint.strip() and not cfg.config_path.strip():
        raise ValueError("SAM3 service requires 'checkpoint' or 'config_path' before starting")


def _build_actor_cmd(cfg: _StrictConfig) -> list[str]:
    assert isinstance(cfg, ActorServiceConfig)
    cmd = [
        sys.executable,
        "-m",
        "uni_robot_agent.services.actor.server",
        "--backend",
        cfg.backend,
        "--host",
        cfg.host,
        "--port",
        str(cfg.port),
        "--cuda-device",
        str(cfg.cuda_device),
        "--max-batch-size",
        str(cfg.max_batch_size),
        "--batch-wait-ms",
        str(cfg.max_wait_ms),
        "--max-queue-size",
        str(cfg.max_queue_size),
    ]
    if cfg.config_path.strip():
        cmd.extend(["--config", cfg.config_path.strip()])
    if cfg.profile.strip():
        cmd.extend(["--profile", cfg.profile.strip()])
    if cfg.checkpoint.strip():
        cmd.extend(["--checkpoint", cfg.checkpoint.strip()])
    if cfg.checkpoint_sha256.strip():
        cmd.extend(["--checkpoint-sha256", cfg.checkpoint_sha256.strip()])
    if cfg.native_root.strip():
        cmd.extend(["--native-root", cfg.native_root.strip()])
    return cmd


def _check_actor_start(cfg: _StrictConfig) -> None:
    assert isinstance(cfg, ActorServiceConfig)
    if not cfg.checkpoint.strip() and not cfg.config_path.strip() and not cfg.profile.strip():
        raise ValueError("Actor service requires 'profile', 'checkpoint', or 'config_path' before starting")


def _build_deploy_env_cmd(cfg: _StrictConfig) -> list[str]:
    assert isinstance(cfg, DeploymentEnvConfig)
    cmd = [
        sys.executable,
        "-m",
        "uni_robot_agent.cli",
        "deploy",
        "env",
        "--integration",
        cfg.integration,
        "--host",
        cfg.host,
        "--port",
        str(cfg.port),
        "--gpu",
        str(cfg.deploy_gpu),
        "--startup-timeout-s",
        str(cfg.startup_timeout_s),
        "--output-dir",
        cfg.output_dir,
    ]
    cmd.append("--depth" if cfg.depth else "--no-depth")
    if cfg.task.strip():
        cmd.extend(["--task", cfg.task.strip()])
    if cfg.runtime_profile.strip():
        cmd.extend(["--runtime-profile", cfg.runtime_profile.strip()])
    return cmd


SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    ServiceDefinition(
        service_id="wheeled_folding_env",
        title="轮式折叠双臂环境服务",
        category="Environment",
        description="Company wheeled folding dual-arm EnvironmentService (devices-2). Supports mock testing and ROS 2/SDK bridge stubs.",
        config_model=WheeledFoldingEnvConfig,
        build_command=_build_wfda_cmd,
        layer="robot_env",
        fields=(
            FieldSchema("host", "监听地址 (Host)", "网络与端口", "text", "Use 0.0.0.0 for LAN access", required=True),
            FieldSchema("port", "服务端口 (Port)", "网络与端口", "number", "HTTP listening port", required=True, min=1, max=65535, step=1),
            FieldSchema("bridge_mode", "通信桥接模式", "机器人与协议", "select", "mock runs locally; ros2/sdk require hardware drivers", required=True, choices=("mock", "ros2", "sdk")),
            FieldSchema("robot_id", "机器人标识 (Robot ID)", "机器人与协议", "text", "Expected physical or mock robot ID", required=True),
            FieldSchema("effector_type", "末端执行器类型", "机器人与协议", "select", "Parallel gripper or dexterous hand placeholder", required=True, choices=("gripper", "dex_hand")),
            FieldSchema("task", "默认任务描述（回退值）", "机器人与协议", "text", "Fallback task text in /info; can be dynamically overridden per scenario run without restarting"),
            FieldSchema("run_id", "默认 Run ID（可选）", "机器人与协议", "text", "Optional default env Run ID; leave empty to auto-generate (scenario runs generate their own run IDs)"),
            FieldSchema("enable_depth", "启用深度图", "感知与限位", "boolean", "Publish paired depth maps alongside RGB"),
            FieldSchema("enable_calibration", "启用相机标定矩阵", "感知与限位", "boolean", "Publish intrinsic_K and extrinsics in snapshots"),
            FieldSchema("max_vx_m_s", "最大线速度 (m/s)", "感知与限位", "number", "Chassis forward/backward limit", min=0.05, max=5.0, step=0.05),
            FieldSchema("max_wz_rad_s", "最大角速度 (rad/s)", "感知与限位", "number", "Chassis yaw rate limit", min=0.05, max=5.0, step=0.05),
            FieldSchema("torso_min_height_m", "躯干最低高度 (m)", "感知与限位", "number", "Minimum lift height", min=0.1, max=2.0, step=0.01),
            FieldSchema("torso_max_height_m", "躯干最高高度 (m)", "感知与限位", "number", "Maximum lift height", min=0.2, max=3.0, step=0.01),
            FieldSchema("output_dir", "产物输出目录", "路径与文件", "text", "Directory for environment artifacts", required=True),
            FieldSchema("config_path", "外部配置 JSON 路径（可选）", "路径与文件", "text", "Overrides template robot_profile.example.json"),
        ),
    ),
    ServiceDefinition(
        service_id="perception_sam3",
        title="SAM3 感知分割服务",
        category="Perception",
        description="Standalone GPU segmentation service (uni_robot_agent.services.perception.server).",
        config_model=PerceptionSam3Config,
        build_command=_build_sam3_cmd,
        startup_check=_check_sam3_start,
        layer="shared_service",
        fields=(
            FieldSchema("host", "监听地址 (Host)", "网络与端口", "text", "Use 0.0.0.0 for LAN access", required=True),
            FieldSchema("port", "服务端口 (Port)", "网络与端口", "number", "HTTP listening port", required=True, min=1, max=65535, step=1),
            FieldSchema("checkpoint", "模型权重路径 (Checkpoint)", "模型与推理", "text", "Path to sam3.pt checkpoint"),
            FieldSchema("config_path", "TOML 配置文件路径（可选）", "模型与推理", "text", "e.g. examples/services/sam3.toml"),
            FieldSchema("cuda_device", "GPU 索引 (CUDA Device)", "模型与推理", "number", "CUDA_VISIBLE_DEVICES index", min=0, max=15, step=1),
            FieldSchema("max_batch_size", "最大批大小", "批处理", "number", "BatchWorker max batch size", min=1, max=64, step=1),
            FieldSchema("max_wait_ms", "批等待超时 (ms)", "批处理", "number", "BatchWorker coalescing window", min=0, max=5000, step=1),
            FieldSchema("max_queue_size", "队列上限", "批处理", "number", "Must be >= max_batch_size", min=1, max=4096, step=1),
        ),
    ),
    ServiceDefinition(
        service_id="actor_service",
        title="VLA / Actor 策略服务",
        category="Actor",
        description="Standalone action-model service supporting OpenPI, GR00T, NaVILA, and XPolicyLab.",
        config_model=ActorServiceConfig,
        build_command=_build_actor_cmd,
        startup_check=_check_actor_start,
        layer="shared_service",
        fields=(
            FieldSchema("host", "监听地址 (Host)", "网络与端口", "text", "Use 0.0.0.0 for LAN access", required=True),
            FieldSchema("port", "服务端口 (Port)", "网络与端口", "number", "HTTP listening port", required=True, min=1, max=65535, step=1),
            FieldSchema("backend", "策略后端", "模型与推理", "select", "Actor runtime implementation", required=True, choices=("openpi", "gr00t", "navila", "xpolicylab")),
            FieldSchema("profile", "配方名称 (Profile)", "模型与推理", "text", "Named recipe in actor/recipes/"),
            FieldSchema("checkpoint", "权重路径 (Checkpoint)", "模型与推理", "text", "Model checkpoint path or directory"),
            FieldSchema("checkpoint_sha256", "权重 SHA256（可选）", "模型与推理", "text", "Expected checksum"),
            FieldSchema("native_root", "原生代码根目录（可选）", "模型与推理", "text", "Path to native model checkout"),
            FieldSchema("config_path", "TOML 配置文件路径（可选）", "模型与推理", "text", "Overrides individual fields"),
            FieldSchema("cuda_device", "GPU 索引 (CUDA Device)", "模型与推理", "number", "CUDA_VISIBLE_DEVICES index", min=0, max=15, step=1),
            FieldSchema("max_batch_size", "最大批大小", "批处理", "number", "BatchWorker max batch size", min=1, max=64, step=1),
            FieldSchema("max_wait_ms", "批等待超时 (ms)", "批处理", "number", "BatchWorker coalescing window", min=0, max=5000, step=1),
            FieldSchema("max_queue_size", "队列上限", "批处理", "number", "Must be >= max_batch_size", min=1, max=4096, step=1),
        ),
    ),
    ServiceDefinition(
        service_id="deployment_env",
        title="通用集成部署环境",
        category="Deployment",
        description="Launch any integration with a deployment recipe via `uni-robot-agent deploy env`.",
        config_model=DeploymentEnvConfig,
        build_command=_build_deploy_env_cmd,
        layer="robot_env",
        fields=(
            FieldSchema("integration", "集成名称", "部署目标", "text", "e.g. wheeled_folding_dual_arm, robodojo, robouse", required=True),
            FieldSchema("task", "任务名称（可选）", "部署目标", "text", "Optional task identifier"),
            FieldSchema("runtime_profile", "运行时 Profile（可选）", "部署目标", "text", "Optional native runtime profile"),
            FieldSchema("host", "监听地址 (Host)", "网络与端口", "text", "Use 0.0.0.0 for LAN access", required=True),
            FieldSchema("port", "服务端口 (Port)", "网络与端口", "number", "HTTP listening port", required=True, min=1, max=65535, step=1),
            FieldSchema("deploy_gpu", "GPU 索引", "运行参数", "number", "Visible GPU index", min=0, max=15, step=1),
            FieldSchema("depth", "启用深度", "运行参数", "boolean", "Enable depth output if supported"),
            FieldSchema("startup_timeout_s", "启动超时 (s)", "运行参数", "number", "Readiness deadline", min=5, max=3600, step=5),
            FieldSchema("output_dir", "输出目录", "路径与文件", "text", "Base directory for deployment artifacts", required=True),
        ),
    ),
)


@dataclass
class _ManagedEntry:
    definition: ServiceDefinition
    config: _StrictConfig
    config_version: int = 1
    running_config_version: int | None = None
    process: OwnedProcess | None = None
    status: str = "stopped"
    started_at: float | None = None
    stopped_at: float | None = None
    last_error: str | None = None
    health: dict[str, Any] = field(default_factory=dict)


def _reject_secret_keys(payload: dict[str, Any]) -> None:
    for key in payload:
        upper = str(key).upper()
        if any(token in upper for token in _SECRET_TOKENS):
            raise ValueError(f"Refusing to persist secret-like configuration key: {key}")


class ServiceManager:
    """Thread-safe controller for standalone robot, perception, actor, and deployment services."""

    def __init__(self, config_dir: Path | str, *, work_dir: Path | str | None = None):
        self.config_dir = Path(config_dir).expanduser().resolve()
        self.work_dir = Path(work_dir).expanduser().resolve() if work_dir else Path.cwd().resolve()
        self.config_file = self.config_dir / "services.json"
        self.logs_dir = self.config_dir / "logs"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._entries: dict[str, _ManagedEntry] = {
            defn.service_id: _ManagedEntry(definition=defn, config=defn.config_model())
            for defn in SERVICE_DEFINITIONS
        }
        self._gpu_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._load_configs()

    def _load_configs(self) -> None:
        if not self.config_file.is_file():
            self._save_configs()
            return
        try:
            import json

            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        services_data = raw.get("services", raw)
        if not isinstance(services_data, dict):
            return
        for service_id, entry in self._entries.items():
            saved = services_data.get(service_id)
            if not isinstance(saved, dict):
                continue
            cfg_dict = saved.get("config", saved)
            try:
                entry.config = entry.definition.config_model.model_validate(cfg_dict)
                entry.config_version = int(saved.get("config_version", 1))
            except (ValidationError, ValueError, TypeError):
                continue

    def _save_configs(self) -> None:
        payload = {
            "schema_version": 1,
            "updated_at": time.time(),
            "services": {
                service_id: {
                    "config_version": entry.config_version,
                    "config": entry.config.model_dump(mode="json"),
                }
                for service_id, entry in self._entries.items()
            },
        }
        write_json_atomic(self.config_file, payload, ensure_ascii=False, trailing_newline=True)

    def _entry(self, service_id: str) -> _ManagedEntry:
        entry = self._entries.get(service_id)
        if entry is None:
            raise KeyError(f"Unknown service: {service_id}")
        return entry

    def _log_path(self, service_id: str) -> Path:
        return self.logs_dir / f"{service_id}.log"

    def _refresh_process_state(self, entry: _ManagedEntry) -> None:
        if entry.process is None or entry.process.process is None:
            if entry.status in {"running", "starting"}:
                entry.status = "stopped"
            return
        rc = entry.process.process.poll()
        if rc is None:
            entry.status = "running"
            return
        entry.stopped_at = entry.stopped_at or time.time()
        entry.process = None
        entry.running_config_version = None
        if entry.status != "stopping":
            entry.status = "failed" if rc != 0 else "stopped"
            if rc != 0 and not entry.last_error:
                entry.last_error = f"Service exited with code {rc}; inspect logs"

    def _probe_url(self, cfg: _StrictConfig, health_path: str) -> str:
        probe_host = "127.0.0.1" if cfg.host in {"0.0.0.0", "::"} else cfg.host
        return f"http://{probe_host}:{cfg.port}{health_path}"

    def _access_url(self, cfg: _StrictConfig) -> str:
        display_host = cfg.host
        if display_host == "0.0.0.0":
            display_host = "127.0.0.1"
        return f"http://{display_host}:{cfg.port}"

    def probe_health(self, service_id: str, *, timeout_s: float = 1.0) -> dict[str, Any]:
        with self._lock:
            entry = self._entry(service_id)
            self._refresh_process_state(entry)
            url = self._probe_url(entry.config, entry.definition.health_path)
            is_running = entry.status == "running"
        started = time.monotonic()
        try:
            with httpx.Client(trust_env=False, timeout=timeout_s) as client:
                resp = client.get(url)
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            ok = resp.status_code < 400
            info: Any = None
            if ok:
                try:
                    info = resp.json()
                except ValueError:
                    info = {"raw": resp.text[:500]}
            health = {
                "healthy": ok,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "checked_at": time.time(),
                "probe_url": url,
                "managed": is_running,
                "info": info,
                "error": None if ok else f"HTTP {resp.status_code}",
            }
        except Exception as error:
            health = {
                "healthy": False,
                "status_code": None,
                "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
                "checked_at": time.time(),
                "probe_url": url,
                "managed": is_running,
                "info": None,
                "error": f"{type(error).__name__}: {error}" if is_running else "offline",
            }
        with self._lock:
            entry.health = health
        return health

    def _serialize(self, entry: _ManagedEntry, *, probe: bool = False) -> dict[str, Any]:
        self._refresh_process_state(entry)
        if probe:
            self.probe_health(entry.definition.service_id, timeout_s=0.6)
        pid = entry.process.process.pid if entry.process and entry.process.process else None
        cmd = entry.definition.build_command(entry.config)
        restart_required = (
            entry.status == "running"
            and entry.running_config_version is not None
            and entry.running_config_version != entry.config_version
        )
        uptime_s = (
            max(0.0, round(time.time() - entry.started_at, 1))
            if entry.status == "running" and entry.started_at is not None
            else None
        )
        return {
            "id": entry.definition.service_id,
            "title": entry.definition.title,
            "category": entry.definition.category,
            "layer": entry.definition.layer,
            "description": entry.definition.description,
            "status": entry.status,
            "pid": pid,
            "host": entry.config.host,
            "port": entry.config.port,
            "endpoint_url": self._access_url(entry.config),
            "started_at": entry.started_at,
            "stopped_at": entry.stopped_at,
            "uptime_s": uptime_s,
            "last_error": entry.last_error,
            "config_version": entry.config_version,
            "running_config_version": entry.running_config_version,
            "restart_required": restart_required,
            "config": entry.config.model_dump(mode="json"),
            "default_config": entry.definition.config_model().model_dump(mode="json"),
            "schema": [field.to_dict() for field in entry.definition.fields],
            "command_preview": " ".join(shlex.quote(part) for part in cmd),
            "health": dict(entry.health),
            "log_path": str(self._log_path(entry.definition.service_id)),
        }

    def list_services(self, *, probe: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            ids = list(self._entries)
        result = []
        for service_id in ids:
            with self._lock:
                entry = self._entry(service_id)
                self._refresh_process_state(entry)
            if probe and entry.status == "running":
                self.probe_health(service_id, timeout_s=0.6)
            with self._lock:
                result.append(self._serialize(entry, probe=False))
        return result

    def get_service(self, service_id: str, *, probe: bool = True) -> dict[str, Any]:
        with self._lock:
            entry = self._entry(service_id)
            self._refresh_process_state(entry)
        if probe:
            self.probe_health(service_id, timeout_s=0.8)
        with self._lock:
            return self._serialize(entry, probe=False)

    def update_config(self, service_id: str, raw_config: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw_config, dict):
            raise ValueError("Configuration payload must be a JSON object")
        _reject_secret_keys(raw_config)
        with self._lock:
            entry = self._entry(service_id)
            validated = entry.definition.config_model.model_validate(raw_config)
            if validated.model_dump(mode="json") != entry.config.model_dump(mode="json"):
                entry.config = validated
                entry.config_version += 1
                self._save_configs()
            return self._serialize(entry, probe=False)

    def reset_config(self, service_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry(service_id)
            default = entry.definition.config_model()
            if default.model_dump(mode="json") != entry.config.model_dump(mode="json"):
                entry.config = default
                entry.config_version += 1
                self._save_configs()
            return self._serialize(entry, probe=False)

    def start(self, service_id: str, *, wait_ready_s: float = 12.0) -> dict[str, Any]:
        with self._lock:
            entry = self._entry(service_id)
            self._refresh_process_state(entry)
            if entry.status == "running":
                return self._serialize(entry, probe=False)
            if entry.definition.startup_check is not None:
                entry.definition.startup_check(entry.config)
            probe_url = self._probe_url(entry.config, entry.definition.health_path)
            require_free_port(probe_url)
            log_path = self._log_path(service_id)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as stream:
                stream.write(
                    f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] [manager] Starting {service_id} "
                    f"on {entry.config.host}:{entry.config.port} (config v{entry.config_version})\n"
                )
            cmd = entry.definition.build_command(entry.config)
            env = {"PYTHONUNBUFFERED": "1"}
            proc = OwnedProcess(cmd, environment=env, cwd=self.work_dir, log_path=log_path, shutdown_timeout=10)
            entry.last_error = None
            entry.status = "starting"
            entry.started_at = time.time()
            entry.stopped_at = None
            entry.running_config_version = entry.config_version
            proc.start()
            entry.process = proc

        deadline = time.monotonic() + max(0.5, wait_ready_s)
        healthy = False
        while time.monotonic() < deadline:
            with self._lock:
                self._refresh_process_state(entry)
                if entry.process is None:
                    break
            health = self.probe_health(service_id, timeout_s=0.5)
            if health["healthy"]:
                healthy = True
                break
            time.sleep(0.2)

        with self._lock:
            self._refresh_process_state(entry)
            if entry.status == "running" and not healthy:
                entry.last_error = "Process started; health endpoint not yet ready"
            return self._serialize(entry, probe=False)

    def stop(self, service_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry(service_id)
            proc = entry.process
            if proc is None:
                entry.status = "stopped"
                entry.running_config_version = None
                return self._serialize(entry, probe=False)
            entry.status = "stopping"
            log_path = self._log_path(service_id)
            with log_path.open("a", encoding="utf-8") as stream:
                stream.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [manager] Stopping {service_id}\n")
        try:
            proc.close()
        finally:
            with self._lock:
                entry.process = None
                entry.running_config_version = None
                entry.stopped_at = time.time()
                entry.status = "stopped"
                entry.last_error = None
                entry.health = {"healthy": False, "error": "stopped", "checked_at": time.time()}
        with self._lock:
            return self._serialize(entry, probe=False)

    def restart(self, service_id: str, *, wait_ready_s: float = 12.0) -> dict[str, Any]:
        self.stop(service_id)
        return self.start(service_id, wait_ready_s=wait_ready_s)

    def read_logs(self, service_id: str, *, tail: int = 200) -> dict[str, Any]:
        with self._lock:
            self._entry(service_id)
            path = self._log_path(service_id)
        if not path.is_file():
            return {"service_id": service_id, "lines": [], "size_bytes": 0, "updated_at": None}
        limit = max(1, min(2000, int(tail)))
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            lines = list(deque((line.rstrip("\r\n") for line in stream), maxlen=limit))
        stat = path.stat()
        return {
            "service_id": service_id,
            "lines": lines,
            "size_bytes": stat.st_size,
            "updated_at": stat.st_mtime,
        }

    def system_health(self) -> dict[str, Any]:
        load_1 = load_5 = load_15 = None
        if hasattr(os, "getloadavg"):
            try:
                load_1, load_5, load_15 = (round(v, 2) for v in os.getloadavg())
            except OSError:
                pass
        mem_total_mb = mem_avail_mb = None
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                values: dict[str, int] = {}
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].endswith(":"):
                        values[parts[0][:-1]] = int(parts[1])
                if "MemTotal" in values:
                    mem_total_mb = round(values["MemTotal"] / 1024.0, 1)
                if "MemAvailable" in values:
                    mem_avail_mb = round(values["MemAvailable"] / 1024.0, 1)
            except (OSError, ValueError):
                pass
        disk = shutil.disk_usage(self.work_dir)
        gpus = self._read_gpu_info()
        services = self.list_services(probe=False)
        return {
            "checked_at": time.time(),
            "cpu_count": os.cpu_count() or 1,
            "load_avg": [load_1, load_5, load_15],
            "memory_total_mb": mem_total_mb,
            "memory_available_mb": mem_avail_mb,
            "disk_total_gb": round(disk.total / (1024**3), 1),
            "disk_free_gb": round(disk.free / (1024**3), 1),
            "gpus": gpus,
            "services_total": len(services),
            "services_running": sum(1 for item in services if item["status"] == "running"),
            "services_healthy": sum(1 for item in services if item["health"].get("healthy")),
            "services_restart_required": sum(1 for item in services if item["restart_required"]),
            "services_failed": sum(1 for item in services if item["status"] == "failed"),
        }

    def _read_gpu_info(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached_at, cached = self._gpu_cache
        if now - cached_at < 5.0:
            return cached
        gpus: list[dict[str, Any]] = []
        if shutil.which("nvidia-smi"):
            try:
                completed = subprocess.run(
                    [
                        "nvidia-smi",
                        "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                        "--format=csv,noheader,nounits",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                if completed.returncode == 0:
                    for line in completed.stdout.strip().splitlines():
                        parts = [item.strip() for item in line.split(",")]
                        if len(parts) == 4:
                            gpus.append(
                                {
                                    "name": parts[0],
                                    "memory_used_mb": int(float(parts[1])),
                                    "memory_total_mb": int(float(parts[2])),
                                    "utilization_pct": int(float(parts[3])),
                                }
                            )
            except (OSError, ValueError, subprocess.SubprocessError):
                gpus = []
        self._gpu_cache = (now, gpus)
        return gpus

    def robot_service_targets(self) -> list[dict[str, Any]]:
        """Return managed robot-environment service descriptors for scenario binding."""
        with self._lock:
            targets: list[dict[str, Any]] = []
            for entry in self._entries.values():
                if entry.definition.layer != "robot_env":
                    continue
                self._refresh_process_state(entry)
                cfg = entry.config
                if isinstance(cfg, WheeledFoldingEnvConfig):
                    integration = "wheeled_folding_dual_arm"
                    robot_id = cfg.robot_id
                elif isinstance(cfg, DeploymentEnvConfig):
                    integration = cfg.integration
                    robot_id = ""
                else:
                    integration = ""
                    robot_id = ""
                targets.append(
                    {
                        "service_id": entry.definition.service_id,
                        "title": entry.definition.title,
                        "integration": integration,
                        "robot_id": robot_id,
                        "endpoint_url": self._access_url(cfg),
                        "local_url": self._probe_url(cfg, "").rstrip("/"),
                        "status": entry.status,
                        "healthy": bool(entry.health.get("healthy")),
                    }
                )
            return targets

    def shared_service_endpoints(self) -> dict[str, dict[str, Any]]:
        """Return managed shared inference service descriptors (SAM3 and Actor)."""
        mapping = {"sam3": "perception_sam3", "actor": "actor_service"}
        with self._lock:
            endpoints: dict[str, dict[str, Any]] = {}
            for key, service_id in mapping.items():
                entry = self._entries.get(service_id)
                if entry is None:
                    continue
                self._refresh_process_state(entry)
                endpoints[key] = {
                    "service_id": entry.definition.service_id,
                    "title": entry.definition.title,
                    "endpoint_url": self._access_url(entry.config),
                    "local_url": self._probe_url(entry.config, "").rstrip("/"),
                    "status": entry.status,
                    "healthy": bool(entry.health.get("healthy")),
                }
            return endpoints

    def shutdown_all(self) -> None:
        with self._lock:
            running = [sid for sid, entry in self._entries.items() if entry.process is not None]
        for service_id in running:
            try:
                self.stop(service_id)
            except Exception:
                continue
