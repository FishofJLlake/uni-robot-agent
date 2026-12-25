"""4-layer configuration persistence and composition for Web-managed scenario runs.

Layers:
  L1 (InfraConfig): global planner/provider/context/storage defaults (env-var refs only for secrets).
  L2 (ServiceManager): managed robot environments and shared inference services.
  L3 (ScenarioConfig): reusable per-task scenario templates bound to a robot & tool profile.
  L4 (RunLaunchRequest): dynamic per-run instruction, detection targets, constraints, and overrides.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from uni_robot_agent.agents.registry import list_agent_backends
from uni_robot_agent.artifacts.run import write_json_atomic
from uni_robot_agent.config import AgentConfig, SessionConfig, public_config
from uni_robot_agent.context.history import list_context_policies
from uni_robot_agent.integrations import load_integration
from uni_robot_agent.integrations.composition import canonical_tool_profile
from uni_robot_agent.provider.registry import list_provider_profiles
from uni_robot_agent.services.deployment.service_manager import FieldSchema, ServiceManager

_SECRET_TOKENS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY")
_ENV_VAR_ALLOWED_KEYS = frozenset({"api_key_env", "vla_review_api_key_env"})
_NON_SECRET_ALLOWED_KEYS = frozenset({"context_max_input_tokens", "context_target_input_tokens"})
_ENV_VAR_PATTERN = re.compile(r"^$|^[A-Za-z_][A-Za-z0-9_]*$")
_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_INTEGRATION_CATALOG_CACHE: list[dict[str, Any]] | None = None
_CATALOG_LOCK = threading.Lock()


def _reject_secret_values(payload: Any) -> None:
    """Reject secret-bearing literal keys except whitelisted environment variable names."""
    if not isinstance(payload, dict):
        return
    for key, value in payload.items():
        key_str = str(key)
        if key_str in _NON_SECRET_ALLOWED_KEYS:
            continue
        if key_str in _ENV_VAR_ALLOWED_KEYS:
            if value is not None and not isinstance(value, str):
                raise ValueError(f"Environment variable reference '{key_str}' must be a string")
            if isinstance(value, str) and not _ENV_VAR_PATTERN.match(value.strip()):
                raise ValueError(
                    f"'{key_str}' must be an environment variable name (e.g. OPENAI_API_KEY), not a secret value"
                )
            continue
        upper = key_str.upper()
        if any(token in upper for token in _SECRET_TOKENS):
            raise ValueError(f"Refusing to persist secret-like configuration key: {key_str}")
        if isinstance(value, dict):
            _reject_secret_values(value)


def _normalize_string_list(values: list[str] | None) -> list[str]:
    if not values:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        item = str(raw).strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _validate_optional_http_url(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{field_name} must be a valid http:// or https:// URL")
    return cleaned.rstrip("/")


def list_integration_catalog() -> list[dict[str, Any]]:
    """Lazily inspect packaged integrations and expose their offline capabilities."""
    global _INTEGRATION_CATALOG_CACHE
    with _CATALOG_LOCK:
        if _INTEGRATION_CATALOG_CACHE is not None:
            return list(_INTEGRATION_CATALOG_CACHE)
        integrations_root = Path(__file__).resolve().parents[2] / "integrations"
        entries: list[dict[str, Any]] = []
        if integrations_root.is_dir():
            for child in sorted(integrations_root.iterdir()):
                if not child.is_dir() or child.name.startswith("_"):
                    continue
                if not (child / "__init__.py").is_file():
                    continue
                try:
                    mod = load_integration(child.name)
                    spec = mod.get_integration_spec()
                    entries.append(
                        {
                            "name": spec.name,
                            "tool_profiles": list(spec.tool_profiles.keys()),
                            "default_tool_profile": spec.default_tool_profile,
                            "execution_mode": spec.execution_mode,
                            "allow_automatic_retry": bool(spec.allow_automatic_retry),
                        }
                    )
                except Exception:
                    continue
        _INTEGRATION_CATALOG_CACHE = entries
        return list(entries)


def build_catalog(service_manager: ServiceManager | None = None) -> dict[str, Any]:
    """Return offline option catalogs plus live managed service endpoints for UI dropdowns."""
    return {
        "integrations": list_integration_catalog(),
        "agent_backends": list(list_agent_backends()),
        "context_policies": list(list_context_policies()),
        "provider_profiles": list(list_provider_profiles()),
        "robot_targets": service_manager.robot_service_targets() if service_manager else [],
        "shared_services": service_manager.shared_service_endpoints() if service_manager else {},
    }


class InfraConfig(BaseModel):
    """L1 global common infrastructure settings shared across scenarios."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    agent_backend: str = Field(default="codex", min_length=1)
    model: str = Field(default="gpt-5", min_length=1)
    provider_url: str = ""
    provider_profile: str = ""
    api_key_env: str = "UNI_ROBOT_AGENT_API_KEY"
    vla_review_api_key_env: str = "UNI_ROBOT_AGENT_VLA_REVIEW_API_KEY"
    reasoning_effort: Literal["", "none", "minimal", "low", "medium", "high", "xhigh", "max"] = ""
    provider_timeout_s: int = Field(default=600, gt=0, le=3600)
    provider_retries: int = Field(default=2, ge=0, le=10)
    model_parallel_tool_calls: bool = True
    context_policy: Literal["identity", "sliding_window", "observation_window"] = "identity"
    context_observation_horizon: int = Field(default=2, gt=0, le=32)
    context_max_input_tokens: int | None = Field(default=None, gt=0)
    context_target_input_tokens: int | None = Field(default=None, gt=0)
    default_output_dir: str = Field(default="runs", min_length=1)
    telemetry: Literal["off", "standard", "debug"] = "standard"
    save_exchanges: bool = True
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    default_sam3_url: str = ""
    default_actor_url: str = ""

    @field_validator("api_key_env", "vla_review_api_key_env")
    @classmethod
    def validate_env_name(cls, value: str, info) -> str:
        cleaned = value.strip()
        if not _ENV_VAR_PATTERN.match(cleaned):
            raise ValueError(
                f"{info.field_name} must be an environment variable name (e.g. OPENAI_API_KEY), not a secret value"
            )
        return cleaned

    @field_validator("provider_url", "default_sam3_url", "default_actor_url")
    @classmethod
    def validate_urls(cls, value: str, info) -> str:
        return _validate_optional_http_url(value, info.field_name)

    @model_validator(mode="after")
    def validate_backend_and_context(self):
        available = list_agent_backends()
        if self.agent_backend not in available:
            raise ValueError(f"Unknown agent_backend '{self.agent_backend}'. Available: {', '.join(available)}")
        if self.provider_profile:
            profiles = list_provider_profiles()
            if self.provider_profile not in profiles:
                raise ValueError(
                    f"Unknown provider_profile '{self.provider_profile}'. Available: {', '.join(profiles)}"
                )
        if self.context_policy == "sliding_window":
            if self.context_max_input_tokens is None or self.context_target_input_tokens is None:
                raise ValueError(
                    "context_policy='sliding_window' requires both context_max_input_tokens and context_target_input_tokens"
                )
            if self.context_target_input_tokens > self.context_max_input_tokens:
                raise ValueError("context_target_input_tokens cannot exceed context_max_input_tokens")
        return self


