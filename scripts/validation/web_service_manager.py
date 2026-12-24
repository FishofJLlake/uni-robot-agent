"""Validation suite for ServiceManager lifecycle/config persistence and upgraded Web UI APIs.

Run from repository root:
    PYTHONPATH=. python scripts/validation/web_service_manager.py
"""

from __future__ import annotations

import json
import socket
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from uni_robot_agent.services.deployment.service_manager import ServiceManager
from uni_robot_agent.ui.web.server import Collection, create_monitor_app
from uni_robot_agent.ui.web.state import project


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class WebServiceManagerTests(unittest.TestCase):
    def test_config_validation_persistence_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "svc_cfg"
            mgr = ServiceManager(cfg_dir)

            # Reject invalid port and inverted torso bounds
            with self.assertRaises(Exception):
                mgr.update_config("wheeled_folding_env", {**mgr.get_service("wheeled_folding_env", probe=False)["config"], "port": 70000})
            with self.assertRaises(Exception):
                mgr.update_config(
                    "wheeled_folding_env",
                    {
                        **mgr.get_service("wheeled_folding_env", probe=False)["config"],
                        "torso_min_height_m": 1.5,
                        "torso_max_height_m": 1.2,
                    },
                )
            # Reject secret-like key
            with self.assertRaises(ValueError):
                mgr.update_config("wheeled_folding_env", {"api_key": "should-not-save"})

            # Persist valid change and verify reload
            port = _free_port()
            current = mgr.get_service("wheeled_folding_env", probe=False)["config"]
            updated = mgr.update_config(
                "wheeled_folding_env",
                {**current, "host": "127.0.0.1", "port": port, "robot_id": "wfda-test-99"},
            )
            self.assertEqual(updated["config_version"], 2)
            self.assertEqual(updated["config"]["robot_id"], "wfda-test-99")

            reloaded = ServiceManager(cfg_dir)
            svc = reloaded.get_service("wheeled_folding_env", probe=False)
            self.assertEqual(svc["config"]["port"], port)
            self.assertEqual(svc["config"]["robot_id"], "wfda-test-99")

            # Reset restores defaults
            reset = reloaded.reset_config("wheeled_folding_env")
            self.assertEqual(reset["config"]["robot_id"], "wfda-proto-01")
            self.assertEqual(reset["config_version"], 3)

    def test_service_lifecycle_restart_required_and_web_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            cfg_dir = tmpdir / "svc_cfg"
            runs_dir = tmpdir / "runs"
            runs_dir.mkdir()
            mgr = ServiceManager(cfg_dir, work_dir=Path.cwd())
            port1 = _free_port()
            port2 = _free_port()
            collection = Collection([], archive_scopes=[runs_dir], source_paths=[runs_dir])
            app = create_monitor_app(collection, service_manager=mgr)
            client = TestClient(app)
            try:
                # Capabilities and HTML pages
                self.assertEqual(client.get("/api/capabilities").json(), {"services_enabled": True, "read_only": False})
                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(client.get("/services").status_code, 200)
                self.assertEqual(client.get("/api/system/health").status_code, 200)
                self.assertEqual(client.get("/api/runs").json(), [])

                # Update config and start real mock env service subprocess
                base_cfg = client.get("/api/services/wheeled_folding_env?probe=false").json()["config"]
                base_cfg.update(
                    {
                        "host": "127.0.0.1",
                        "port": port1,
                        "bridge_mode": "mock",
                        "output_dir": str(tmpdir / "wfda_env_1"),
                    }
                )
                r = client.put("/api/services/wheeled_folding_env/config", json={"config": base_cfg})
                self.assertEqual(r.status_code, 200, r.text)

                started = client.post("/api/services/wheeled_folding_env/start")
                self.assertEqual(started.status_code, 200, started.text)
                data = started.json()
                self.assertEqual(data["status"], "running")
                self.assertIsNotNone(data["pid"])
                self.assertTrue(data["health"]["healthy"], data["health"])
                self.assertEqual(data["health"]["info"]["integration"], "wheeled_folding_dual_arm")

                # Logs readable
                logs = client.get("/api/services/wheeled_folding_env/logs?tail=50").json()
                self.assertTrue(len(logs["lines"]) >= 1)

                # Modifying config while running flags restart_required=True
                new_cfg = dict(base_cfg, port=port2, robot_id="wfda-restarted")
                upd = client.put("/api/services/wheeled_folding_env/config", json={"config": new_cfg}).json()
                self.assertTrue(upd["restart_required"])

                # Restart picks up new port and robot_id
                restarted = client.post("/api/services/wheeled_folding_env/restart").json()
                self.assertEqual(restarted["status"], "running")
                self.assertFalse(restarted["restart_required"])
                self.assertEqual(restarted["port"], port2)
                self.assertTrue(restarted["health"]["healthy"])
                self.assertEqual(restarted["health"]["info"]["metadata"]["robot_id"], "wfda-restarted")

                # Dynamic rescan detects newly created run dir
                run_dir = runs_dir / "sample_run"
                run_dir.mkdir()
                (run_dir / "monitor.json").write_text(
                    json.dumps({"state": "finished", "task": "demo_task", "integration": "wheeled_folding_dual_arm"}),
                    encoding="utf-8",
                )
                refreshed = client.post("/api/runs/refresh").json()
                self.assertEqual(refreshed["count"], 1)
                self.assertEqual(refreshed["runs"][0]["task"], "demo_task")

                # Stop cleans up process
                stopped = client.post("/api/services/wheeled_folding_env/stop").json()
                self.assertEqual(stopped["status"], "stopped")
                self.assertIsNone(stopped["pid"])
            finally:
                collection.closing.set()
                mgr.shutdown_all()

    def test_state_projection_supports_devices_telemetry_and_logs(self):
        events = [
            {
                "type": "ToolExecution",
                "phase": "finished",
                "execution_id": "exec_1",
                "call_id": "call_1",
                "tool_name": "drive_relative",
                "resource": "episode",
                "success": False,
                "error": "obstacle_stop",
                "timestamp": 100.0,
            },
            {
                "type": "ToolResult",
                "call_id": "call_1",
                "tool_name": "drive_relative",
                "success": False,
                "timestamp": 100.1,
                "output": {
                    "completed_commands": 3,
                    "error": "obstacle_stop",
                    "replan": {"phase": "observation_required", "next_action": "Call capture_scene"},
                    "state": {
                        "kind": "devices",
                        "completed_commands": 3,
                        "devices": {
                            "base": {"pose_2d": {"x_m": 1.2, "y_m": 0.4, "yaw_rad": 0.1, "frame": "map"}},
                            "torso": {"height_m": 0.9, "folded": False},
                            "assembly": {"estop_active": False, "battery_pct": 88.0},
                        },
                    },
                },
            },
        ]
        projected = project(events, [], {"monitor": {"state": "running", "task": "wfda_demo"}}, "wfda_demo")
        self.assertEqual(projected["steps"], 3)
        self.assertIsNotNone(projected["device_telemetry"])
        self.assertEqual(projected["replan_state"]["phase"], "observation_required")
        self.assertTrue(any(item["level"] == "ERROR" for item in projected["logs"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
