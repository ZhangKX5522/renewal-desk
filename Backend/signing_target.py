"""Local signing target for the CLI and the user-session LaunchAgent."""
import argparse
import json
import os
from pathlib import Path
import re
import tempfile


def validate(device, team):
    if not isinstance(device, str) or not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{16}|[0-9a-fA-F]{40}", device):
        raise ValueError("请使用 iPhone 的硬件 UDID。")
    if not isinstance(team, str) or not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise ValueError("请使用 Xcode 中 10 位的开发者 Team ID。")
    return device.upper(), team


def recorded_target(directory):
    # Existing releases stored the pair in both active and archived records.
    targets = set()
    for name in ("app.json", "inactive.json"):
        for path in (directory / "apps").glob("[!.]*/" + name):
            try:
                record = json.loads(path.read_text())
            except FileNotFoundError:
                continue
            targets.add(validate(record["device"], record["team"]))
    if len(targets) > 1:
        raise ValueError("现有记录属于多台设备或多个团队，请检查本机配置。")
    return next(iter(targets), None)


def load(directory):
    try:
        values = json.loads((directory / "target.json").read_text())
    except FileNotFoundError:
        return recorded_target(directory)
    return validate(values["device"], values["team"])


def configure(directory, device, team):
    target = validate(device, team)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    existing = recorded_target(directory)
    if existing and target != existing:
        raise ValueError("设备或团队与本机已有应用记录不一致。")
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False) as output:
        tmp = Path(output.name)
        try:
            json.dump(dict(device=target[0], team=target[1]), output)
            output.flush()
            os.fsync(output.fileno())
            os.replace(tmp, directory / "target.json")
        finally:
            tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="设置这台 Mac 管理的 iPhone 和开发者团队。")
    parser.add_argument("--device", required=True)
    parser.add_argument("--team", required=True)
    args = parser.parse_args()
    try:
        configure(Path.home() / "Library/Application Support/SignWatch", args.device, args.team)
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, str(error) + "\n")
    print("已保存本机签名配置。")
