"""Supervised multi-run launcher with single-robot exclusive lease protection."""

from __future__ import annotations

import hashlib
import json
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from uni_robot_agent.artifacts.run import write_json_atomic
from uni_robot_agent.services.deployment.process import OwnedProcess
from uni_robot_agent.services.deployment.scenario_store import (
    RunLaunchRequest,
    ScenarioStore,
    compose_run_plan,
)
from uni_robot_agent.services.deployment.service_manager import ServiceManager

_ACTIVE_STATES = frozenset({"starting", "running", "stopping"})


class RobotBusyError(RuntimeError):
    """Raised when attempting to launch a concurrent run on an already-leased robot endpoint."""

    def __init__(self, *, env_url: str, active_run_id: str, active_scenario_id: str):
        super().__init__(
            f"Robot endpoint {env_url} is currently occupied by active run "
            f"{active_run_id} (scenario '{active_scenario_id}'). Stop it or select another robot endpoint."
        )
        self.env_url = env_url
        self.active_run_id = active_run_id
        self.active_scenario_id = active_scenario_id


def normalize_env_target(url: str) -> str:
    """Normalize an environment HTTP URL for single-robot lease matching."""
    parsed = urlsplit(url.strip())
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").lower()
    if host in {"0.0.0.0", "localhost", "::", "::1"}:
        host = "127.0.0.1"
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}:{port}{path}"


def _redact_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlsplit(url)
    host = parsed.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def _run_id_for_dir(path: Path) -> str:
    """Match Collection's deterministic run ID hash in ui/web/server.py."""
    return hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]


def _default_launch_command(run_dir: Path, resolved_args: Any) -> list[str]:
    del run_dir, resolved_args
    return [
        sys.executable,
        "-c",
        "from uni_robot_agent.services.deployment.manager import evaluator_entry; evaluator_entry()",
    ]


@dataclass
class _ManagedRun:
    run_id: str
    scenario_id: str
    scenario_name: str
    run_label: str
    session_dir: Path
    env_url: str
    target_key: str
    integration: str
    model: str
    tool_profile: str
    instruction: str
    detection_targets: list[str]
    episode_timeout_s: int
    process: OwnedProcess
    log_path: Path
    started_at: float
    status: str = "starting"
    finished_at: float | None = None
    exit_code: int | None = None
    error: str | None = None
    stop_requested: bool = False
    monitor_record: dict[str, Any] = field(default_factory=dict)
    monitor_lock: threading.Lock = field(default_factory=threading.Lock)
    watcher: threading.Thread | None = None

    def update_monitor(self, **fields: Any) -> None:
        with self.monitor_lock:
            self.monitor_record.update(fields)
            write_json_atomic(self.session_dir / "monitor.json", self.monitor_record)

    def serialize(self) -> dict[str, Any]:
        pid = self.process.process.pid if self.process.process is not None and self.status in _ACTIVE_STATES else None
        return {
            "run_id": self.run_id,
            "scenario_id": self.scenario_id,
            "scenario_name": self.scenario_name,
            "run_label": self.run_label,
            "status": self.status,
            "active": self.status in _ACTIVE_STATES,
            "pid": pid,
            "session_dir": str(self.session_dir),
            "env_url": _redact_url(self.env_url),
            "integration": self.integration,
            "model": self.model,
            "tool_profile": self.tool_profile,
            "instruction": self.instruction,
            "detection_targets": list(self.detection_targets),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "error": self.error,
            "log_path": str(self.log_path),
        }


