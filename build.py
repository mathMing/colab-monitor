#!/usr/bin/env python3
"""Cross-platform PyInstaller packaging script for Colab Monitor (macOS, Windows, Linux)."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
SRC_DIR = ROOT / "src"
ENTRYPOINT = SRC_DIR / "colab_monitor" / "app.py"
STATIC_DIR = SRC_DIR / "colab_monitor" / "static"


def _normalize_arch() -> str:
    machine = platform.machine().lower()
    mapping = {
        "x86_64": "x64",
        "amd64": "x64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    return mapping.get(machine, machine or "unknown")


def build() -> Path:
    """Build the native executable/bundle for the current OS and package a release archive."""
    arch = _normalize_arch()
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    add_data_sep = os.pathsep
    static_arg = f"{STATIC_DIR}{add_data_sep}colab_monitor/static"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--paths",
        str(SRC_DIR),
        "--add-data",
        static_arg,
        "--collect-data",
        "colab_cli",
        "--collect-data",
        "certifi",
        "--collect-data",
        "webview",
        "--collect-submodules",
        "keyring.backends",
        "--collect-submodules",
        "colab_monitor",
        "--hidden-import",
        "colab_cli.auth",
        "--hidden-import",
        "colab_cli.client",
    ]

    if sys.platform == "darwin":
        app_name = "ColabMonitor"
        cmd.extend(
            [
                "--name",
                app_name,
                "--windowed",
                "--onedir",
                "--osx-bundle-identifier",
                "com.colabmonitor.app",
                "--hidden-import",
                "webview.platforms.cocoa",
            ]
        )
    elif sys.platform == "win32":
        app_name = "ColabMonitor"
        cmd.extend(
            [
                "--name",
                app_name,
                "--windowed",
                "--onefile",
                "--hidden-import",
                "webview.platforms.edgechromium",
                "--hidden-import",
                "webview.platforms.winforms",
            ]
        )
    else:
        app_name = "colab-monitor"
        cmd.extend(
            [
                "--name",
                app_name,
                "--onefile",
                "--hidden-import",
                "webview.platforms.gtk",
                "--hidden-import",
                "webview.platforms.qt",
            ]
        )

    cmd.append(str(ENTRYPOINT))
    print("[build] Running:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    if sys.platform == "darwin":
        app_bundle = DIST_DIR / "ColabMonitor.app"
        if not app_bundle.exists():
            raise FileNotFoundError(f"Expected macOS bundle missing: {app_bundle}")
        archive = DIST_DIR / f"ColabMonitor-macos-{arch}.zip"
        if archive.exists():
            archive.unlink()
        ditto = shutil.which("ditto")
        if ditto:
            subprocess.run(
                [ditto, "-c", "-k", "--keepParent", str(app_bundle), str(archive)],
                check=True,
            )
        else:
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for item in app_bundle.rglob("*"):
                    if item.is_file():
                        zf.write(item, item.relative_to(DIST_DIR))
        print(f"[build] Created macOS app: {app_bundle}")
        print(f"[build] Created macOS archive: {archive}")
        return archive

    if sys.platform == "win32":
        exe = DIST_DIR / "ColabMonitor.exe"
        if not exe.is_file():
            raise FileNotFoundError(f"Expected Windows executable missing: {exe}")
        archive = DIST_DIR / f"ColabMonitor-windows-{arch}.zip"
        if archive.exists():
            archive.unlink()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(exe, exe.name)
        print(f"[build] Created Windows executable: {exe}")
        print(f"[build] Created Windows archive: {archive}")
        return archive

    binary = DIST_DIR / "colab-monitor"
    if not binary.is_file():
        raise FileNotFoundError(f"Expected Linux binary missing: {binary}")
    archive = DIST_DIR / f"colab-monitor-linux-{arch}.tar.gz"
    if archive.exists():
        archive.unlink()
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(binary, arcname=binary.name)
    print(f"[build] Created Linux executable: {binary}")
    print(f"[build] Created Linux archive: {archive}")
    return archive


if __name__ == "__main__":
    build()
