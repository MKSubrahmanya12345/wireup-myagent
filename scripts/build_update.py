#!/usr/bin/env python3
"""Build an in-app update bundle and its release manifest.

The bundle contains only code-bearing files (frontend dist, backend source,
agent source, and the Electron asar). It never contains user projects, the
Python environment, Arduino cores, or .env secrets. The installer is therefore
a one-time download: subsequent releases ship small update bundles that the
installed app applies itself.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import pathlib
import stat
import tarfile
import zipfile

DEFAULT_REPO = "MKSubrahmanya12345/wireup-myagent"

INCLUDE = [
    "app/resources/app.asar",
    "app/resources/app/frontend",
    "app/resources/app/backend",
    "app/resources/app/langgraph-agent",
    "python/backend",
    "python/langgraph-agent",
    "python/frontend/public",
]

SKIP_DIR_NAMES = {"__pycache__", ".git", ".pytest_cache", "data"}
SKIP_FILE_NAMES = {".env", ".DS_Store"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".log")


def should_skip(relative: str) -> bool:
    parts = pathlib.PurePosixPath(relative).parts
    if any(part in SKIP_DIR_NAMES for part in parts):
        return True
    if any(part in SKIP_FILE_NAMES for part in parts):
        return True
    return relative.endswith(SKIP_SUFFIXES)


def collect(stage: pathlib.Path) -> list[tuple[pathlib.Path, str]]:
    files: list[tuple[pathlib.Path, str]] = []
    for item in INCLUDE:
        source = stage / item
        if source.is_file():
            if not should_skip(item):
                files.append((source, item))
        elif source.is_dir():
            for path in sorted(source.rglob("*")):
                if not path.is_file():
                    continue
                relative = f"{item}/{path.relative_to(source).as_posix()}"
                if should_skip(relative):
                    continue
                files.append((path, relative))
    if not files:
        raise SystemExit(f"No update files found under {stage}. Check --stage.")
    return files


def write_tar(files: list[tuple[pathlib.Path, str]], destination: pathlib.Path) -> None:
    with tarfile.open(destination, "w:gz") as archive:
        for source, relative in files:
            info = archive.gettarinfo(str(source), arcname=relative)
            info.mode = stat.S_IMODE(source.stat().st_mode)
            with source.open("rb") as handle:
                archive.addfile(info, handle)


def write_zip(files: list[tuple[pathlib.Path, str]], destination: pathlib.Path) -> None:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for source, relative in files:
            archive.write(source, relative)


def sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=["linux", "windows", "darwin"])
    parser.add_argument("--version", required=True, help="Application version, e.g. 0.1.22")
    parser.add_argument("--stage", required=True, type=pathlib.Path, help="Installer payload staging directory")
    parser.add_argument("--out", required=True, type=pathlib.Path, help="Release output directory")
    parser.add_argument("--tag", default="", help="Release tag used in asset URLs (default: vVERSION)")
    parser.add_argument("--repo", default=os.environ.get("WIREUP_REPO", DEFAULT_REPO))
    args = parser.parse_args()

    stage = args.stage.resolve()
    out = args.out.resolve()
    if not stage.is_dir():
        raise SystemExit(f"Stage directory does not exist: {stage}")
    out.mkdir(parents=True, exist_ok=True)

    extension = "zip" if args.platform == "windows" else "tar.gz"
    archive_name = f"wireup-update-{args.platform}.{extension}"
    archive = out / archive_name
    files = collect(stage)
    if args.platform == "windows":
        write_zip(files, archive)
    else:
        write_tar(files, archive)

    tag = args.tag or os.environ.get("WIREUP_RELEASE_TAG") or f"v{args.version}"
    manifest = {
        "version": args.version,
        "platform": args.platform,
        "publishedAt": _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "components": ["frontend", "backend", "agent", "app-shell"],
        "artifact": {
            "fileName": archive_name,
            "url": f"https://github.com/{args.repo}/releases/download/{tag}/{archive_name}",
            "sha256": sha256(archive),
            "size": archive.stat().st_size,
        },
    }
    manifest_path = out / f"update-manifest-{args.platform}.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"Update bundle: {archive} ({archive.stat().st_size} bytes)")
    print(f"Update manifest: {manifest_path}")


if __name__ == "__main__":
    main()
