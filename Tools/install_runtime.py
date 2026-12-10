"""Install a complete, versioned worker and register it with launchd."""
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def fingerprint(directory):
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(str(path.relative_to(directory)).encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def select(active, target):
    with tempfile.TemporaryDirectory(dir=active.parent) as tmp:
        link = Path(tmp) / "runtime"
        link.symlink_to(target, target_is_directory=True)
        os.replace(link, active)


def initialize(runtime):
    subprocess.run(["/usr/bin/python3", "-B", str(runtime / "service.py"), "init"], check=True)


def install():
    os.umask(0o077)
    resources = Path(__file__).resolve().parent
    source = resources / "Backend"
    data = Path.home() / "Library/Application Support/SignWatch"
    data.mkdir(parents=True, exist_ok=True)
    releases = data / "Releases"
    releases.mkdir(exist_ok=True)
    with (data / ".installer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = releases / fingerprint(source)
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=releases) as tmp:
                assembled = Path(tmp) / "release"
                shutil.copytree(source, assembled, ignore=shutil.ignore_patterns("__pycache__"))
                assembled.rename(target)
        active = data / "Runtime"
        previous = active.resolve() if active.is_symlink() else None
        stamp = data / ".initialized-release"
        if previous == target and stamp.exists() and stamp.read_text() == target.name:
            return
        if active.exists() and not active.is_symlink():
            raise RuntimeError(f"已有独立后台位于 {active}，请先检查安装位置。")
        select(active, target)
        try:
            initialize(active)
        except BaseException:
            if previous is not None:
                select(active, previous)
                if previous != target:
                    initialize(active)
            else:
                active.unlink(missing_ok=True)
            raise
        stamp.write_text(target.name)


if __name__ == "__main__":
    install()
