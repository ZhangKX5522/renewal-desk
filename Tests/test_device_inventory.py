import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import device_inventory as inventory
import renewal as r

from signing_fixture import SigningTargetTestCase

class InventoryTests(SigningTargetTestCase):
    def setUp(self):
        self.identifier = "00000000-0000-0000-0000-000000000123"
        self.details = dict(identifier=self.identifier, hardwareProperties=dict(
            udid=r.DEVICE, reality="physical", platform="iOS"), connectionProperties=dict(pairingState="paired"))
        self.listing = dict(deviceIdentifier=self.identifier, defaultAppsIncluded=True, hiddenAppsIncluded=True,
                            internalAppsIncluded=True, removableAppsIncluded=True, apps=[
                                dict(bundleIdentifier="com.apple.settings", defaultApp=True, removable=False),
                                dict(bundleIdentifier="org.example.Hidden", defaultApp=False, hidden=True,
                                     containerAccessible=False)])
        self.called = []

    def fetch(self, *args, **kwargs):
        kind = args[4]
        self.called.append((kind, args))
        return json.dumps(dict(info=dict(commandType="devicectl.device.info."+kind, outcome="success"),
                               result=self.details if kind == "details" else self.listing)).encode()

    def run_inventory(self):
        with patch.object(r, "command", side_effect=self.fetch):
            return inventory.installed_ids()

    def test_full_physical_inventory_includes_hidden_unreachable_and_default_apps(self):
        self.assertEqual(self.run_inventory(), {"com.apple.settings", "org.example.hidden"})
        self.assertEqual([name for name, args in self.called], ["details", "apps"])
        args = self.called[1][1]
        self.assertIn("--include-all-apps", args)
        self.assertNotIn("--bundle-id", args)
        self.assertNotIn("--require-container-access", args)
        self.assertIn(r.DEVICE, args)

    def test_new_coredevice_properties(self):
        self.details["properties"] = dict(hardware=self.details.pop("hardwareProperties"),
                                          connection=self.details.pop("connectionProperties"))
        self.assertIn("org.example.hidden", self.run_inventory())

    def test_wrong_device_or_pairing_does_not_read_apps(self):
        for key, replacement in (("udid", "0"), ("reality", "simulated"), ("platform", "macOS"),
                                 ("pairingState", "unpaired")):
            with self.subTest(key=key):
                field = self.details["connectionProperties" if key == "pairingState" else "hardwareProperties"]
                with patch.dict(field, {key:replacement}), self.assertRaises(r.RenewalError):
                    self.run_inventory()
        self.assertNotIn("apps", [name for name, args in self.called])

    def test_missing_or_filtered_inventory_cannot_confirm_absence(self):
        for updates in ({"deviceIdentifier":"00000000-0000-0000-0000-000000000321"},
                        {"defaultAppsIncluded":False}, {"hiddenAppsIncluded":0}, {"internalAppsIncluded":False},
                        {"removableAppsIncluded":None}, {"appClipsIncluded":False},
                        {"matchingBundleIdentifier":"org.example.Hidden"}, {"apps":[]},
                        {"apps":[self.listing["apps"][1]]}, {"apps":None}):
            with self.subTest(updates=updates), patch.dict(self.listing, updates), self.assertRaises(r.RenewalError):
                self.run_inventory()

    def test_bad_single_row_invalidates_entire_listing(self):
        for row in ([None], [{}], [{"bundleIdentifier": " "}], [{"bundleIdentifier": "org.\nword"}]):
            with self.subTest(row=row), patch.dict(self.listing, {"apps":self.listing["apps"]+row}), \
                    self.assertRaises(r.RenewalError):
                self.run_inventory()

    def test_proxy_receives_only_managed_ids_and_builtin_controls(self):
        with patch.object(r, "command", side_effect=self.fetch), \
                patch.object(inventory, "_reconcile_proxy", return_value={"org.example.hidden"}) as lookup:
            inventory.installed_ids()
            lookup.assert_not_called()
            candidates = ["org.example.Hidden", "org.example.missing"]
            self.assertIn("org.example.hidden", inventory.installed_ids(candidates))
            lookup.assert_called_once_with(candidates, ["com.apple.settings"],
                                           {"org.example.hidden", "com.apple.settings"})

    def test_proxy_requires_completed_lookup_with_installed_control(self):
        control, missing = "com.apple.settings", "org.example.gone"
        row = {control: {"CFBundleIdentifier": control, "IsDemotedApp": False}}
        with patch.object(inventory, "_proxy_python", return_value="/usr/bin/python3"):
            for raw, valid in (({"Status": "Complete", "LookupResult": row}, True),
                               ({"Status": "Complete", "LookupResult": {}}, False),
                               ({"Status": "Complete", "LookupResult": {control: dict(row[control], IsDemotedApp=True)}}, False),
                               ({"Status": "Complete", "LookupResult": {control: dict(row[control], IsPlaceholder=True)}}, False),
                               ({"Status": "Error", "LookupResult": row}, False),
                               ({"Status": "Complete", "Error": "Locked", "LookupResult": row}, False),
                               ({"Status": "Complete", "LookupResult": {"unexpected": row[control]}}, False)):
                with self.subTest(raw=raw), patch.object(r, "command", return_value=json.dumps(raw)):
                    if valid:
                        self.assertEqual(inventory._reconcile_proxy([missing], [control], {control}), {control})
                    else:
                        with self.assertRaises(r.RenewalError):
                            inventory._reconcile_proxy([missing], [control], {control})

    def test_offload_must_be_explicit_and_corroborated(self):
        control, target = "com.apple.settings", "org.example.test"
        for in_core, flags, keep in (
                (False, None, False), (True, None, True),
                (False, {"IsDemotedApp": True}, False), (True, {"IsDemotedApp": True}, True),
                (True, {"IsDemotedApp": True, "IsPlaceholder": True}, False),
                (True, {"IsDemotedApp": True, "IsPlaceholder": False}, True),
                (False, {"IsDemotedApp": True, "IsPlaceholder": True}, False),
                (False, {"IsDemotedApp": False}, True), (True, {"IsDemotedApp": False}, True),
                (False, {"IsPlaceholder": True}, True), (True, {"IsPlaceholder": True}, True),
                (False, {}, True), (False, {"IsDemotedApp": 1, "IsPlaceholder": True}, True),
                (True, {"IsDemotedApp": True, "IsPlaceholder": 1}, True),
                (False, {"IsDemotedApp": "true"}, True)):
            with self.subTest(in_core=in_core, flags=flags):
                core = {control, target} if in_core else {control}
                rows = {control: {"CFBundleIdentifier": control, "IsDemotedApp": False}}
                if flags is not None:
                    rows[target] = dict(flags, CFBundleIdentifier=target)
                proxy = json.dumps({"Status": "Complete", "LookupResult": rows})
                with patch.object(inventory, "_proxy_python", return_value="/usr/bin/python3"), \
                        patch.object(r, "command", return_value=proxy):
                    present = inventory._reconcile_proxy([target], [control], core)
                self.assertEqual(target in present, keep)
    def test_failure_and_malformed_response(self):
        with patch.object(r, "command", side_effect=r.RenewalError("timed out")), self.assertRaises(r.DeviceOffline):
            inventory.installed_ids()
        success = json.loads(self.fetch("x", "x", "x", "x", "details"))
        failed = copy.deepcopy(success)
        failed["info"]["outcome"] = "failed"
        wrong = copy.deepcopy(success)
        wrong["info"]["commandType"] = "devicectl.list.devices"
        for data in (b"{", b"null", json.dumps(failed), json.dumps(wrong)):
            with self.subTest(data=data), patch.object(r, "command", return_value=data), self.assertRaises(r.RenewalError):
                inventory.installed_ids()


if __name__ == "__main__":
    unittest.main()
