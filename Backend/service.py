#!/usr/bin/python3
"""User-session scheduler and JSON interface for SignWatch."""

import argparse
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import uuid

import renewal

DATA = Path.home() / "Library/Application Support/SignWatch"
AGENTS = Path.home() / "Library/LaunchAgents"
LABEL = "local.signwatch.refresh"
LEGACY = "local.pilinara.refresh"
DOMAIN = f"gui/{os.getuid()}"
MAX_EVENTS = 200
VALID_RESULTS = {"current", "renewed", "offline", "absent", "error"}


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def now_timestamp():
    return datetime.now().timestamp()


def atomic_write(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


@contextmanager
def locked(path, wait=True):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as handle:
        flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_state():
    path = DATA / "schedule.json"
    if path.exists():
        return json.loads(path.read_text())
    return {"minutes": 10, "start": "00:00", "enabled": True,
            "eligible_since": int(now_timestamp() // 60) * 60, "last_slot": 0,
            "generation": uuid.uuid4().hex, "events": []}


def save_state(state):
    atomic_write(DATA / "schedule.json", json.dumps(state, ensure_ascii=False).encode())


def validate_schedule(minutes, start):
    if minutes < 1 or minutes > 1440:
        raise ValueError("检查间隔必须介于 1 和 1440 分钟之间。")
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", start):
        raise ValueError("首次检查时间应为 24 小时制，例如 09:30。")


def slots_for_day(day, state):
    """Wall-clock schedule. Spring gaps coalesce and a repeated hour fires only once."""
    hour, minute = map(int, state["start"].split(":"))
    midnight = datetime.combine(day, time())
    slots = set()
    for wall_minute in range(hour * 60 + minute, 24 * 60, state["minutes"]):
        local = midnight + timedelta(minutes=wall_minute)
        timestamp = local.timestamp()
        if datetime.fromtimestamp(timestamp).date() == day:
            slots.add(timestamp)
    return sorted(slots)


def due_and_next(state, now):
    if not state["enabled"]:
        return None, None
    day = date.fromtimestamp(now)
    slots = slots_for_day(day, state)
    latest = max((slot for slot in slots if slot <= now), default=None)
    if latest is None:
        # A Mac may wake after midnight but before today's first scheduled check.
        latest = slots_for_day(day - timedelta(days=1), state)[-1]
    due = latest if latest is not None and latest >= state["eligible_since"] and latest > state["last_slot"] else None
    next_slot = next((slot for slot in slots if slot > max(now, state["last_slot"])), None)
    if next_slot is None:
        next_slot = slots_for_day(day + timedelta(days=1), state)[0]
    return due, next_slot


def launchctl(*args, required=True):
    proc = subprocess.run(["/bin/launchctl", *map(str, args)], capture_output=True, text=True, timeout=25)
    if required and proc.returncode:
        raise RuntimeError("macOS 后台服务操作失败：" + (proc.stderr.strip() or proc.stdout.strip() or str(proc.returncode)))
    return proc.returncode == 0


def job_loaded(label):
    return launchctl("print", f"{DOMAIN}/{label}", required=False)


def calendar_intervals(state):
    hour, minute = map(int, state["start"].split(":"))
    slots = set(range(hour * 60 + minute, 1440, state["minutes"]))
    entries = []
    # Missing fields are calendar wildcards. Collapse full hours first so even
    # a one-minute plan starting partway through an hour has a compact plist.
    for hour in range(24):
        full_hour = set(range(hour * 60, hour * 60 + 60))
        if full_hour <= slots:
            entries.append({"Hour": hour})
            slots -= full_hour
    for minute in range(60):
        hourly = set(range(minute, 1440, 60))
        if hourly <= slots:
            entries.append({"Minute": minute})
            slots -= hourly
    entries.extend({"Hour": slot // 60, "Minute": slot % 60} for slot in sorted(slots))
    return entries


def agent_payload(state):
    service = DATA / "Runtime/service.py"
    if not service.is_file():
        raise RuntimeError("找不到已安装的后台组件，请重新运行安装脚本。")
    payload = {"Label": LABEL, "ProgramArguments": ["/usr/bin/python3", str(service), "tick"],
               "WorkingDirectory": str(service.parent), "ProcessType": "Background", "Umask": 0o077}
    if state["enabled"]:
        # launchd coalesces missed calendar events after sleep. A login/load
        # check handles logout or a shutdown across a scheduled time.
        payload.update(StartCalendarInterval=calendar_intervals(state), RunAtLoad=True)
    return payload


def migrate_legacy():
    path = AGENTS / f"{LEGACY}.plist"
    if not path.exists():
        return
    content = path.read_bytes()
    config = plistlib.loads(content)
    legacy_dir = DATA.parent / "PiliNara"
    if config.get("Label") != LEGACY or config.get("ProgramArguments") != ["/usr/bin/python3", str(legacy_dir / "refresh.py")]:
        raise RuntimeError("原有续签任务的配置已更改，未能自动迁移。")
    with locked(legacy_dir / ".refresh.lock", wait=False) as available:
        if not available:
            raise RuntimeError("PiliNara 原有任务正在运行，请稍后重试。")
        # Preserve the exact old job outside LaunchAgents so it cannot reload at next login.
        atomic_write(DATA / "Migration" / path.name, content)
        was_loaded = job_loaded(LEGACY)
        if was_loaded:
            launchctl("bootout", f"{DOMAIN}/{LEGACY}")
        try:
            path.unlink()
        except BaseException:
            if was_loaded:
                launchctl("bootstrap", DOMAIN, path)
            raise


def ensure_agent(state):
    """Install our job before retiring its predecessor. Restore prior job on failure."""
    with locked(DATA / ".agent.lock"):
        expected = agent_payload(state)
        path = AGENTS / f"{LABEL}.plist"
        previous = path.read_bytes() if path.exists() else None
        previous_config = plistlib.loads(previous) if previous else None
        if previous_config and previous_config.get("ProgramArguments") != expected["ProgramArguments"]:
            raise RuntimeError("同名后台任务已被其他程序使用。")
        changed = previous_config != expected
        was_loaded = job_loaded(LABEL)
        if was_loaded and changed:
            launchctl("bootout", f"{DOMAIN}/{LABEL}")
        try:
            if changed:
                atomic_write(path, plistlib.dumps(expected))
            if changed or not was_loaded:
                launchctl("bootstrap", DOMAIN, path)
            migrate_legacy()
        except BaseException:
            if (changed or not was_loaded) and job_loaded(LABEL):
                launchctl("bootout", f"{DOMAIN}/{LABEL}")
            if changed:
                if previous is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, previous)
                if was_loaded:
                    launchctl("bootstrap", DOMAIN, path)
            raise


def snapshot():
    import app_artwork

    state = read_state()
    due, following = due_and_next(state, now_timestamp())
    upcoming = due if due is not None else following
    schedule = {key: state[key] for key in ["enabled", "minutes", "start"]}
    schedule["next_check"] = iso(upcoming) if upcoming is not None else None
    with locked(DATA / ".work.lock", wait=False) as available:
        busy = not available
    apps = renewal.list_apps(DATA)
    for app in apps:
        folder = DATA / "apps" / app["id"]
        if renewal.has_archive(app):
            app["icon_path"] = app_artwork.cached_icon(DATA, renewal.archive_path(folder, app), app["sha256"])
        elif app.get("device_icon_sha256"):
            app["icon_path"] = app_artwork.cached_device_icon(DATA, app["device_icon_sha256"])
        else:
            app["icon_path"] = None
    return {"ok": True, "apps": apps, "schedule": schedule,
            "events": state["events"], "running": busy, "background_loaded": job_loaded(LABEL)}


def configure(minutes, start, enabled):
    validate_schedule(minutes, start)
    # Re-registering a launchd job terminates its current invocation. Let any
    # installation/signing finish before replacing the calendar and settings.
    with locked(DATA / ".work.lock"), locked(DATA / ".state.lock"):
        previous = read_state()
        state = previous.copy()
        if (state["minutes"], state["start"], state["enabled"]) != (minutes, start, enabled):
            state.update(minutes=minutes, start=start, enabled=enabled, last_slot=0,
                         eligible_since=int(now_timestamp() // 60) * 60, generation=uuid.uuid4().hex)
        save_state(state)
        try:
            ensure_agent(state)
        except BaseException:
            save_state(previous)
            raise


def record(event):
    with locked(DATA / ".state.lock"):
        state = read_state()
        state["events"] = [event] + state["events"][:MAX_EVENTS - 1]
        save_state(state)


def record_install(app):
    record({"date": iso(now_timestamp()), "source": "install", "status": "installed",
            "name": app["name"], "app_id": app["id"],
            "message": f"已在 iPhone 上验证 {app['version']}（{app['build']}），已加入续签管理。"})


def recover_installs():
    # Only interrupted installations require a separate verification pass.
    receipts = DATA / "InstallTransactions"
    if not any(receipts.glob("*.json")):
        return set()
    import ipa_install
    for app in ipa_install.recover(DATA):
        record_install(app)
    return {receipt.stem for receipt in receipts.glob("*.json")}


def install_ipa(path, token):
    import ipa_install

    with locked(DATA / ".work.lock", wait=False) as available:
        if not available:
            raise RuntimeError("另一项安装或续签正在进行，请稍后重试。")
        try:
            app = ipa_install.install(DATA, path, token)
        except Exception as exc:
            record({"date": iso(now_timestamp()), "source": "install", "status": "error",
                    "name": path.name, "app_id": "", "message": "安装未完成。",
                    "detail": str(exc)[-3000:]})
            raise
        record_install(app)


def refresh_inventory():
    """Explicit device sync: reconcile removed managed apps and discover unmanaged same-team apps."""
    import device_inventory

    with locked(DATA / ".work.lock", wait=False) as available:
        if not available:
            raise RuntimeError("另一项任务正在执行，完成后可刷新应用列表。")
        apps = renewal.list_apps(DATA)
        pending = {receipt.stem for receipt in (DATA / "InstallTransactions").glob("*.json")}
        exclude_discovery = {app["id"] for app in apps} | pending
        try:
            installed, discovered = device_inventory.sync_snapshot(
                tuple(app["id"] for app in apps),
                exclude_discovery=exclude_discovery,
            )
        except (renewal.RenewalError, OSError) as exc:
            raise RuntimeError(f"刷新未完成，已保留受管记录。{exc}") from exc

        events = []
        deferred = 0
        for app in apps:
            if app["id"].casefold() in installed:
                continue
            try:
                if app["id"] in pending:
                    import ipa_install
                    if not ipa_install.release_removed_install(DATA, app["id"]):
                        deferred += 1
                        continue
                if not renewal.untrack(DATA, app):
                    deferred += 1
                    continue
                event = {"status": "untracked", "message": "iPhone 已移除该应用，已停止跟踪和续签。"}
            except (OSError, renewal.RenewalError, ValueError) as exc:
                event = {"status": "error", "message": "无法保存取消跟踪记录。", "detail": str(exc)[-3000:]}
            event.update(date=iso(now_timestamp()), source="device", app_id=app["id"], name=app["name"])
            record(event)
            events.append(event)

        added = 0
        for item in discovered:
            try:
                adopted = renewal.adopt_discovered(DATA, item)
                if not adopted:
                    continue
                added += 1
                mode_note = "已恢复原有 IPA 管理" if renewal.has_archive(adopted) else "已按描述文件模式自动纳入续签"
                event = {
                    "date": iso(now_timestamp()),
                    "source": "device",
                    "app_id": adopted["id"],
                    "name": adopted["name"],
                    "status": "discovered",
                    "message": f"发现同团队签名应用 v{adopted['version']}（{adopted['build']}），{mode_note}。",
                }
            except (OSError, renewal.RenewalError, ValueError, KeyError) as exc:
                event = {
                    "date": iso(now_timestamp()),
                    "source": "device",
                    "app_id": str(item.get("id") or ""),
                    "name": str(item.get("name") or item.get("id") or "未知应用"),
                    "status": "error",
                    "message": "发现了同团队应用，但未能纳入管理。",
                    "detail": str(exc)[-3000:],
                }
            record(event)
            events.append(event)

        removed = sum(event["status"] == "untracked" for event in events)
        errors = sum(event["status"] == "error" for event in events)
        if not apps and not added and not errors:
            return events, "当前没有受管应用，未在 iPhone 上发现同团队签名应用。"
        parts = []
        if apps:
            parts.append(f"已核对 {len(apps)} 个应用。")
        if added:
            parts.append(f"新发现并纳管 {added} 个同团队应用。")
        if removed:
            parts.append(f"已取消跟踪 {removed} 个已卸载的应用。")
        if deferred:
            parts.append(f"{deferred} 个应用待确认，已保留管理记录。")
        if errors:
            parts.append("部分记录更新失败，请查看检查记录。")
        return events, "".join(parts)


def run_checks(manual, app_id=None):
    if not manual and not (DATA / "schedule.json").exists():
        return
    # A calendar firing has no polling retry. Wait behind an overlapping manual
    # operation and reevaluate the persisted schedule when the lock is available.
    with locked(DATA / ".work.lock", wait=not manual) as available:
        if not available:
            if manual:
                raise RuntimeError("已有续签任务正在执行，请稍后查看记录。")
            return
        state = read_state()
        slot = None if manual else due_and_next(state, now_timestamp())[0]
        if not manual and slot is None:
            return []
        pending = recover_installs()
        apps = renewal.list_apps(DATA)
        if app_id is not None:
            apps = [app for app in apps if app["id"] == app_id]
            if not apps:
                raise ValueError("找不到这个受管应用。")
        source = "manual" if manual else "automatic"
        events = []
        for app in apps:
            if not manual and read_state()["generation"] != state["generation"]:
                break
            try:
                if app["id"] in pending:
                    result = {"status": "error", "message": "上次安装等待设备验证。请连接 iPhone 后重新检查。"}
                else:
                    result = renewal.renew(DATA, app["id"], manual)
                if result.get("status") not in VALID_RESULTS or not result.get("message"):
                    raise RuntimeError("续签组件返回了未知结果。")
            except Exception as exc:
                result = {"status": "error", "message": "检查失败", "detail": str(exc)}
            event = {"date": iso(now_timestamp()), "source": source,
                     "app_id": app["id"], "name": app["name"],
                     "status": result["status"], "message": str(result["message"])[:1600]}
            if result.get("detail"):
                event["detail"] = str(result["detail"])[-3000:]
            record(event)
            events.append(event)
        if slot is not None:
            with locked(DATA / ".state.lock"):
                latest = read_state()
                if latest["generation"] == state["generation"]:
                    # Coalesce slots elapsed during a long check.
                    last_due, _ = due_and_next(latest, now_timestamp())
                    latest["last_slot"] = max(slot, last_due or slot)
                    save_state(latest)
        return events


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main():
    parser = Parser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for cmd in ["status", "init", "tick", "refresh"]:
        sub.add_parser(cmd)
    config = sub.add_parser("configure")
    config.add_argument("--minutes", type=int, required=True)
    config.add_argument("--start", required=True)
    config.add_argument("--enabled", choices=["true", "false"], required=True)
    sub.add_parser("renew").add_argument("--app")
    sub.add_parser("import").add_argument("path", type=Path)
    sub.add_parser("preview").add_argument("path", type=Path)
    install = sub.add_parser("install")
    install.add_argument("path", type=Path)
    install.add_argument("--token", required=True)
    args = parser.parse_args()
    if args.command == "preview":
        import ipa_install
        return {"ok": True, "preview": ipa_install.preview(DATA, args.path)}
    elif args.command == "install":
        install_ipa(args.path, args.token)
    elif args.command == "init":
        with locked(DATA / ".work.lock"):
            renewal.bootstrap(DATA)
            with locked(DATA / ".state.lock"):
                if not (DATA / "schedule.json").exists():
                    save_state(read_state())
            recover_installs()
            ensure_agent(read_state())
    elif args.command == "configure":
        configure(args.minutes, args.start, args.enabled == "true")
    elif args.command == "renew":
        results = run_checks(True, args.app)
        return dict(snapshot(), results=results)
    elif args.command == "refresh":
        results, message = refresh_inventory()
        return dict(snapshot(), results=results, refresh_message=message)
    elif args.command == "tick":
        run_checks(False)
    elif args.command == "import":
        with locked(DATA / ".work.lock", wait=False) as available:
            if not available:
                raise RuntimeError("有续签任务正在运行，请完成后再导入。")
            renewal.import_ipa(DATA, args.path)
    if args.command == "tick":
        return {"ok": True}
    return snapshot()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except Exception as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        sys.exit(1)
