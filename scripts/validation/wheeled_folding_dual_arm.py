"""CPU & live HTTP mock validation suite for the wheeled folding dual-arm integration.

Run from the repository root with:
    PYTHONPATH=. python scripts/validation/wheeled_folding_dual_arm.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from uni_robot_agent import Session, SessionConfig
from uni_robot_agent.artifacts.store import ArtifactStore
from uni_robot_agent.execution.replanning import ReplanningToolExecutor
from uni_robot_agent.integrations.wheeled_folding_dual_arm.config import (
    default_robot_profile,
    load_calibration_template,
)
from uni_robot_agent.integrations.wheeled_folding_dual_arm.environment.adapter import (
    WheeledFoldingDualArmAdapter,
)
from uni_robot_agent.integrations.wheeled_folding_dual_arm.environment.bridge import (
    MockHardwareBridge,
)
from uni_robot_agent.services.environment.device_contracts import DeviceEpisodeInfo
from uni_robot_agent.services.environment.routes import build_router
from uni_robot_agent.services.environment.service import EnvironmentService
from uni_robot_agent.services.hosting import HttpServer, create_app


class WheeledFoldingDualArmTests(unittest.TestCase):
    def _start_mock_server(self, tmpdir: Path):
        profile = default_robot_profile(effector_type="gripper")
        bridge = MockHardwareBridge(profile)
        bridge.connect()
        adapter = WheeledFoldingDualArmAdapter(
            profile,
            bridge,
            episode_id="wfda_test_ep",
            calibration=load_calibration_template(),
            enable_depth=True,
            enable_calibration=True,
        )
        artifacts = ArtifactStore(tmpdir / "env_artifacts")
        info = DeviceEpisodeInfo(
            episode_id="wfda_test_ep",
            task="Navigate to table and manipulate object",
            integration="wheeled_folding_dual_arm",
            protocol_version="devices-2",
            tool_schema_version="devices-2",
            environment=adapter.description,
            capabilities=["coordinated_control", "published_observations", "navigation_goal"],
            metadata={"robot_id": profile.robot_id, "bridge_mode": "mock"},
        )
        service = EnvironmentService(adapter, info, artifacts)
        service.initialize()
        server = HttpServer(create_app(build_router(service)), host="127.0.0.1", port=0)
        url = server.start_background()
        return server, service, bridge, profile, url

    def _session_cfg(self, url: str, output_dir: Path, profile: str = "direct") -> SessionConfig:
        return SessionConfig(
            integration="wheeled_folding_dual_arm",
            tool_profile=profile,
            env_url=url,
            no_sam3=True,
            output_dir=str(output_dir),
            integration_options={"robot_id": "wfda-proto-01", "run_id": "wfda_test_ep"},
        )

    def test_offline_cli_doctor_and_validate_config(self):
        doc = subprocess.run(
            [sys.executable, "-m", "uni_robot_agent.cli", "doctor", "--integration", "wheeled_folding_dual_arm", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        report = json.loads(doc.stdout)
        self.assertTrue(report["ok"])

        val = subprocess.run(
            [
                sys.executable,
                "-m",
                "uni_robot_agent.cli",
                "run",
                "--integration",
                "wheeled_folding_dual_arm",
                "--model",
                "mock-model",
                "--env-url",
                "http://127.0.0.1:18770",
                "--no-sam3",
                "--validate-config",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
        self.assertIn("Configuration valid", val.stdout)

    def test_tool_profiles_visibility(self):
        expected = {
            "direct": {
                "list_skills",
                "read_skill",
                "view_env_state",
                "capture_scene",
                "locate",
                "drive_relative",
                "navigate_to",
                "stop_base",
                "set_torso_posture",
                "move_arms",
                "set_arm_joints",
                "set_grippers",
                "home_robot",
                "finish",
            },
            "manipulation_only": {
                "list_skills",
                "read_skill",
                "view_env_state",
                "capture_scene",
                "locate",
                "set_torso_posture",
                "move_arms",
                "set_arm_joints",
                "set_grippers",
                "home_robot",
                "finish",
            },
            "nav_only": {
                "list_skills",
                "read_skill",
                "view_env_state",
                "capture_scene",
                "locate",
                "drive_relative",
                "navigate_to",
                "stop_base",
                "finish",
            },
            "readonly": {
                "list_skills",
                "read_skill",
                "view_env_state",
                "capture_scene",
                "locate",
                "finish",
            },
        }
        for profile_name, expected_names in expected.items():
            with tempfile.TemporaryDirectory() as tmp:
                tmpdir = Path(tmp)
                server, service, _bridge, _profile, url = self._start_mock_server(tmpdir)
                try:
                    with Session(self._session_cfg(url, tmpdir / "out", profile=profile_name)) as sess:
                        names = {item["name"] for item in sess.tools.list()}
                        self.assertTrue(
                            expected_names.issubset(names),
                            f"Profile {profile_name} missing {expected_names - names}; got {names}",
                        )
                        forbidden = (
                            {"drive_relative", "navigate_to", "move_arms", "set_torso_posture"}
                            - expected_names
                        )
                        self.assertFalse(names & forbidden, f"Profile {profile_name} leaked {names & forbidden}")
                finally:
                    server.stop()
                    service.close()

    def test_full_end_to_end_pipeline_and_interlocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            server, service, bridge, profile, url = self._start_mock_server(tmpdir)
            try:
                with Session(self._session_cfg(url, tmpdir / "out", profile="direct")) as sess:
                    # 1. Navigate to workstation
                    nav = sess.tools.call("navigate_to", {"x_m": 1.8, "y_m": -0.6, "yaw_rad": 0.2, "frame": "map"})
                    self.assertTrue(nav.success, nav.error)
                    self.assertAlmostEqual(nav.extra["state"]["devices"]["base"]["pose_2d"]["x_m"], 1.8, places=3)

                    # 2. Drive relative
                    drv = sess.tools.call("drive_relative", {"forward_m": 0.3, "yaw_rad": 0.0, "max_speed_m_s": 0.3})
                    self.assertTrue(drv.success, drv.error)
                    self.assertGreater(drv.extra["measured_travel_m"], 0.25)

                    # 3. Torso elevation interlock: high speed blocked when torso is elevated
                    torso = sess.tools.call("set_torso_posture", {"height_m": 1.10})
                    self.assertTrue(torso.success, torso.error)
                    blocked_fast = sess.tools.call("drive_relative", {"forward_m": 0.2, "max_speed_m_s": 0.5})
                    self.assertFalse(blocked_fast.success)
                    self.assertTrue(blocked_fast.extra.get("no_execution"))

                    # 4. Out-of-bounds torso height rejected cleanly
                    bad_height = sess.tools.call("set_torso_posture", {"height_m": 2.5})
                    self.assertFalse(bad_height.success)
                    self.assertTrue(bad_height.extra.get("no_execution"))

                    # 5. Capture calibrated RGB-D scene snapshot
                    snap = sess.tools.call("capture_scene", {"cameras": ["head", "left_wrist", "right_wrist", "front_nav"]})
                    self.assertTrue(snap.success, snap.error)
                    self.assertEqual(len(snap.images), 4)
                    self.assertIn("head", snap.extra["camera_calibration"])

                    # 6. Move dual arms and close grippers
                    moved = sess.tools.call(
                        "move_arms",
                        {
                            "targets": [
                                {"arm": "left_arm", "pose": [0.55, 0.22, 0.90, 0.0, 1.2, 0.0], "gripper": 0.9},
                                {"arm": "right_arm", "pose": [0.52, -0.22, 0.90, 0.0, 1.2, 0.0], "gripper": 0.9},
                            ]
                        },
                    )
                    self.assertTrue(moved.success, moved.error)
                    grip = sess.tools.call(
                        "set_grippers",
                        {"targets": [{"gripper": "left_gripper", "opening": 0.15}]},
                    )
                    self.assertTrue(grip.success, grip.error)
                    self.assertAlmostEqual(
                        grip.extra["state"]["devices"]["left_gripper"]["opening"], 0.15, places=3
                    )

                    # 7. Fold interlock: rejected while arms are NOT stowed
                    bad_fold = sess.tools.call("set_torso_posture", {"preset": "fold"})
                    self.assertFalse(bad_fold.success)
                    self.assertTrue(bad_fold.extra.get("no_execution"))
                    self.assertIn("stow", (bad_fold.error or "").lower())

                    # 8. Stow both arms -> fold succeeds
                    for arm_cfg in profile.arms:
                        stowed = sess.tools.call(
                            "set_arm_joints",
                            {"arm": arm_cfg.name, "joints": list(arm_cfg.stow_joints_rad)},
                        )
                        self.assertTrue(stowed.success, stowed.error)
                    folded = sess.tools.call("set_torso_posture", {"preset": "fold"})
                    self.assertTrue(folded.success, folded.error)
                    self.assertTrue(folded.extra["state"]["devices"]["torso"]["folded"])

                    # 9. Independent stop_base via /interrupts
                    stopped = sess.tools.call("stop_base", {})
                    self.assertTrue(stopped.success, stopped.error)
                    self.assertTrue(stopped.extra["stop_confirmed"])

                    # 10. Finish
                    fin = sess.tools.call("finish", {"status": "success", "summary": "mock pipeline verified"})
                    self.assertTrue(fin.success, fin.error)
                self.assertTrue(bridge.read_telemetry().safety.estop_active is False)
            finally:
                server.stop()
                service.close()

    def test_replanning_obstacle_and_estop(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            server, service, bridge, _profile, url = self._start_mock_server(tmpdir)
            try:
                with Session(self._session_cfg(url, tmpdir / "out", profile="direct")) as sess:
                    self.assertIsInstance(sess._assembly.executor, ReplanningToolExecutor)

                    # Inject obstacle stop: motion fails partially with stop_confirmed=True
                    bridge.inject_fault("obstacle_stop")
                    obs_fail = sess.tools.call("drive_relative", {"forward_m": 0.5, "max_speed_m_s": 0.3})
                    self.assertFalse(obs_fail.success)
                    self.assertEqual(obs_fail.extra["replan"]["phase"], "observation_required")

                    # Next motion must be refused until a fresh capture_scene succeeds
                    blocked = sess.tools.call("drive_relative", {"forward_m": 0.2, "max_speed_m_s": 0.2})
                    self.assertFalse(blocked.success)
                    self.assertEqual(blocked.extra.get("reason"), "replan_required")

                    # Fresh capture_scene clears the replan requirement
                    cap = sess.tools.call("capture_scene", {"cameras": ["head", "front_nav"]})
                    self.assertTrue(cap.success, cap.error)
                    self.assertEqual(cap.extra["replan"]["phase"], "ready_to_replan")

                    # Normal drive succeeds again
                    ok_drive = sess.tools.call("drive_relative", {"forward_m": 0.2, "max_speed_m_s": 0.2})
                    self.assertTrue(ok_drive.success, ok_drive.error)

                    # Hardware E-Stop locks the executor into operator_required
                    bridge.inject_fault("estop")
                    estop_fail = sess.tools.call("drive_relative", {"forward_m": 0.1, "max_speed_m_s": 0.1})
                    self.assertFalse(estop_fail.success)
                    self.assertEqual(estop_fail.extra["replan"]["phase"], "operator_required")

                    # Even after capture_scene, operator_required remains locked
                    sess.tools.call("capture_scene", {"cameras": ["head"]})
                    still_blocked = sess.tools.call("drive_relative", {"forward_m": 0.1, "max_speed_m_s": 0.1})
                    self.assertFalse(still_blocked.success)
                    self.assertEqual(still_blocked.extra.get("reason"), "replan_required")
                    self.assertEqual(still_blocked.extra["replan"]["phase"], "operator_required")
            finally:
                server.stop()
                service.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
