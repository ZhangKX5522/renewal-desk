"""Renew pinned copies of iPhone applications with the paired device's Xcode team."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile
import unicodedata
import zipfile

import signing_target

UTC = dt.timezone.utc
TOOLS = Path(__file__).resolve().parent
try:
    DEVICE, TEAM = signing_target.load(Path.home() / "Library/Application Support/SignWatch") or ("", "")
    TARGET_ERROR = "请先运行 Backend/signing_target.py 配置 iPhone 和开发者团队。"
except (OSError, KeyError, TypeError, ValueError) as exc:
    DEVICE, TEAM = "", ""
    TARGET_ERROR = f"本机签名目标配置无效。{exc}"
PILI = "local.pilinara.p" + TEAM.lower()
ATLAS = "studio.atlasjournal.pocket"
PILI_HASH = "1f237392d987d599e013705c26f1208c22ab2f9b9b9e76a9dceac76482ea91a1"
ATLAS_HASH = "730cd640441c1b7895492421f4b1476a9013cedcf3f238729e7724b83d19f127"


class RenewalError(Exception):
    """An actionable failure that may be shown to the user."""


class DeviceOffline(RenewalError):
    pass


def require_target():
    if not DEVICE or not TEAM:
        raise RenewalError(TARGET_ERROR)


def matches_target(record):
    return (bool(DEVICE and TEAM) and isinstance(record, dict) and record.get("team") == TEAM
            and str(record.get("device", "")).upper() == DEVICE)


def command(*args, timeout=90):
    try:
        result = subprocess.run([str(a) for a in args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RenewalError(f"{Path(args[0]).name} 超时，请稍后重试。") from exc
    if result.returncode:
        output = (result.stderr + result.stdout).decode(errors="replace").strip()
        # xcodebuild includes a full build transcript; keep the actual diagnostic.
        errors = [line for line in output.splitlines() if "error:" in line.lower()]
        raise RenewalError(("\n".join(errors) if errors else output)[-1800:] or f"{args[0]} 执行失败。")
    return result.stdout


def timestamp(value):
    return value.replace(tzinfo=UTC).isoformat()


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def valid_bundle(bundle):
    if not isinstance(bundle, str) or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", bundle):
        raise RenewalError("安装包的 Bundle ID 无效。")
    return bundle


def write_record(folder, record):
    with tempfile.NamedTemporaryFile("w", dir=folder, delete=False) as out:
        json.dump(record, out, ensure_ascii=False, indent=2)
        out.write("\n")
    os.replace(out.name, folder / "app.json")


def _read_record(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        # A concurrent status reader may see the old name just before untracking.
        return None


def _records(data_dir, filename):
    records = []
    for path in sorted((data_dir / "apps").glob("[!.]*/" + filename)):
        record = _read_record(path)
        if record is not None:
            records.append(record)
    return records


def list_apps(data_dir):
    return _records(data_dir, "app.json")


def inactive_apps(data_dir):
    return _records(data_dir, "inactive.json")


def stored_record(folder):
    return _read_record(folder / "app.json") or _read_record(folder / "inactive.json")


def untrack(data_dir, record):
    """Stop managing this exact record. Caller holds the service work lock."""
    if not matches_target(record):
        return False
    try:
        bundle = valid_bundle(record.get("id"))
    except RenewalError:
        return False
    folder = data_dir / "apps" / bundle
    active = folder / "app.json"
    if folder.is_symlink() or active.is_symlink() or (data_dir / "InstallTransactions" / (bundle + ".json")).exists():
        return False
    if _read_record(active) != record:
        return False
    # app.json is the only marker the scheduler enumerates. Keep the original IPA
    # alongside the inactive record, including all imported source IDs and aliases.
    os.replace(active, folder / "inactive.json")
    return True


def extract(ipa, work, allow_extensions=False):
    """Extract regular files ourselves; archives never get to create links or devices."""
    with zipfile.ZipFile(ipa) as archive:
        members = archive.infolist()
        if len(members) > 100000 or sum(i.file_size for i in members) > 4 * 1024**3:
            raise RenewalError("IPA 解压后太大。")
        seen = set()
        for member in members:
            name = member.filename.rstrip("/")
            parts = name.split("/")
            mode = member.external_attr >> 16
            key = unicodedata.normalize("NFD", name).casefold()
            if (any(p in ("", ".", "..") for p in parts) or "\\" in name or ":" in name
                    or stat.S_IFMT(mode) not in (0, stat.S_IFDIR, stat.S_IFREG) or key in seen):
                raise RenewalError("IPA 含有不支持的路径、链接或重复文件。")
            seen.add(key)
            if parts[0] != "Payload":
                continue
            dest = work.joinpath(*parts)
            if member.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out, length=1024*1024)
                dest.chmod(0o755 if mode & 0o111 else 0o644)
    apps = list((work / "Payload").glob("*.app"))
    if len(apps) != 1 or not apps[0].is_dir():
        raise RenewalError("请选择只含一个 iPhone 应用的 IPA。")
    app = apps[0]
    # The worker uses a private umask; iOS still needs traversable bundle directories.
    command("/bin/chmod", "-R", "a+rX", app)
    for path in app.rglob("*"):
        if not path.is_dir():
            continue
        kind = path.suffix.lower()
        if allow_extensions and kind == ".appex" and path.parent == app / "PlugIns":
            continue
        if kind in (".appex", ".app", ".xpc", ".plugin", ".systemextension", ".dext"):
            raise RenewalError("此 IPA 的内嵌应用或扩展结构暂不支持（包括 Watch 和 App Clip）。")
    for bundle in app.rglob("*.bundle"):
        info = bundle / "Info.plist"
        if info.is_file() and plistlib.loads(info.read_bytes()).get("CFBundleExecutable"):
            raise RenewalError("此 IPA 含有需要独立签名的可执行资源包。")
    return app


def read_profile(path, bundle):
    profile = plistlib.loads(command("/usr/bin/security", "cms", "-D", "-i", path))
    app_id = f"{TEAM}.{bundle}"
    if (profile.get("TeamIdentifier") != [TEAM] or
            profile.get("Entitlements", {}).get("application-identifier") != app_id or
            DEVICE.lower() not in [str(d).lower() for d in profile.get("ProvisionedDevices", [])]):
        raise RenewalError("描述文件未同时匹配当前团队、应用标识与 iPhone。")
    return profile


def read_entitlements(app):
    return plistlib.loads(command("/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", app))


def check_entitlements(values, bundle):
    ident = f"{TEAM}.{bundle}"
    if values.get("application-identifier") != ident or values.get("com.apple.developer.team-identifier") != TEAM:
        raise RenewalError("签名中的团队或应用标识不匹配。")
    basic = {"application-identifier", "com.apple.developer.team-identifier", "get-task-allow", "keychain-access-groups"}
    unsupported = set(values) - basic
    if unsupported or any(group != ident for group in values.get("keychain-access-groups", [])):
        raise RenewalError("此 IPA 带有专用签名权限，当前仅支持标准开发签名权限。")


def installed(bundle):
    require_target()
    try:
        data = command("/usr/bin/xcrun", "devicectl", "device", "info", "apps", "--device", DEVICE,
                       "--bundle-id", bundle, "--timeout", "25", "--json-output", "-", timeout=30)
    except RenewalError as exc:
        raise DeviceOffline("无法查询 iPhone，请检查同一 Wi-Fi 或 USB 连接并解锁设备。") from exc
    return next((app for app in json.loads(data)["result"]["apps"] if app["bundleIdentifier"] == bundle), None)


def check_version(current, record):
    if (str(current.get("bundleVersion")) != record["build"] or str(current.get("version")) != record["version"]
            or not current.get("builtByDeveloper")):
        raise RenewalError("手机上的版本或安装类型已改变，已保留设备上的应用。")


def has_archive(record):
    return isinstance(record, dict) and bool(record.get("sha256")) and record.get("signing_recipe") != "profile-v1"


def archive_path(folder, record):
    return folder / (record["sha256"] + ".ipa" if record.get("versionedArchive") else "Original.ipa")


def adopt_discovered(data_dir, item):
    """Add an auto-discovered same-team app on the iPhone to managed records."""
    import base64
    import app_artwork

    require_target()
    bundle = valid_bundle(item.get("id"))
    folder = data_dir / "apps" / bundle
    if folder.is_symlink() or (folder / "app.json").exists():
        return None
    if (data_dir / "InstallTransactions" / (bundle + ".json")).exists():
        return None

    previous = _read_record(folder / "inactive.json")
    version = str(item.get("version") or "1.0")
    build = str(item.get("build") or "1")
    name = str(item.get("name") or bundle)
    expires = str(item["expires"])
    issued = str(item.get("issued") or expires)
    profile_uuid = str(item.get("profile") or "")

    # If a previously untracked local IPA matches the exact version/build back on device, reactivate full IPA management.
    if (previous and matches_target(previous) and has_archive(previous)
            and previous.get("version") == version and previous.get("build") == build):
        archived = archive_path(folder, previous)
        if archived.is_file() and digest(archived) == previous["sha256"]:
            reactivated = dict(previous)
            reactivated.update(
                name=name,
                expires=expires,
                issued=issued,
                profile=profile_uuid or previous.get("profile", ""),
                expirySource="设备描述文件（自动发现）",
            )
            if item.get("installation_url"):
                reactivated["installation_url"] = item["installation_url"]
            write_record(folder, reactivated)
            (folder / "inactive.json").unlink(missing_ok=True)
            return reactivated

    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = dict(
        id=bundle,
        name=name,
        version=version,
        build=build,
        team=TEAM,
        device=DEVICE,
        signing_recipe="profile-v1",
        source_id=bundle,
        source_team=TEAM,
        expires=expires,
        issued=issued,
        profile=profile_uuid,
        expirySource="设备描述文件（自动发现）",
        extensions=int(item.get("extensions") or 0),
        profile_targets=item.get("profile_targets") or [{"id": bundle, "capabilities": {}}],
        cert_fingerprints=list(item.get("cert_fingerprints") or []),
    )
    if item.get("installation_url"):
        record["installation_url"] = item["installation_url"]
    if previous and previous.get("source_aliases"):
        record["source_aliases"] = list(previous["source_aliases"])
    icon_b64 = item.get("icon_png_b64")
    if isinstance(icon_b64, str) and icon_b64:
        try:
            icon_sha = app_artwork.cache_device_icon(data_dir, base64.b64decode(icon_b64))
            if icon_sha:
                record["device_icon_sha256"] = icon_sha
        except (ValueError, OSError):
            pass
    write_record(folder, record)
    (folder / "inactive.json").unlink(missing_ok=True)
    return record


def commit_import(entry, target, record):
    if not target.exists():
        write_record(entry, record)
        entry.rename(target)
        return
    previous = stored_record(target)
    if previous is None:
        raise RenewalError("应用目录中缺少可核实的记录。")
    active = (target / "app.json").exists()
    if active and previous.get("sha256") == record["sha256"]:
        raise RenewalError("这个 IPA 已在续签列表中。")
    if active and has_archive(previous) and (previous["version"], previous["build"]) == (record["version"], record["build"]):
        raise RenewalError("这个版本已在续签列表中。请在手机上更新后导入对应版本。")
    if "source_id" in previous:
        prior = [previous["source_id"], previous.get("source_team")]
        aliases = list(previous.get("source_aliases", []))
        if prior not in aliases:
            aliases.append(prior)
        record["source_aliases"] = aliases
    # Readers keep using the previous pin until the metadata is atomically replaced.
    record["versionedArchive"] = True
    saved = archive_path(target, record)
    old = archive_path(target, previous) if has_archive(previous) else None
    (entry / "Original.ipa").replace(saved)
    try:
        write_record(target, record)
    except OSError:
        if old != saved:
            saved.unlink(missing_ok=True)
        raise
    try:
        if old and old != saved:
            old.unlink(missing_ok=True)
        (target / "inactive.json").unlink(missing_ok=True)
    except OSError:
        pass  # The committed record always points at the verified new archive.


def add(data_dir, ipa, expected_id=None):
    require_target()
    directory = data_dir / "apps"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".import-") as tmp:
        work = Path(tmp)
        entry = work / "entry"
        entry.mkdir(mode=0o700)
        source = entry / "Original.ipa"
        shutil.copyfile(ipa, source)
        checksum = digest(source)
        expected_hash = {PILI: PILI_HASH, ATLAS: ATLAS_HASH}.get(expected_id)
        if expected_hash and checksum != expected_hash:
            raise RenewalError("预置 IPA 校验值已改变，请通过导入功能选择当前开发签名包。")
        app = extract(source, work)
        info = plistlib.loads((app / "Info.plist").read_bytes())
        bundle = valid_bundle(PILI if expected_id == PILI else info["CFBundleIdentifier"])
        if expected_id and bundle != expected_id:
            raise RenewalError("预置的 IPA 应用标识不匹配。")
        if "iPhoneOS" not in info.get("CFBundleSupportedPlatforms", []):
            raise RenewalError("请选择 iPhone 真机版 IPA。")
        record = dict(id=bundle, name=str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or bundle),
                      version=str(info["CFBundleShortVersionString"]), build=str(info["CFBundleVersion"]),
                      team=TEAM, device=DEVICE, sha256=checksum)
        if expected_id == PILI:
            legacy = json.loads((ipa.parent / "state.json").read_text())
            if (legacy.get("bundle"), str(legacy.get("device", "")).upper(), legacy.get("build")) != (PILI, DEVICE, record["build"]):
                raise RenewalError("PiliNara 原安装记录与设备或版本不符。")
            expires = dt.datetime.fromisoformat(legacy["expires"])
            record.update(expires=expires.isoformat(), profile=legacy["profile"],
                          issued=(expires-dt.timedelta(days=7)).isoformat(), expirySource="已验证的安装记录")
        else:
            profile_path = app / "embedded.mobileprovision"
            if not profile_path.is_file():
                raise RenewalError("请选择当前团队已签名、并已装入这台 iPhone 的 IPA。")
            profile = read_profile(profile_path, bundle)
            command("/usr/bin/codesign", "--verify", "--deep", "--strict", app)
            command("/usr/bin/codesign", "-d", f"--extract-certificates={work}/cert-", app)
            leaf = work / "cert-0"
            if not leaf.is_file() or leaf.read_bytes() not in profile["DeveloperCertificates"]:
                raise RenewalError("IPA 的签名证书与内嵌描述文件不匹配。")
            values = read_entitlements(app)
            check_entitlements(values, bundle)
            record.update(expires=timestamp(profile["ExpirationDate"]), issued=timestamp(profile["CreationDate"]),
                          profile=profile["UUID"], expirySource="安装包内签名", entitlements=values)
            target = directory / bundle
            if (_read_record(target / "app.json") or {}).get("sha256") == checksum:
                raise RenewalError("这个 IPA 已在续签列表中。")
            if not expected_id:
                current = installed(bundle)
                if not current:
                    raise RenewalError("这台 iPhone 尚未安装该应用。")
                check_version(current, record)
        commit_import(entry, directory / bundle, record)


def bootstrap(data_dir):
    if not TEAM or not DEVICE:
        return
    legacy = Path.home() / "Library/Application Support/PiliNara/Original.ipa"
    atlas = Path(os.environ.get("SIGNWATCH_ATLAS_IPA", Path.home() / "CodexProject/Atlas/Delivery/iPhone/Atlas-iPhone-1.0-Development.ipa"))
    for bundle, path in ((PILI, legacy), (ATLAS, atlas)):
        folder = data_dir / "apps" / bundle
        if not (folder / "app.json").exists() and not (folder / "inactive.json").exists() and path.is_file():
            add(data_dir, path, expected_id=bundle)


def import_ipa(data_dir, ipa):
    if not ipa.is_file() or ipa.suffix.lower() != ".ipa":
        raise RenewalError("请选择 .ipa 文件。")
    try:
        add(data_dir, ipa)
    except (zipfile.BadZipFile, plistlib.InvalidFileException, KeyError, FileExistsError, NotADirectoryError) as exc:
        raise RenewalError("IPA 文件不完整或应用包结构有误。") from exc


def new_profile(work, record, capabilities=None):
    # Build from a writable temporary copy, so Xcode cannot alter the signed Mac app.
    project = work / "Profile.xcodeproj"
    shutil.copytree(TOOLS / "Profile.xcodeproj", project)
    shutil.copyfile(TOOLS / "main.c", work / "main.c")
    products = work / "Products"
    options = []
    if capabilities:
        entitlements = work / "Requested.entitlements"
        entitlements.write_bytes(plistlib.dumps(capabilities))
        options.append(f"CODE_SIGN_ENTITLEMENTS={entitlements}")
    command("/usr/bin/xcodebuild", "-project", project, "-scheme", "Profile", "-configuration", "Release",
            "-destination", f"id={DEVICE}", "-derivedDataPath", work / "Derived", "-allowProvisioningUpdates",
            f"PRODUCT_BUNDLE_IDENTIFIER={record['id']}", f"DEVELOPMENT_TEAM={TEAM}",
            f"CONFIGURATION_BUILD_DIR={products}", "COMPILER_INDEX_STORE_ENABLE=NO", *options, "build", timeout=240)
    source = products / "Profile.app/embedded.mobileprovision"
    return source, read_profile(source, record["id"])


def prepare_app(work, ipa, record, source, profile):
    if digest(ipa) != record["sha256"]:
        raise RenewalError("已保存的 IPA 校验失败。")
    app = extract(ipa, work)
    infofile = app / "Info.plist"
    info = plistlib.loads(infofile.read_bytes())
    info["CFBundleIdentifier"] = record["id"]
    infofile.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
    values = record.get("entitlements")
    if values is None:
        values = read_entitlements(source.parent)
    check_entitlements(values, record["id"])
    if values.get("get-task-allow") and not profile["Entitlements"].get("get-task-allow"):
        raise RenewalError("新描述文件缺少原应用的调试权限。")
    profile_groups = profile["Entitlements"].get("keychain-access-groups", [])
    for group in values.get("keychain-access-groups", []):
        if group not in profile_groups and TEAM + ".*" not in profile_groups:
            raise RenewalError("新描述文件未授权原应用的钥匙串访问组。")
    shutil.copyfile(source, app / "embedded.mobileprovision")
    identities = command("/usr/bin/security", "find-identity", "-v", "-p", "codesigning").decode()
    valid_certs = set(re.findall(r"\b[0-9A-F]{40}\b", identities))
    cert = next((hashlib.sha1(c).hexdigest().upper() for c in profile["DeveloperCertificates"]
                 if hashlib.sha1(c).hexdigest().upper() in valid_certs), None)
    if not cert:
        raise RenewalError("钥匙串中没有与新描述文件匹配的有效开发者证书。")
    sign = ["/usr/bin/codesign", "--force", "--sign", cert, "--timestamp=none", "--generate-entitlement-der"]
    nested = [p for p in app.rglob("*") if p.suffix in (".framework", ".dylib")]
    for child in sorted(nested, key=lambda p: -len(p.parts)):
        command(*sign, child)
    entitlements = work / "App.entitlements"
    entitlements.write_bytes(plistlib.dumps(values))
    command(*sign, "--entitlements", entitlements, app)
    command("/usr/bin/codesign", "--verify", "--deep", "--strict", app)
    return app


def _renew_profile_only(folder, record, current, previous, now):
    import device_inventory

    if not current.get("builtByDeveloper"):
        raise RenewalError("手机上的应用安装类型已改变，已保留设备上的应用。")
    targets = record.get("profile_targets") or [{"id": record["id"], "capabilities": {}}]
    expected_certs = {c.upper() for c in (record.get("cert_fingerprints") or []) if isinstance(c, str)}
    with tempfile.TemporaryDirectory(prefix="signwatch-profile-") as tmp:
        work = Path(tmp)
        profile_files = []
        profiles = []
        for idx, target in enumerate(targets):
            sub_dir = work / f"target-{idx}"
            sub_dir.mkdir()
            bundle = valid_bundle(target["id"])
            caps = target.get("capabilities") if isinstance(target.get("capabilities"), dict) else None
            source, profile = new_profile(sub_dir, {"id": bundle}, caps or None)
            new_certs = {hashlib.sha1(c).hexdigest().upper() for c in profile.get("DeveloperCertificates") or []}
            if expected_certs and not (expected_certs & new_certs):
                raise RenewalError("当前 Mac 签名证书已更换，无法仅刷新描述文件；请重新构建安装或导入新的已签名 IPA。")
            expiry = profile["ExpirationDate"].replace(tzinfo=UTC)
            if expiry <= now:
                raise RenewalError("Xcode 返回的描述文件已经到期，请检查 Xcode 账户。")
            profile_files.append(source)
            profiles.append(profile)
        earliest = min(profiles, key=lambda p: p["ExpirationDate"])
        earliest_expiry = earliest["ExpirationDate"].replace(tzinfo=UTC)
        if earliest_expiry <= previous:
            return {"status": "current", "message": "已验证手机上的版本。Xcode 尚未提供更晚的有效期。"}
        installed_uuids = device_inventory.install_profiles(profile_files)
        expected_uuids = {str(p["UUID"]) for p in profiles if p.get("UUID")}
        if not expected_uuids <= installed_uuids:
            raise RenewalError("描述文件已发送但未能在 iPhone 上核实，请保持解锁连接后重试。")
        main_profile = profiles[0]
        record.update(
            expires=earliest_expiry.isoformat(),
            issued=timestamp(main_profile["CreationDate"]),
            profile=str(main_profile["UUID"]),
            expirySource="设备描述文件（已续期）",
            version=str(current.get("version") or record["version"]),
            build=str(current.get("bundleVersion") or record["build"]),
        )
        if current.get("url"):
            record["installation_url"] = current["url"]
        write_record(folder, record)
    return {"status": "renewed", "message": "已更新 iPhone 上的描述文件并验证有效期。"}


def renew(data_dir, app_id, manual):
    try:
        require_target()
        folder = data_dir / "apps" / valid_bundle(app_id)
        record = json.loads((folder / "app.json").read_text())
        if not matches_target(record):
            raise RenewalError("这条记录的设备或团队与本机配置不一致。")
        previous = dt.datetime.fromisoformat(record["expires"])
        now = dt.datetime.now(UTC)
        if not manual and previous > now + dt.timedelta(days=3):
            return {"status": "current", "message": "签名有效，尚未进入到期前 3 天的续签期。"}
        current = installed(app_id)
        if not current:
            return {"status": "absent", "message": "iPhone 上未找到该应用，已跳过。"}
        if record.get("signing_recipe") == "profile-v1":
            return _renew_profile_only(folder, record, current, previous, now)
        check_version(current, record)
        with tempfile.TemporaryDirectory(prefix="signwatch-") as tmp:
            work = Path(tmp)
            app = None
            if record.get("signing_recipe") == "import-v1":
                import package_signing
                app, profile = package_signing.prepare(archive_path(folder, record), record, work)
            else:
                source, profile = new_profile(work, record)
            expiry = profile["ExpirationDate"].replace(tzinfo=UTC)
            if expiry <= now:
                raise RenewalError("Xcode 返回的描述文件已经到期，请检查 Xcode 账户。")
            if expiry <= previous:
                return {"status": "current", "message": "已验证手机上的版本。Xcode 尚未提供更晚的有效期。"}
            if app is None:
                app = prepare_app(work, archive_path(folder, record), record, source, profile)
            current = installed(app_id)
            if not current:
                return {"status": "absent", "message": "应用已从 iPhone 移除，已跳过安装。"}
            check_version(current, record)
            command("/usr/bin/xcrun", "devicectl", "device", "install", "app", "--device", DEVICE,
                    app, "--timeout", "180", "--json-output", "-", timeout=190)
            verified = installed(app_id)
            if not verified:
                raise RenewalError("安装后未能核实应用，请重新连接设备。")
            check_version(verified, record)
            record.update(expires=expiry.isoformat(), issued=timestamp(profile["CreationDate"]),
                          profile=profile["UUID"], expirySource="已验证的安装记录")
            if verified.get("url") and record.get("signing_recipe") == "import-v1":
                record["installation_url"] = verified["url"]
            write_record(folder, record)
        return {"status": "renewed", "message": "已续签并验证 iPhone 上的应用。"}
    except DeviceOffline as exc:
        return {"status": "offline", "message": str(exc)}
    except (RenewalError, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        return {"status": "error", "message": "续签未完成。", "detail": str(exc)}
