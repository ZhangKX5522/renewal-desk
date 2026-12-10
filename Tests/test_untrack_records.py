import datetime as dt
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import ipa_install as i
import renewal as r

from signing_fixture import SigningTargetTestCase

class UntrackRecordsTests(SigningTargetTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.ipa = self.root / "Chosen.ipa"
        self.ipa.write_bytes(b"new build")

    def seed(self, bundle, versioned=False, **extra):
        folder = self.data / "apps" / bundle
        folder.mkdir(parents=True)
        content = b"archived ipa"
        record = dict(id=bundle, device=r.DEVICE, team=r.TEAM, version="2.1", build="3",
                      sha256=hashlib.sha256(content).hexdigest(), versionedArchive=versioned, **extra)
        r.write_record(folder, record)
        r.archive_path(folder, record).write_bytes(content)
        return record, folder

    def test_legacy_markers_survive_repeated_bootstrap_without_touching_any_ipa(self):
        fake_home = self.root / "home"
        pili = fake_home / "Library/Application Support/PiliNara/Original.ipa"
        pili.parent.mkdir(parents=True)
        pili.write_bytes(b"original on disk")
        atlas = self.root / "legacy-atlas.ipa"
        atlas.write_bytes(b"other original")
        pins = []
        for bundle in (r.PILI, r.ATLAS):
            record, folder = self.seed(bundle)
            pins.append(r.archive_path(folder, record))
            self.assertTrue(r.untrack(self.data, record))
            self.assertFalse(r.untrack(self.data, record))
        with patch.object(Path, "home", return_value=fake_home), patch.dict(r.os.environ, SIGNWATCH_ATLAS_IPA=str(atlas)), \
                patch.object(r, "add", side_effect=AssertionError("inactive records must not bootstrap")):
            r.bootstrap(self.data)
            r.bootstrap(self.data)
        self.assertEqual(r.list_apps(self.data), [])
        self.assertEqual(len(r.inactive_apps(self.data)), 2)
        self.assertEqual([p.read_bytes() for p in pins], [b"archived ipa"] * 2)
        self.assertEqual(pili.read_bytes(), b"original on disk")
        self.assertEqual(atlas.read_bytes(), b"other original")

    def test_stale_foreign_and_pending_records_remain_active(self):
        record, folder = self.seed(r.ATLAS)
        for altered in [dict(record, device="other"), dict(record, team="other"),
                        dict(record, version="0"), dict(record, id="../../outside")]:
            self.assertFalse(r.untrack(self.data, altered))
        marker = self.data / "InstallTransactions" / (r.ATLAS + ".json")
        marker.parent.mkdir()
        marker.write_text("{}")
        self.assertFalse(r.untrack(self.data, record))
        self.assertEqual(r.list_apps(self.data), [record])
        self.assertFalse((folder / "inactive.json").exists())

    def test_reader_tolerates_rename_after_enumeration(self):
        record, folder = self.seed(r.ATLAS)
        original_read = r._read_record

        def read_while_untracking(path):
            (folder / "app.json").rename(folder / "inactive.json")
            return original_read(path)

        with patch.object(r, "_read_record", side_effect=read_while_untracking):
            self.assertEqual(r.list_apps(self.data), [])
        self.assertEqual(r.inactive_apps(self.data), [record])

    def test_explicit_reinstall_preserves_legacy_destination_and_old_preview_expires(self):
        record, folder = self.seed(r.PILI)
        info = dict(source_id="com.example.pilinara", source_team=None, name="PiliNara",
                    version="2.2", build="4", extensions=0, signature="未签名")
        current = None
        profile = dict(UUID="updated", CreationDate=dt.datetime.utcnow(),
                       ExpirationDate=dt.datetime.utcnow()+dt.timedelta(days=7))

        def submit(app, target):
            nonlocal current
            self.assertEqual(target, r.PILI)
            current = dict(id=target, version=info["version"], build=info["build"],
                           url="file:///installed/updated/Runner.app", developer=True)
            return current["url"]

        with patch.object(i.package_signing, "inspect_archive", return_value=info), \
                patch.object(i.package_signing, "prepare", return_value=(Path("Signed.app"), profile)), \
                patch.object(i, "_device_state", side_effect=lambda _: ("iPhone", current)), \
                patch.object(i, "_install_app", side_effect=submit):
            old = i.preview(self.data, self.ipa)
            self.assertTrue(r.untrack(self.data, record))
            with self.assertRaisesRegex(r.RenewalError, "重新预览"):
                i.install(self.data, self.ipa, old["token"])
            for build in ("4", "5"):
                self.ipa.write_bytes(("chosen source " + build).encode())
                info["build"] = build
                fresh = i.preview(self.data, self.ipa)
                self.assertEqual(fresh["target_id"], r.PILI)
                self.assertEqual(r.list_apps(self.data), [])
                restored = i.install(self.data, self.ipa, fresh["token"])
                self.assertEqual(r.list_apps(self.data), [restored])
                self.assertEqual(len(list(folder.glob("*.ipa"))), 1)
                self.assertTrue(r.untrack(self.data, restored))
                current = None
            self.assertEqual(len(r.inactive_apps(self.data)), 1)
            self.assertEqual(r.list_apps(self.data), [])

    def test_inactive_source_alias_survives_failed_install(self):
        info = dict(source_id="org.upstream.reader", source_team="OTHERTEAM", name="Reader",
                    version="2.1", build="3", signature="其他团队签名", extensions=0)
        record, folder = self.seed("local.custom.reader", versioned=True,
                                   source_id="local.custom.reader", source_team=r.TEAM,
                                   source_aliases=[[info["source_id"], info["source_team"]]])
        original = r.archive_path(folder, record)
        self.ipa.write_bytes(original.read_bytes())
        self.assertTrue(r.untrack(self.data, record))
        profile = dict(UUID="candidate", CreationDate=dt.datetime.utcnow(),
                       ExpirationDate=dt.datetime.utcnow()+dt.timedelta(days=7))
        with patch.object(i.package_signing, "inspect_archive", return_value=info), \
                patch.object(i.package_signing, "prepare", return_value=(Path("app"), profile)), \
                patch.object(i, "_device_state", return_value=("iPhone", None)), \
                patch.object(i, "_install_app", side_effect=r.RenewalError("device is locked")):
            fresh = i.preview(self.data, self.ipa)
            self.assertEqual(fresh["target_id"], record["id"])
            with self.assertRaisesRegex(r.RenewalError, "解锁"):
                i.install(self.data, self.ipa, fresh["token"])
        self.assertEqual(r.inactive_apps(self.data), [record])
        self.assertEqual(r.list_apps(self.data), [])
        self.assertEqual(original.read_bytes(), b"archived ipa")

    def test_explicit_legacy_import_reactivates_same_pin_once(self):
        record, folder = self.seed(r.ATLAS, versioned=True)
        self.assertTrue(r.untrack(self.data, record))
        entry = self.root / "import"
        entry.mkdir()
        (entry / "Original.ipa").write_bytes(b"archived ipa")
        r.commit_import(entry, folder, record.copy())
        self.assertEqual(r.list_apps(self.data), [record])
        self.assertEqual(r.inactive_apps(self.data), [])
        self.assertEqual(r.archive_path(folder, record).read_bytes(), b"archived ipa")

    def test_complete_receipt_can_release_matching_active_pin_and_preserves_both_archives(self):
        old, folder = self.seed(r.ATLAS)
        candidate = dict(old, sha256=r.digest(self.ipa), versionedArchive=True)
        r.archive_path(folder, candidate).write_bytes(self.ipa.read_bytes())
        marker = i._marker(self.data, r.ATLAS)
        tx = dict(phase="acknowledged", record=candidate, previous=i._fingerprint(old),
                  receipt="file:///private/var/containers/Bundle/Application/ABCD/Atlas.app/")
        for changes in (dict(receipt=""), dict(receipt="https://invalid/App.app"), dict(receipt="file:///other/../App.app"),
                        dict(phase="submitted"), dict(previous=i._fingerprint(None)),
                        dict(record=dict(candidate, team="other")), dict(record=dict(candidate, id=r.PILI)),
                        dict(record=dict(candidate, device="other"))):
            with self.subTest(changes=changes):
                i._save(marker, dict(tx, **changes))
                self.assertFalse(i.release_removed_install(self.data, r.ATLAS))
                self.assertTrue(marker.exists())
        i._save(marker, tx)
        self.assertTrue(i.release_removed_install(self.data, r.ATLAS))
        self.assertFalse(i.release_removed_install(self.data, r.ATLAS))
        self.assertTrue(r.untrack(self.data, old))
        self.assertEqual(len(list(folder.glob("*.ipa"))), 2)

    def test_missing_receipt_after_timeout_does_not_release_apparently_unchanged_device(self):
        old, _ = self.seed(r.ATLAS)
        info = dict(source_id=r.ATLAS, source_team=r.TEAM, name="Atlas",
                    version="2.1", build="3", signature="当前团队签名", extensions=0)
        profile = dict(UUID="candidate", CreationDate=dt.datetime.utcnow(),
                       ExpirationDate=dt.datetime.utcnow()+dt.timedelta(days=7))
        with patch.object(i.package_signing, "inspect_archive", return_value=info), \
                patch.object(i.package_signing, "prepare", return_value=(Path("app"), profile)), \
                patch.object(i, "_device_state", return_value=("iPhone", None)), \
                patch.object(i, "_install_app", side_effect=r.RenewalError("devicectl 超时，请稍后重试。")):
            plan = i.preview(self.data, self.ipa)
            with self.assertRaisesRegex(r.RenewalError, "超时"):
                i.install(self.data, self.ipa, plan["token"])
            self.assertEqual(i.recover(self.data), [])
        self.assertTrue(i.pending(self.data, old["id"]))
        self.assertFalse(i.release_removed_install(self.data, r.ATLAS))
        self.assertFalse(r.untrack(self.data, old))


if __name__ == "__main__":
    unittest.main()
