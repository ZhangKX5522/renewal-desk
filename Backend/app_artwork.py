"""Read the main iOS app's primary icon from an IPA without unpacking its payload."""
import hashlib
from pathlib import Path
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import time
import zipfile
import zlib
import lzma
from xml.parsers.expat import ExpatError

from catalog_artwork import write_catalog_icon

PNG = b"\x89PNG\r\n\x1a\n"
END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
MAX_PNG = 8 * 1024 * 1024
MAX_CATALOG = 256 * 1024 * 1024
MAX_EDGE = 2048
# Icon files can omit their extension, scale or idiom in Info.plist.
QUALIFIERS = re.compile(r"(?:@[1-9]x|~iphone|~ipad)$", re.I)
SIZES = re.compile(r"[-_]?(?:\d+(?:\.\d+)?x\d+(?:\.\d+)?|[-_]\d+)$", re.I)


def normalized(name):
    if not isinstance(name, str) or not name or "\\" in name or "\0" in name:
        return None
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if any(p.casefold() in ("plugins", "watch", "appclips", "frameworks")
           or p.casefold().endswith((".app", ".appex", ".framework", ".xpc")) for p in parts[:-1]):
        return None
    stem = name[:-4] if name.lower().endswith(".png") else name
    while True:
        plain = QUALIFIERS.sub("", stem)
        if plain == stem:
            return stem.casefold()
        stem = plain


def declarations(info):
    files, names, alternates = {}, {}, set()

    def add(objects, rank, mapping):
        for entry in objects if isinstance(objects, list) else [objects]:
            if isinstance(entry, str) and normalized(entry):
                mapping.setdefault(entry, rank)

    for rank, key in ((0, "CFBundleIcons~iphone"), (1, "CFBundleIcons"), (4, "CFBundleIcons~ipad")):
        icons = info.get(key)
        if not isinstance(icons, dict):
            continue
        primary = icons.get("CFBundlePrimaryIcon")
        if isinstance(primary, dict):
            add(primary.get("CFBundleIconFiles"), rank, files)
            add(primary.get("CFBundleIconName"), rank, names)
        other = icons.get("CFBundleAlternateIcons")
        if isinstance(other, dict):
            for alias, desc in other.items():
                aliases = {alias: 0}
                if isinstance(desc, dict):
                    add(desc.get("CFBundleIconFiles"), 0, aliases)
                    add(desc.get("CFBundleIconName"), 0, aliases)
                alternates.update(n for n in map(normalized, aliases) if n)
    add(info.get("CFBundleIconFiles"), 2, files)
    add(info.get("CFBundleIconFile"), 2, files)
    add(info.get("CFBundleIconName"), 2, names)
    return files, names, alternates


def png_dimensions(header):
    if not header.startswith(PNG) or len(header) < 33:
        return None
    pos = 8
    if header[12:16] == b"CgBI":
        pos += 12 + int.from_bytes(header[8:12], "big")
    if pos + 25 > len(header) or header[pos:pos+8] != b"\0\0\0\rIHDR":
        return None
    width, height = struct.unpack_from(">II", header, pos+8)
    if not (0 < width <= MAX_EDGE and 0 < height <= MAX_EDGE):
        return None
    return width, height


def regular(member, limit):
    kind = stat.S_IFMT(member.external_attr >> 16)
    return not member.flag_bits & 1 and kind in (0, stat.S_IFREG) and 0 < member.file_size <= limit


def loose_candidates(archive, members, root, files, names, alternates):
    declared = {normalized(key): rank for key, rank in reversed(list(files.items()))}
    named = {normalized(key): rank for key, rank in reversed(list(names.items()))}
    candidates = []
    for member in members:
        path = member.filename
        if not path.startswith(root) or not path.lower().endswith(".png") or not regular(member, MAX_PNG):
            continue
        rel = path[len(root):]
        stem = normalized(rel)
        if not stem:
            continue
        family = SIZES.sub("", stem)
        if (stem in alternates or family in alternates) and stem not in declared and stem not in named:
            continue
        if stem in declared:
            rank = declared[stem]
        elif family in named or stem in named:
            rank = named.get(stem, named.get(family, 5))
        elif family == "appicon" or stem == "appicon" or re.fullmatch(r"icon(?:-\d+)?", stem):
            rank = 6
        else:
            continue
        # Reserve iPad-specific files for the fallback even if their bitmap has more pixels.
        ipad = "~ipad" in rel.lower()
        candidates.append((rank, ipad, rel, member))
    candidates.sort(key=lambda row: row[:3])
    by_size = []
    for rank, ipad, rel, member in candidates[:100]:
        try:
            with archive.open(member) as stream:
                dimensions = png_dimensions(stream.read(128))
        except (OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error, lzma.LZMAError):
            continue
        if dimensions:
            by_size.append((rank, ipad, -min(dimensions), rel, member))
    ranked = sorted(by_size, key=lambda row: row[:-1])
    return [row[-1] for row in ranked if row[0] < 6], [row[-1] for row in ranked if row[0] == 6]