def infra_field_schema() -> list[dict[str, Any]]:
    """Declarative L1 infrastructure configuration schema for Web forms."""
    fields = (
        FieldSchema("agent_backend", "默认规划器后端", "模型与规划器（L1 共性）", "select", "所有场景默认使用的 Agent SDK", required=True, choices=list_agent_backends()),
        FieldSchema("model", "默认模型 ID", "模型与规划器（L1 共性）", "text", "例如 gpt-5 / claude-sonnet-4-5", required=True),
        FieldSchema("provider_url", "模型网关 URL（可选）", "模型与规划器（L1 共性）", "text", "留空则使用 SDK 原生配置；使用自定义上下文策略时必填"),
        FieldSchema("provider_profile", "Provider 协议适配器（可选）", "模型与规划器（L1 共性）", "select", "留空则默认 passthrough", choices=("", *list_provider_profiles())),
        FieldSchema("api_key_env", "主模型 API Key 环境变量名", "模型与规划器（L1 共性）", "text", "仅保存环境变量名（如 OPENAI_API_KEY），严禁填写密钥明文"),
        FieldSchema("vla_review_api_key_env", "Reviewer API Key 环境变量名", "模型与规划器（L1 共性）", "text", "Hybrid Reviewer 密钥环境变量名"),
        FieldSchema("reasoning_effort", "默认推理强度", "模型与规划器（L1 共性）", "select", "留空使用后端默认值", choices=("", "none", "minimal", "low", "medium", "high", "xhigh", "max")),
        FieldSchema("provider_timeout_s", "请求超时 (s)", "模型与规划器（L1 共性）", "number", "单次 LLM HTTP 请求超时", min=10, max=3600, step=10),
        FieldSchema("provider_retries", "请求重试次数", "模型与规划器（L1 共性）", "number", "仅重试模型请求，不重放物理动作", min=0, max=10, step=1),
        FieldSchema("model_parallel_tool_calls", "允许单轮多工具并发调用", "模型与规划器（L1 共性）", "boolean", "仅在配置 provider_url（模型网关）时显式下发"),
        FieldSchema("context_policy", "上下文历史策略", "上下文与存储", "select", "非 identity 策略需要配置 provider_url", choices=tuple(list_context_policies())),
        FieldSchema("context_observation_horizon", "观测保留窗口", "上下文与存储", "number", "observation_window 策略保留的最近观测组数", min=1, max=32, step=1),
        FieldSchema("context_max_input_tokens", "输入 Token 上限（可选）", "上下文与存储", "number", "sliding_window 策略必填", min=512, step=512),
        FieldSchema("context_target_input_tokens", "裁剪目标 Token 数（可选）", "上下文与存储", "number", "sliding_window 策略必填", min=256, step=256),
        FieldSchema("default_output_dir", "默认运行输出根目录", "上下文与存储", "text", "所有任务产物的默认父目录", required=True),
        FieldSchema("telemetry", "遥测等级", "上下文与存储", "select", "debug 会保存原始请求", choices=("off", "standard", "debug")),
        FieldSchema("save_exchanges", "保存模型交互报文", "上下文与存储", "boolean", "关闭可节省磁盘空间"),
        FieldSchema("log_level", "日志级别", "上下文与存储", "select", "Agent 子进程日志输出级别", choices=("DEBUG", "INFO", "WARNING", "ERROR")),
        FieldSchema("default_sam3_url", "默认共享 SAM3 服务 URL（可选）", "共享推理端点（默认）", "text", "留空时自动引用“托管服务”中的 perception_sam3"),
        FieldSchema("default_actor_url", "默认共享 Actor/VLA 服务 URL（可选）", "共享推理端点（默认）", "text", "留空时自动引用“托管服务”中的 actor_service"),
    )
    return [item.to_dict() for item in fields]


