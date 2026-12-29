import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import device_inventory
import ipa_install
import renewal
import service

from signing_fixture import SigningTargetTestCase

class UninstallSyncTests(SigningTargetTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        for change in [patch.object(service, "DATA", self.data), patch.object(service, "job_loaded", return_value=True)]:
            change.start()
            self.addCleanup(change.stop)
        self.inventory = self.start_mock(patch.object(device_inventory, "sync_snapshot"))
        self.renew = self.start_mock(patch.object(renewal, "renew", return_value=dict(status="current", message="有效")))
        self.state = service.read_state()
        self.state.update(enabled=False, minutes=600)
        service.save_state(self.state)

    def start_mock(self, change):
        result = change.start()
        self.addCleanup(change.stop)
        return result

    def seed(self, bundle):
        app = dict(id=bundle, name=bundle, team=renewal.TEAM, device=renewal.DEVICE,
                   version="1", build="1", expires="2099-01-01T00:00:00+00:00")
        folder = self.data / "apps" / bundle
        folder.mkdir(parents=True)
        renewal.write_record(folder, app)
        return app

    def test_only_explicit_refresh_untracks_then_due_checks_skip_removed_app(self):
        keep = self.seed("example.Keep")
        gone = self.seed("example.Gone")
        self.inventory.return_value = ({keep["id"].casefold()}, [])
        self.state.update(enabled=True, eligible_since=service.now_timestamp() + 86400)
        service.save_state(self.state)
        self.assertEqual(service.run_checks(False), [])
        self.inventory.assert_not_called()
        first, notice = service.refresh_inventory()
        self.assertIn("已取消跟踪 1 个", notice)
        self.assertEqual([(e["app_id"], e["status"], e["source"]) for e in first],
                         [(gone["id"], "untracked", "device")])
        self.assertEqual(renewal.list_apps(self.data), [keep])
        self.assertEqual(service.run_checks(False), [])
        self.renew.assert_not_called()
        with patch.object(service, "due_and_next", return_value=(123, 456)):
            service.run_checks(False)
        self.renew.assert_called_once_with(self.data, keep["id"], False)
        self.inventory.assert_called_once()
        self.assertEqual(service.read_state()["last_slot"], 123)
        self.assertEqual([e["status"] for e in service.read_state()["events"]], ["current", "untracked"])

    def test_manual_refresh_reports_failure_and_keeps_pins_until_user_retries(self):
        app = self.seed("example.Gone")
        self.inventory.side_effect = [renewal.DeviceOffline("离线"), renewal.RenewalError("列表不完整"),
                                      OSError("连接中断"), ({"com.apple.settings"}, []),
                                      ({"com.apple.settings"}, [])]
        for _ in range(3):
            with self.assertRaisesRegex(RuntimeError, "刷新未完成"):
                service.refresh_inventory()
            self.assertEqual(renewal.list_apps(self.data), [app])
            self.assertEqual(service.read_state()["events"], [])
        self.assertEqual(service.refresh_inventory()[0][0]["status"], "untracked")
        self.assertEqual(renewal.list_apps(self.data), [])
        self.assertEqual(service.refresh_inventory(), ([], "当前没有受管应用，未在 iPhone 上发现同团队签名应用。"))
        self.assertEqual(self.inventory.call_count, 5)
        self.renew.assert_not_called()

    def test_manual_refresh_syncs_other_pins_while_receipt_protects_pending_app(self):
        pending = self.seed("example.Pending")
        gone = self.seed("example.Gone")
        folder = self.data / "InstallTransactions"
        folder.mkdir()
        (folder / (pending["id"] + ".json")).write_text("{}")
        self.inventory.return_value = ({"com.apple.settings"}, [])
        with patch.object(service, "recover_installs", side_effect=AssertionError("unexpected install recovery")):
            results, notice = service.refresh_inventory()
            self.assertEqual([e["app_id"] for e in results], [gone["id"]])
            self.assertIn("1 个应用待确认", notice)
            self.assertEqual(service.refresh_inventory()[0], [])
        self.assertEqual(renewal.list_apps(self.data), [pending])
        self.assertEqual(self.inventory.call_count, 2)
        self.renew.assert_not_called()

    def test_manual_removal_of_last_app_is_returned_even_with_empty_overview(self):
        app = self.seed("example.Gone")
        self.inventory.return_value = ({"com.apple.settings"}, [])
        with patch.object(sys, "argv", ["service", "refresh"]):
            result = service.main()
        self.assertEqual(result["apps"], [])
        self.assertEqual(result["results"], result["events"])
        self.assertEqual([(e["source"], e["status"]) for e in result["results"]], [("device", "untracked")])
        self.assertIn("已取消跟踪 1 个", result["refresh_message"])
        self.renew.assert_not_called()

    def test_completed_install_receipt_can_be_reconciled_while_schedule_is_paused(self):
        app = self.seed("example.RemovedAfterInstall")
        receipt = self.data / "InstallTransactions" / (app["id"] + ".json")
        ipa_install._save(receipt, dict(phase="acknowledged", record=dict(app, build="2"),
                                        previous=ipa_install._fingerprint(app),
                                        receipt="file:///private/var/mobile/Applications/UUID/Example.app/"))
        self.inventory.return_value = ({"com.apple.settings"}, [])
        events, _ = service.refresh_inventory()
        self.assertEqual([e["status"] for e in events], ["untracked"])
        self.assertFalse(receipt.exists())
        self.assertEqual(renewal.list_apps(self.data), [])
        self.renew.assert_not_called()

    def test_narrow_renewal_absence_alone_does_not_cancel_tracking(self):
        app = self.seed("example.Hidden")
        self.inventory.return_value = ({app["id"].casefold()}, [])
        self.renew.return_value = dict(status="absent", message="未找到")
        self.assertEqual(service.run_checks(True)[0]["status"], "absent")
        self.inventory.assert_not_called()
        self.assertEqual(renewal.list_apps(self.data), [app])

    def test_paused_or_early_tick_skips_entire_inventory_and_engine(self):
        self.seed("example.Wait")
        with patch.object(service, "recover_installs") as recover, patch.object(renewal, "list_apps") as read:
            for enabled in [False, True]:
                self.state.update(enabled=enabled, eligible_since=service.now_timestamp()+86400)
                service.save_state(self.state)
                self.assertEqual(service.run_checks(False), [])
            recover.assert_not_called()
            read.assert_not_called()
        self.inventory.assert_not_called()
        self.renew.assert_not_called()

    def test_busy_refresh_has_no_device_or_state_side_effect(self):
        self.seed("example.Busy")
        with service.locked(self.data / ".work.lock"), self.assertRaisesRegex(RuntimeError, "正在执行"):
            service.refresh_inventory()
        self.inventory.assert_not_called()
        self.assertEqual(service.read_state()["events"], [])


if __name__ == "__main__":
    unittest.main()
