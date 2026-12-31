"""Assemble a self-contained x64 Electron client with a private CPython runtime."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from uninstall import write_uninstall

DESKTOP = Path(__file__).resolve().parents[1]
BACKEND = DESKTOP.parent / "backend"
OUT = DESKTOP.parent / "output" / "windows"
CACHE = OUT / "cache"
TOOLS = Path(os.environ["LOCALAPPDATA"]) / "electron-builder" / "Cache"
PYTHON = "python-3.13.5-embed-amd64.zip"
PYTHON_HASH = "7d2650fd9d1b9d002d4a315d5f354247fd6a44f30517c7ef577b08f57a0fb6d9"
ENCODINGS = {
    "cl100k_base": "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7",
    "o200k_base": "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d",
}
VERSION = json.loads((DESKTOP / "package.json").read_text("utf8"))["version"]


def audit_stage(stage: Path) -> None:
    """Fail closed on local state, credentials and accidental build caches."""
    blocked = {".taskmind", ".git", "__pycache__", "workspace", "sessions.token"}
    for item in stage.rglob("*"):
        name = item.name.casefold()
        if (
            name in blocked
            or name.startswith(".env")
            or item.suffix.lower() in {
                ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".log",
                ".token", ".pfx", ".key", ".p12", ".jsonl",
            }
            or item.is_symlink()
            or item.is_junction()
        ):
            raise RuntimeError(f"Unexpected package file: {item.relative_to(stage)}")


def cached(url: str, dest: Path, digest: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_file():
        with urllib.request.urlopen(url, timeout=120) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Invalid download for {dest.name}")
        dest.write_bytes(data)
    if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Corrupt cache: {dest.name}")
    return dest


def runtime(resources: Path):
    root = resources / "runtime"
    archive = cached(
        f"https://www.python.org/ftp/python/3.13.5/{PYTHON}",
        CACHE / PYTHON,
        PYTHON_HASH,
    )
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(root)
    (root / "python313._pth").write_text(
        "python313.zip\n.\n../backend\nLib/site-packages\nimport site\n", "ascii"
    )
    # Only wheel-owned files. Exclude local configuration, bytecode and tools.
    packages = BACKEND / ".venv" / "Lib" / "site-packages"
    dev = {"pip", "pytest", "pytest-asyncio", "ruff", "pluggy", "iniconfig", "pygments"}
    for dist in importlib.metadata.distributions(path=[str(packages)]):
        if dist.name.lower().replace("_", "-") in dev:
            continue
        for entry in dist.files or ():
            relative = Path(entry)
            if (
                ".." in relative.parts
                or relative.is_absolute()
                or "__pycache__" in relative.parts
                or {".agents", "demos", "examples", "samples", "tests"} & set(relative.parts[:-1])
                or relative.name in {"direct_url.json", "RECORD", "uv_cache.json"}
                or relative.suffix in {".pyc", ".chm"}
            ):
                continue
            src = packages / relative
            if src.is_file() and src.resolve().is_relative_to(packages.resolve()):
                dest = root / "Lib" / "site-packages" / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
    for name, digest in ENCODINGS.items():
        url = f"https://openaipublic.blob.core.windows.net/encodings/{name}.tiktoken"
        key = hashlib.sha1(url.encode()).hexdigest()  # tiktoken cache filename
        dest = resources / "encodings" / key
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(cached(url, CACHE / "encodings" / key, digest), dest)
    return root / "python.exe"


def stage_build():
    stage = Path(tempfile.mkdtemp(dir=OUT, prefix="build-")) / "TaskMind"
    electron = DESKTOP / "node_modules" / "electron" / "dist"
    shutil.copytree(electron, stage, ignore=shutil.ignore_patterns("default_app.asar"))
    exe = stage / "TaskMind.exe"
    (stage / "electron.exe").rename(exe)
    editor = TOOLS / "winCodeSign" / "winCodeSign-2.6.0" / "rcedit-x64.exe"
    subprocess.run([
        os.getenv("RCEDIT", str(editor)), str(exe),
        "--set-icon", str(DESKTOP / "design" / "taskmind.ico"),
        "--set-version-string", "ProductName", "TaskMind",
        "--set-version-string", "FileDescription", "TaskMind",
        "--set-version-string", "CompanyName", "TaskMind",
        "--set-version-string", "OriginalFilename", "TaskMind.exe",
        "--set-version-string", "InternalName", "TaskMind",
        "--set-file-version", VERSION, "--set-product-version", VERSION,
    ], check=True)
    res = stage / "resources"
    app = res / "app"
    for folder in ["dist", "dist-electron"]:
        shutil.copytree(DESKTOP / folder, app / folder)
    (app / "design").mkdir()
    for filename in ["taskmind.ico", "taskmind.png", "startup.html"]:
        shutil.copyfile(DESKTOP / "design" / filename, app / "design" / filename)
    manifest = {
        "name": "taskmind-client", "version": VERSION, "productName": "TaskMind",
        "main": "dist-electron/electron/main.js",
    }
    (app / "package.json").write_text(json.dumps(manifest), "utf8")
    # Build from a clean checkout. Never pick up untracked developer files.
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "app"], cwd=BACKEND,
    )
    for name in tracked.decode("utf8").split("\0"):
        src = BACKEND / name
        if src.is_file() and (src.suffix == ".py" or
                (name.startswith("app/skills/presets/") and src.suffix in {".txt", ".md"})):
            if src.is_symlink() or not src.resolve().is_relative_to(BACKEND.resolve()):
                raise RuntimeError("Unexpected source link")
            target = res / "backend" / src.relative_to(BACKEND)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
    python = runtime(res)
    audit_stage(stage)
    subprocess.run([
        str(python), "-B", "-I", "-c",
        "import app.application,win32cred,win32gui,win32ui,uiautomation,sqlite3,"
        "ssl,uvicorn,tiktoken;print('Embedded Python OK')",
    ], check=True, cwd=stage)
    return stage


def build_installer(stage: Path):
    audit_stage(stage)
    write_uninstall(stage, stage.parent / "uninstall.nsh")
    nsis = TOOLS / "nsis" / "nsis-3.0.4.1" / "makensis.exe"
    installer = OUT / f"TaskMind-Setup-{VERSION}-x64.exe"
    subprocess.run([
        os.getenv("MAKENSIS", str(nsis)), "/V2", "/INPUTCHARSET", "UTF8",
        f"/DSTAGE={stage}", f"/DOUTPUT={installer}", f"/DVERSION={VERSION}",
        "installer.nsi",
    ], cwd=Path(__file__).parent, check=True)
    with installer.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    (OUT / "SHA256SUMS.txt").write_text(
        f"{digest}  {installer.name}\n", encoding="ascii", newline="\n"
    )
    print(installer, installer.stat().st_size)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage-only", action="store_true")
    parser.add_argument("--installer-from", type=Path)
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["python", "tools/version.py", "check"], cwd=DESKTOP.parent, check=True
    )
    if args.installer_from:
        stage = args.installer_from.resolve()
    else:
        subprocess.run(["npm.cmd", "run", "build"], cwd=DESKTOP, check=True)
        stage = stage_build()
    print(stage, flush=True)
    if not args.stage_only:
        build_installer(stage)