class ScenarioConfig(BaseModel):
    """L3 reusable task scenario template binding a robot target to task capabilities and priors."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    integration: str = Field(default="wheeled_folding_dual_arm", min_length=1)
    env_service_id: str = "wheeled_folding_env"
    env_url: str = ""
    robot_id: str = ""
    tool_profile: str = Field(default="direct", min_length=1)
    use_sam3: bool = False
    sam3_url_override: str = ""
    use_actor: bool = False
    actor_url_override: str = ""
    integration_options: dict[str, Any] = Field(default_factory=dict)
    default_instruction: str = ""
    detection_targets: list[str] = Field(default_factory=list)
    detection_min_score: float = Field(default=0.2, ge=0.0, le=1.0)
    scene_constraints: str = ""
    skill_writing: bool = False
    interaction_mode: Literal["tool_calling", "code_as_policy"] = "tool_calling"
    tool_return_mode: Literal["immediate", "background"] = "background"
    resource_scheduling: Literal["per-resource", "global-serial"] = "per-resource"
    execution_mode: Literal["", "parallel", "replanning"] = ""
    max_turns: int = Field(default=0, ge=0, le=500)
    episode_timeout_s: int = Field(default=1800, ge=0, le=86400)
    agent_backend_override: str = ""
    model_override: str = ""
    reasoning_effort_override: Literal["", "none", "minimal", "low", "medium", "high", "xhigh", "max"] = ""
    config_version: int = 1
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    @field_validator("id")
    @classmethod
    def validate_slug(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SLUG_PATTERN.match(cleaned):
            raise ValueError("Scenario id must be lowercase alphanumeric with '-' or '_' (max 64 chars)")
        return cleaned

    @field_validator("env_url", "sam3_url_override", "actor_url_override")
    @classmethod
    def validate_urls(cls, value: str, info) -> str:
        return _validate_optional_http_url(value, info.field_name)

    @field_validator("tags", "detection_targets")
    @classmethod
    def normalize_lists(cls, value: list[str]) -> list[str]:
        return _normalize_string_list(value)

    @model_validator(mode="after")
    def validate_integration_and_profile(self):
        self.tool_profile = canonical_tool_profile(self.tool_profile)
        mod = load_integration(self.integration)
        spec = mod.get_integration_spec()
        if self.tool_profile not in spec.tool_profiles:
            allowed = ", ".join(spec.tool_profiles.keys())
            raise ValueError(
                f"tool_profile '{self.tool_profile}' is not supported by integration '{self.integration}'. Allowed: {allowed}"
            )
        if self.integration_options:
            _reject_secret_values(self.integration_options)
            spec.config_model.model_validate(self.integration_options)
        if self.agent_backend_override:
            available = list_agent_backends()
            if self.agent_backend_override not in available:
                raise ValueError(
                    f"Unknown agent_backend_override '{self.agent_backend_override}'. Available: {', '.join(available)}"
                )
        return self


def scenario_field_schema() -> list[dict[str, Any]]:
    """Declarative L3 scenario template schema for Web forms."""
    fields = (
        FieldSchema("id", "场景 ID (Slug)", "场景标识", "text", "仅限小写字母、数字、短横线与下划线", required=True),
        FieldSchema("name", "场景名称", "场景标识", "text", "便于识别的业务场景名称", required=True),
        FieldSchema("description", "场景描述", "场景标识", "text", "说明该场景的任务目标与适用工位"),
        FieldSchema("integration", "机器人集成 (Integration)", "机器人与环境绑定（L2 引用）", "select", "选择对应的机器人构型适配器", required=True, choices=tuple(item["name"] for item in list_integration_catalog())),
        FieldSchema("env_service_id", "托管环境服务 ID", "机器人与环境绑定（L2 引用）", "text", "关联服务管理中的机器人环境服务；填写外部 URL 时忽略"),
        FieldSchema("env_url", "外部环境 URL 覆盖（可选）", "机器人与环境绑定（L2 引用）", "text", "多机并发时可直接指向指定机器人端点，留空则引用托管服务"),
        FieldSchema("robot_id", "期望机器人 ID（可选）", "机器人与环境绑定（L2 引用）", "text", "用于启动前核对目标硬件身份，防止发错机器人"),
        FieldSchema("tool_profile", "工具能力组合 (Tool Profile)", "能力与感知开关", "text", "根据所选集成动态提供（如 direct / manipulation_only / nav_only / readonly / clean / hybrid）", required=True),
        FieldSchema("use_sam3", "启用 SAM3 开放词表分割", "能力与感知开关", "boolean", "开启后向 locate 开放开放词表分割能力"),
        FieldSchema("sam3_url_override", "SAM3 端点覆盖（可选）", "能力与感知开关", "text", "留空则继承 L1 默认或托管 perception_sam3"),
        FieldSchema("use_actor", "启用 VLA/Actor 策略", "能力与感知开关", "boolean", "仅 Hybrid 兼容场景开启"),
        FieldSchema("actor_url_override", "Actor 端点覆盖（可选）", "能力与感知开关", "text", "留空则继承 L1 默认或托管 actor_service"),
        FieldSchema("default_instruction", "默认任务口令模板", "默认任务与动态目标（L3 先验）", "text", "可在每次发起运行时动态改写"),
        FieldSchema("detection_targets", "默认检测目标列表", "默认任务与动态目标（L3 先验）", "text", "逗号分隔，如 red cup, green bowl；Agent 仍可动态查询新目标"),
        FieldSchema("detection_min_score", "建议检测置信度阈值", "默认任务与动态目标（L3 先验）", "number", "注入提示供 locate(method=segment) 参考", min=0.0, max=1.0, step=0.05),
        FieldSchema("scene_constraints", "场景规则与安全约束", "默认任务与动态目标（L3 先验）", "text", "如禁止触碰某区域、先观察再靠近等追加约束"),
        FieldSchema("skill_writing", "允许沉淀环境技能", "执行与预算", "boolean", "需配置外部技能库目录"),
        FieldSchema("interaction_mode", "交互模式", "执行与预算", "select", "tool_calling 为标准工具调用", choices=("tool_calling", "code_as_policy")),
        FieldSchema("tool_return_mode", "工具返回模式", "执行与预算", "select", "clean 模式下会自动切为 immediate", choices=("background", "immediate")),
        FieldSchema("resource_scheduling", "资源调度策略", "执行与预算", "select", "per-resource 允许感知与运动重叠", choices=("per-resource", "global-serial")),
        FieldSchema("execution_mode", "执行保护模式", "执行与预算", "select", "留空使用集成默认（真机默认 replanning）", choices=("", "parallel", "replanning")),
        FieldSchema("max_turns", "最大回合数（0 不限）", "执行与预算", "number", "控制 Agent 推理轮次预算", min=0, max=500, step=1),
        FieldSchema("episode_timeout_s", "单次任务超时 (s)", "执行与预算", "number", "0 表示不限制墙钟超时", min=0, max=86400, step=60),
        FieldSchema("agent_backend_override", "规划器覆盖（可选）", "模型覆盖（留空继承 L1）", "select", "留空则继承 L1 全局默认值", choices=("", *list_agent_backends())),
        FieldSchema("model_override", "模型 ID 覆盖（可选）", "模型覆盖（留空继承 L1）", "text", "留空则继承 L1 全局默认模型"),
        FieldSchema("reasoning_effort_override", "推理强度覆盖（可选）", "模型覆盖（留空继承 L1）", "select", "留空则继承 L1 默认值", choices=("", "none", "minimal", "low", "medium", "high", "xhigh", "max")),
    )
    return [item.to_dict() for item in fields]


class RunLaunchRequest(BaseModel):
    """L4 dynamic runtime input supplied when launching one concrete run of a scenario."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    instruction: str = ""
    detection_targets: list[str] | None = None
    detection_min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    scene_constraints: str | None = None
    env_url: str = ""
    run_label: str = ""
    max_turns: int | None = Field(default=None, ge=0, le=500)
    episode_timeout_s: int | None = Field(default=None, ge=0, le=86400)
    dry_run: bool = False

    @field_validator("env_url")
    @classmethod
    def validate_env_url(cls, value: str) -> str:
        return _validate_optional_http_url(value, "env_url")

    @field_validator("detection_targets")
    @classmethod
    def normalize_targets(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _normalize_string_list(value)


def _starter_scenarios() -> list[ScenarioConfig]:
    now = time.time()
    return [
        ScenarioConfig(
            id="wfda_tabletop_pick_place",
            name="轮式折叠双臂 · 桌面抓取摆放",
            description="底盘停稳后在 base_link 坐标系下执行桌面双臂抓取与放置，隔离导航能力降低误操作风险。",
            tags=["桌面操作", "双臂"],
            integration="wheeled_folding_dual_arm",
            env_service_id="wheeled_folding_env",
            tool_profile="manipulation_only",
            use_sam3=False,
            default_instruction="Pick up the red cup on the table and place it neatly inside the green bowl.",
            detection_targets=["red cup", "green bowl"],
            detection_min_score=0.25,
            scene_constraints="Keep the wheeled base stationary. Verify object grasp visually before lifting.",
            execution_mode="replanning",
            episode_timeout_s=1800,
            created_at=now,
            updated_at=now,
        ),
        ScenarioConfig(
            id="wfda_mobile_fetch",
            name="轮式折叠双臂 · 移动导航取物",
            description="完整移动操作模式：先降躯干导航到目标台面，停稳后切换桌面坐标执行抓取。",
            tags=["移动操作", "全功能"],
            integration="wheeled_folding_dual_arm",
            env_service_id="wheeled_folding_env",
            tool_profile="direct",
            use_sam3=False,
            default_instruction="Navigate to the table, locate the water bottle, pick it up safely, and hold it in front of the torso.",
            detection_targets=["water bottle", "table"],
            detection_min_score=0.25,
            scene_constraints="Lower torso before fast base travel. Switch to base_link poses once stationary.",
            execution_mode="replanning",
            episode_timeout_s=2400,
            created_at=now,
            updated_at=now,
        ),
        ScenarioConfig(
            id="wfda_readonly_inspect",
            name="轮式折叠双臂 · 只读安全巡检",
            description="仅开放观测与场景查询工具，不向模型暴露任何运动执行接口，用于安全巡检与视觉调试。",
            tags=["巡检", "只读"],
            integration="wheeled_folding_dual_arm",
            env_service_id="wheeled_folding_env",
            tool_profile="readonly",
            use_sam3=False,
            default_instruction="Capture views from all available cameras, identify obstacles and target objects, and report the scene state.",
            detection_targets=["obstacle", "target object"],
            detection_min_score=0.2,
            scene_constraints="Read-only inspection: report observations and potential hazards clearly.",
            execution_mode="replanning",
            episode_timeout_s=600,
            created_at=now,
            updated_at=now,
        ),
    ]


class ScenarioStore:
    """Thread-safe JSON persistence for L1 InfraConfig and L3 ScenarioConfig templates."""

    def __init__(self, config_dir: Path | str):
        self.config_dir = Path(config_dir).expanduser().resolve()
        self.infra_file = self.config_dir / "infra.json"
        self.scenarios_dir = self.config_dir / "scenarios"
        self._seed_marker = self.scenarios_dir / ".initialized"
        self._lock = threading.RLock()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self._infra = self._load_infra()
        self._scenarios = self._load_scenarios()

    def _load_infra(self) -> InfraConfig:
        if not self.infra_file.is_file():
            cfg = InfraConfig()
            self._save_infra(cfg)
            return cfg
        try:
            raw = json.loads(self.infra_file.read_text(encoding="utf-8"))
            data = raw.get("infra", raw) if isinstance(raw, dict) else {}
            _reject_secret_values(data)
            return InfraConfig.model_validate(data)
        except (OSError, ValueError, ValidationError):
            cfg = InfraConfig()
            return cfg

    def _save_infra(self, cfg: InfraConfig) -> None:
        write_json_atomic(
            self.infra_file,
            {
                "schema_version": 1,
                "updated_at": time.time(),
                "infra": cfg.model_dump(mode="json"),
            },
            ensure_ascii=False,
            trailing_newline=True,
        )

    def _load_scenarios(self) -> dict[str, ScenarioConfig]:
        scenarios: dict[str, ScenarioConfig] = {}
        needs_seed = not self.scenarios_dir.exists() or not self._seed_marker.is_file()
        self.scenarios_dir.mkdir(parents=True, exist_ok=True)
        for path in sorted(self.scenarios_dir.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                _reject_secret_values(raw)
                cfg = ScenarioConfig.model_validate(raw)
                scenarios[cfg.id] = cfg
            except (OSError, ValueError, ValidationError):
                continue
        if needs_seed and not scenarios:
            for starter in _starter_scenarios():
                scenarios[starter.id] = starter
                self._save_scenario(starter)
            self._seed_marker.write_text("1\n", encoding="utf-8")
        elif needs_seed:
            self._seed_marker.write_text("1\n", encoding="utf-8")
        return scenarios

    def _save_scenario(self, cfg: ScenarioConfig) -> None:
        path = self.scenarios_dir / f"{cfg.id}.json"
        write_json_atomic(
            path,
            cfg.model_dump(mode="json"),
            ensure_ascii=False,
            trailing_newline=True,
        )

    def get_infra(self) -> InfraConfig:
        with self._lock:
            return self._infra.model_copy(deep=True)

    def infra_payload(self) -> dict[str, Any]:
        cfg = self.get_infra()
        return {
            "config": cfg.model_dump(mode="json"),
            "default_config": InfraConfig().model_dump(mode="json"),
            "schema": infra_field_schema(),
            "env_key_status": {
                "api_key_env": {
                    "name": cfg.api_key_env,
                    "configured": bool(cfg.api_key_env and os.environ.get(cfg.api_key_env)),
                },
                "vla_review_api_key_env": {
                    "name": cfg.vla_review_api_key_env,
                    "configured": bool(cfg.vla_review_api_key_env and os.environ.get(cfg.vla_review_api_key_env)),
                },
            },
        }

    def update_infra(self, raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("Infrastructure config payload must be a JSON object")
        _reject_secret_values(raw)
        with self._lock:
            merged = {**self._infra.model_dump(mode="json"), **raw}
            validated = InfraConfig.model_validate(merged)
            self._infra = validated
            self._save_infra(validated)
        return self.infra_payload()

    def reset_infra(self) -> dict[str, Any]:
        with self._lock:
            self._infra = InfraConfig()
            self._save_infra(self._infra)
        return self.infra_payload()

    def list_scenarios(self) -> list[ScenarioConfig]:
        with self._lock:
            return [cfg.model_copy(deep=True) for cfg in sorted(self._scenarios.values(), key=lambda c: c.created_at)]

    def get_scenario(self, scenario_id: str) -> ScenarioConfig:
        with self._lock:
            cfg = self._scenarios.get(scenario_id)
            if cfg is None:
                raise KeyError(f"Unknown scenario: {scenario_id}")
            return cfg.model_copy(deep=True)

    def create_scenario(self, raw: dict[str, Any]) -> ScenarioConfig:
        if not isinstance(raw, dict):
            raise ValueError("Scenario payload must be a JSON object")
        _reject_secret_values(raw)
        data = {k: v for k, v in raw.items() if k not in {"config_version", "created_at", "updated_at"}}
        now = time.time()
        cfg = ScenarioConfig.model_validate({**data, "config_version": 1, "created_at": now, "updated_at": now})
        with self._lock:
            if cfg.id in self._scenarios:
                raise FileExistsError(f"Scenario '{cfg.id}' already exists")
            self._scenarios[cfg.id] = cfg
            self._save_scenario(cfg)
            self._seed_marker.write_text("1\n", encoding="utf-8")
        return cfg.model_copy(deep=True)

    def update_scenario(self, scenario_id: str, raw: dict[str, Any]) -> ScenarioConfig:
        if not isinstance(raw, dict):
            raise ValueError("Scenario payload must be a JSON object")
        _reject_secret_values(raw)
        with self._lock:
            existing = self._scenarios.get(scenario_id)
            if existing is None:
                raise KeyError(f"Unknown scenario: {scenario_id}")
            merged = existing.model_dump(mode="json")
            for key, value in raw.items():
                if key in {"id", "config_version", "created_at", "updated_at"}:
                    continue
                merged[key] = value
            merged["id"] = scenario_id
            merged["config_version"] = existing.config_version + 1
            merged["created_at"] = existing.created_at
            merged["updated_at"] = time.time()
            validated = ScenarioConfig.model_validate(merged)
            self._scenarios[scenario_id] = validated
            self._save_scenario(validated)
            return validated.model_copy(deep=True)

    def duplicate_scenario(self, scenario_id: str, *, new_id: str, new_name: str = "") -> ScenarioConfig:
        with self._lock:
            existing = self._scenarios.get(scenario_id)
            if existing is None:
                raise KeyError(f"Unknown scenario: {scenario_id}")
            payload = existing.model_dump(mode="json")
            payload["id"] = new_id
            payload["name"] = new_name.strip() or f"{existing.name}（副本）"
            return self.create_scenario(payload)

    def delete_scenario(self, scenario_id: str) -> None:
        with self._lock:
            if scenario_id not in self._scenarios:
                raise KeyError(f"Unknown scenario: {scenario_id}")
            self._scenarios.pop(scenario_id)
            path = self.scenarios_dir / f"{scenario_id}.json"
            path.unlink(missing_ok=True)


@dataclass
class ComposedRunPlan:
    """Validated L1 + L2 + L3 + L4 execution plan ready for dry-run preview or launch."""

    session_config: SessionConfig
    resolved_args: SimpleNamespace
    public_resolved: dict[str, Any]
    preflight: list[dict[str, Any]]
    env_url: str
    effective_instruction: str | None
    effective_targets: list[str]
    effective_min_score: float
    effective_constraints: str
    cli_preview: str


def _resolve_env_endpoint(
    scenario: ScenarioConfig,
    launch: RunLaunchRequest,
    service_manager: ServiceManager | None,
) -> tuple[str, dict[str, Any] | None]:
    if launch.env_url:
        return launch.env_url, None
    if scenario.env_url:
        return scenario.env_url, None
    if service_manager is not None and scenario.env_service_id:
        for target in service_manager.robot_service_targets():
            if target["service_id"] == scenario.env_service_id:
                return target["local_url"], target
    raise ValueError(
        f"Cannot resolve env_url for scenario '{scenario.id}'. "
        "Provide env_url or bind an existing managed env_service_id."
    )


def _build_cli_preview(args: SimpleNamespace) -> str:
    parts = [
        "uni-robot-agent",
        "run",
        "--integration",
        args.integration,
        "--agent",
        str(args.agent_backend),
        "--model",
        str(args.model),
        "--tool-profile",
        str(args.tool_profile),
        "--env-url",
        str(args.env_url),
    ]
    if args.no_sam3:
        parts.append("--no-sam3")
    elif args.sam3_url:
        parts.extend(["--sam3-url", str(args.sam3_url)])
    if args.action_model_url:
        parts.extend(["--action-model-url", str(args.action_model_url)])
    if args.provider_url:
        parts.extend(["--provider-url", str(args.provider_url)])
    if getattr(args, "provider_profile", None):
        parts.extend(["--provider-profile", str(args.provider_profile)])
    if getattr(args, "reasoning_effort", None):
        parts.extend(["--reasoning-effort", str(args.reasoning_effort)])
    if getattr(args, "execution_mode", None):
        parts.extend(["--execution-mode", str(args.execution_mode)])
    parts.extend(["--tool-return-mode", str(args.tool_return_mode)])
    parts.extend(["--resource-scheduling", str(args.resource_scheduling)])
    if args.max_turns:
        parts.extend(["--max-turns", str(args.max_turns)])
    parts.extend(["--episode-timeout-s", str(args.episode_timeout_s)])
    if args.instruction:
        parts.extend(["--instruction", args.instruction])
    return " ".join(shlex.quote(part) for part in parts)


def compose_run_plan(
    infra: InfraConfig,
    scenario: ScenarioConfig,
    launch: RunLaunchRequest | None = None,
    service_manager: ServiceManager | None = None,
) -> ComposedRunPlan:
    """Compose L1 + L2 + L3 + L4 into a validated SessionConfig and secret-free preflight."""
    launch = launch or RunLaunchRequest()
    env_url, managed_env = _resolve_env_endpoint(scenario, launch, service_manager)
    shared = service_manager.shared_service_endpoints() if service_manager is not None else {}

    sam3_url: str | None = None
    no_sam3 = True
    managed_sam3 = shared.get("sam3")
    if scenario.use_sam3:
        no_sam3 = False
        sam3_url = (
            scenario.sam3_url_override
            or infra.default_sam3_url
            or (managed_sam3["local_url"] if managed_sam3 else "")
            or None
        )
        if not sam3_url:
            raise ValueError("SAM3 is enabled for this scenario, but no SAM3 URL or managed service is configured")

    action_model_url: str | None = None
    managed_actor = shared.get("actor")
    if scenario.use_actor:
        action_model_url = (
            scenario.actor_url_override
            or infra.default_actor_url
            or (managed_actor["local_url"] if managed_actor else "")
            or None
        )
        if not action_model_url:
            raise ValueError("Actor is enabled for this scenario, but no Actor URL or managed service is configured")

    spec = load_integration(scenario.integration).get_integration_spec()
    integration_options = dict(scenario.integration_options)
    if scenario.robot_id and "robot_id" in type(spec.config_model).model_fields:
        integration_options.setdefault("robot_id", scenario.robot_id)

    effective_backend = scenario.agent_backend_override or infra.agent_backend
    effective_model = scenario.model_override or infra.model
    effective_effort = scenario.reasoning_effort_override or infra.reasoning_effort
    api_key = os.environ.get(infra.api_key_env) if infra.api_key_env else None

    agent_kwargs: dict[str, Any] = {
        "agent_backend": effective_backend,
        "model": effective_model,
        "context_policy": infra.context_policy,
    }
    if infra.provider_url:
        agent_kwargs["provider_url"] = infra.provider_url
        agent_kwargs["provider_timeout_s"] = infra.provider_timeout_s
        agent_kwargs["provider_retries"] = infra.provider_retries
        agent_kwargs["model_parallel_tool_calls"] = infra.model_parallel_tool_calls
    if infra.provider_profile:
        agent_kwargs["provider_profile"] = infra.provider_profile
    if effective_effort:
        agent_kwargs["reasoning_effort"] = effective_effort
    if api_key:
        agent_kwargs["api_key"] = api_key
    if infra.context_policy == "observation_window":
        agent_kwargs["context_observation_horizon"] = infra.context_observation_horizon
        if infra.context_max_input_tokens is not None:
            agent_kwargs["context_max_input_tokens"] = infra.context_max_input_tokens
    elif infra.context_policy == "sliding_window":
        if infra.context_max_input_tokens is not None:
            agent_kwargs["context_max_input_tokens"] = infra.context_max_input_tokens
        if infra.context_target_input_tokens is not None:
            agent_kwargs["context_target_input_tokens"] = infra.context_target_input_tokens

    agent_config = AgentConfig(**agent_kwargs)

    effective_instruction = (launch.instruction or scenario.default_instruction).strip() or None
    effective_targets = (
        list(launch.detection_targets)
        if launch.detection_targets is not None
        else list(scenario.detection_targets)
    )
    effective_min_score = (
        launch.detection_min_score
        if launch.detection_min_score is not None
        else scenario.detection_min_score
    )
    effective_constraints = (
        launch.scene_constraints.strip()
        if launch.scene_constraints is not None
        else scenario.scene_constraints.strip()
    )
    effective_max_turns = launch.max_turns if launch.max_turns is not None else scenario.max_turns
    effective_timeout_s = (
        launch.episode_timeout_s if launch.episode_timeout_s is not None else scenario.episode_timeout_s
    )
    tool_return_mode = "immediate" if scenario.tool_profile == "clean" else scenario.tool_return_mode

    session_kwargs: dict[str, Any] = {
        "integration": scenario.integration,
        "env_url": env_url,
        "agent": agent_config,
        "integration_options": integration_options,
        "instruction": effective_instruction,
        "sam3_url": sam3_url,
        "no_sam3": no_sam3,
        "action_model_url": action_model_url,
        "output_dir": Path(infra.default_output_dir),
        "episode_timeout_s": effective_timeout_s,
        "interaction_mode": scenario.interaction_mode,
        "tool_return_mode": tool_return_mode,
        "resource_scheduling": scenario.resource_scheduling,
        "execution_mode": scenario.execution_mode or None,
        "skill_writing": scenario.skill_writing,
        "tool_profile": scenario.tool_profile,
        "save_exchanges": infra.save_exchanges,
        "telemetry": infra.telemetry,
    }
    session_config = SessionConfig(**session_kwargs)
    resolved_args = session_config.resolve()
    # Attach runtime-only attributes expected by evaluator_entry / Session.
    resolved_args.max_turns = effective_max_turns
    resolved_args.log_level = infra.log_level
    resolved_args.monitor = False
    resolved_args._monitor_parent = True
    resolved_args._scenario_meta = {
        "scenario_id": scenario.id,
        "scenario_name": scenario.name,
        "run_label": launch.run_label.strip(),
        "detection_targets": effective_targets,
    }
    resolved_args._scenario_context = {
        "scenario_id": scenario.id,
        "scenario_name": scenario.name,
        "detection_targets": effective_targets,
        "detection_min_score": effective_min_score,
        "scene_constraints": effective_constraints,
    }
    review_key = os.environ.get(infra.vla_review_api_key_env) if infra.vla_review_api_key_env else None
    if review_key and hasattr(resolved_args, "_vla_review_api_key") and resolved_args._vla_review_api_key is None:
        resolved_args._vla_review_api_key = review_key

    # Build human-readable preflight checklist without exposing secrets.
    preflight: list[dict[str, Any]] = []
    if managed_env is not None:
        if managed_env["status"] == "running" and managed_env["healthy"]:
            preflight.append({
                "id": "env",
                "label": "机器人环境服务",
                "status": "ok",
                "message": f"托管服务 {managed_env['service_id']} 运行中且健康 ({env_url})",
                "service_id": managed_env["service_id"],
            })
        elif managed_env["status"] == "running":
            preflight.append({
                "id": "env",
                "label": "机器人环境服务",
                "status": "warn",
                "message": f"托管服务 {managed_env['service_id']} 运行中但健康探针未就绪 ({env_url})",
                "service_id": managed_env["service_id"],
            })
        else:
            preflight.append({
                "id": "env",
                "label": "机器人环境服务",
                "status": "warn",
                "message": f"托管服务 {managed_env['service_id']} 当前离线（状态：{managed_env['status']}），启动前请先拉起该服务",
                "service_id": managed_env["service_id"],
            })
    else:
        preflight.append({
            "id": "env",
            "label": "机器人环境服务",
            "status": "ok",
            "message": f"已指向外部环境端点：{env_url}",
        })

    if scenario.use_sam3:
        if managed_sam3 and sam3_url == managed_sam3["local_url"]:
            ok = managed_sam3["status"] == "running" and managed_sam3["healthy"]
            preflight.append({
                "id": "sam3",
                "label": "SAM3 感知分割服务",
                "status": "ok" if ok else "warn",
                "message": (
                    f"perception_sam3 健康就绪 ({sam3_url})"
                    if ok
                    else f"perception_sam3 当前状态：{managed_sam3['status']}，启动前请确认服务可用"
                ),
                "service_id": "perception_sam3",
            })
        else:
            preflight.append({
                "id": "sam3",
                "label": "SAM3 感知分割服务",
                "status": "ok",
                "message": f"已配置 SAM3 端点：{sam3_url}",
            })
    else:
        preflight.append({
            "id": "sam3",
            "label": "SAM3 感知分割服务",
            "status": "ok",
            "message": "当前场景未启用 SAM3（--no-sam3）",
        })

    if scenario.use_actor:
        if managed_actor and action_model_url == managed_actor["local_url"]:
            ok = managed_actor["status"] == "running" and managed_actor["healthy"]
            preflight.append({
                "id": "actor",
                "label": "VLA / Actor 策略服务",
                "status": "ok" if ok else "warn",
                "message": (
                    f"actor_service 健康就绪 ({action_model_url})"
                    if ok
                    else f"actor_service 当前状态：{managed_actor['status']}，启动前请确认服务可用"
                ),
                "service_id": "actor_service",
            })
        else:
            preflight.append({
                "id": "actor",
                "label": "VLA / Actor 策略服务",
                "status": "ok",
                "message": f"已配置 Actor 端点：{action_model_url}",
            })

    key_present = bool(infra.api_key_env and os.environ.get(infra.api_key_env))
    preflight.append({
        "id": "credentials",
        "label": "模型密钥环境变量",
        "status": "ok" if key_present else "warn",
        "message": (
            f"环境变量 {infra.api_key_env} 已就绪（不会落盘）"
            if key_present
            else f"环境变量 {infra.api_key_env or '(未设置)'} 当前为空；若规划器后端依赖该 Key，请先在服务端环境中导出"
        ),
    })

    preflight.append({
        "id": "instruction",
        "label": "有效任务口令",
        "status": "ok" if effective_instruction else "warn",
        "message": (
            "已提供任务口令"
            if effective_instruction
            else "未填写口令，将回退到环境服务 /info 返回的默认任务描述"
        ),
    })

    return ComposedRunPlan(
        session_config=session_config,
        resolved_args=resolved_args,
        public_resolved=public_config(resolved_args),
        preflight=preflight,
        env_url=env_url,
        effective_instruction=effective_instruction,
        effective_targets=effective_targets,
        effective_min_score=effective_min_score,
        effective_constraints=effective_constraints,
        cli_preview=_build_cli_preview(resolved_args),
    )
