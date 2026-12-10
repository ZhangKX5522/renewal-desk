"""Export a named primary iPhone icon from a compiled asset catalog using macOS."""
import os
from pathlib import Path
import struct
import subprocess
import tempfile


def write_catalog_icon(catalog_path, primary_names, destination):
    """Atomically write a PNG up to 256px, returning False when Apple cannot render it."""
    catalog, destination = Path(catalog_path).absolute(), Path(destination)
    try:
        if not catalog.is_file() or not 0 < catalog.stat().st_size <= 256 * 1024**2:
            return False
        with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
            names = []
            for name in primary_names:
                if (isinstance(name, str) and 0 < len(name) <= 255 and name.isprintable()
                        and not name.startswith("-") and not any(c in name for c in "/\\:")
                        and name not in names):
                    names.append(name)
                if len(names) == 6:
                    break
            for index, name in enumerate(names):
                iconset = Path(temporary) / f"{index}.iconset"
                result = subprocess.run(
                    ["/usr/bin/iconutil", "-c", "iconset", "-o", str(iconset), str(catalog), name],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=8,
                )
                if result.returncode:
                    continue
                for size in (256, 128, 32, 16):
                    png = iconset / f"icon_{size}x{size}.png"
                    if not png.is_file() or not 32 <= png.stat().st_size <= 2 * 1024**2:
                        continue
                    with png.open("rb") as image:
                        header = image.read(24)
                    if (header[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" and
                            struct.unpack(">II", header[16:]) == (size, size)):
                        os.replace(png, destination)
                        return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False
