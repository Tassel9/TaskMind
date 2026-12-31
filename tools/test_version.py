"""Run the release CLI on disposable repositories, including Windows line endings."""

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "项目 目录"
        self.script = self.root / "tools/version.py"
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).with_name("version.py"), self.script)
        self.package = self.root / "desktop/package.json"
        self.lock = self.root / "desktop/package-lock.json"
        self.host = self.root / "backend/app/server/version.py"
        self.version = self.root / "VERSION"
        self.log = self.root / "CHANGELOG.md"
        self.package.parent.mkdir()
        self.host.parent.mkdir(parents=True)
        self.version.write_bytes(b"1.2.3\r\n")
        self.package.write_bytes(b'{"name":"desktop","version":"1.2.3"}\r\n')
        self.host.write_bytes(b'__version__ = "1.2.3"\r\n')
        self.lock.write_bytes(
            b'{\r\n\t"version": "1.2.3", "packages": {\r\n'
            b'\t\t"": {"version" : "1.2.3"},\r\n'
            b'\t\t"node_modules/pkg": {"version": "1.2.3"}\r\n\t}\r\n}\r\n'
        )
        self.log.write_bytes(
            "# 更新日志\r\n\r\n## [Unreleased]\r\n\r\n- 待发布\r\n\r\n"
            "## [1.2.3] - 2026-01-01\r\n\r\n### 改进\r\n\r\n- 当前版本\r\n\r\n"
            "## [1.2.2] - 2025-12-29\r\n\r\n- 历史版本\r\n".encode()
        )

    def cli(self, *args, success=True):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", self.script, *args],
            cwd=self.root,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0 if success else 1, proc.stderr)
        return proc.stdout.strip()

    def test_tag_and_notes_only_include_current_release(self):
        self.assertEqual(self.cli("check", "--tag", "v1.2.3"), "1.2.3")
        for tag in ("1.2.3", "v1.2.4", "v01.2.3", "v1.2.3-beta"):
            self.cli("check", "--tag", tag, success=False)
        target = self.root / "结果/发布 说明.md"
        self.cli("notes", "--output", target)
        self.assertEqual(target.read_bytes(), "### 改进\n\n- 当前版本\n".encode())
        self.cli("notes", "--output", self.log, success=False)

    def test_all_version_fields_are_checked_before_any_writes(self):
        files = [self.version, self.package, self.lock, self.host, self.log]
        for file, marker in [
            *((f, b"1.2.3") for f in files),
            (self.lock, b'"version" : "1.2.3"'),
        ]:
            with self.subTest(file=file.name, marker=marker):
                original = file.read_bytes()
                invalid = marker.replace(b"1.2.3", b"1.2.9")
                file.write_bytes(original.replace(marker, invalid, 1))
                before = [p.read_bytes() for p in files]
                self.cli("check", success=False)
                self.cli("bump", "patch", success=False)
                self.assertEqual([p.read_bytes() for p in files], before)
                file.write_bytes(original)

    def test_patch_preserves_lock_format_dependencies_and_changelog(self):
        lock = self.lock.read_bytes()
        self.assertEqual(self.cli("bump", "patch"), "1.2.4")
        self.cli("check", "--tag", "v1.2.4")
        self.assertEqual(self.version.read_bytes(), b"1.2.4\r\n")
        self.assertEqual(self.lock.read_bytes(), lock.replace(b"1.2.3", b"1.2.4", 2))
        self.assertEqual(self.host.read_bytes(), b'__version__ = "1.2.4"\r\n')
        self.assertEqual(json.loads(self.package.read_bytes())["version"], "1.2.4")
        self.assertIn(b"## [Unreleased]\r\n\r\n## [1.2.4]", self.log.read_bytes())
        self.assertIn("历史版本", self.log.read_text("utf-8"))
        self.cli("notes", "--output", "notes.md")
        self.assertEqual((self.root / "notes.md").read_bytes(), "- 待发布\n".encode())
        self.cli("bump", "minor", success=False)

    def test_notes_file_and_reset_of_lower_digits(self):
        notes = self.root / "更新.md"
        notes.write_bytes("### 新功能\r\n\r\n- 第一项\r\n".encode("utf-8-sig"))
        self.assertEqual(self.cli("bump", "minor", "--notes-file", notes), "1.3.0")
        self.cli("notes", "--output", "notes.md")
        self.assertEqual(
            (self.root / "notes.md").read_bytes(), "### 新功能\n\n- 第一项\n".encode()
        )
        self.assertEqual(self.cli("bump", "major"), "2.0.0")
        self.cli("check", "--tag", "v2.0.0")
        self.assertEqual(self.log.read_text("utf-8").count("- 待发布"), 1)

    def test_invalid_notes_and_duplicate_releases_are_rejected(self):
        original = self.log.read_bytes()
        for body in ("  \n", "## [1.2.4] - 2026-01-02\n\n- 重复标题"):
            notes = self.root / "notes.md"
            notes.write_bytes(body.encode())
            self.cli("bump", "minor", "--notes-file", notes, success=False)
            self.assertEqual(self.log.read_bytes(), original)
        self.log.write_bytes(original.replace(b"[1.2.2]", b"[1.2.3]"))
        self.cli("check", success=False)


if __name__ == "__main__":
    unittest.main()
