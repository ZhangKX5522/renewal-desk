import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import device_inventory as inventory
import ipa_install as installer
import renewal as r
import service

from signing_fixture import SigningTargetTestCase


class DiscoveryAndProfileRenewalTests(SigningTargetTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        for change in [patch.object(service, "DATA", self.data), patch.object(service, "job_loaded", return_value=True)]:
            change.start()
            self.addCleanup(change.stop)
        state = service.read_state()
        state.update(enabled=False, minutes=600)
        service.save_state(state)

    def _discovered_payload(self, bundle="com.example.hearth", name="家灯", version="1.0.0", build="1",
                            days=6, extensions=1, certs=None):
        now = dt.datetime.now(r.UTC).replace(microsecond=0)
        expires = (now + dt.timedelta(days=days)).isoformat()
        issued = (now - dt.timedelta(days=7 - days)).isoformat()
        targets = [{"id": bundle, "capabilities": {"com.apple.developer.healthkit": True}}]
        for idx in range(extensions):
            targets.append({"id": f"{bundle}.widget{idx + 1}", "capabilities": {}})
        return {
            "id": bundle,
            "name": name,
            "version": version,
            "build": build,
            "expires": expires,
            "issued": issued,
            "profile": "prof-main-1",
            "extensions": extensions,
            "profile_targets": targets,
            "cert_fingerprints": certs if certs is not None else [hashlib.sha1(b"cert-a").hexdigest().upper()],
            "installation_url": f"file:///private/var/containers/Bundle/Application/UUID/{name}.app/",
        }

    def test_sync_snapshot_filters_only_unmanaged_developer_candidates(self):
        identifier = "00000000-0000-0000-0000-000000000999"
        details = dict(identifier=identifier, hardwareProperties=dict(
            udid=r.DEVICE, reality="physical", platform="iOS"), connectionProperties=dict(pairingState="paired"))
        listing = dict(deviceIdentifier=identifier, defaultAppsIncluded=True, hiddenAppsIncluded=True,
                       internalAppsIncluded=True, removableAppsIncluded=True, apps=[
                           dict(bundleIdentifier="com.apple.preferences", defaultApp=True, builtByDeveloper=False),
                           dict(bundleIdentifier="com.store.app", defaultApp=False, builtByDeveloper=False),
                           dict(bundleIdentifier="com.example.managed", defaultApp=False, builtByDeveloper=True),
                           dict(bundleIdentifier="com.example.clip", defaultApp=False, builtByDeveloper=True, appClip=True),
                           dict(bundleIdentifier="com.example.discovered", defaultApp=False, builtByDeveloper=True,
                                name="新应用", version="1.2", bundleVersion="5", url="file:///installed/New.app/"),
                       ])

        def fetch(*args, **kwargs):
            kind = args[4]
            return json.dumps(dict(info=dict(commandType="devicectl.device.info." + kind, outcome="success"),
                                   result=details if kind == "details" else listing)).encode()

        discovered_item = self._discovered_payload("com.example.discovered", name="新应用", version="1.2", build="5")
        with patch.object(r, "command", side_effect=fetch), \
                patch.object(inventory, "_reconcile_proxy", return_value={"com.apple.preferences", "com.example.managed", "com.example.discovered"}) as reconcile, \
                patch.object(inventory, "_discover_proxy", return_value=[discovered_item]) as discover:
            present, found = inventory.sync_snapshot(
                candidates=("com.example.managed",),
                exclude_discovery={"com.example.managed"},
            )
        self.assertIn("com.example.managed", present)
        self.assertEqual([d["id"] for d in found], ["com.example.discovered"])
        reconcile.assert_called_once()
        discover.assert_called_once()
        args = discover.call_args[0]
        self.assertEqual(args[0], ["com.example.discovered"])
        self.assertEqual(args[1], ["com.apple.preferences"])

    def test_refresh_discovers_same_team_apps_even_when_empty_and_alongside_untracks(self):
        gone = dict(id="com.example.gone", name="Gone", team=r.TEAM, device=r.DEVICE,
                    version="1.0", build="1", expires="2099-01-01T00:00:00+00:00")
        folder = self.data / "apps" / gone["id"]
        folder.mkdir(parents=True)
        r.write_record(folder, gone)

        discovered = self._discovered_payload("com.zhangkx.hearthlight", name="家灯", version="1.0.0", build="1")
        with patch.object(inventory, "sync_snapshot", return_value=({"com.apple.preferences", "com.zhangkx.hearthlight"}, [discovered])):
            events, message = service.refresh_inventory()

        self.assertIn("新发现并纳管 1 个同团队应用", message)
        self.assertIn("已取消跟踪 1 个已卸载的应用", message)
        self.assertEqual([(e["app_id"], e["status"], e["source"]) for e in events], [
            ("com.example.gone", "untracked", "device"),
            ("com.zhangkx.hearthlight", "discovered", "device"),
        ])
        apps = r.list_apps(self.data)
        self.assertEqual(len(apps), 1)
        self.assertEqual(apps[0]["id"], "com.zhangkx.hearthlight")
        self.assertEqual(apps[0]["signing_recipe"], "profile-v1")
        self.assertEqual(apps[0]["extensions"], 1)

    def test_adopt_discovered_reactivates_matching_inactive_ipa_archive(self):
        bundle = "com.example.returning"
        folder = self.data / "apps" / bundle
        folder.mkdir(parents=True)
        ipa_bytes = b"matching ipa bytes"
        sha = hashlib.sha256(ipa_bytes).hexdigest()
        (folder / f"{sha}.ipa").write_bytes(ipa_bytes)
        inactive = dict(
            id=bundle, name="Returning", version="2.0", build="4",
            team=r.TEAM, device=r.DEVICE, sha256=sha, versionedArchive=True,
            signing_recipe="import-v1", expires="2026-01-01T00:00:00+00:00",
        )
        (folder / "inactive.json").write_text(json.dumps(inactive))

        item = self._discovered_payload(bundle, name="Returning", version="2.0", build="4", extensions=0)
        adopted = r.adopt_discovered(self.data, item)
        self.assertIsNotNone(adopted)
        self.assertEqual(adopted["signing_recipe"], "import-v1")
        self.assertEqual(adopted["sha256"], sha)
        self.assertEqual(adopted["expires"], item["expires"])
        self.assertFalse((folder / "inactive.json").exists())
        self.assertTrue((folder / "app.json").exists())

    def test_profile_only_renewal_installs_all_targets_and_checks_cert_continuity(self):
        cert_bytes = b"leaf-cert-material"
        cert_fp = hashlib.sha1(cert_bytes).hexdigest().upper()
        item = self._discovered_payload("com.zhangkx.hearthlight", days=2, extensions=1, certs=[cert_fp])
        record = r.adopt_discovered(self.data, item)
        phone_row = dict(version="1.0.1", bundleVersion="2", builtByDeveloper=True,
                         url="file:///private/var/containers/Bundle/Application/NEW/Hearthlight.app/")
        later = dt.datetime.now(r.UTC).replace(tzinfo=None, microsecond=0) + dt.timedelta(days=7)

        def fake_new_profile(work_dir, rec, capabilities=None):
            prof_file = work_dir / f"{rec['id']}.mobileprovision"
            prof_file.write_bytes(b"profile")
            return prof_file, {
                "UUID": f"uuid-{rec['id']}",
                "CreationDate": later - dt.timedelta(days=7),
                "ExpirationDate": later,
                "DeveloperCertificates": [cert_bytes],
            }

        with patch.object(r, "installed", return_value=phone_row), \
                patch.object(r, "new_profile", side_effect=fake_new_profile) as build_prof, \
                patch.object(inventory, "install_profiles",
                             return_value={"uuid-com.zhangkx.hearthlight", "uuid-com.zhangkx.hearthlight.widget1"}) as push_prof:
            outcome = r.renew(self.data, record["id"], manual=False)

        self.assertEqual(outcome["status"], "renewed")
        self.assertEqual(build_prof.call_count, 2)
        push_prof.assert_called_once()
        updated = r.list_apps(self.data)[0]
        self.assertEqual(updated["version"], "1.0.1")
        self.assertEqual(updated["build"], "2")
        self.assertEqual(updated["profile"], "uuid-com.zhangkx.hearthlight")
        self.assertEqual(updated["expirySource"], "设备描述文件（已续期）")

        # Certificate rotation must fail cleanly rather than pushing mismatched profiles.
        def rotated_profile(work_dir, rec, capabilities=None):
            prof_file = work_dir / f"{rec['id']}.mobileprovision"
            prof_file.write_bytes(b"profile")
            return prof_file, {
                "UUID": "uuid-rotated",
                "CreationDate": later - dt.timedelta(days=7),
                "ExpirationDate": later + dt.timedelta(days=1),
                "DeveloperCertificates": [b"different-cert"],
            }

        with patch.object(r, "installed", return_value=phone_row), \
                patch.object(r, "new_profile", side_effect=rotated_profile), \
                patch.object(inventory, "install_profiles", side_effect=AssertionError("must not push rotated cert")):
            failed = r.renew(self.data, record["id"], manual=True)
        self.assertEqual(failed["status"], "error")
        self.assertIn("证书已更换", failed["detail"])

    def test_profile_only_record_upgrades_cleanly_to_full_ipa_management(self):
        bundle = "com.zhangkx.hearthlight"
        item = self._discovered_payload(bundle, name="家灯", version="1.0.0", build="1", extensions=1)
        r.adopt_discovered(self.data, item)

        ipa = self.data / "Hearthlight.ipa"
        ipa.write_bytes(b"signed hearthlight ipa")
        info = dict(source_id=bundle, name="家灯", version="1.0.0", build="1",
                    signature="当前团队签名", source_team=r.TEAM, extensions=1)
        phone = dict(id=bundle, version="1.0.0", build="1",
                     url="file:///private/var/containers/Bundle/Application/OLD/Hearthlight.app/", developer=True)
        profile = dict(ExpirationDate=dt.datetime.now(r.UTC).replace(tzinfo=None) + dt.timedelta(days=7),
                       CreationDate=dt.datetime.now(r.UTC).replace(tzinfo=None), UUID="ipa-upgrade-uuid")

        def do_install(_, target):
            phone["url"] = "file:///private/var/containers/Bundle/Application/NEW/Hearthlight.app/"
            return phone["url"]

        with patch.object(installer.package_signing, "inspect_archive", return_value=info), \
                patch.object(installer, "_device_state", side_effect=lambda _: ("iPhone", dict(phone))), \
                patch.object(installer, "_owned", return_value=True), \
                patch.object(installer.package_signing, "prepare", return_value=(Path("App.app"), profile)), \
                patch.object(installer, "_install_app", side_effect=do_install):
            preview = installer.preview(self.data, ipa)
            self.assertTrue(preview["can_install"])
            self.assertEqual(preview["target_id"], bundle)
            self.assertIn("升级为完整 IPA 管理", preview["reason"])
            upgraded = installer.install(self.data, ipa, preview["token"])

        self.assertEqual(upgraded["signing_recipe"], "import-v1")
        self.assertTrue(r.has_archive(upgraded))
        self.assertEqual(r.list_apps(self.data)[0]["signing_recipe"], "import-v1")


if __name__ == "__main__":
    unittest.main()
