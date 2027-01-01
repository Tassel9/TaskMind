"""Trusted interpreter selection. No PATH lookup or ambient user packages."""

import hashlib
import io
import os
import sys
import zipfile
from functools import lru_cache
from pathlib import Path

from .errors import SandboxPolicyError, SandboxUnavailableError


def interpreter(runtime: str, code: str, workspace: Path):
    if os.name != "nt" or runtime not in ("python", "node"):
        raise SandboxUnavailableError("unsupported sandbox runtime")
    if len(code.encode("utf-8")) > 16_384 or "\0" in code:
        raise SandboxPolicyError("invalid inline script")
    if runtime == "python":
        program = Path(sys.base_prefix) / "python.exe"
        args = ("-I", "-B", "-S", "-X", "utf8", "-c", code)
    else:
        root = os.environ.get("ProgramFiles", "")
        program = Path(root) / "nodejs" / "node.exe"
        args = ("--no-addons", "--eval", code)
    if not program.is_absolute() or not program.is_file():
        raise SandboxUnavailableError("trusted runtime unavailable")
    binary = program.resolve(strict=True)
    if binary.is_relative_to(workspace) or binary.name.lower() != program.name:
        raise SandboxPolicyError("runtime must be installed outside the workspace")
    return str(binary), args


def _stdlib(prefix: Path, version: str):
    library = prefix / "Lib"
    names = set(sys.stdlib_module_names) | {"_collections_abc", "_weakrefset"}
    packages = ("collections", "encodings", "json", "re", "importlib")
    embedded = prefix / (version + ".zip")
    if not (library / "encodings" / "__init__.py").is_file() and embedded.is_file():
        # The packaged desktop uses the CPython embeddable distribution.
        # Rebuild the same subset from bytecode without extracting the archive.
        if embedded.resolve().parent != prefix:
            raise SandboxPolicyError("unexpected Python archive path")
        with zipfile.ZipFile(embedded) as source:
            for name in sorted(source.namelist()):
                package, _, file = name.rpartition("/")
                stem = file.removesuffix(".pyc")
                if (
                    file.endswith(".pyc") and stem.isidentifier()
                    and (package in packages or (not package and stem in names))
                    and not name.startswith("/")
                ):
                    yield name, source.read(name)
        return
    modules = [library / (n + ".py") for n in sorted(names)]
    for package in packages:
        modules.extend(sorted((library / package).glob("*.py")))
    for path in modules:
        if path.is_file():
            if not path.resolve().is_relative_to(library):
                raise SandboxPolicyError("unexpected Python library path")
            yield path.relative_to(library).as_posix(), path.read_bytes()


@lru_cache(maxsize=1)
def _python_files() -> tuple[tuple[str, bytes], ...]:
    # The Host's interpreter installation is trusted. Copy a small standard
    # library, never site-packages, .pth hooks, user modules or environment.
    prefix = Path(sys.base_prefix).resolve()
    version = f"python{sys.version_info.major}{sys.version_info.minor}"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in _stdlib(prefix, version):
            bundle.writestr(zipfile.ZipInfo(name), data)
        if not {"encodings/__init__.py", "encodings/__init__.pyc"}.intersection(
            bundle.namelist()
        ):
            raise SandboxUnavailableError("Python standard library unavailable")
    files = [
        (version + ".zip", archive.getvalue()),
        (version + "._pth", (version + ".zip\n.\n").encode("ascii")),
    ]
    for dll in (version + ".dll", "vcruntime140.dll", "vcruntime140_1.dll", "zlib.dll"):
        source = prefix / dll
        if source.exists() or dll.startswith("python"):
            files.append((dll, source.read_bytes()))
    return tuple(files)


@lru_cache(maxsize=1)
def python_version() -> str:
    digest = hashlib.sha256()
    for name, content in _python_files():
        digest.update(name.encode("ascii") + b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def stage_runtime(folder: Path, version: str):
    if version != python_version():
        raise SandboxPolicyError("Python image changed")
    for name, content in _python_files():
        with (folder / name).open("xb") as target:
            target.write(content)
