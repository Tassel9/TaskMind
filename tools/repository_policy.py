"""Check GitHub pull-request routes and filenames introduced by a PR or push."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEV_PREFIXES = {
    "feat",
    "feature",
    "fix",
    "docs",
    "refactor",
    "test",
    "chore",
    "perf",
    "ci",
    "build",
    "revert",
    "style",
    "dependabot",
    "release",
}
LOCAL_DIRS = {
    ".taskmind",
    ".oneagent",
    ".venv",
    ".codex",
    ".codex-tmp",
    ".claude",
    ".ssh",
    "node_modules",
    "personal-data",
    "personal_data",
    "个人数据",
    "个人资料",
    "私有知识库",
}
PRIVATE_NAMES = {
    "credentials.json",
    "client_secret.json",
    "secrets.json",
    "token.json",
    "cookies.txt",
    "cookies.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
}
PRIVATE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".log",
    ".eml",
    ".mbox",
    ".pst",
    ".ost",
    ".exe",
    ".msi",
    ".msix",
    ".msixbundle",
    ".nupkg",
    ".dmg",
    ".pkg",
    ".deb",
    ".rpm",
    ".appimage",
    ".zip",
    ".7z",
    ".rar",
    ".tar.gz",
    ".tgz",
)


def check_route(pr):
    """Trust the refs and repository identities in the event, never PR labels."""
    base, head = pr["base"], pr["head"]
    target, source = base["ref"], head["ref"]
    origin, fork = base["repo"]["full_name"], head["repo"]["full_name"]
    if not all(isinstance(x, str) and x for x in (target, source, origin, fork)):
        raise ValueError("PR 缺少目标分支、来源分支或仓库标识")
    if not all(re.fullmatch(r"[^/\s]+/[^/\s]+", x) for x in (origin, fork)):
        raise ValueError("PR 仓库标识无效")
    same = origin == fork
    prefix, _, name = source.partition("/")
    if name and (
        not any(c.isalnum() for c in name)
        or "\0" in source
        or subprocess.run(
            ["git", "check-ref-format", f"refs/heads/{source}"], cwd=ROOT
        ).returncode
    ):
        raise ValueError("PR 来源分支名称无效")
    if target == "main":
        if same and (source == "dev" or (prefix == "hotfix" and name)):
            return
        raise ValueError("main 只接受同仓库的 dev 或 hotfix/<名称>")
    if target == "dev":
        if (same and source == "main") or (prefix in DEV_PREFIXES and name):
            return
        raise ValueError("dev 接受同仓库的 main 回合或带类型前缀的工作分支")
    raise ValueError("PR 目标分支必须为 main 或 dev")


def restricted(path):
    """Check paths only. No file contents, credential values or git history scans."""
    parts = [s.rstrip(" .") for s in path.replace("\\", "/").casefold().split("/")]
    file = parts[-1]
    if set(parts) & LOCAL_DIRS:
        return True
    if ("docs", "knowledge") in zip(parts, parts[1:]):
        return True
    if parts[0] in {"workspace", "output"} and parts != ["workspace", ".gitkeep"]:
        return True
    if parts[:2] in (["desktop", "dist"], ["desktop", "dist-electron"]):
        return True
    for index, part in enumerate(parts):
        if part == ".env.example" and index == len(parts) - 1:
            continue
        if part.endswith(".env") or ".env." in part:
            return True
    return (
        file in PRIVATE_NAMES
        or file.endswith(PRIVATE_SUFFIXES)
        or bool(re.search(r"\.(?:db|sqlite|sqlite3)(?:-wal|-shm|-journal)?$", file))
    )


def check_files(base):
    if (
        not isinstance(base, str)
        or not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", base)
        or not base.strip("0")
    ):
        print("没有可比较的基线 SHA，跳过文件名检查。")
        return
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{base}^{{commit}}"],
        cwd=ROOT,
        stderr=subprocess.DEVNULL,
    )
    if exists.returncode:
        print("本地缺少基线提交，跳过文件名检查。")
        return
    names = (
        subprocess.check_output(
            [
                "git",
                "diff",
                "--name-only",
                "-z",
                f"{base}...HEAD",
                "--diff-filter=ACMR",
                "--",
            ],
            cwd=ROOT,
        )
        .decode("utf-8", "surrogateescape")
        .split("\0")
    )
    blocked = [path for path in names if path and restricted(path)]
    if blocked:
        # Escape control characters, including newlines in Git filenames.
        raise ValueError("变更包含本机数据、凭据或发布产物 " + json.dumps(blocked))
    print(f"已检查 {sum(bool(path) for path in names)} 个变更文件名。")


def main():
    event = os.environ.get("GITHUB_EVENT_NAME")
    if event not in {"pull_request", "push"}:
        print("当前事件无需执行 PR 路线或变更文件名检查。")
        return 0
    try:
        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        if event == "pull_request":
            pr = payload["pull_request"]
            check_route(pr)
            print("PR 路线检查通过。")
            check_files(pr["base"].get("sha"))
        elif not payload.get("deleted"):
            check_files(payload.get("before"))
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"仓库规范检查失败，{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
