"""Embed an exact uninstall list in NSIS instead of trusting files at runtime."""

from pathlib import Path


def write_uninstall(stage: Path, dest: Path) -> None:
    """Write uninstall.nsh outside the staged application directory."""
    stage = stage.resolve(strict=True)
    if dest.resolve().is_relative_to(stage) or not (stage / "TaskMind.exe").is_file():
        raise ValueError(
            "Expected a TaskMind application directory and an external manifest"
        )
    if (stage / "Uninstall.exe").exists():
        raise ValueError("Uninstall.exe is reserved for NSIS")

    files: list[str] = []
    folders: list[str] = []
    for path in sorted(stage.rglob("*")):
        if (
            path.is_symlink()
            or path.is_junction()
            or not (path.is_dir() or path.is_file())
        ):
            raise ValueError(f"Unsupported package entry: {path}")
        relative = str(path.relative_to(stage)).replace("/", "\\")
        if any(c in relative for c in '"*?:\r\n') or "${" in relative:
            raise ValueError(f"Invalid NSIS path: {relative}")
        (folders if path.is_dir() else files).append(relative.replace("$", "$$"))

    # Parent directories precede their children. Abort before following a junction
    # or another directory link placed inside the installed tree.
    lines = ["!macro CheckDirectories PREFIX"]
    for folder in folders:
        lines.append(f'  Push "$INSTDIR\\{folder}"')
        lines.append("  Call ${PREFIX}CheckDirectory")
    lines += ["!macroend", "", "!macro RemoveTaskMindFiles"]
    lines += [f'  Delete "$INSTDIR\\{file}"' for file in files]
    lines += ["!macroend", "", "!macro RemoveEmptyDirectories"]
    lines += [f'  RMDir "$INSTDIR\\{folder}"' for folder in reversed(folders)]
    lines += ["!macroend", ""]
    dest.write_text("\n".join(lines), encoding="utf-8-sig")
