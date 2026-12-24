"""FastAPI routes for managed services, configuration, health probes, and log streaming."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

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


def build_services_router(manager: ServiceManager, closing_event) -> APIRouter:
    router = APIRouter()

    @router.get("/api/system/health")
    def system_health():
        return manager.system_health()

    @router.get("/api/services")
    def list_services(probe: bool = False):
        return {"services": manager.list_services(probe=probe)}

    @router.get("/api/services/events")
    async def service_events(request: Request):
        async def stream():
            last_payload = None
            tick = 0
            while not closing_event.is_set():
                if await request.is_disconnected():
                    break
                # Probe running services every ~3 ticks (3s) to avoid excess HTTP polling.
                should_probe = tick % 3 == 0
                tick += 1
                payload = await run_in_threadpool(
                    lambda: {
                        "services": manager.list_services(probe=should_probe),
                        "system": manager.system_health(),
                    }
                )
                encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                if encoded != last_payload:
                    last_payload = encoded
                    yield f"event: services\ndata: {encoded}\n\n"
                else:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(1.0)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.get("/api/services/{service_id}")
    def get_service(service_id: str, probe: bool = True):
        try:
            return manager.get_service(service_id, probe=probe)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None

    @router.post("/api/services/{service_id}/start")
    def start_service(service_id: str):
        try:
            return manager.start(service_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except (ValueError, RuntimeError, OSError) as error:
            raise HTTPException(400, str(error)) from None

    @router.post("/api/services/{service_id}/stop")
    def stop_service(service_id: str):
        try:
            return manager.stop(service_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except (ValueError, RuntimeError, OSError) as error:
            raise HTTPException(400, str(error)) from None

    @router.post("/api/services/{service_id}/restart")
    def restart_service(service_id: str):
        try:
            return manager.restart(service_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except (ValueError, RuntimeError, OSError) as error:
            raise HTTPException(400, str(error)) from None

    @router.put("/api/services/{service_id}/config")
    def update_config(service_id: str, payload: dict[str, Any] = Body(...)):
        config_data = payload.get("config", payload) if isinstance(payload, dict) else payload
        try:
            return manager.update_config(service_id, config_data)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None
        except ValidationError as error:
            raise HTTPException(422, _validation_detail(error)) from None
        except ValueError as error:
            raise HTTPException(422, {"message": str(error), "errors": []}) from None

    @router.post("/api/services/{service_id}/config/reset")
    def reset_config(service_id: str):
        try:
            return manager.reset_config(service_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None

    @router.get("/api/services/{service_id}/logs")
    def service_logs(service_id: str, tail: int = 200):
        try:
            return manager.read_logs(service_id, tail=tail)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None

    @router.get("/api/services/{service_id}/logs/stream")
    async def service_logs_stream(service_id: str, request: Request, tail: int = 200):
        try:
            await run_in_threadpool(manager.get_service, service_id, probe=False)
        except KeyError as error:
            raise HTTPException(404, str(error)) from None

        async def stream():
            last_signature = None
            while not closing_event.is_set():
                if await request.is_disconnected():
                    break
                data = await run_in_threadpool(lambda: manager.read_logs(service_id, tail=tail))
                signature = (data.get("size_bytes"), data.get("updated_at"), len(data.get("lines", ())))
                if signature != last_signature:
                    last_signature = signature
                    yield f"event: logs\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                else:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.8)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router
