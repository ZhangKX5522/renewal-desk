import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import service


class InstallationServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = patch.object(service, "DATA", Path(temp.name))
        data.start()
        self.addCleanup(data.stop)
        self.installer = Mock()
        module = patch.dict(sys.modules, {"ipa_install": self.installer})
        module.start()
        self.addCleanup(module.stop)
        self.ipa = Path(temp.name) / "A sample.ipa"
        self.app = dict(id="example.sample", name="示例", version="1.0", build="3")

    def test_preview_never_installs_or_changes_schedule(self):
        self.installer.preview.return_value = {"name": self.app["name"], "token": "preview"}
        with patch.object(sys, "argv", ["service", "preview", str(self.ipa)]):
            data = service.main()
        self.assertTrue(data["ok"])
        self.assertEqual(data["preview"]["token"], "preview")
        self.installer.install.assert_not_called()
        self.assertFalse((service.DATA / "schedule.json").exists())

    def test_install_obeys_background_work_lock(self):
        with service.locked(service.DATA / ".work.lock"), self.assertRaisesRegex(RuntimeError, "正在进行"):
            service.install_ipa(self.ipa, "approved")
        self.installer.install.assert_not_called()

    def test_success_and_failure_reach_history_separately(self):
        self.installer.install.return_value = self.app
        service.install_ipa(self.ipa, "approved")
        self.installer.install.side_effect = ValueError("签名前文件已更改")
        with self.assertRaises(ValueError):
            service.install_ipa(self.ipa, "stale")
        events = service.read_state()["events"]
        self.assertEqual([(e["source"], e["status"]) for e in events],
                         [("install", "error"), ("install", "installed")])
        self.assertEqual(events[1]["app_id"], self.app["id"])

    def test_pending_install_blocks_old_pin_without_blocking_other_apps(self):
        folder = service.DATA / "InstallTransactions"
        folder.mkdir()
        (folder / "example.sample.json").write_text("{}")
        self.installer.recover.return_value = []
        self.installer.release_removed_install.return_value = False
        other = dict(self.app, id="example.other")
        with patch.object(service.renewal, "list_apps", return_value=[self.app, other]), \
             patch("device_inventory.installed_ids", return_value={"example.other"}), \
             patch.object(service.renewal, "renew", return_value={"status": "current", "message": "有效"}) as renew:
            service.run_checks(True)
        renew.assert_called_once_with(service.DATA, other["id"], True)
        events = service.read_state()["events"]
        self.assertEqual([e["status"] for e in events], ["current", "error"])
