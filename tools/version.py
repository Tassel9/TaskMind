"""Check, prepare and describe TaskMind releases using the standard library."""

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "desktop/package.json"
LOCK = "desktop/package-lock.json"
HOST = "backend/app/server/version.py"
LOG = "CHANGELOG.md"
FILES = ("VERSION", PACKAGE, LOCK, HOST, LOG)
SEMVER = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
HOST_VERSION = re.compile(
    r"""(?m)^__version__[ \t]*=[ \t]*(["'])([^"'\r\n]+)\1[ \t]*\r?$"""
)
HEADING = re.compile(r"(?m)^## \[([^\]\n]+)\]([^\n]*)$")


def parts(version):
    if not SEMVER.fullmatch(version):
        raise ValueError("版本号必须为 X.Y.Z，不含前缀、前导零或预发布标记")
    return tuple(map(int, version.split(".")))


def sections(log, current):
    headings = list(HEADING.finditer(log))
    if len(headings) < 2 or headings[0].group(0) != "## [Unreleased]":
        raise ValueError(f"{LOG} 需要以 ## [Unreleased] 和当前版本开头")
    if headings[1][1] != current:
        raise ValueError(f"{LOG} 最新发布版本应为 {current}")
    previous = None
    for heading in headings[1:]:
        number = parts(heading[1])
        if previous is not None and number >= previous:
            raise ValueError(f"{LOG} 发布版本必须从新到旧排列，不能重复")
        previous = number
        if not re.fullmatch(r" - [0-9]{4}-[0-9]{2}-[0-9]{2}", heading[2]):
            raise ValueError(f"{LOG} 日期格式应为 ## [{heading[1]}] - YYYY-MM-DD")
        date.fromisoformat(heading[2][3:])
    stop = headings[2].start() if len(headings) > 2 else len(log)
    notes = log[headings[1].end() : stop].strip()
    if not notes:
        raise ValueError(f"{LOG} 中 {current} 的发布说明为空")
    return headings[0].end(), headings[1].start(), notes


def check(files, tag=None):
    current = files["VERSION"].removesuffix("\n").removesuffix("\r")
    parts(current)
    if tag is not None and tag != f"v{current}":
        raise ValueError(f"Git 标签应为 v{current}")
    for name in (PACKAGE, LOCK):
        doc = json.loads(files[name])
        if doc.get("version") != current:
            raise ValueError(f"{name} 的 version 应为 {current}")
        if name == LOCK and doc["packages"][""].get("version") != current:
            raise ValueError(f'{LOCK} 的 packages[""].version 应为 {current}')
    versions = [match[2] for match in HOST_VERSION.finditer(files[HOST])]
    if versions != [current]:
        raise ValueError(f"{HOST} 的 __version__ 应为 {current}")
    return current, sections(files[LOG].replace("\r\n", "\n"), current)


def replace_json(text, old, new, lock):
    # npm writes the two root versions first. Check the complete parsed result
    # so a reordered lockfile can never silently change a dependency instead.
    expected = json.loads(text)
    expected["version"] = new
    if lock:
        expected["packages"][""]["version"] = new
    result = re.sub(
        rf'("version"\s*:\s*"){re.escape(old)}"',
        lambda match: match[1] + new + '"',
        text,
        count=2 if lock else 1,
    )
    if json.loads(result) != expected:
        raise ValueError("无法定位 npm 根版本号，已停止以保留依赖版本和格式")
    return result


def bump(files, kind, notes_file):
    old, (start, stop, _) = check(files)
    index = ("major", "minor", "patch").index(kind)
    numbers = list(parts(old))
    numbers[index] += 1
    numbers[index + 1 :] = [0] * (2 - index)
    new = ".".join(map(str, numbers))
    log = files[LOG].replace("\r\n", "\n")
    pending = log[start:stop].strip()
    body = notes_file.read_text(encoding="utf-8-sig").strip() if notes_file else pending
    if not body or HEADING.search(body):
        raise ValueError(
            "请在 Unreleased 或 --notes-file 中提供非空的发布正文，省去版本标题"
        )
    keep = pending + "\n\n" if notes_file and pending else ""
    log = (
        f"{log[:start]}\n\n{keep}## [{new}] - {date.today()}\n\n{body}\n\n{log[stop:]}"
    )
    updated = {
        "VERSION": new + ("\r\n" if "\r\n" in files["VERSION"] else "\n"),
        PACKAGE: replace_json(files[PACKAGE], old, new, False),
        LOCK: replace_json(files[LOCK], old, new, True),
        HOST: HOST_VERSION.sub(lambda m: m[0].replace(old, new), files[HOST]),
        LOG: log.replace("\n", "\r\n") if "\r\n" in files[LOG] else log,
    }
    check(updated)
    return updated


def main():
    parser = argparse.ArgumentParser(description="TaskMind 版本检查与发布说明")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check").add_argument("--tag")
    commands.add_parser("notes").add_argument("--output", type=Path, required=True)
    prepare = commands.add_parser("bump")
    prepare.add_argument("kind", choices=("patch", "minor", "major"))
    prepare.add_argument("--notes-file", type=Path)
    args = parser.parse_args()
    try:
        files = {name: (ROOT / name).read_bytes().decode("utf-8") for name in FILES}
        if args.command == "check":
            print(check(files, args.tag)[0])
        elif args.command == "notes":
            _, (_, _, notes) = check(files)
            if args.output.resolve() in {(ROOT / name).resolve() for name in FILES}:
                raise ValueError("发布说明输出文件不能覆盖项目版本文件")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_bytes((notes + "\n").encode("utf-8"))
        else:
            updated = bump(files, args.kind, args.notes_file)
            for name, content in updated.items():
                (ROOT / name).write_bytes(content.encode("utf-8"))
            print(updated["VERSION"].strip())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"版本检查失败，{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
