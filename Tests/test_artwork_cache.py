import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))

import app_artwork
import ipa_install
import renewal
import service


class ArtworkCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.archive = self.data / "sample.ipa"
        self.archive.write_bytes(b"one")
        self.digest = renewal.digest(self.archive)

    @staticmethod
    def produce(ipa, out):
        out.write_bytes(ipa.read_bytes())
        return True

    def test_old_pin_gets_icon_without_changing_record_or_phone(self):
        folder = self.data / "apps" / "example.app"
        folder.mkdir(parents=True)
        pin = {"id": "example.app", "name": "App", "sha256": self.digest}
        renewal.write_record(folder, pin)
        self.archive.rename(folder / "Original.ipa")
        with patch.object(service, "DATA", self.data), patch.object(service, "job_loaded", return_value=True), \
             patch.object(app_artwork, "write_icon", side_effect=self.produce) as extract:
            first = service.snapshot()["apps"][0]["icon_path"]
            self.assertEqual(service.snapshot()["apps"][0]["icon_path"], first)
            self.assertEqual(Path(first).read_bytes(), b"one")
            self.assertEqual(json.loads((folder / "app.json").read_bytes()), pin)
            self.assertEqual(extract.call_count, 1)

    def test_preview_icon_survives_staging_and_refreshes_on_new_contents(self):
        with patch.object(ipa_install.package_signing, "inspect_archive", return_value={}), \
             patch.object(ipa_install, "_plan", side_effect=lambda *a: ({"token": "t"}, None, None)), \
             patch.object(app_artwork, "write_icon", side_effect=self.produce):
            first = ipa_install.preview(self.data, self.archive)
            self.archive.write_bytes(b"two")
            second = ipa_install.preview(self.data, self.archive)
            self.assertNotEqual(first["icon_path"], second["icon_path"])
            self.assertEqual(first["token"], second["token"])
            self.assertEqual(Path(first["icon_path"]).read_bytes(), b"one")
            self.assertEqual(Path(second["icon_path"]).read_bytes(), b"two")

    def test_no_icon_is_nonfatal_and_does_not_retry_on_every_poll(self):
        with patch.object(app_artwork, "write_icon", return_value=False) as extract:
            for _ in range(2):
                self.assertIsNone(app_artwork.cached_icon(self.data, self.archive, self.digest))
            self.assertEqual(extract.call_count, 1)
