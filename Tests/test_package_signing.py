import datetime as dt
import hashlib
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import package_signing as signing
import renewal as engine

from signing_fixture import SigningTargetTestCase

class SigningTests(SigningTargetTestCase):
    original = "com.original.test"
    destination = "local.signwatch.imported"

    def target(self, team=None, **values):
        return signing.Target(Path("Test.app"), {"CFBundleIdentifier": self.original}, values, team, "已有签名")

    def profile(self, destination=None):
        destination = destination or self.destination
        return {"Entitlements": {signing.APP_ID: engine.TEAM + "." + destination,
                                 signing.GROUPS: [engine.TEAM + ".*"], signing.DEBUG: True}}

    def test_all_untrusted_keychain_groups_are_isolated_including_foreign_prefix(self):
        ours = f"{engine.TEAM}.com.unrelated.bank"
        source_groups = ["FOREIGNTEAM." + self.original, "FOREIGNTEAM.shared", ours]
        for prefix in (True, False):
            values = {signing.GROUPS: source_groups}
            if prefix:
                values[signing.APP_ID] = "FOREIGNTEAM." + self.original
            target = self.target(**values)
            mapped = signing.target_entitlements(target, self.original, self.destination, self.profile())
            groups = mapped[signing.GROUPS]
            self.assertTrue(all(g.startswith(engine.TEAM + "." + self.destination) for g in groups))
            self.assertNotIn(ours, groups)
            self.assertEqual(len(set(groups)), 3)

    def test_profile_allowlist_and_local_ownership_both_required_for_shared_container(self):
        key = "com.apple.security.application-groups"
        profile = self.profile(self.original)
        profile["Entitlements"][key] = ["group.com.example"]
        group = {key: ["group.com.example"]}
        with self.assertRaisesRegex(engine.RenewalError, "跨应用共享"):
            signing.target_entitlements(self.target(**group), self.original, self.original, profile)
        trusted = self.target(team=engine.TEAM, **group)
        self.assertEqual(signing.target_entitlements(trusted, self.original, self.original, profile)[key],
                         ["group.com.example"])
        profile["Entitlements"][key] = ["group.different"]
        with self.assertRaisesRegex(engine.RenewalError, key):
            signing.target_entitlements(trusted, self.original, self.original, profile)

    def test_profile_authorization_checks_array_and_dictionary_values(self):
        self.assertTrue(signing.authorized(["a", "b"], "*"))
        self.assertTrue(signing.authorized(["a.b"], ["a.*"]))
        self.assertFalse(signing.authorized(["a.b", "other"], ["a.*"]))
        self.assertTrue(signing.authorized({"env": "test"}, {"env": "test", "mode": True}))
        self.assertFalse(signing.authorized("elsewhere", "else?here"))
        target = self.target(**{"aps-environment": "production"})
        with self.assertRaisesRegex(engine.RenewalError, "aps-environment"):
            signing.target_entitlements(target, self.original, self.destination, self.profile())

    def test_executable_must_be_basename(self):
        for name in ("", "..", "../bin", "/bin/sh", "a\\b", "a:b", 3):
            with self.subTest(name=name), self.assertRaisesRegex(engine.RenewalError, "可执行文件名"):
                signing.executable(Path("/unneeded"), {"CFBundleExecutable": name})

    def test_verified_local_owner_requires_valid_cms_leaf_and_matching_application(self):
        app = Path("App.app")
        values = {signing.APP_ID: f"{engine.TEAM}.{self.original}", signing.TEAM_ID: engine.TEAM}
        with patch.object(engine, "command", side_effect=engine.RenewalError("invalid signature")):
            self.assertFalse(signing.verified_local_owner(app, values, self.original))
        with patch.object(engine, "command", side_effect=AssertionError("source ID mismatch")):
            self.assertFalse(signing.verified_local_owner(app, values, "another.bundle"))

    def test_encrypted_or_non_device_slices_fail_for_main_binary_and_libraries(self):
        for target in ("EXECUTE", "DYLIB"):
            base = f"Mach header\nMH_MAGIC_64 ARM64 ALL 0x00 {target} 0 0 0\n"
            for commands, reason in ((" platform IOS\n cryptid 1\n", "FairPlay"),
                                     (" platform IOSSIMULATOR\n", "模拟器"),
                                     (" platform MACOS\n", "真机")):
                with self.subTest(target=target, commands=commands), \
                        patch.object(engine, "command", return_value=(base+commands).encode()), \
                        self.assertRaisesRegex(engine.RenewalError, reason):
                    signing.inspect_binary(Path("App"), target)

    def test_extension_uses_own_profile_then_parent_seal_and_earliest_expiry(self):
        short = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=2)
        long = short + dt.timedelta(days=3)
        local_cert = b"test certificate"
        fp = hashlib.sha1(local_cert).hexdigest().upper()
        def profile(work, record, capabilities):
            bundle = record["id"]
            p = self.profile(bundle)
            is_ext = bundle.endswith(".share")
            p.update(ExpirationDate=short if is_ext else long, UUID=bundle, DeveloperCertificates=[local_cert])
            file = work / "embedded.mobileprovision"
            file.write_bytes(b"profile")
            return file, p
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            ipa = tmp / "App.ipa"
            out = tmp / "work"
            out.mkdir()
            with zipfile.ZipFile(ipa, "w") as z:
                for sub, suffix in (("", ""), ("PlugIns/Share.appex/", ".share")):
                    plist = dict(CFBundleIdentifier=self.original+suffix, CFBundleExecutable="Binary",
                                 CFBundleShortVersionString="1.0", CFBundleVersion="1")
                    if suffix:
                        plist["NSExtension"] = {"NSExtensionPointIdentifier": "com.apple.share-services"}
                    z.writestr("Payload/App.app/"+sub+"Info.plist", plistlib.dumps(plist))
                    z.writestr("Payload/App.app/"+sub+"Binary", b"device binary fixture")
            record = dict(id=self.destination, sha256=engine.digest(ipa))
            signed_paths = []
            def command(*args, **kwargs):
                if args[0] == "/usr/bin/security":
                    return fp.encode()
                if "--sign" in args:
                    signed_paths.append(args[-1].name)
                return b""
            with patch.object(signing, "inspect_binary"), patch.object(signing, "source_signature",
                    return_value=({}, None, "未签名")), patch.object(engine, "new_profile", side_effect=profile), \
                    patch.object(engine, "command", side_effect=command):
                app, aggregate = signing.prepare(ipa, record, out)
            self.assertEqual(signed_paths, ["Share.appex", "App.app"])
            self.assertEqual(aggregate["ExpirationDate"], short)
            ext = app / "PlugIns/Share.appex"
            self.assertEqual(plistlib.loads((ext / "Info.plist").read_bytes())["CFBundleIdentifier"],
                             self.destination + ".share")
            self.assertTrue((ext / "Binary").stat().st_mode & 0o111)
            self.assertTrue((ext / "embedded.mobileprovision").is_file())

    def test_imported_renewal_keeps_current_expiry_or_records_verified_new_container(self):
        now = dt.datetime.now(engine.UTC)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            app_dir = data / "apps" / self.destination
            app_dir.mkdir(parents=True)
            record = dict(id=self.destination, version="1.0", build="1", expires=(now+dt.timedelta(days=1)).isoformat(),
                          team=engine.TEAM, device=engine.DEVICE, signing_recipe="import-v1",
                          installation_url="previous-container")
            engine.write_record(app_dir, record)
            original, later = dt.datetime.fromisoformat(record["expires"]).replace(tzinfo=None), now + dt.timedelta(days=5)
            for expiry, expected in ((original, "current"), (later.replace(tzinfo=None), "renewed")):
                profile = dict(ExpirationDate=expiry, CreationDate=now.replace(tzinfo=None), UUID="new")
                phone = dict(version="1.0", bundleVersion="1", builtByDeveloper=True, url="new-container")
                with patch.object(signing, "prepare", return_value=(Path("Test.app"), profile)), \
                        patch.object(engine, "installed", return_value=phone), patch.object(engine, "command") as install:
                    result = engine.renew(data, self.destination, True)
                self.assertEqual(result["status"], expected)
                self.assertEqual(install.call_count, 1 if expected == "renewed" else 0)
                url = engine.list_apps(data)[0]["installation_url"]
                self.assertEqual(url, "new-container" if expected == "renewed" else "previous-container")


if __name__ == "__main__":
    unittest.main()
