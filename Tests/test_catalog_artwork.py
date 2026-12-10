import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Backend"))
from catalog_artwork import write_catalog_icon


def png_chunk(name, payload):
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload))


class CatalogArtworkTests(unittest.TestCase):
    def test_renders_declared_icon_from_standalone_iphone_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source = work / "Source.xcassets"
            app = source / "Primary.appiconset"
            app.mkdir(parents=True)
            metadata = {"info": {"version": 1, "author": "xcode"}}
            (source / "Contents.json").write_text(json.dumps(metadata))
            (app / "Contents.json").write_text(json.dumps(dict(metadata, images=[
                {"size": "1024x1024", "idiom": "universal", "platform": "ios", "filename": "Artwork.png"},
            ])))
            red = bytes((225, 32, 40))
            scanline = b"\0" + 1024 * red
            (app / "Artwork.png").write_bytes(
                b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">2I5B", 1024, 1024, 8, 2, 0, 0, 0)) +
                png_chunk(b"IDAT", zlib.compress(1024 * scanline)) + png_chunk(b"IEND", b"")
            )
            compiled = work / "Compilation"
            compiled.mkdir()
            subprocess.run(["/usr/bin/xcrun", "actool", "--compile", compiled, "--platform", "iphoneos",
                            "--target-device", "iphone", "--minimum-deployment-target", "17.0",
                            "--app-icon", "Primary", "--output-partial-info-plist", work / "Partial.plist", source],
                           check=True, capture_output=True, timeout=60)
            # Only the CAR is visible in the isolated source directory.
            icons = work / "Bundle"
            icons.mkdir()
            catalog = (compiled / "Assets.car").rename(icons / "Assets.car")
            png = work / "Preview.png"
            self.assertTrue(write_catalog_icon(catalog, ["Unavailable", "Primary"], png))
            with png.open("rb") as file:
                self.assertEqual(struct.unpack(">II", file.read(24)[16:]), (256, 256))
            pixel = work / "Center.bmp"
            subprocess.run(["/usr/bin/sips", "-c", "1", "1", "-s", "format", "bmp", png, "--out", pixel],
                           check=True, capture_output=True)
            bmp = pixel.read_bytes()
            offset = int.from_bytes(bmp[10:14], "little")
            self.assertEqual(bmp[offset:offset+3], red[::-1])

            saved = png.read_bytes()
            self.assertFalse(write_catalog_icon(catalog, ["Missing"], png))
            self.assertEqual(png.read_bytes(), saved)

    def test_malformed_catalog_leaves_existing_artwork_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            car = root / "Assets.car"
            car.write_bytes(b"invalid catalog")
            png = root / "Existing.png"
            png.write_bytes(b"prior image")
            self.assertFalse(write_catalog_icon(car, ["../../../Other", "-h", "AppIcon"], png))
            self.assertEqual(png.read_bytes(), b"prior image")


if __name__ == "__main__":
    unittest.main()
