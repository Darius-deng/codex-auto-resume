from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import install
import release_agent


class FirstRunTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="codex-auto-resume-first-run-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = self.root / "Applications" / "Codex Auto Resume.app"
        self.service = release_agent.service_path(self.app)
        self.service.parent.mkdir(parents=True)
        self.service.touch()
        self.state = self.root / "state"
        self.agent = self.root / "LaunchAgents" / "service.plist"
        self.logs = self.root / "logs"
        self.bootstrap = Mock()
        self.ready = Mock()
        self.unload = Mock()
        env = patch.multiple(install, HOME_PATH=self.root, STATE=self.state, PLIST=self.agent, LOGS=self.logs,
                             loaded=Mock(return_value=False), available_port=Mock(return_value=17765),
                             bootstrap=self.bootstrap, await_dashboard=self.ready, unload=self.unload)
        env.start()
        self.addCleanup(env.stop)
        finder = patch("release_agent.find_codex", return_value=self.root / "mock-codex")
        finder.start()
        self.addCleanup(finder.stop)

    def setup_app(self):
        with patch("release_agent.sys.executable", str(self.service)):
            release_agent.setup(self.app)

    def test_configures_bundle_relative_runtime_and_local_user_state(self):
        self.setup_app()
        item = plistlib.loads(self.agent.read_bytes())
        self.assertEqual(item["ProgramArguments"][0], str(self.service.resolve()))
        self.assertIn(str(self.state), item["ProgramArguments"])
        self.assertIn(str(self.app.resolve()), item["ProgramArguments"])
        self.assertTrue(item["RunAtLoad"] and item["KeepAlive"])
        self.bootstrap.assert_called_once_with()
        self.ready.assert_called_once_with(17765)

    def test_installed_service_is_reused(self):
        self.state.mkdir()
        (self.state / "dashboard-port").write_text("17901")
        with patch("install.loaded", return_value=True):
            self.setup_app()
        self.ready.assert_called_once_with(17901)
        self.bootstrap.assert_not_called()
        self.assertFalse(self.agent.exists())

    def test_failed_start_restores_previous_registration(self):
        self.agent.parent.mkdir()
        self.agent.write_bytes(b"previous configuration")
        self.ready.side_effect = RuntimeError("readiness failure")
        with self.assertRaises(ValueError):
            self.setup_app()
        self.unload.assert_called_once_with()
        self.assertEqual(self.agent.read_bytes(), b"previous configuration")

    def test_stopping_preserves_local_task_records(self):
        self.setup_app()
        records = self.state / "tasks.sqlite3"
        records.write_bytes(b"existing records")
        release_agent.stop()
        self.unload.assert_called_once_with()
        self.assertFalse(self.agent.exists())
        self.assertEqual(records.read_bytes(), b"existing records")
