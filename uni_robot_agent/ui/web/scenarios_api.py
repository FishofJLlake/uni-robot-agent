"""FastAPI routes for L1 infra config, L3 task scenarios, and L4 concurrent run control."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException
from pydantic import ValidationError

from uni_robot_agent.services.deployment.run_manager import RobotBusyError, TaskRunManager
from uni_robot_agent.services.deployment.scenario_store import (
    RunLaunchRequest,
    ScenarioStore,
    build_catalog,
    compose_run_plan,
    scenario_field_schema,
)
from uni_robot_agent.services.deployment.service_manager import ServiceManager


def _validation_detail(error: ValidationError) -> dict[str, Any]:
    return {
        "message": "Configuration validation failed",
        "errors": [
            {
                "field": ".".join(str(part) for part in item.get("loc", ())) or "config",
                "message": item.get("msg", "Invalid value"),
            }
            for item in error.errors()
        ],
    }


def _enrich_scenario(
    scenario,
    infra,
    service_manager: ServiceManager | None,
    run_manager: TaskRunManager | None,
    all_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    scenario_runs = [item for item in all_runs if item.get("scenario_id") == scenario.id]
    active_ids: set[str] = set()
    if run_manager is not None:
        active_ids = {
            item["run_id"]
            for item in run_manager.list_active()["active_runs"]
            if item["scenario_id"] == scenario.id
        }
    enriched_runs = [
        {**item, "managed_active": item["id"] in active_ids}
        for item in sorted(scenario_runs, key=lambda r: r.get("started_at") or 0, reverse=True)
    ]
    live_count = sum(
        1
        for item in enriched_runs
        if item["managed_active"] or item.get("status") in {"starting", "running", "deploying", "finishing"}
    )
    success_count = sum(1 for item in enriched_runs if item.get("status") == "success")

    preflight: list[dict[str, Any]] = []
    resolved_preview: dict[str, Any] | None = None
    cli_preview = ""
    env_url = scenario.env_url
    compose_error: str | None = None
    busy: dict[str, Any] | None = None
    try:
        plan = compose_run_plan(infra, scenario, RunLaunchRequest(), service_manager)
        preflight = plan.preflight
        resolved_preview = plan.public_resolved
        cli_preview = plan.cli_preview
        env_url = plan.env_url
    except Exception as error:
        compose_error = str(error)
        preflight = [
            {
                "id": "compose",
                "label": "配置校验",
                "status": "error",
                "message": compose_error,
            }
        ]
    if run_manager is not None and env_url:
        busy = run_manager.lease_for_env(env_url)

    return {
        "config": scenario.model_dump(mode="json"),
        "env_url": env_url,
        "preflight": preflight,
        "resolved_config": resolved_preview,
        "cli_preview": cli_preview,
        "compose_error": compose_error,
        "busy": busy,
        "stats": {
            "total_runs": len(enriched_runs),
            "active_runs": live_count,
            "success_count": success_count,
            "last_run_at": enriched_runs[0].get("started_at") if enriched_runs else None,
            "last_status": enriched_runs[0].get("status") if enriched_runs else None,
        },
        "runs": enriched_runs,
    }


def build_scenarios_router(
    scenario_store: ScenarioStore,
    run_manager: TaskRunManager | None,
    service_manager: ServiceManager | None,
    collection,
    closing_event,
) -> APIRouter:
    del closing_event
    router = APIRouter()

    # --- Catalog & L1 Global Infrastructure Config ---

    @router.get("/api/catalog")
    def catalog():
        return build_catalog(service_manager)

    @router.get("/api/infra")
    def get_infra():
        return scenario_store.infra_payload()

    @router.put("/api/infra")
    def update_infra(payload: dict[str, Any] = Body(...)):
        data = payload.get("config", payload) if isinstance(payload, dict) else payload
        try:
            return scenario_store.update_infra(data)
        except ValidationError as error:
            raise HTTPException(422, _validation_detail(error)) from None
        except ValueError as error:
            raise HTTPException(422, {"message": str(error), "errors": []}) from None

    @router.post("/api/infra/reset")
    def reset_infra():
        return scenario_store.reset_infra()

    # --- L3 Task Scenarios ---

    @router.get("/api/scenarios/schema")
    def scenarios_schema():
        return {"schema": scenario_field_schema()}

    @router.get("/api/scenarios")
    def list_scenarios():
        all_runs = collection.overview()
        infra = scenario_store.get_infra()
        items = []
        for scenario in scenario_store.list_scenarios():
            detail = _enrich_scenario(scenario, infra, service_manager, run_manager, all_runs)
            detail.pop("runs", None)
            items.append(detail)
        active = run_manager.list_active() if run_manager is not None else {"active_runs": [], "leases": {}}
        return {
            "scenarios": items,
            "summary": {
                "total_scenarios": len(items),
                "active_runs": len(active["active_runs"]),
                "leased_robots": len(active["leases"]),
                "total_runs": len(all_runs),
            },
        }

    @router.post("/api/scenarios", status_code=201)
    def create_scenario(payload: dict[str, Any] = Body(...)):
        data = payload.get("config", payload) if isinstance(payload, dict) else payload
        try:
            created = scenario_store.create_scenario(data)
        except FileExistsError as error:
            raise HTTPException(409, str(error)) from None
        except ValidationError as error:
            raise HTTPException(422, _validation_detail(error)) from None
        except ValueError as error:
            raise HTTPException(422, {"message": str(error), "errors": []}) from None
        all_runs = collection.overview()
        return _enrich_scenario(created, scenario_store.get_infra(), service_manager, run_manager, all_runs)

    @router.get("/api/scenarios/{scenario_id}")
    def get_scenario(scenario_id: str):
        try:
            scenario = scenario_store.get_scenario(scenario_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        all_runs = collection.overview()
        return _enrich_scenario(scenario, scenario_store.get_infra(), service_manager, run_manager, all_runs)

    @router.put("/api/scenarios/{scenario_id}")
    def update_scenario(scenario_id: str, payload: dict[str, Any] = Body(...)):
        data = payload.get("config", payload) if isinstance(payload, dict) else payload
        try:
            updated = scenario_store.update_scenario(scenario_id, data)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except ValidationError as error:
            raise HTTPException(422, _validation_detail(error)) from None
        except ValueError as error:
            raise HTTPException(422, {"message": str(error), "errors": []}) from None
        all_runs = collection.overview()
        return _enrich_scenario(updated, scenario_store.get_infra(), service_manager, run_manager, all_runs)

    @router.post("/api/scenarios/{scenario_id}/duplicate", status_code=201)
    def duplicate_scenario(scenario_id: str, payload: dict[str, Any] = Body(...)):
        new_id = str(payload.get("id", "")).strip()
        new_name = str(payload.get("name", "")).strip()
        try:
            duplicated = scenario_store.duplicate_scenario(scenario_id, new_id=new_id, new_name=new_name)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except FileExistsError as error:
            raise HTTPException(409, str(error)) from None
        except ValidationError as error:
            raise HTTPException(422, _validation_detail(error)) from None
        except ValueError as error:
            raise HTTPException(422, {"message": str(error), "errors": []}) from None
        all_runs = collection.overview()
        return _enrich_scenario(duplicated, scenario_store.get_infra(), service_manager, run_manager, all_runs)

    @router.delete("/api/scenarios/{scenario_id}")
    def delete_scenario(scenario_id: str):
        if run_manager is not None and run_manager.has_active_runs_for_scenario(scenario_id):
            raise HTTPException(409, f"Scenario '{scenario_id}' has active runs; stop them before deleting")
        try:
            scenario_store.delete_scenario(scenario_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        return {"deleted": True, "id": scenario_id}

    @router.post("/api/scenarios/{scenario_id}/validate")
    def validate_scenario(scenario_id: str, payload: dict[str, Any] = Body(default_factory=dict)):
        try:
            scenario = scenario_store.get_scenario(scenario_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        try:
            launch = RunLaunchRequest.model_validate(payload or {})
            plan = compose_run_plan(scenario_store.get_infra(), scenario, launch, service_manager)
        except ValidationError as error:
            raise HTTPException(422, _validation_detail(error)) from None
        except ValueError as error:
            raise HTTPException(422, {"message": str(error), "errors": []}) from None
        return {
            "valid": True,
            "scenario_id": scenario.id,
            "env_url": plan.env_url,
            "effective_instruction": plan.effective_instruction,
            "detection_targets": plan.effective_targets,
            "preflight": plan.preflight,
            "resolved_config": plan.public_resolved,
            "cli_preview": plan.cli_preview,
        }

    # --- L4 Dynamic Run Launch & Monitoring ---

    @router.post("/api/scenarios/{scenario_id}/runs")
    def launch_scenario_run(scenario_id: str, payload: dict[str, Any] = Body(default_factory=dict)):
        if run_manager is None:
            raise HTTPException(503, "Run launcher is disabled in this mode")
        try:
            launch = RunLaunchRequest.model_validate(payload or {})
            result = run_manager.launch(scenario_id, launch)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except RobotBusyError as error:
            raise HTTPException(
                409,
                {
                    "message": str(error),
                    "active_run_id": error.active_run_id,
                    "active_scenario_id": error.active_scenario_id,
                    "env_url": error.env_url,
                },
            ) from None
        except ValidationError as error:
            raise HTTPException(422, _validation_detail(error)) from None
        except (ValueError, RuntimeError, OSError) as error:
            raise HTTPException(422, {"message": str(error), "errors": []}) from None
        if not result.get("dry_run"):
            collection.rescan()
        from fastapi.responses import JSONResponse
        return JSONResponse(result, status_code=200 if result.get("dry_run") else 201)

    @router.get("/api/scenarios/{scenario_id}/runs")
    def scenario_runs(scenario_id: str):
        try:
            scenario_store.get_scenario(scenario_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        all_runs = collection.overview()
        active_map = {}
        if run_manager is not None:
            active_map = {
                item["run_id"]: item
                for item in run_manager.list_active()["active_runs"]
                if item["scenario_id"] == scenario_id
            }
        runs = [
            {**item, "managed_active": item["id"] in active_map}
            for item in all_runs
            if item.get("scenario_id") == scenario_id
        ]
        runs.sort(key=lambda r: r.get("started_at") or 0, reverse=True)
        return {"scenario_id": scenario_id, "runs": runs, "active_runs": list(active_map.values())}

    @router.get("/api/active-runs")
    def active_runs():
        if run_manager is None:
            return {"active_runs": [], "recent_runs": [], "leases": {}}
        return run_manager.list_active()

    @router.post("/api/runs/{run_id}/stop")
    def stop_run(run_id: str):
        if run_manager is None:
            raise HTTPException(503, "Run control is disabled in this mode")
        try:
            stopped = run_manager.stop(run_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except RuntimeError as error:
            raise HTTPException(409, str(error)) from None
        collection.rescan()
        return stopped

    @router.get("/api/runs/{run_id}/runner-log")
    def runner_log(run_id: str, tail: int = 200):
        run_dir = None
        try:
            run_dir = collection.reader(run_id).root
        except HTTPException:
            pass
        if run_manager is not None:
            return run_manager.read_runner_log(run_id, tail=tail, run_dir=run_dir)
        if run_dir is None:
            raise HTTPException(404, "Unknown run")
        from collections import deque
        log_path = run_dir / "runner.log"
        if not log_path.is_file():
            return {"run_id": run_id, "lines": [], "size_bytes": 0, "updated_at": None}
        limit = max(1, min(2000, int(tail)))
        with log_path.open("r", encoding="utf-8", errors="replace") as stream:
            lines = list(deque((line.rstrip("\r\n") for line in stream), maxlen=limit))
        stat = log_path.stat()
        return {"run_id": run_id, "lines": lines, "size_bytes": stat.st_size, "updated_at": stat.st_mtime}

    return router
