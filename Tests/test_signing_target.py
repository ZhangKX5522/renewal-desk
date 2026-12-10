import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import signing_target


class SigningTargetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.device, self.team = "FFFFFFFF-0000000000000000", "DEMO000001"

    def test_fresh_target_is_local_and_validated(self):
        self.assertIsNone(signing_target.load(self.root))
        with self.assertRaises(ValueError):
            signing_target.configure(self.root, "invalid", self.team)
        with self.assertRaises(ValueError):
            signing_target.configure(self.root, self.device, "invalid")
        signing_target.configure(self.root, self.device.lower(), self.team)
        self.assertEqual(signing_target.load(self.root), (self.device, self.team))
        self.assertEqual((self.root / "target.json").stat().st_mode & 0o777, 0o600)

    def test_upgrade_uses_archived_records_and_preserves_existing_target_on_conflict(self):
        folder = self.root / "apps/example.test"
        folder.mkdir(parents=True)
        (folder / "inactive.json").write_text(json.dumps(dict(device=self.device.lower(), team=self.team)))
        self.assertEqual(signing_target.load(self.root), (self.device, self.team))
        signing_target.configure(self.root, self.device, self.team)
        with self.assertRaises(ValueError):
            signing_target.configure(self.root, self.device, "OTHER00001")
        self.assertEqual(signing_target.load(self.root), (self.device, self.team))


if __name__ == "__main__":
    unittest.main()
