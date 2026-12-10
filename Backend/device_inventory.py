"""Read an authoritative application inventory from the paired physical iPhone."""
import json
import os
from pathlib import Path
import sys
import re
import uuid

import renewal as r


def _query(kind, *options):
    try:
        data = r.command("/usr/bin/xcrun", "devicectl", "device", "info", kind,
                         "--device", r.DEVICE, *options, "--timeout", "15", "--json-output", "-", timeout=20)
    except (r.RenewalError, OSError) as exc:
        raise r.DeviceOffline("无法读取 iPhone 上的应用清单，请检查设备连接。") from exc
    try:
        response = json.loads(data)
        info, result = response["info"], response["result"]
        if (info["outcome"] != "success" or info["commandType"] != "devicectl.device.info." + kind
                or not isinstance(result, dict)):
            raise ValueError("unexpected result")
    except (ValueError, TypeError, KeyError) as exc:
        raise r.RenewalError("Xcode 未返回完整的设备查询结果。") from exc
    return result


def _paired_identifier(details):
    try:
        props = details.get("properties", {})
        hardware = details.get("hardwareProperties") or props.get("hardware")
        connection = details.get("connectionProperties") or props.get("connection")
        if (hardware["udid"].casefold() != r.DEVICE.casefold() or hardware["reality"] != "physical"
                or hardware["platform"] != "iOS" or connection["pairingState"] != "paired"):
            raise ValueError("unconfirmed device")
        return uuid.UUID(details["identifier"])
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise r.RenewalError("无法确认应用清单来自指定的已配对 iPhone。") from exc


def _proxy_python():
    # Use the installed pymobiledevice3 environment. The macOS system Python used
    # by the main service does not have access to its Homebrew/venv packages.
    for tool in (Path("/opt/homebrew/bin/pymobiledevice3"), Path("/usr/local/bin/pymobiledevice3")):
        if tool.is_file():
            with tool.open("rb") as launcher:
                shebang = launcher.readline(1024).decode(errors="replace").strip()
            if shebang.startswith("#!/"):
                executable = Path(shebang[2:])
                if executable.name.startswith("python") and executable.is_file() and os.access(executable, os.X_OK):
                    return executable
    raise r.RenewalError("缺少可用的 iPhone 安装记录查询工具，暂时保留本地记录。")


def _reconcile_proxy(candidates, anchors, core_ids):
    managed = {bundle.casefold() for bundle in candidates}
    controls = {bundle.casefold() for bundle in anchors}
    requested = managed | controls
    try:
        response = json.loads(r.command(_proxy_python(), "-B", Path(__file__).resolve(), "--proxy", *candidates,
                                        *anchors, timeout=12))
        if response.get("Status") != "Complete" or "Error" in response:
            raise ValueError("incomplete installation-proxy reply")
        present = core_ids.copy()
        seen = set()
        live_control = False
        for key, app in response["LookupResult"].items():
            bundle = key.casefold()
            if (bundle not in requested or bundle in seen or app["CFBundleIdentifier"].casefold() != bundle):
                raise ValueError("unrelated or duplicate application")
            seen.add(bundle)
            demoted = app.get("IsDemotedApp")
            placeholder = app.get("IsPlaceholder")
            if bundle in controls and demoted is False and (placeholder is None or placeholder is False):
                live_control = True
            if bundle in managed:
                if demoted is True and (bundle not in core_ids or placeholder is True):
                    present.discard(bundle)
                else:
                    # Protect ordinary placeholders, conflicting reports, and untyped flags.
                    present.add(bundle)
        if not live_control:
            raise ValueError("missing installed positive control")
        return present
    except (AttributeError, KeyError, TypeError, ValueError, OSError, r.RenewalError) as exc:
        raise r.RenewalError("无法再次核实 iPhone 的应用安装记录，暂时保留本地记录。") from exc


async def _lookup(bundles):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    async with await create_using_usbmux(serial=r.DEVICE, autopair=False) as phone:
        if phone.udid.casefold() != r.DEVICE.casefold() or not (phone.paired or await phone.validate_pairing()):
            raise ValueError("unconfirmed device")
        async with InstallationProxyService(lockdown=phone) as proxy:
            options = {"ApplicationType": "Any", "ShowPlaceholders": True, "BundleIDs": bundles,
                       "ReturnAttributes": ["CFBundleIdentifier", "IsDemotedApp", "IsPlaceholder"]}
            # The convenience lookup() drops Status. Keep the envelope so an
            # empty or interrupted response cannot be mistaken for a deletion.
            await proxy.service.send_plist({"Command": "Lookup", "ClientOptions": options})
            return await proxy.service.recv_plist()


def installed_ids(candidates=()) -> set[str]:
    r.require_target()
    expected = _paired_identifier(_query("details"))
    listing = _query("apps", "--include-all-apps")
    try:
        if uuid.UUID(listing["deviceIdentifier"]) != expected:
            raise ValueError("wrong device")
        complete = ("defaultAppsIncluded", "hiddenAppsIncluded", "internalAppsIncluded", "removableAppsIncluded")
        if (any(listing.get(key) is not True for key in complete)
                or listing.get("matchingBundleIdentifier") is not None or listing.get("appClipsIncluded", True) is not True):
            raise ValueError("restricted scope")
        apps = listing["apps"]
        # A full physical iPhone inventory always includes built-in apps. An empty or
        # developer-only reply must never be used as evidence for removing local records.
        if not isinstance(apps, list) or not any(a.get("defaultApp") is True for a in apps):
            raise ValueError("missing default apps")
        identifiers = set()
        for app in apps:
            bundle = app["bundleIdentifier"]
            if not isinstance(bundle, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", bundle):
                raise ValueError("missing or malformed bundle ID")
            # Hidden, container-inaccessible and system rows all count as present.
            # CoreDevice does not expose an offload flag on application rows.
            identifiers.add(bundle.casefold())
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise r.RenewalError("iPhone 返回的应用清单不完整，无法确认哪些应用已移除。") from exc
    validated = [r.valid_bundle(bundle) for bundle in candidates]
    if validated:
        # Verify usability with a built-in app independently reported as installed on both services.
        controls = [app["bundleIdentifier"] for app in apps if app.get("defaultApp") is True
                    and app["bundleIdentifier"].casefold().startswith("com.apple.")]
        controls.sort(key=lambda bundle: bundle.casefold() != "com.apple.preferences")
        identifiers = _reconcile_proxy(validated, controls[:5], identifiers)
    return identifiers


if __name__ == "__main__" and sys.argv[1:2] == ["--proxy"]:
    import asyncio

    try:
        print(json.dumps(asyncio.run(_lookup(sys.argv[2:]))))
    except Exception:
        sys.exit(1)
