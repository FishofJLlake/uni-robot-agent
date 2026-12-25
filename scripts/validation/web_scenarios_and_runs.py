"""Validation suite for 4-layer config separation, ScenarioStore, TaskRunManager, and Web APIs.

Run from repository root:
    PYTHONPATH=. python scripts/validation/web_scenarios_and_runs.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from uni_robot_agent.artifacts.run import build_run_result
from uni_robot_agent.integrations.base import EpisodeOutcome
from uni_robot_agent.services.deployment.run_manager import RobotBusyError, TaskRunManager
from uni_robot_agent.services.deployment.scenario_store import (
    InfraConfig,
    RunLaunchRequest,
    ScenarioStore,
    compose_run_plan,
)
from uni_robot_agent.services.deployment.service_manager import ServiceManager
from uni_robot_agent.session import assemble_session
from uni_robot_agent.ui.web.server import Collection, create_monitor_app


def _dummy_runner_factory(run_dir: Path, resolved_args) -> list[str]:
    del run_dir, resolved_args
    # Reads stdin JSON payload, logs a message, and sleeps until stopped.
    code = (
        "import json, sys, time; "
        "payload = json.load(sys.stdin); "
        "print('dummy-runner started:', payload.get('integration'), payload.get('instruction'), flush=True); "
        "time.sleep(30)"
    )
    return [sys.executable, "-c", code]


class WebScenariosAndRunsTests(unittest.TestCase):
    def test_infra_config_validation_persistence_and_secret_hygiene(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            store = ScenarioStore(cfg_dir)

            # Secret-bearing literal keys are rejected; env-var name references are allowed.
            with self.assertRaises(ValueError):
                store.update_infra({"api_key": "sk-literal-secret"})
            with self.assertRaises(ValueError):
                store.update_infra({"api_key_env": "sk-not-an-env-var"})

            # sliding_window requires both token bounds.
            with self.assertRaises(Exception):
                store.update_infra({"context_policy": "sliding_window", "context_max_input_tokens": None})

            with mock.patch.dict(os.environ, {"TEST_UNI_KEY": "super-secret-value"}, clear=False):
                updated = store.update_infra(
                    {
                        "agent_backend": "codex",
                        "model": "gpt-5-mini",
                        "api_key_env": "TEST_UNI_KEY",
                        "default_output_dir": str(Path(tmp) / "runs"),
                    }
                )
                self.assertEqual(updated["config"]["model"], "gpt-5-mini")
                self.assertTrue(updated["env_key_status"]["api_key_env"]["configured"])
                self.assertNotIn("super-secret-value", json.dumps(updated))

            raw_disk = (cfg_dir / "infra.json").read_text(encoding="utf-8")
            self.assertNotIn("super-secret-value", raw_disk)

            reloaded = ScenarioStore(cfg_dir)
            self.assertEqual(reloaded.get_infra().model, "gpt-5-mini")
            self.assertEqual(reloaded.get_infra().api_key_env, "TEST_UNI_KEY")

            reset = reloaded.reset_infra()
            self.assertEqual(reset["config"]["model"], InfraConfig().model)

    def test_scenario_crud_validation_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            store = ScenarioStore(cfg_dir)

            starters = store.list_scenarios()
            self.assertEqual(len(starters), 3)
            self.assertIn("wfda_tabletop_pick_place", [s.id for s in starters])

            # Reject unsupported tool profile for integration.
            with self.assertRaises(Exception):
                store.create_scenario(
                    {
                        "id": "bad_profile",
                        "name": "Bad",
                        "integration": "wheeled_folding_dual_arm",
                        "tool_profile": "nonexistent_profile",
                    }
                )

            created = store.create_scenario(
                {
                    "id": "custom_sort",
                    "name": "自定义分拣",
                    "integration": "wheeled_folding_dual_arm",
                    "tool_profile": "manipulation_only",
                    "detection_targets": [" red cup ", "blue box", "red cup"],
                    "default_instruction": "Sort the red cup and blue box.",
                }
            )
            self.assertEqual(created.detection_targets, ["red cup", "blue box"])

            updated = store.update_scenario("custom_sort", {"name": "自定义分拣 v2"})
            self.assertEqual(updated.config_version, 2)
            self.assertEqual(updated.name, "自定义分拣 v2")

            duplicated = store.duplicate_scenario("custom_sort", new_id="custom_sort_copy")
            self.assertEqual(duplicated.id, "custom_sort_copy")
            self.assertEqual(duplicated.config_version, 1)

            reloaded = ScenarioStore(cfg_dir)
            ids = {s.id for s in reloaded.list_scenarios()}
            self.assertIn("custom_sort", ids)
            self.assertIn("custom_sort_copy", ids)

            # Deleting all scenarios does not re-seed starters on reload.
            for sid in list(ids):
                reloaded.delete_scenario(sid)
            self.assertEqual(reloaded.list_scenarios(), [])
            reloaded_again = ScenarioStore(cfg_dir)
            self.assertEqual(reloaded_again.list_scenarios(), [])

    def test_four_layer_composition_and_session_prompt_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            cfg_dir = tmpdir / "cfg"
            store = ScenarioStore(cfg_dir)
            svc_mgr = ServiceManager(cfg_dir)
            with mock.patch.dict(os.environ, {"UNI_ROBOT_AGENT_API_KEY": "secret-in-env"}, clear=False):
                plan = compose_run_plan(
                    store.get_infra(),
                    store.get_scenario("wfda_tabletop_pick_place"),
                    RunLaunchRequest(
                        instruction="Pick up the yellow mug instead.",
                        detection_targets=["yellow mug", "coaster"],
                        scene_constraints="Approach from the left side only.",
                        run_label="demo-label",
                    ),
                    svc_mgr,
                )
            self.assertEqual(plan.effective_instruction, "Pick up the yellow mug instead.")
            self.assertEqual(plan.effective_targets, ["yellow mug", "coaster"])
            self.assertNotIn("secret-in-env", json.dumps(plan.public_resolved))
            self.assertNotIn("secret-in-env", plan.cli_preview)
            self.assertEqual(plan.resolved_args._api_key, "secret-in-env")

            # Verify build_run_result persists scenario metadata without leaking secrets.
            record = build_run_result(
                plan.resolved_args,
                agent_result=None,
                error_msg=None,
                elapsed_s=1.2,
                outcome=EpisodeOutcome(success=True, accepted=True),
            )
            self.assertEqual(record["scenario_id"], "wfda_tabletop_pick_place")
            self.assertEqual(record["run_label"], "demo-label")
            self.assertEqual(record["detection_targets"], ["yellow mug", "coaster"])
            self.assertNotIn("secret-in-env", json.dumps(record))

            # Verify assemble_session injects dynamic detection_targets & scene_constraints into effective_prompt.md.
            from uni_robot_agent.services.environment.device_contracts import (
                DeviceDescription,
                DeviceEnvironmentDescription,
                DeviceEpisodeInfo,
                DeviceState,
            )

            env_desc = DeviceEnvironmentDescription(
                devices=[
                    DeviceDescription(
                        name="arm_left",
                        kind="arm",
                        joint_names=["j1"],
                        joint_units={"j1": "rad"},
                        joint_limits=[(-1.0, 1.0)],
                    )
                ],
                world_frame="base_link",
            )
            fake_info = DeviceEpisodeInfo(
                episode_id="ep_1",
                task="default task",
                integration="wheeled_folding_dual_arm",
                protocol_version="devices-2",
                tool_schema_version="devices-2",
                environment=env_desc,
            )
            fake_state = DeviceState(
                devices={"arm_left": {"joints": {"j1": 0.0}}},
                state_version=0,
                completed_commands=0,
                measured_at=0.0,
            )
            fake_episode = SimpleNamespace(
                description=fake_info,
                state=fake_state,
                instruction="Pick up the yellow mug instead.",
                robot_resources=lambda: [],
            )
            fake_assembly = SimpleNamespace(
                tools=[],
                policies={},
                runtime_prompts=(),
                prompt_contributions=(),
                debug_catalog=lambda *_: ([], {}),
            )
            fake_session = SimpleNamespace(
                start=lambda: None,
                close=lambda: None,
                tool_assembly=fake_assembly,
                episode=fake_episode,
                action_model_name=None,
                task_succeeded=lambda: None,
            )
            fake_spec = SimpleNamespace(
                create_session=lambda ctx: fake_session,
                tool_profiles={"manipulation_only": ()},
                debug_modules=(),
                execution_mode="replanning",
                allow_automatic_retry=False,
            )
            args = plan.resolved_args
            args._session_dir = str(tmpdir / "session_out")
            with mock.patch("uni_robot_agent.session.load_integration") as mock_load:
                mock_load.return_value = SimpleNamespace(get_integration_spec=lambda: fake_spec)
                assembled = assemble_session(args)
                try:
                    prompt = assembled.build_prompt("Pick up the yellow mug instead.")
                    effective_md = (Path(args._session_dir) / "effective_prompt.md").read_text(encoding="utf-8")
                    self.assertIn("yellow mug, coaster", effective_md)
                    self.assertIn("Approach from the left side only.", effective_md)
                    self.assertIn("scenario/runtime", prompt.sources)
                finally:
                    assembled.executor.close()
                    assembled.telemetry.close()
                    assembled.artifacts.close()

    def test_concurrent_runs_lease_protection_stop_and_web_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            cfg_dir = tmpdir / "cfg"
            runs_dir = tmpdir / "runs"
            runs_dir.mkdir()

            svc_mgr = ServiceManager(cfg_dir, work_dir=Path.cwd())
            store = ScenarioStore(cfg_dir)
            run_mgr = TaskRunManager(
                store,
                svc_mgr,
                runs_root=runs_dir,
                work_dir=Path.cwd(),
                launch_command_factory=_dummy_runner_factory,
                heartbeat_interval_s=0.3,
            )
            collection = Collection([], archive_scopes=[runs_dir], source_paths=[runs_dir])
            app = create_monitor_app(
                collection,
                service_manager=svc_mgr,
                scenario_store=store,
                run_manager=run_mgr,
            )
            client = TestClient(app)
            try:
                # Capabilities and static pages
                caps = client.get("/api/capabilities").json()
                self.assertEqual(
                    caps,
                    {
                        "services_enabled": True,
                        "read_only": False,
                        "scenarios_enabled": True,
                        "runs_control_enabled": True,
                    },
                )
                for path in ("/", "/services", "/scenarios", "/static/scenarios.js"):
                    self.assertEqual(client.get(path).status_code, 200, path)

                # Catalog, infra, schema, scenarios
                cat = client.get("/api/catalog").json()
                self.assertIn("wheeled_folding_dual_arm", [i["name"] for i in cat["integrations"]])
                self.assertEqual(len(cat["robot_targets"]), 2)
                self.assertEqual(client.get("/api/infra").status_code, 200)
                self.assertEqual(client.get("/api/scenarios/schema").status_code, 200)
                sc_list = client.get("/api/scenarios").json()
                self.assertEqual(sc_list["summary"]["total_scenarios"], 3)

                # Dry-run validate returns 200 and creates no run directory.
                dry = client.post(
                    "/api/scenarios/wfda_tabletop_pick_place/runs",
                    json={"instruction": "Dry run check", "dry_run": True},
                )
                self.assertEqual(dry.status_code, 200, dry.text)
                self.assertTrue(dry.json()["dry_run"])
                self.assertEqual(list(runs_dir.iterdir()), [])

                # Launch run A on Robot 1.
                r1 = client.post(
                    "/api/scenarios/wfda_tabletop_pick_place/runs",
                    json={
                        "instruction": "Pick mug on robot 1",
                        "detection_targets": ["mug"],
                        "env_url": "http://127.0.0.1:19101",
                        "run_label": "robot-1-run",
                    },
                )
                self.assertEqual(r1.status_code, 201, r1.text)
                run1_id = r1.json()["run_id"]

                # Second concurrent launch on SAME robot 1 returns HTTP 409.
                conflict = client.post(
                    "/api/scenarios/wfda_mobile_fetch/runs",
                    json={
                        "instruction": "Should conflict on robot 1",
                        "env_url": "http://localhost:19101",
                    },
                )
                self.assertEqual(conflict.status_code, 409, conflict.text)

                # Concurrent launch on Robot 2 succeeds!
                r2 = client.post(
                    "/api/scenarios/wfda_mobile_fetch/runs",
                    json={
                        "instruction": "Fetch bottle on robot 2",
                        "env_url": "http://127.0.0.1:19102",
                        "run_label": "robot-2-run",
                    },
                )
                self.assertEqual(r2.status_code, 201, r2.text)
                run2_id = r2.json()["run_id"]

                # Wait briefly so dummy runners print to runner.log.
                time.sleep(0.4)
                active = client.get("/api/active-runs").json()
                self.assertEqual(len(active["active_runs"]), 2)
                self.assertEqual(len(active["leases"]), 2)

                # Scenario runs endpoint filters cleanly by scenario_id.
                sc1_runs = client.get("/api/scenarios/wfda_tabletop_pick_place/runs").json()
                self.assertEqual(len(sc1_runs["runs"]), 1)
                self.assertEqual(sc1_runs["runs"][0]["id"], run1_id)
                self.assertTrue(sc1_runs["runs"][0]["managed_active"])

                # Global runs endpoint also sees both with scenario metadata.
                all_runs = client.get("/api/runs").json()
                self.assertEqual(len(all_runs), 2)
                self.assertEqual({r["scenario_id"] for r in all_runs}, {"wfda_tabletop_pick_place", "wfda_mobile_fetch"})

                # runner.log readable
                log_res = client.get(f"/api/runs/{run1_id}/runner-log?tail=50").json()
                self.assertTrue(any("dummy-runner started" in line for line in log_res["lines"]), log_res)

                # Cannot delete scenario with active run.
                del_res = client.delete("/api/scenarios/wfda_tabletop_pick_place")
                self.assertEqual(del_res.status_code, 409)

                # Stopping run 1 transitions state to cancelled and releases robot 1 lease.
                stopped1 = client.post(f"/api/runs/{run1_id}/stop")
                self.assertEqual(stopped1.status_code, 200, stopped1.text)
                self.assertEqual(stopped1.json()["status"], "cancelled")

                run1_state = client.get(f"/api/runs/{run1_id}").json()
                self.assertEqual(run1_state["status"], "cancelled")

                # Re-launching on robot 1 now succeeds immediately.
                r1b = client.post(
                    "/api/scenarios/wfda_tabletop_pick_place/runs",
                    json={"instruction": "Second run on robot 1", "env_url": "http://127.0.0.1:19101"},
                )
                self.assertEqual(r1b.status_code, 201, r1b.text)
                run1b_id = r1b.json()["run_id"]

                # Cleanup remaining runs.
                client.post(f"/api/runs/{run1b_id}/stop")
                client.post(f"/api/runs/{run2_id}/stop")
                self.assertEqual(len(client.get("/api/active-runs").json()["active_runs"]), 0)
            finally:
                collection.closing.set()
                run_mgr.shutdown_all()
                svc_mgr.shutdown_all()


if __name__ == "__main__":
    unittest.main(verbosity=2)
