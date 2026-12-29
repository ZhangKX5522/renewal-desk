"""Read an authoritative application inventory and discover same-team apps on the paired iPhone."""
import base64
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import re
import uuid

import renewal as r

_IDENTITY_ENTITLEMENTS = {
    "application-identifier",
    "com.apple.developer.team-identifier",
    "get-task-allow",
    "keychain-access-groups",
    "beta-reports-active",
}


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


def _extract_capabilities(entitlements):
    if not isinstance(entitlements, dict):
        return {}
    return {k: v for k, v in entitlements.items() if k not in _IDENTITY_ENTITLEMENTS}


def _profile_summary(plist):
    expiry = plist.get("ExpirationDate")
    created = plist.get("CreationDate")
    if isinstance(expiry, dt.datetime):
        expiry_iso = (expiry if expiry.tzinfo else expiry.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat()
    elif isinstance(expiry, str):
        expiry_iso = expiry
    else:
        return None
    if isinstance(created, dt.datetime):
        created_iso = (created if created.tzinfo else created.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat()
    elif isinstance(created, str):
        created_iso = created
    else:
        created_iso = expiry_iso
    certs = []
    for cert in plist.get("DeveloperCertificates") or []:
        if isinstance(cert, (bytes, bytearray)):
            certs.append(hashlib.sha1(cert).hexdigest().upper())
    ent = plist.get("Entitlements") if isinstance(plist.get("Entitlements"), dict) else {}
    return {
        "uuid": str(plist.get("UUID") or ""),
        "app_id": str(ent.get("application-identifier") or ""),
        "team": [str(t) for t in (plist.get("TeamIdentifier") or [])],
        "devices": [str(d).lower() for d in (plist.get("ProvisionedDevices") or [])],
        "expires": expiry_iso,
        "issued": created_iso,
        "certs": certs,
    }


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


async def _discover_device(candidates, controls):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.installation_proxy import InstallationProxyService
    from pymobiledevice3.services.misagent import MisagentService
    from pymobiledevice3.services.springboard import SpringBoardServicesService

    requested = list(dict.fromkeys([*candidates, *controls]))
    async with await create_using_usbmux(serial=r.DEVICE, autopair=False) as phone:
        if phone.udid.casefold() != r.DEVICE.casefold() or not (phone.paired or await phone.validate_pairing()):
            raise ValueError("unconfirmed device")
        async with InstallationProxyService(lockdown=phone) as proxy:
            options = {
                "ApplicationType": "Any",
                "ShowPlaceholders": True,
                "BundleIDs": requested,
                "ReturnAttributes": [
                    "CFBundleIdentifier", "CFBundleDisplayName", "CFBundleName",
                    "CFBundleShortVersionString", "CFBundleVersion", "Path",
                    "Entitlements", "SignerIdentity", "IsDemotedApp", "IsPlaceholder",
                ],
            }
            await proxy.service.send_plist({"Command": "Lookup", "ClientOptions": options})
            lookup = await proxy.service.recv_plist()
        if lookup.get("Status") != "Complete" or "Error" in lookup:
            raise ValueError("incomplete installation-proxy reply")
        rows = lookup.get("LookupResult") or {}
        control_set = {c.casefold() for c in controls}
        live_control = any(
            key.casefold() in control_set
            and app.get("IsDemotedApp") is False
            and (app.get("IsPlaceholder") is None or app.get("IsPlaceholder") is False)
            for key, app in rows.items()
        )
        if not live_control:
            raise ValueError("missing installed positive control")

        matched = {}
        candidate_set = {c.casefold() for c in candidates}
        for key, app in rows.items():
            bundle = app.get("CFBundleIdentifier")
            if not isinstance(bundle, str) or bundle.casefold() != key.casefold() or bundle.casefold() not in candidate_set:
                continue
            if app.get("IsDemotedApp") is True or app.get("IsPlaceholder") is True:
                continue
            ent = app.get("Entitlements")
            if not isinstance(ent, dict):
                continue
            if ent.get("com.apple.developer.team-identifier") != r.TEAM:
                continue
            if ent.get("application-identifier") != f"{r.TEAM}.{bundle}":
                continue
            matched[bundle] = app

        if not matched:
            return {"Status": "Complete", "Apps": []}

        async with MisagentService(lockdown=phone) as mis:
            raw_profiles = await mis.copy_all()

        team_profiles = []
        for prof in raw_profiles:
            plist = getattr(prof, "plist", None)
            if not isinstance(plist, dict):
                continue
            summary = _profile_summary(plist)
            if not summary:
                continue
            if summary["team"] != [r.TEAM] or r.DEVICE.lower() not in summary["devices"]:
                continue
            team_profiles.append(summary)

        icons = {}
        try:
            async with SpringBoardServicesService(lockdown=phone) as sb:
                for bundle in matched:
                    try:
                        png = await sb.get_icon_pngdata(bundle)
                        if isinstance(png, (bytes, bytearray)) and png:
                            icons[bundle] = base64.b64encode(bytes(png)).decode("ascii")
                    except Exception:
                        continue
        except Exception:
            pass

        results = []
        for bundle, app in matched.items():
            prefix = f"{r.TEAM}.{bundle}"
            by_app_id = {}
            for summary in team_profiles:
                aid = summary["app_id"]
                if aid != prefix and not aid.startswith(prefix + "."):
                    continue
                prev = by_app_id.get(aid)
                if prev is None or summary["expires"] > prev["expires"]:
                    by_app_id[aid] = summary
            main_profile = by_app_id.get(prefix)
            if not main_profile:
                # Require a device-matched provisioning profile so App Store / TestFlight / foreign builds are excluded.
                continue
            related = list(by_app_id.values())
            earliest = min(related, key=lambda p: p["expires"])
            extension_ids = sorted(aid[len(r.TEAM) + 1:] for aid in by_app_id if aid != prefix)
            profile_targets = [{"id": bundle, "capabilities": _extract_capabilities(app.get("Entitlements"))}]
            for ext_id in extension_ids:
                profile_targets.append({"id": ext_id, "capabilities": {}})
            cert_set = set(main_profile["certs"])
            for rel in related:
                if rel["certs"]:
                    cert_set &= set(rel["certs"])
            if not cert_set:
                cert_set = set(main_profile["certs"])
            results.append({
                "id": bundle,
                "name": str(app.get("CFBundleDisplayName") or app.get("CFBundleName") or bundle),
                "version": str(app.get("CFBundleShortVersionString") or ""),
                "build": str(app.get("CFBundleVersion") or ""),
                "expires": earliest["expires"],
                "issued": main_profile["issued"],
                "profile": main_profile["uuid"],
                "extensions": len(extension_ids),
                "profile_targets": profile_targets,
                "cert_fingerprints": sorted(cert_set),
                "icon_png_b64": icons.get(bundle),
            })
        return {"Status": "Complete", "Apps": results}


async def _install_profiles_device(paths):
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.misagent import MisagentService

    async with await create_using_usbmux(serial=r.DEVICE, autopair=False) as phone:
        if phone.udid.casefold() != r.DEVICE.casefold() or not (phone.paired or await phone.validate_pairing()):
            raise ValueError("unconfirmed device")
        async with MisagentService(lockdown=phone) as mis:
            for item in paths:
                raw = Path(item).read_bytes()
                await mis.install(io.BytesIO(raw))
            installed = await mis.copy_all()
            uuids = []
            for prof in installed:
                plist = getattr(prof, "plist", None)
                if isinstance(plist, dict) and plist.get("UUID"):
                    uuids.append(str(plist["UUID"]))
            return {"Status": "Complete", "InstalledUUIDs": uuids}


def _fetch_device_listing():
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
        for app in apps:
            bundle = app["bundleIdentifier"]
            if not isinstance(bundle, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", bundle):
                raise ValueError("missing or malformed bundle ID")
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise r.RenewalError("iPhone 返回的应用清单不完整，无法确认哪些应用已移除。") from exc
    return apps


def _control_bundles(apps):
    controls = [app["bundleIdentifier"] for app in apps if app.get("defaultApp") is True
                and app["bundleIdentifier"].casefold().startswith("com.apple.")]
    controls.sort(key=lambda bundle: bundle.casefold() != "com.apple.preferences")
    return controls[:5]


def _discover_proxy(candidates, anchors, row_by_id):
    if not candidates or not anchors:
        return []
    try:
        payload = json.dumps({"candidates": list(candidates), "controls": list(anchors)})
        raw = r.command(_proxy_python(), "-B", Path(__file__).resolve(), "--discover", payload, timeout=20)
        response = json.loads(raw)
        if response.get("Status") != "Complete" or not isinstance(response.get("Apps"), list):
            raise ValueError("incomplete discovery reply")
        discovered = []
        allowed = {c.casefold() for c in candidates}
        seen = set()
        for item in response["Apps"]:
            bundle = r.valid_bundle(item.get("id"))
            key = bundle.casefold()
            if key not in allowed or key in seen:
                continue
            seen.add(key)
            dev_row = row_by_id.get(key) or {}
            if not item.get("version") and dev_row.get("version"):
                item["version"] = str(dev_row["version"])
            if not item.get("build") and dev_row.get("bundleVersion"):
                item["build"] = str(dev_row["bundleVersion"])
            if not item.get("name") and dev_row.get("name"):
                item["name"] = str(dev_row["name"])
            if dev_row.get("url"):
                item["installation_url"] = str(dev_row["url"])
            discovered.append(item)
        return discovered
    except (AttributeError, KeyError, TypeError, ValueError, OSError, r.RenewalError) as exc:
        raise r.RenewalError("无法探测 iPhone 上的同团队签名应用。") from exc


def installed_ids(candidates=()) -> set[str]:
    apps = _fetch_device_listing()
    # Hidden, container-inaccessible and system rows all count as present.
    # CoreDevice does not expose an offload flag on application rows.
    identifiers = {app["bundleIdentifier"].casefold() for app in apps}
    validated = [r.valid_bundle(bundle) for bundle in candidates]
    if validated:
        # Verify usability with a built-in app independently reported as installed on both services.
        identifiers = _reconcile_proxy(validated, _control_bundles(apps), identifiers)
    return identifiers


def sync_snapshot(candidates=(), exclude_discovery=()):
    """Single-pass device sync: reconcile managed apps and discover unmanaged same-team developer apps."""
    apps = _fetch_device_listing()
    identifiers = {app["bundleIdentifier"].casefold() for app in apps}
    controls = _control_bundles(apps)
    validated = [r.valid_bundle(bundle) for bundle in candidates]
    if validated:
        identifiers = _reconcile_proxy(validated, controls, identifiers)

    excluded = {bundle.casefold() for bundle in exclude_discovery}
    dev_candidates = []
    row_by_id = {}
    for app in apps:
        if (app.get("builtByDeveloper") is not True or app.get("defaultApp") is True
                or app.get("internalApp") is True or app.get("appClip") is True):
            continue
        bundle = app["bundleIdentifier"]
        key = bundle.casefold()
        if key in excluded or key in row_by_id:
            continue
        try:
            r.valid_bundle(bundle)
        except r.RenewalError:
            continue
        dev_candidates.append(bundle)
        row_by_id[key] = app

    discovered = _discover_proxy(dev_candidates, controls, row_by_id) if dev_candidates else []
    return identifiers, discovered


def install_profiles(profile_paths):
    """Install one or more .mobileprovision files onto the paired iPhone via misagent and return installed UUIDs."""
    r.require_target()
    paths = [str(Path(p)) for p in profile_paths]
    if not paths:
        return set()
    try:
        raw = r.command(_proxy_python(), "-B", Path(__file__).resolve(), "--install-profiles", *paths, timeout=30)
        response = json.loads(raw)
        if response.get("Status") != "Complete" or not isinstance(response.get("InstalledUUIDs"), list):
            raise ValueError("incomplete misagent install reply")
        return {str(u) for u in response["InstalledUUIDs"]}
    except (AttributeError, KeyError, TypeError, ValueError, OSError, r.RenewalError) as exc:
        raise r.RenewalError(f"无法将新描述文件安装到 iPhone。{exc}") from exc


if __name__ == "__main__":
    import asyncio

    mode = sys.argv[1:2]
    try:
        if mode == ["--proxy"]:
            print(json.dumps(asyncio.run(_lookup(sys.argv[2:]))))
        elif mode == ["--discover"] and len(sys.argv) == 3:
            req = json.loads(sys.argv[2])
            print(json.dumps(asyncio.run(_discover_device(req["candidates"], req["controls"]))))
        elif mode == ["--install-profiles"] and len(sys.argv) >= 3:
            print(json.dumps(asyncio.run(_install_profiles_device(sys.argv[2:]))))
        else:
            sys.exit(2)
    except Exception:
        sys.exit(1)
