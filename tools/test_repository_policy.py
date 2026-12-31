"""Exercise branch routes and filename checks without a GitHub connection."""

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if __package__:
    from . import repository_policy as policy
else:
    import repository_policy as policy


BASE = "b" * 40
REPO = "Tassel9/TaskMind"
FORK = "contributor/TaskMind"


def pr(target, source, repo=REPO):
    return {
        "base": {"ref": target, "repo": {"full_name": REPO}, "sha": BASE},
        "head": {"ref": source, "repo": {"full_name": repo}, "sha": "a" * 40},
    }


class Routes(unittest.TestCase):
    def test_stable_branch_only_accepts_trusted_promotions_and_hotfixes(self):
        for branch in ("dev", "hotfix/issue-97", "hotfix/邮件/修复"):
            policy.check_route(pr("main", branch))
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                policy.check_route(pr("main", branch, FORK))
        for branch in ("main", "Dev", "dev/topic", "feat/a", "release/v2", "hotfix/"):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                policy.check_route(pr("main", branch))

    def test_dev_supports_contributions_and_trusted_backmerges(self):
        policy.check_route(pr("dev", "main"))
        with self.assertRaises(ValueError):
            policy.check_route(pr("dev", "main", FORK))
        for repo in (REPO, FORK):
            for name in (
                "feat/add",
                "feature/feature",
                "fix/修复",
                "ci/check",
                "build/v2",
                "docs/guide",
                "test/agent",
                "refactor/server",
                "revert/123",
                "chore/version-v1.2.3",
                "perf/cache",
                "style/css",
                "release/v2.1.3",
                "dependabot/npm_and_yarn/desktop/vite-5.4.1",
            ):
                with self.subTest(repo=repo, name=name):
                    policy.check_route(pr("dev", name, repo))

    def test_bad_routes_and_invalid_refs(self):
        for name in (
            "fix",
            "feat/",
            "Feat/demo",
            "dev",
            "random/item",
            "verify/previous-run",
            "integration/temporary",
            "hotfix/issue",
            "docs//a",
            "fix/../bad",
            "feat/a ",
            "feat/.hidden",
            "fix/x.lock",
            "docs/a\nb",
            "ci/a\0b",
            "refs/heads/feat/a",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                policy.check_route(pr("dev", name))
        for target in ("feature/a", "Main", "refs/heads/dev"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                policy.check_route(pr(target, "feat/a"))


class Files(unittest.TestCase):
    def test_rejects_runtime_data_credentials_private_notes_and_installers(self):
        for path in (
            ".env",
            "backend/.env.local",
            "tests/fixtures/.env",
            "prod.env",
            "local/credentials.json",
            "local/secrets.json",
            "signing.PFX",
            "local/.env.example/secret",
            r"backend\.TaskMind\tasks\memo.md",
            "app/.oneagent/preferences",
            "project/个人数据/mail.txt",
            "data/用户.eml",
            "output/snapshot.json",
            "workspace/a.txt",
            "desktop/dist/main.js",
            "private.db",
            "job.SQLITE3-wal",
            "data.sqlite-journal",
            "user.log",
            "TaskMind-Setup-1.0.0.EXE",
            "app.msix",
            "installer.zip",
            "docs/knowledge/README.md",
            "TaskMind/Docs/Knowledge/个人.md",
        ):
            with self.subTest(path=path):
                self.assertTrue(policy.restricted(path))

    def test_public_examples_and_fixtures_are_allowed(self):
        for path in (
            "backend/.env.example",
            "workspace/.gitkeep",
            "backend/app/memory/profile.py",
            "backend/app/model_settings/secrets.py",
            "backend/tests/fixtures/sandbox_probe.c",
            "backend/tests/fixtures/fake_mcp_server.py",
            "docs/context-budget-1214.csv",
            "desktop/packaging/build_windows.py",
            "docs/personal-agent.md",
            "docs/knowledge-guide.md",
            "tools/test_repository_policy.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(policy.restricted(path))

    def test_diff_checks_new_paths_and_respects_null_delimiters(self):
        with (
            patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
            ),
            patch.object(
                subprocess, "check_output", return_value=b"a b.md\0new\nfile.exe\0"
            ) as diff,
            self.assertRaises(ValueError) as error,
        ):
            policy.check_files(BASE)
        diff.assert_called_once_with(
            [
                "git",
                "diff",
                "--name-only",
                "-z",
                BASE + "...HEAD",
                "--diff-filter=ACMR",
                "--",
            ],
            cwd=policy.ROOT,
        )
        self.assertIn(r"new\nfile.exe", str(error.exception))
        self.assertNotIn("a b.md", str(error.exception))

    def test_missing_or_untrusted_sha_never_reaches_diff(self):
        with (
            patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 1)
            ) as resolve,
            patch.object(subprocess, "check_output") as diff,
            redirect_stdout(io.StringIO()),
        ):
            for value in (None, 1, "", "0" * 40, "--help", "HEAD", "b" * 39, "b" * 41):
                policy.check_files(value)
            resolve.assert_not_called()
            policy.check_files(BASE)
            resolve.assert_called_once()
            diff.assert_not_called()


class Events(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.event = Path(folder.name) / "事件 文件.json"

    def run_event(self, event, payload):
        self.event.write_text(json.dumps(payload), encoding="utf-8")
        env = {"GITHUB_EVENT_NAME": event, "GITHUB_EVENT_PATH": str(self.event)}
        with (
            patch.dict(os.environ, env),
            patch.object(policy, "check_files") as files,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            status = policy.main()
        return status, files

    def test_pr_and_push_compare_the_correct_commits(self):
        data = {"pull_request": pr("main", "dev"), "before": "c" * 40}
        status, files = self.run_event("pull_request", data)
        self.assertEqual(status, 0)
        files.assert_called_once_with(BASE)
        data["pull_request"] = pr("main", "dev", FORK)
        status, files = self.run_event("push", data)
        self.assertEqual(status, 0)
        files.assert_called_once_with(data["before"])
        for name in ("workflow_dispatch", "schedule"):
            status, files = self.run_event(name, data)
            self.assertEqual(status, 0)
            files.assert_not_called()

    def test_cli_ignores_spoofed_environment_refs_and_fails_closed(self):
        env = {
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": str(self.event),
            "GITHUB_BASE_REF": "main",
            "GITHUB_HEAD_REF": "dev",
        }
        good = pr("main", "dev")
        good["base"]["sha"] = "0" * 40
        for record, expected in (
            (good, 0),
            (pr("main", "dev", FORK), 1),
            (pr("main", "docs/update"), 1),
            ({"base": good["base"], "head": {"ref": "dev", "repo": None}}, 1),
        ):
            self.event.write_text(
                json.dumps({"pull_request": record}), encoding="utf-8"
            )
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", policy.__file__],
                cwd=self.event.parent,
                env=env,
                capture_output=True,
                encoding="utf-8",
            )
            self.assertEqual(result.returncode, expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
