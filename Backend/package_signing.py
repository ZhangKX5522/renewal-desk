"""Inspect iPhone bundles as data and re-sign them with per-target Xcode profiles."""
import datetime as dt
from dataclasses import dataclass
import hashlib
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile
import zipfile

import renewal as engine

Error = engine.RenewalError
APP_ID = "application-identifier"
TEAM_ID = "com.apple.developer.team-identifier"
GROUPS = "keychain-access-groups"
DEBUG = "get-task-allow"
IDENTITY = {APP_ID, TEAM_ID, GROUPS, DEBUG}
# These values identify resources shared outside the app. A profile grant alone cannot
# establish that an unrelated IPA owns an existing container, merchant ID or pass type.
EXTERNAL_RESOURCES = {
    "com.apple.security.application-groups", "com.apple.developer.icloud-container-identifiers",
    "com.apple.developer.icloud-container-development-container-identifiers",
    "com.apple.developer.ubiquity-container-identifiers", "com.apple.developer.ubiquity-kvstore-identifier",
    "com.apple.developer.in-app-payments", "com.apple.developer.pass-type-identifiers",
    "com.apple.developer.associated-application-identifier", "com.apple.developer.parent-application-identifiers",
    "com.apple.developer.associated-appclip-app-identifiers",
}
MACH_MAGICS = {bytes.fromhex(x) for x in (
    "feedface", "cefaedfe", "feedfacf", "cffaedfe", "cafebabe", "bebafeca", "cafebabf", "bfbafeca")}


@dataclass
class Target:
    folder: Path
    info: dict
    values: dict
    team: str
    signature: str

    @property
    def bundle(self):
        return self.info["CFBundleIdentifier"]


def load_info(folder):
    info = plistlib.loads((folder / "Info.plist").read_bytes())
    if not isinstance(info, dict):
        raise Error(f"{folder.name} 的 Info.plist 无效。")
    return info


def executable(folder, info):
    name = info.get("CFBundleExecutable")
    if not isinstance(name, str) or not name or name in (".", "..") or any(c in name for c in "/\\:\0"):
        raise Error(f"{folder.name} 的可执行文件名无效。")
    path = folder / name
    if not path.is_file():
        raise Error(f"{folder.name} 缺少可执行文件。")
    return path


def inspect_binary(path, expected):
    # Inspect every architecture. In particular, arm64 alone does not distinguish an iOS simulator.
    dump = engine.command("/usr/bin/otool", "-arch", "all", "-hlv", path).decode(errors="replace")
    slices = re.split(r"(?m)^Mach header\s*$", dump)[1:]
    has_arm64 = False
    for part in slices:
        header = re.search(r"(?m)^\s*MH_(?:CIGAM|MAGIC)(?:_64)?\s+(\S+)\s+\S+\s+\S+\s+(\S+)", part)
        if not header or header[1] not in ("ARM", "ARM64", "ARM64E") or header[2] != expected:
            raise Error(f"{path.name} 的二进制类型或架构与 iPhone 不符。")
        has_arm64 |= header[1] in ("ARM64", "ARM64E")
        if any(int(x, 0) for x in re.findall(r"(?m)^\s*cryptid\s+(\w+)", part)):
            raise Error(f"{path.name} 使用 FairPlay 加密，请选择开发者导出的未加密 IPA。")
        platforms = re.findall(r"(?m)^\s*platform\s+(\S+)", part)
        if platforms:
            ios = all(x.upper() in ("2", "IOS") for x in platforms)
        else:
            ios = re.findall(r"(?m)^\s*cmd LC_VERSION_MIN_(\w+)", part) == ["IPHONEOS"]
        if not ios:
            raise Error(f"{path.name} 并非 iPhone 真机二进制，请检查是否为模拟器版本。")
    if not has_arm64:
        raise Error(f"{path.name} 缺少当前 iPhone 所需的 arm64 架构。")


