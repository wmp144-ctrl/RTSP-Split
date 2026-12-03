"""Filesystem locations used by the application (portable / frozen friendly)."""

from __future__ import annotations

import os
import shutil
import sys
import zipfile
from pathlib import Path

IS_WINDOWS = os.name == "nt"
APP_NAME = "RTSP Split"
VERSION = "1.1.0"


def bundle_dir() -> Path:
    """Folder that holds bundled resources (static files in a frozen build)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def app_dir() -> Path:
    """Writable folder next to the executable (config, runtime files, bin/)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def static_dir() -> Path:
    return bundle_dir() / "app" / "static"


def bin_dir() -> Path:
    return app_dir() / "bin" / ("win64" if IS_WINDOWS else "linux-x64")


def runtime_dir() -> Path:
    d = app_dir() / "runtime"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ensure_runtime(folder: Path | None = None) -> list[str]:
    """Unpack the compressed executables bundled in bin/<platform>/.

    GitHub rejects files larger than 100 MB, so ffmpeg / ffprobe / mediamtx are
    stored as .zip archives and expanded here on the first start. Returns the
    names of the files that were written.
    """
    target = folder or bin_dir()
    if not target.is_dir():
        return []
    written: list[str] = []
    for archive in sorted(target.glob("*.zip")):
        if not archive.stem.lower().startswith(("ffmpeg", "ffprobe", "mediamtx")):
            continue
        try:
            with zipfile.ZipFile(archive) as bundle:
                for info in bundle.infolist():
                    if info.is_dir():
                        continue
                    name = os.path.basename(info.filename)
                    if not name.lower().endswith((".exe", ".dll")):
                        continue
                    destination = target / name
                    if destination.is_file() and destination.stat().st_size == info.file_size:
                        continue
                    partial = target / (name + ".part")
                    with bundle.open(info) as source, open(partial, "wb") as output:
                        shutil.copyfileobj(source, output, 1024 * 1024)
                    os.replace(partial, destination)
                    written.append(name)
        except (OSError, zipfile.BadZipFile):
            for leftover in target.glob("*.part"):
                try:
                    leftover.unlink()
                except OSError:
                    pass
            continue
    return written
