from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
import app_artwork as artwork


def png(edge, rgb=b"\xf1\x30\x57"):
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind+data) & 0xffffffff))
    header = struct.pack(">IIBBBBB", edge, edge, 8, 2, 0, 0, 0)
    return (artwork.PNG + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress((b"\0"+rgb*edge)*edge)) + artwork.END)


class PrimaryIconTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.ipa = self.tmp / "fixture.ipa"
        self.dest = self.tmp / "logo.png"

    def archive(self, info, entries):
        with zipfile.ZipFile(self.ipa, "w", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("Payload/Example.app/Info.plist", plistlib.dumps(info))
            for rel, data in entries.items():
                z.writestr("Payload/Example.app/"+rel, data)

    def result(self):
        self.assertTrue(artwork.write_icon(self.ipa, self.dest))
        data = self.dest.read_bytes()
        self.assertEqual(data[12:16], b"IHDR")
        self.assertTrue(data.endswith(artwork.END))
        return artwork.png_dimensions(data[:128])

    def test_declared_scales_subpath_and_iphone_over_ipad_or_extension(self):
        self.archive({"CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconFiles": ["Resources/Flower"]}}},
                     {"Resources/Flower@2x~iphone.png": png(120), "Resources/Flower.png": png(60),
                      "Resources/Flower@3x~ipad.png": png(180),
                      "PlugIns/Share.appex/Resources/Flower@3x.png": png(181)})
        self.assertEqual(self.result(), (120, 120))

    def test_legacy_filename_and_root_default_name(self):
        for info, name in (({"CFBundleIconFile": "Pocket.png"}, "Pocket@2x.png"),
                           ({}, "AppIcon60x60@3x.png"), ({}, "Icon.png")):
            with self.subTest(name=name):
                self.archive(info, {name: png(31), "NewsArticle.png": png(90)})
                self.assertEqual(self.result(), (31, 31))

    def test_never_uses_extension_or_declared_alternate_or_arbitrary_resources(self):
        info = {"CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconName": "Missing"},
                                  "CFBundleAlternateIcons": {"AppIcon": {"CFBundleIconFiles": ["AppIcon60x60"]}}}}
        self.archive(info, {"AppIcon60x60@2x.png": png(120), "PlugIns/Share.appex/Icon.png": png(180),
                            "Photo.png": png(75), "Another.bundle/Icon.png": png(100)})
        self.dest.write_bytes(b"previous image")
        self.assertFalse(artwork.write_icon(self.ipa, self.dest))
        self.assertEqual(self.dest.read_bytes(), b"previous image")

    def test_named_catalog_before_unrelated_generic_png(self):
        self.archive({"CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconName": "Primary"},
                                        "CFBundleAlternateIcons": {"Other": {"CFBundleIconName": "Other"}}}},
                     {"AppIcon.png": png(50), "Assets.car": b"fixture"})
        def catalog(path, names, target):
            self.assertEqual(names, ["Primary"])
            self.assertEqual(path.read_bytes(), b"fixture")
            target.write_bytes(png(48))
            return True
        with patch.object(artwork, "write_catalog_icon", side_effect=catalog):
            self.assertEqual(self.result(), (48, 48))

    def test_unsafe_large_or_corrupt_primary_can_fall_back_to_valid_variant(self):
        oversized = bytearray(png(1))
        struct.pack_into(">I", oversized, 16, artwork.MAX_EDGE+1)
        self.archive({"CFBundleIconFiles": ["Big", "Broken", "Valid"]}, {
            "Big@3x.png": oversized, "Broken.png": png(99)[:-12], "Valid.png": png(32)})
        self.assertEqual(self.result(), (32, 32))

    def test_ambiguous_roots_or_malformed_plist_preserves_output(self):
        self.dest.write_bytes(b"keep")
        self.archive({}, {"AppIcon.png": png(31)})
        with zipfile.ZipFile(self.ipa, "a") as z:
            z.writestr("Payload/Other.app/Info.plist", plistlib.dumps({}))
        self.assertFalse(artwork.write_icon(self.ipa, self.dest))
        with zipfile.ZipFile(self.ipa, "w") as z:
            z.writestr("Payload/Example.app/Info.plist", b'<?xml version="1.0"?><plist><broken')
        self.assertFalse(artwork.write_icon(self.ipa, self.dest))
        self.assertEqual(self.dest.read_bytes(), b"keep")

    def test_native_cgbi_becomes_standard_png_without_upscaling(self):
        src, optimized = self.tmp / "in.png", self.tmp / "optimized.png"
        src.write_bytes(png(48))
        result = subprocess.run(["/usr/bin/xcrun", "pngcrush", "-q", "-iphone", src, optimized],
                                capture_output=True)
        if result.returncode:
            self.skipTest("Xcode pngcrush unavailable for generating fixture")
        self.assertEqual(optimized.read_bytes()[12:16], b"CgBI")
        self.archive({"CFBundleIconFiles": ["Home"]}, {"Home@2x.png": optimized.read_bytes()})
        self.assertEqual(self.result(), (48, 48))


if __name__ == "__main__":
    unittest.main()