def verified_local_owner(path, values, bundle):
    if (values.get(APP_ID) != f"{engine.TEAM}.{bundle}" or values.get(TEAM_ID) != engine.TEAM):
        return False
    try:
        engine.command("/usr/bin/codesign", "--verify", "--deep", "--strict", path)
        with tempfile.TemporaryDirectory(prefix="signwatch-cert-") as tmp:
            engine.command("/usr/bin/codesign", "-d", f"--extract-certificates={tmp}/leaf-", path)
            leaf = Path(tmp) / "leaf-0"
            if not leaf.is_file():
                return False
            fingerprint = hashlib.sha1(leaf.read_bytes()).hexdigest().upper()
        identities = engine.command("/usr/bin/security", "find-identity", "-v", "-p", "codesigning").decode()
        return fingerprint in re.findall(r"\b[0-9A-F]{40}\b", identities)
    except Error:
        # Expired or modified foreign copies can still be re-signed under an isolated identity.
        return False


def source_signature(path, bundle=None):
    args = ["/usr/bin/codesign", "-d", "--verbose=2", "--entitlements", "-", "--xml", str(path)]
    result = subprocess.run(args, capture_output=True, timeout=60, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    description = result.stderr.decode(errors="replace")
    if result.returncode:
        if "code object is not signed at all" in description:
            return {}, None, "未签名"
        raise Error(f"无法读取 {path.name} 的原签名。")
    if re.search(r"(?i)warning:.*(?:entitlements.*invalid|invalid.*entitlements)", description):
        raise Error(f"{path.name} 原签名的权限无效。")
    values = plistlib.loads(result.stdout) if result.stdout.strip() else {}
    if not isinstance(values, dict):
        raise Error(f"{path.name} 的原签名权限格式无效。")
    match = re.search(r"(?m)^TeamIdentifier=([A-Z0-9]+)$", description)
    team = match.group(1) if match else None
    if "Signature=adhoc" in description:
        return values, None, "临时签名"
    if team == engine.TEAM:
        if bundle and verified_local_owner(path, values, bundle):
            return values, team, "当前团队签名"
        return values, None, "已有签名（归属未验证）"
    return values, team, "其他团队签名" if team else "已有签名"


def inspect_payload(ipa, work):
    try:
        root = engine.extract(ipa, work, allow_extensions=True)
        folders = [root] + sorted((root / "PlugIns").glob("*.appex"))
        targets = []
        known = set()
        for folder in folders:
            info = load_info(folder)
            engine.valid_bundle(info.get("CFBundleIdentifier"))
            if ("CFBundleSupportedPlatforms" in info and "iPhoneOS" not in info["CFBundleSupportedPlatforms"]
                    or str(info.get("DTPlatformName", "iphoneos")).lower() != "iphoneos"
                    or "UIDeviceFamily" in info and 1 not in info["UIDeviceFamily"]):
                raise Error(f"{folder.name} 并非 iPhone 真机应用。")
            if folder != root and not isinstance(info.get("NSExtension"), dict):
                raise Error(f"{folder.name} 缺少扩展信息。")
            exe = executable(folder, info)
            known.add(exe)
            inspect_binary(exe, "EXECUTE")
            targets.append(Target(folder, info, *source_signature(folder, info["CFBundleIdentifier"])))
        base = targets[0].bundle
        ids = [t.bundle for t in targets]
        if len(set(i.casefold() for i in ids)) != len(ids) or any(not i.startswith(base + ".") for i in ids[1:]):
            raise Error("扩展的 Bundle ID 必须唯一，且以主应用的 Bundle ID 为前缀。")
        libraries = []
        for path in root.rglob("*"):
            if path.is_dir() and path.suffix == ".framework":
                # Framework Info.plist also supplies an executable name to codesign.
                binary = executable(path, load_info(path))
            elif path.is_file() and path.suffix == ".dylib":
                binary = path
            else:
                continue
            inspect_binary(binary, "DYLIB")
            if source_signature(path)[0]:
                raise Error(f"内嵌库 {path.name} 声明了独立签名权限，无法作为普通动态库签名。")
            known.add(binary)
            libraries.append(path)
        for path in root.rglob("*"):
            if path.is_file() and path not in known:
                with path.open("rb") as stream:
                    if stream.read(4) in MACH_MAGICS:
                        raise Error(f"安装包包含未识别的内嵌二进制文件 {path.relative_to(root)}。")
        return targets, libraries
    except (KeyError, TypeError, ValueError, plistlib.InvalidFileException, zipfile.BadZipFile,
            RuntimeError, OSError, NotImplementedError, subprocess.TimeoutExpired) as exc:
        raise Error(f"IPA 文件结构、应用信息或签名无法读取。{exc}") from exc


def metadata(targets):
    first = targets[0]
    version = first.info.get("CFBundleShortVersionString")
    build = first.info.get("CFBundleVersion")
    if not isinstance(version, str) or not version or not isinstance(build, str) or not build:
        raise Error("主应用缺少有效的版本号或构建号。")
    name = first.info.get("CFBundleDisplayName") or first.info.get("CFBundleName") or first.bundle
    return dict(source_id=first.bundle, name=str(name), version=version, build=build,
                signature=first.signature, source_team=first.team, extensions=len(targets)-1)


def inspect_archive(ipa, work):
    targets, _ = inspect_payload(Path(ipa), Path(work))
    return metadata(targets)


def authorized(value, grant):
    """Match the profile's scalar, array, or dictionary grants, including suffix wildcards."""
    if isinstance(value, list):
        grants = grant if isinstance(grant, list) else [grant]
        return all(any(authorized(v, g) for g in grants) for v in value)
    if isinstance(value, dict):
        return isinstance(grant, dict) and all(k in grant and authorized(v, grant[k]) for k, v in value.items())
    if isinstance(grant, list):
        return any(authorized(value, g) for g in grant)
    if isinstance(value, str) and isinstance(grant, str):
        return value == grant or grant.endswith("*") and value.startswith(grant[:-1])
    return type(value) is type(grant) and value == grant


def allowed_capabilities(target, source_root, destination):
    capabilities = {k: v for k, v in target.values.items() if k not in IDENTITY}
    if target.team != engine.TEAM or source_root != destination:
        shared = sorted(k for k in EXTERNAL_RESOURCES if capabilities.get(k))
        if shared:
            raise Error(f"{target.bundle} 声明了跨应用共享资源，无法确认原团队对本机资源的授权：" + "、".join(shared))
    return capabilities


def target_entitlements(target, source_root, destination, profile):
    bundle = destination + target.bundle[len(source_root):]
    grants = profile["Entitlements"]
    values = allowed_capabilities(target, source_root, destination)
    for key, value in values.items():
        if key not in grants or not authorized(value, grants[key]):
            raise Error(f"{bundle} 的新描述文件未授权原签名权限 {key}。")
    values[APP_ID] = grants[APP_ID]
    values[TEAM_ID] = engine.TEAM
    values[DEBUG] = target.values.get(DEBUG, grants.get(DEBUG, False))
    if values[DEBUG] and not grants.get(DEBUG):
        raise Error(f"{bundle} 的描述文件未授权调试权限。")
    original = target.values.get(APP_ID, "")
    prefix = original.split(".", 1)[0] if "." in original else target.team
    if GROUPS in target.values:
        groups = target.values[GROUPS]
        if not isinstance(groups, list):
            raise Error(f"{bundle} 钥匙串访问组格式无效。")
        mapped = []
        for group in groups:
            if not isinstance(group, str) or "*" in group:
                raise Error(f"{bundle} 钥匙串访问组无效。")
            suffix = group[len(prefix)+1:] if prefix and group.startswith(prefix + ".") else None
            dest_prefix = grants[APP_ID].split(".", 1)[0]
            if suffix and (suffix == source_root or suffix.startswith(source_root + ".")):
                group = f"{dest_prefix}.{destination}" + suffix[len(source_root):]
            elif target.team != engine.TEAM or destination != source_root or prefix != dest_prefix:
                # Keep private sharing between this app and its extensions across a team/ID change.
                token = hashlib.sha256(group.encode()).hexdigest()[:24]
                group = f"{dest_prefix}.{destination}.shared.{token}"
            elif suffix is None and group not in grants.get(GROUPS, []):
                raise Error(f"{bundle} 声明的外部钥匙串访问组没有明确授权。")
            if not authorized(group, grants.get(GROUPS, [])):
                raise Error(f"{bundle} 的新描述文件未授权钥匙串访问组 {group}。")
            mapped.append(group)
        values[GROUPS] = mapped
    return values


def prepare(ipa, record, work):
    ipa, work = Path(ipa), Path(work)
    destination = engine.valid_bundle(record["id"])
    if engine.digest(ipa) != record["sha256"]:
        raise Error("已保存的 IPA 校验失败。")
    targets, libraries = inspect_payload(ipa, work)
    facts = metadata(targets)
    for key in ("source_id", "version", "build"):
        if key in record and facts[key] != record[key]:
            raise Error("安装包与已确认的应用标识或版本不一致。")
    source_root = targets[0].bundle
    local = engine.command("/usr/bin/security", "find-identity", "-v", "-p", "codesigning").decode()
    certificates = set(re.findall(r"\b[0-9A-F]{40}\b", local))
    profiles = []
    plans = []
    for index, target in enumerate(targets):
        directory = work / f"profile-{index}"
        directory.mkdir()
        bundle = engine.valid_bundle(destination + target.bundle[len(source_root):])
        caps = allowed_capabilities(target, source_root, destination)
        try:
            source, profile = engine.new_profile(directory, {"id": bundle}, caps)
        except Error as exc:
            detail = "，签名权限 " + "、".join(sorted(caps)) if caps else ""
            raise Error(f"无法为 {bundle} 获取描述文件{detail}。{exc}") from exc
        if profile["ExpirationDate"] <= dt.datetime.now(dt.timezone.utc).replace(tzinfo=None):
            raise Error(f"{bundle} 的描述文件已经到期。")
        values = target_entitlements(target, source_root, destination, profile)
        profiles.append(profile)
        certificates &= {hashlib.sha1(c).hexdigest().upper() for c in profile["DeveloperCertificates"]}
        plans.append((target, bundle, source, values, directory))
    if not certificates:
        raise Error("钥匙串中没有同时匹配主应用及扩展描述文件的有效开发者证书。")
    sign = ["/usr/bin/codesign", "--force", "--sign", sorted(certificates)[0], "--timestamp=none",
            "--generate-entitlement-der"]
    for library in sorted(libraries, key=lambda p: -len(p.parts)):
        binary = executable(library, load_info(library)) if library.is_dir() else library
        binary.chmod(0o755)
        engine.command(*sign, library)
    for target, bundle, profile_source, values, directory in reversed(plans):
        executable(target.folder, target.info).chmod(0o755)
        target.info["CFBundleIdentifier"] = bundle
        (target.folder / "Info.plist").write_bytes(plistlib.dumps(target.info, fmt=plistlib.FMT_BINARY))
        shutil.copyfile(profile_source, target.folder / "embedded.mobileprovision")
        entitlements = directory / "App.entitlements"
        entitlements.write_bytes(plistlib.dumps(values))
        engine.command(*sign, "--entitlements", entitlements, target.folder)
        engine.command("/usr/bin/codesign", "--verify", "--deep", "--strict", target.folder)
    # The service runs with umask 077. Make new profiles and resource seals readable on-device.
    engine.command("/bin/chmod", "-R", "a+rX", targets[0].folder)
    # The first target to expire determines how long the whole app can be used.
    first_expiring = min(profiles, key=lambda p: p["ExpirationDate"])
    return targets[0].folder, first_expiring