class TaskRunManager:
    """Supervise isolated agent subprocesses with per-robot exclusive leases."""

    def __init__(
        self,
        scenario_store: ScenarioStore,
        service_manager: ServiceManager | None,
        runs_root: Path | str,
        *,
        work_dir: Path | str | None = None,
        launch_command_factory: Callable[[Path, Any], list[str]] | None = None,
        heartbeat_interval_s: float = 2.0,
    ):
        self.scenario_store = scenario_store
        self.service_manager = service_manager
        self.runs_root = Path(runs_root).expanduser().resolve()
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.work_dir = Path(work_dir).expanduser().resolve() if work_dir else Path.cwd().resolve()
        self._launch_command_factory = launch_command_factory or _default_launch_command
        self._heartbeat_interval_s = max(0.2, float(heartbeat_interval_s))
        self._lock = threading.RLock()
        self._runs: dict[str, _ManagedRun] = {}
        self._env_leases: dict[str, str] = {}

    def _refresh_locked(self) -> None:
        for entry in list(self._runs.values()):
            if entry.status in _ACTIVE_STATES and entry.process.process is not None:
                rc = entry.process.process.poll()
                if rc is not None:
                    self._mark_exited_locked(entry, rc)

    def _mark_exited_locked(self, entry: _ManagedRun, rc: int) -> None:
        if entry.status not in _ACTIVE_STATES:
            return
        entry.exit_code = rc
        entry.finished_at = entry.finished_at or time.time()
        if self._env_leases.get(entry.target_key) == entry.run_id:
            self._env_leases.pop(entry.target_key, None)
        has_result = (entry.session_dir / "result.json").is_file()
        if entry.stop_requested:
            entry.status = "cancelled"
        elif rc != 0:
            entry.status = "error"
            if not entry.error:
                entry.error = self._tail_error_excerpt(entry.log_path) or f"Process exited with code {rc}"
        else:
            entry.status = "finished"
        updates: dict[str, Any] = {"finished_at": entry.finished_at}
        if not has_result:
            updates["state"] = entry.status
            if entry.error:
                updates["error"] = entry.error
        try:
            entry.update_monitor(**updates)
        except OSError:
            pass

    def _tail_error_excerpt(self, log_path: Path, max_lines: int = 4) -> str:
        if not log_path.is_file():
            return ""
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as stream:
                lines = [line.strip() for line in deque(stream, maxlen=max_lines) if line.strip()]
            return " | ".join(lines)[-500:]
        except OSError:
            return ""

    def launch(self, scenario_id: str, launch_request: RunLaunchRequest | None = None) -> dict[str, Any]:
        request = launch_request or RunLaunchRequest()
        scenario = self.scenario_store.get_scenario(scenario_id)
        infra = self.scenario_store.get_infra()
        plan = compose_run_plan(infra, scenario, request, self.service_manager)

        if request.dry_run:
            return {
                "dry_run": True,
                "valid": True,
                "scenario_id": scenario.id,
                "scenario_name": scenario.name,
                "env_url": _redact_url(plan.env_url),
                "effective_instruction": plan.effective_instruction,
                "detection_targets": plan.effective_targets,
                "preflight": plan.preflight,
                "resolved_config": plan.public_resolved,
                "cli_preview": plan.cli_preview,
            }

        target_key = normalize_env_target(plan.env_url)
        with self._lock:
            self._refresh_locked()
            existing_run_id = self._env_leases.get(target_key)
            if existing_run_id is not None:
                existing = self._runs.get(existing_run_id)
                if existing is not None and existing.status in _ACTIVE_STATES:
                    raise RobotBusyError(
                        env_url=_redact_url(plan.env_url),
                        active_run_id=existing.run_id,
                        active_scenario_id=existing.scenario_id,
                    )
                self._env_leases.pop(target_key, None)

            stamp = int(time.time())
            run_dir = (self.runs_root / f"{scenario.id}_{stamp}_{uuid4().hex[:8]}").resolve()
            run_dir.mkdir(parents=True, exist_ok=False)
            run_id = _run_id_for_dir(run_dir)
            log_path = run_dir / "runner.log"
            started_at = time.time()

            resolved_args = plan.resolved_args
            resolved_args._session_dir = str(run_dir)
            resolved_args.output_dir = str(self.runs_root)
            effective_task = request.run_label.strip() or scenario.name
            monitor_record: dict[str, Any] = {
                "state": "starting",
                "started_at": started_at,
                "heartbeat_at": started_at,
                "integration": resolved_args.integration,
                "model": resolved_args.model,
                "task": effective_task,
                "instruction": plan.effective_instruction or "",
                "episode_timeout_s": resolved_args.episode_timeout_s,
                "scenario_id": scenario.id,
                "scenario_name": scenario.name,
                "run_label": request.run_label.strip(),
                "detection_targets": plan.effective_targets,
                "tool_profile": resolved_args.tool_profile,
                "env_url": _redact_url(plan.env_url),
                "managed_run_id": run_id,
            }
            write_json_atomic(run_dir / "monitor.json", monitor_record)
            write_json_atomic(
                run_dir / "scenario_run_config.json",
                {
                    "scenario_id": scenario.id,
                    "scenario_name": scenario.name,
                    "scenario_version": scenario.config_version,
                    "run_id": run_id,
                    "run_label": request.run_label.strip(),
                    "effective_instruction": plan.effective_instruction,
                    "detection_targets": plan.effective_targets,
                    "detection_min_score": plan.effective_min_score,
                    "scene_constraints": plan.effective_constraints,
                    "resolved_config": plan.public_resolved,
                    "cli_preview": plan.cli_preview,
                    "preflight": plan.preflight,
                },
                ensure_ascii=False,
                trailing_newline=True,
            )

            cmd = self._launch_command_factory(run_dir, resolved_args)
            env = {"PYTHONUNBUFFERED": "1"}
            proc = OwnedProcess(cmd, environment=env, cwd=self.work_dir, log_path=log_path, shutdown_timeout=15)
            # Secrets travel strictly via stdin JSON to evaluator_entry, never argv or disk.
            stdin_payload = json.dumps(vars(resolved_args), default=str).encode("utf-8")
            proc.start(input_data=stdin_payload)

            entry = _ManagedRun(
                run_id=run_id,
                scenario_id=scenario.id,
                scenario_name=scenario.name,
                run_label=request.run_label.strip(),
                session_dir=run_dir,
                env_url=plan.env_url,
                target_key=target_key,
                integration=resolved_args.integration,
                model=str(resolved_args.model),
                tool_profile=str(resolved_args.tool_profile),
                instruction=plan.effective_instruction or "",
                detection_targets=list(plan.effective_targets),
                episode_timeout_s=int(resolved_args.episode_timeout_s),
                process=proc,
                log_path=log_path,
                started_at=started_at,
                status="running",
                monitor_record=monitor_record,
            )
            entry.update_monitor(state="running", heartbeat_at=time.time())
            self._runs[run_id] = entry
            self._env_leases[target_key] = run_id
            watcher = threading.Thread(target=self._watch_run, args=(entry,), name=f"run-watch-{run_id[:8]}", daemon=True)
            entry.watcher = watcher
            watcher.start()

            return {
                **entry.serialize(),
                "preflight": plan.preflight,
                "resolved_config": plan.public_resolved,
                "cli_preview": plan.cli_preview,
            }

    def _watch_run(self, entry: _ManagedRun) -> None:
        while True:
            proc = entry.process.process
            if proc is None:
                return
            rc = proc.poll()
            if rc is not None:
                try:
                    entry.process.close()
                except Exception:
                    pass
                with self._lock:
                    self._mark_exited_locked(entry, rc)
                return
            with self._lock:
                if entry.status in {"starting", "running"}:
                    try:
                        entry.update_monitor(heartbeat_at=time.time())
                    except OSError:
                        pass
            time.sleep(self._heartbeat_interval_s)

    def stop(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            self._refresh_locked()
            entry = self._runs.get(run_id)
            if entry is None:
                raise KeyError(f"Unknown managed run: {run_id}")
            if entry.status not in _ACTIVE_STATES:
                raise RuntimeError(f"Run '{run_id}' is not active (status={entry.status})")
            entry.stop_requested = True
            entry.status = "stopping"
            proc = entry.process

        sig = signal.SIGINT if sys.platform != "win32" else signal.SIGTERM
        try:
            proc.close(sig=sig)
        finally:
            rc = proc.process.returncode if proc.process is not None else -1
            with self._lock:
                self._mark_exited_locked(entry, 0 if rc is None else rc)
                return entry.serialize()

    def list_active(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_locked()
            runs = [entry.serialize() for entry in sorted(self._runs.values(), key=lambda r: r.started_at, reverse=True)]
            leases = {
                key: {
                    "run_id": run_id,
                    "scenario_id": self._runs[run_id].scenario_id,
                    "env_url": _redact_url(self._runs[run_id].env_url),
                }
                for key, run_id in self._env_leases.items()
                if run_id in self._runs and self._runs[run_id].status in _ACTIVE_STATES
            }
            return {
                "active_runs": [item for item in runs if item["active"]],
                "recent_runs": runs[:50],
                "leases": leases,
            }

    def get_managed_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._refresh_locked()
            entry = self._runs.get(run_id)
            return entry.serialize() if entry is not None else None

    def lease_for_env(self, env_url: str) -> dict[str, Any] | None:
        if not env_url:
            return None
        target_key = normalize_env_target(env_url)
        with self._lock:
            self._refresh_locked()
            run_id = self._env_leases.get(target_key)
            if not run_id:
                return None
            entry = self._runs.get(run_id)
            if entry is None or entry.status not in _ACTIVE_STATES:
                return None
            return {
                "run_id": entry.run_id,
                "scenario_id": entry.scenario_id,
                "scenario_name": entry.scenario_name,
                "env_url": _redact_url(entry.env_url),
            }

    def has_active_runs_for_scenario(self, scenario_id: str) -> bool:
        with self._lock:
            self._refresh_locked()
            return any(
                entry.scenario_id == scenario_id and entry.status in _ACTIVE_STATES
                for entry in self._runs.values()
            )

    def read_runner_log(self, run_id: str, *, tail: int = 200, run_dir: Path | None = None) -> dict[str, Any]:
        log_path: Path | None = None
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is not None:
                log_path = entry.log_path
        if log_path is None and run_dir is not None:
            log_path = Path(run_dir).resolve() / "runner.log"
        if log_path is None or not log_path.is_file():
            return {"run_id": run_id, "lines": [], "size_bytes": 0, "updated_at": None}
        limit = max(1, min(2000, int(tail)))
        with log_path.open("r", encoding="utf-8", errors="replace") as stream:
            lines = list(deque((line.rstrip("\r\n") for line in stream), maxlen=limit))
        stat = log_path.stat()
        return {
            "run_id": run_id,
            "lines": lines,
            "size_bytes": stat.st_size,
            "updated_at": stat.st_mtime,
        }

    def shutdown_all(self) -> None:
        with self._lock:
            active_ids = [run_id for run_id, entry in self._runs.items() if entry.status in _ACTIVE_STATES]
        for run_id in active_ids:
            try:
                self.stop(run_id)
            except Exception:
                continue