def write_loose_icon(archive, member, work, output):
    try:
        data = archive.read(member)
    except (OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error, lzma.LZMAError):
        return False
    dimensions = png_dimensions(data[:128])
    if not dimensions or not data.endswith(END):
        return False
    source = work / "input.png"
    source.write_bytes(data)
    # Image I/O in macOS reads both standard PNG and Xcode's CgBI variant.
    output.unlink(missing_ok=True)
    resize = ["-Z", "512"] if max(dimensions) > 512 else []
    result = subprocess.run(["/usr/bin/sips", "-s", "format", "png", *resize,
                             str(source), "--out", str(output)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    if result.returncode or not output.is_file() or not 0 < output.stat().st_size <= MAX_PNG:
        return False
    result_png = output.read_bytes()
    return result_png[12:16] == b"IHDR" and bool(png_dimensions(result_png[:128])) and result_png.endswith(END)


def write_icon(ipa, destination):
    """Write a normalized primary PNG. Leave destination untouched when no image is available."""
    destination = Path(destination)
    try:
        with zipfile.ZipFile(ipa) as archive, tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
            work = Path(tmp)
            members = archive.infolist()
            if len(members) > 100000:
                return False
            plists = [m for m in members if re.fullmatch(r"Payload/[^/\\]+\.app/Info\.plist", m.filename)]
            if len(plists) != 1 or not regular(plists[0], 2 * 1024 * 1024):
                return False
            info = plistlib.loads(archive.read(plists[0]))
            if not isinstance(info, dict):
                return False
            root = plists[0].filename[:-len("Info.plist")]
            files, names, alternates = declarations(info)
            output = work / "result.png"
            declared, guesses = loose_candidates(archive, members, root, files, names, alternates)
            if not names:
                declared.extend(guesses)
                guesses = []
            for member in declared[:8]:
                if write_loose_icon(archive, member, work, output):
                    os.replace(output, destination)
                    return True
            catalogs = [m for m in members if m.filename == root+"Assets.car" and regular(m, MAX_CATALOG)]
            if len(catalogs) == 1:
                catalog = work / "Assets.car"
                with archive.open(catalogs[0]) as source, catalog.open("wb") as dest:
                    shutil.copyfileobj(source, dest, length=256*1024)
                primary_names = sorted(names, key=names.get) or ["AppIcon"]
                if write_catalog_icon(catalog, primary_names, output):
                    os.replace(output, destination)
                    return True
            for member in guesses[:8]:
                if write_loose_icon(archive, member, work, output):
                    os.replace(output, destination)
                    return True
    except (OSError, ValueError, OverflowError, RuntimeError, EOFError, RecursionError,
            zipfile.BadZipFile, plistlib.InvalidFileException, ExpatError, zlib.error, lzma.LZMAError,
            IndexError, struct.error, subprocess.TimeoutExpired):
        pass
    return False


def cached_icon(data_dir, ipa, checksum):
    """Share artwork across previews and installed versions without mutating signing records."""
    if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        return None
    folder = Path(data_dir) / "Artwork" / "v1"
    image = folder / (checksum + ".png")
    miss = folder / (checksum + ".missing")
    try:
        if image.is_file():
            return str(image)
        if not Path(ipa).is_file():
            return None
        # Avoid scanning an iconless archive on each GUI poll. Retry transient decode failures later.
        if miss.is_file() and time.time() - miss.stat().st_mtime < 86400:
            return None
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if write_icon(ipa, image):
            miss.unlink(missing_ok=True)
            return str(image)
        miss.touch()
    except OSError:
        pass
    return None


def cache_device_icon(data_dir, png_bytes):
    """Normalize and cache a PNG icon fetched directly from SpringBoard on the paired iPhone."""
    if not isinstance(png_bytes, (bytes, bytearray)) or not 0 < len(png_bytes) <= MAX_PNG:
        return None
    dimensions = png_dimensions(bytes(png_bytes[:128]))
    if not dimensions or not bytes(png_bytes).endswith(END):
        return None
    folder = Path(data_dir) / "Artwork" / "v1"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            work = Path(tmp)
            source = work / "input.png"
            output = work / "result.png"
            source.write_bytes(png_bytes)
            resize = ["-Z", "512"] if max(dimensions) > 512 else []
            result = subprocess.run(["/usr/bin/sips", "-s", "format", "png", *resize,
                                     str(source), "--out", str(output)], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            if result.returncode or not output.is_file() or not 0 < output.stat().st_size <= MAX_PNG:
                return None
            normalized_bytes = output.read_bytes()
            if (normalized_bytes[12:16] != b"IHDR" or not png_dimensions(normalized_bytes[:128])
                    or not normalized_bytes.endswith(END)):
                return None
            digest = hashlib.sha256(normalized_bytes).hexdigest()
            destination = folder / f"device-{digest}.png"
            if not destination.is_file():
                os.replace(output, destination)
            return digest
    except (OSError, subprocess.TimeoutExpired):
        return None


def cached_device_icon(data_dir, digest):
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    image = Path(data_dir) / "Artwork" / "v1" / f"device-{digest}.png"
    try:
        return str(image) if image.is_file() else None
    except OSError:
        return None
