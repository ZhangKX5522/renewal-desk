"""Preview and install a verified, locally signed app under the service's work lock."""
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import unquote, urlsplit

import package_signing
import app_artwork
import renewal as r


def _fingerprint(values):
    encoded = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _version_key(value):
    # Match Apple's dotted versions and development-stage suffixes. Unknown formats
    # can be reinstalled exactly, but cannot safely be ordered for an upgrade.
    match = re.fullmatch(r"(\d+(?:\.\d+)*)(?:(d|a|b|fc)(\d+))?", str(value))
    if not match:
        return None
    components = [int(x) for x in match[1].split(".")]
    while components and components[-1] == 0:
        components.pop()
    stage = ["d", "a", "b", "fc", None].index(match[2])
    return components, stage, int(match[3] or 0)


def _compare(incoming, existing):
    for key in ("version", "build"):
        if incoming[key] == existing[key]:
            continue
        a, b = _version_key(incoming[key]), _version_key(existing[key])
        if a is None or b is None:
            raise r.RenewalError("版本格式无法比较，请使用可确认版本号的 IPA。")
        if a != b:
            return 1 if a > b else -1
    return 0


def _identities(record):
    if "source_id" in record:
        return record["source_id"], record.get("source_team")
    if record["id"] == r.PILI:
        return "com.example.pilinara", None
    return record["id"], record["team"]


def _target(data_dir, info, sha):
    r.require_target()
    source = r.valid_bundle(info["source_id"])
    team = info.get("source_team")
    # An inactive source participates only in an explicit IPA preview/install.
    # Its previous destination ID is needed for migrations and locally signed exports.
    known = {a["id"]: a for a in r.inactive_apps(data_dir)}
    known.update({a["id"]: a for a in r.list_apps(data_dir)})
    managed = [a for a in known.values() if r.matches_target(a)]
    matches = []
    for app in managed:
        if (_identities(app) == (source, team) or [source, team] in app.get("source_aliases", [])
                or (app["id"] == source and team == r.TEAM)):
            matches.append(app)
        elif app.get("sha256") and app["sha256"] == sha:
            pin = r.archive_path(data_dir / "apps" / app["id"], app)
            if pin.is_file() and r.digest(pin) == sha:
                matches.append(app)
    if len(matches) > 1:
        raise r.RenewalError("有多个受管应用与这个 IPA 对应，请先检查应用记录。")
    if matches:
        return matches[0]["id"], matches[0]
    if team == r.TEAM:
        return source, None
    suffix = _fingerprint([r.TEAM, source, team])[:22]
    return f"local.signwatch.{r.TEAM.lower()}.app{suffix}", None


def _json_command(*args, timeout=30):
    return json.loads(r.command(*args, timeout=timeout))


def _device_state(target):
    device = ["/usr/bin/xcrun", "devicectl", "device", "info"]
    options = ["--device", r.DEVICE, "--timeout", "12", "--json-output", "-"]
    try:
        details = _json_command(*device, "details", *options)["result"]
        if str(details.get("hardwareProperties", {}).get("udid", "")).upper() != r.DEVICE:
            raise r.RenewalError("Xcode 返回的 iPhone 与配置的设备不一致。")
        listing = _json_command(*device, "apps", "--include-all-apps", "--bundle-id", target, *options)["result"]
        if listing.get("deviceIdentifier") != details.get("identifier") or "apps" not in listing:
            raise r.RenewalError("Xcode 无法确认应用列表来自指定 iPhone。")
    except (r.RenewalError, KeyError, ValueError) as exc:
        raise r.DeviceOffline("无法查询已配对的 iPhone，请检查 Wi-Fi 或 USB 连接并解锁设备。") from exc
    app = next((a for a in listing["apps"] if a["bundleIdentifier"].lower() == target.lower()), None)
    name = details["deviceProperties"]["name"]
    if not app:
        return name, None
    return name, dict(id=app["bundleIdentifier"], version=str(app.get("version", "")),
                      build=str(app.get("bundleVersion", "")), url=app.get("url", ""),
                      developer=bool(app.get("builtByDeveloper")))


def _path(url):
    return unquote(urlsplit(url).path).rstrip("/") if isinstance(url, str) else ""


def _owned(target, current, previously_verified=None):
    if not current["developer"] or current["id"] != target:
        return False
    if _path(previously_verified) and _path(current["url"]) == _path(previously_verified):
        return True
    # CoreDevice doesn't expose the signing team in info apps. Query only this
    # bundle in installation-proxy, and match the specific installed container.
    tool = next((p for p in ("/opt/homebrew/bin/pymobiledevice3", "/usr/local/bin/pymobiledevice3")
                 if Path(p).is_file()), None)
    if not tool:
        return False
    try:
        app = _json_command(tool, "apps", "query", "--udid", r.DEVICE, target, timeout=15)[target]
        ent = app.get("Entitlements", {})
        return (ent.get("application-identifier") == f"{r.TEAM}.{target}" and
                ent.get("com.apple.developer.team-identifier") == r.TEAM and
                _path(app.get("Path")) == _path(current["url"]) and
                str(app.get("CFBundleVersion")) == current["build"])
    except (r.RenewalError, ValueError, KeyError):
        return False


def _marker(data_dir, target):
    return data_dir / "InstallTransactions" / (r.valid_bundle(target) + ".json")


def pending(data_dir, target):
    return _marker(data_dir, target).is_file()


def _save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        try:
            json.dump(value, tmp, ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _read(path):
    return json.loads(path.read_text()) if path.is_file() else None


def _plan(data_dir, info, sha):
    target, record = _target(data_dir, info, sha)
    summary = {k: info[k] for k in ("source_id", "name", "build", "version", "signature", "extensions")}
    summary.update(target_id=target, team=r.TEAM, device=r.DEVICE, sha256=sha, token="",
                   device_name="已配对的 iPhone", action="blocked", can_install=False, reason="")
    current = None
    try:
        transaction = _read(_marker(data_dir, target))
        if transaction and transaction["record"]["sha256"] != sha:
            raise r.RenewalError("上次安装尚待确认。请先重新选择上次使用的 IPA。")
        folder = data_dir / "apps" / target
        if not record and r.stored_record(folder):
            raise r.RenewalError("目标标识已属于另一个受管应用。")
        name, current = _device_state(target)
        summary["device_name"] = name
        adoption = current and not record and not transaction
        if current:
            if adoption and not (info.get("source_team") == r.TEAM and info["source_id"] == target):
                raise r.RenewalError("iPhone 上已有使用该标识的非受管应用，无法覆盖。")
            if not _owned(target, current, (record or {}).get("installation_url")):
                raise r.RenewalError("无法确认设备上这个应用的团队签名，已保留现有安装。")
            order = _compare(info, current)
            if order < 0:
                raise r.RenewalError("手机上的应用版本较新，无法降级安装。")
            action = "reinstall" if order == 0 else "update"
        else:
            action = "install"
            if record and _compare(info, record) < 0:
                raise r.RenewalError("这个 IPA 早于受管的版本，无法降级安装。")
        summary["action"] = action
        summary["can_install"] = True
        summary["reason"] = ("将尝试完成上次安装并验证手机上的应用。" if transaction else
                             "已核实手机上的团队签名。确认后将覆盖当前安装，并纳入自动续签。" if adoption else
                             "将在原应用上升级为完整 IPA 管理并接手续签。" if record and record.get("signing_recipe") == "profile-v1" else
                             "将使用独立的应用标识安装，并加入自动续签。" if action == "install" and target != info["source_id"] else
                             {"install": "安装后加入自动续签。", "update": "将在原应用上更新并接手续签。",
                              "reinstall": "将覆盖安装同一版本并更新续签记录。"}[action])
        summary["token"] = _fingerprint([r.DEVICE, r.TEAM, target, sha, action, current, record,
                                          (folder / "app.json").is_file(),
                                          transaction and transaction.get("phase")])
    except (r.RenewalError, ValueError, KeyError) as exc:
        summary["reason"] = str(exc)
    return summary, current, record


@contextlib.contextmanager
def _inspected(ipa):
    ipa = Path(ipa)
    if ipa.suffix.lower() != ".ipa" or not ipa.is_file():
        raise r.RenewalError("请选择可读取的 .ipa 文件。")
    with tempfile.TemporaryDirectory(prefix="signwatch-install-") as tmp:
        work = Path(tmp)
        source = work / "Source.ipa"
        shutil.copyfile(ipa, source)
        inspect_dir = work / "Inspection"
        inspect_dir.mkdir()
        info = package_signing.inspect_archive(source, inspect_dir)
        yield work, source, info, r.digest(source)


def preview(data_dir, ipa):
    try:
        with _inspected(ipa) as (_, source, info, sha):
            result = _plan(data_dir, info, sha)[0]
            result["icon_path"] = app_artwork.cached_icon(data_dir, source, sha)
            return result
    except OSError as exc:
        raise r.RenewalError(f"无法读取 IPA 或受管记录。{exc}") from exc


def _confirm_device(record, current, before, receipt):
    if not current or current["id"] != record["id"] or not current["developer"]:
        return False
    if (current["version"], current["build"]) != (record["version"], record["build"]):
        return False
    # A same-build reinstall cannot be proved by the version alone. Use the
    # install receipt from CoreDevice or a new, team-verified bundle container.
    actual = _path(current["url"])
    if not actual:
        return False
    if receipt and actual == _path(receipt):
        return True
    return actual != _path((before or {}).get("url")) and _owned(record["id"], current)


def _install_app(app, target):
    report = _json_command("/usr/bin/xcrun", "devicectl", "device", "install", "app", "--device", r.DEVICE,
                           app, "--timeout", "180", "--json-output", "-", timeout=190)
    if report.get("info", {}).get("outcome") != "success":
        raise r.RenewalError("Xcode 未确认安装成功。")
    receipts = report.get("result", {}).get("installedApplications", [])
    return next((e.get("installationURL", "") for e in receipts if e.get("bundleID") == target), "")


def _explain(error):
    detail = str(error)
    low = detail.lower()
    if ("maximum number of apps for free development profiles" in low or
        "maximum number of apps using a free developer profile" in low):
        return "iPhone 已达到免费开发签名应用数量上限。请先在手机上决定保留哪些应用，再重试。"
    if "app id" in low and ("7 days" in low or "7-day" in low or "weekly" in low or "per week" in low):
        return "Apple 提示当前团队已达到本周 App ID 配额。请在配额恢复后重试。"
    if any(text in low for text in ("device is locked", "device was locked", "unlock the device",
                                     "unlock your device", "passwordprotected", "devicelocked")):
        return "请解锁 iPhone，保持 Wi-Fi 或 USB 连接后重试。"
    return detail


def _definite_rejection(error):
    detail = str(error).casefold()
    if any(s in detail for s in ("超时", "timed out", "timeout", "connection reset", "disconnected")):
        return False
    return any(s in detail for s in (
        "device is locked", "device was locked", "passwordprotected", "devicelocked",
        "applicationverificationfailed", "bundleverificationfailed",
        "maximum number of apps for free development profiles",
        "maximum number of apps using a free developer profile",
    ))


def release_removed_install(data_dir, app_id):
    """Caller owns the work lock and just confirmed absence in a full device inventory."""
    try:
        marker = _marker(data_dir, app_id)
        tx = _read(marker)
        if not isinstance(tx, dict) or tx.get("phase") != "acknowledged":
            return False
        candidate = tx["record"]
        active = _read(data_dir / "apps" / app_id / "app.json")
        for item in (active, candidate):
            if not r.matches_target(item) or item.get("id") != app_id:
                return False
        if _fingerprint(active) != tx["previous"]:
            return False
        # _install_app only captures installationURL from a successful receipt for
        # this specific bundle. Without it, same-version installs remain ambiguous.
        raw = tx.get("receipt")
        if not isinstance(raw, str) or not raw.startswith("file:///") or not raw.isprintable():
            return False
        url = urlsplit(raw)
        path = unquote(url.path).rstrip("/")
        if (url.netloc or url.query or url.fragment or not path.endswith(".app") or not path.isprintable()
                or "\\" in path or any(part in ("", ".", "..") for part in path.split("/")[1:])):
            return False
        marker.unlink()
        # Keep both staged and previously active archives available for explicit re-import.
        return True
    except (r.RenewalError, ValueError, KeyError, OSError):
        return False


def _finalize(data_dir, tx):
    record = tx["record"]
    folder = data_dir / "apps" / r.valid_bundle(record["id"])
    active = _read(folder / "app.json")
    previous = active or r.stored_record(folder)
    if active != record:
        if _fingerprint(previous) != tx["previous"]:
            raise r.RenewalError("受管记录已改变，请重新确认安装。")
        if r.digest(r.archive_path(folder, record)) != record["sha256"]:
            raise r.RenewalError("暂存的 IPA 校验失败，请重新选择安装包。")
        r.write_record(folder, record)
        if previous and r.has_archive(previous):
            old = r.archive_path(folder, previous)
            if old != r.archive_path(folder, record):
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass
    (folder / "inactive.json").unlink(missing_ok=True)
    _marker(data_dir, record["id"]).unlink(missing_ok=True)
    return record


def recover(data_dir):
    """Finish interrupted commits; no device writes, even for an uncertain install."""
    completed = []
    for marker in sorted((data_dir / "InstallTransactions").glob("*.json")):
        try:
            tx = _read(marker)
            record = tx["record"]
            if record["id"] != marker.stem or not r.matches_target(record):
                continue
            if tx["phase"] == "submitted":
                # The worker can exit while the phone is still processing this
                # request. Unchanged inventory cannot establish that it failed.
                continue
            if tx["phase"] == "acknowledged":
                _, current = _device_state(record["id"])
                if not _confirm_device(record, current, tx["before"], tx.get("receipt")):
                    continue
                record["installation_url"] = current["url"]
                tx["phase"] = "verified"
                _save(marker, tx)
            if tx["phase"] == "verified":
                completed.append(_finalize(data_dir, tx))
        except (r.RenewalError, OSError, TypeError, ValueError, KeyError):
            continue
    return completed


def _discard_unpinned(data_dir, candidate):
    folder = data_dir / "apps" / candidate["id"]
    active = r.stored_record(folder)
    path = r.archive_path(folder, candidate)
    if not pending(data_dir, candidate["id"]) and (not active or not r.has_archive(active) or r.archive_path(folder, active) != path):
        path.unlink(missing_ok=True)


def _install(data_dir, ipa, token):
    with _inspected(ipa) as (work, source, info, sha):
        plan, before, previous = _plan(data_dir, info, sha)
        if not plan["can_install"]:
            raise r.RenewalError(plan["reason"])
        if not token or not hmac.compare_digest(plan["token"], token):
            raise r.RenewalError("IPA、iPhone 或受管记录已变化，请重新预览。")
        target = plan["target_id"]
        record = dict(id=target, team=r.TEAM, device=r.DEVICE, sha256=sha, versionedArchive=True,
                      signing_recipe="import-v1", source_team=info.get("source_team"))
        for field in ("source_id", "name", "build", "version", "extensions"):
            record[field] = info[field]
        if previous:
            # An upstream package and a locally re-signed export can have different
            # source IDs while both genuinely represent this managed installation.
            aliases = list(previous.get("source_aliases", [])) + [list(_identities(previous))]
            record["source_aliases"] = [a for i, a in enumerate(aliases)
                                        if a not in aliases[:i] and a != [record["source_id"], record["source_team"]]]
        signed = work / "Signing"
        signed.mkdir()
        try:
            app, profile = package_signing.prepare(source, record, signed)
        except r.RenewalError as exc:
            raise r.RenewalError(_explain(exc)) from exc
        if profile["ExpirationDate"].replace(tzinfo=dt.timezone.utc) <= dt.datetime.now(dt.timezone.utc):
            raise r.RenewalError("Xcode 返回的签名已经过期。")
        record.update(expires=r.timestamp(profile["ExpirationDate"]), issued=r.timestamp(profile["CreationDate"]),
                      profile=profile["UUID"], expirySource="已验证的安装记录")
        folder = data_dir / "apps" / target
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        saved = r.archive_path(folder, record)
        if not saved.is_file() or r.digest(saved) != sha:
            # The source and data folder may reside on different volumes.
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as pin:
                try:
                    with source.open("rb") as stream:
                        shutil.copyfileobj(stream, pin, length=1024*1024)
                    pin.flush()
                    os.fsync(pin.fileno())
                except BaseException:
                    Path(pin.name).unlink(missing_ok=True)
                    raise
            os.replace(pin.name, saved)
        fresh, _, _ = _plan(data_dir, info, sha)
        if not fresh["can_install"] or fresh["token"] != plan["token"]:
            _discard_unpinned(data_dir, record)
            raise r.RenewalError("签名期间 iPhone 或受管记录已变化，请重新预览。")
        marker = _marker(data_dir, target)
        tx = dict(phase="submitted", record=record, previous=_fingerprint(previous), before=before)
        _save(marker, tx)
        try:
            receipt = _install_app(app, target)
        except (r.RenewalError, ValueError, OSError) as exc:
            try:
                if _definite_rejection(exc) and _device_state(target)[1] == before:
                    marker.unlink(missing_ok=True)
                    _discard_unpinned(data_dir, record)
            except r.RenewalError:
                pass
            raise r.RenewalError(f"安装未完成。{_explain(exc)}") from exc
        try:
            tx.update(phase="acknowledged", receipt=receipt)
            _save(marker, tx)
            _, actual = _device_state(target)
            if not _confirm_device(record, actual, before, receipt):
                raise r.RenewalError("安装已提交，尚未核实设备上的新安装。请重新连接并重试。")
            record["installation_url"] = actual["url"]
            tx["phase"] = "verified"
            _save(marker, tx)
            return _finalize(data_dir, tx)
        except OSError as exc:
            raise r.RenewalError(f"安装已提交，续签记录尚待写入。请检查 Mac 可用空间后重试。{exc}") from exc


def install(data_dir, ipa, token):
    try:
        return _install(data_dir, ipa, token)
    except OSError as exc:
        raise r.RenewalError(f"无法暂存安装包或更新本地记录，请检查磁盘和文件权限。{exc}") from exc
