"""工作区元数据跟进，使用临时目录和真实文件系统句柄。"""

import builtins
import io
import os
import stat
from datetime import UTC, datetime

import pytest

from app.connectors import workspace as ws
from app.connectors.store import ConnectorError


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        ".",
        "..",
        "dir/../target",
        "a/./b",
        "/tmp/a",
        r"\rooted",
        "C:relative",
        r"C:\outside",
        r"\\server\share",
        r"\\?\D:\outside",
        "a/../b",
        "a//b",
        "a/",
        "file:stream",
        "glob/*",
        "dir/?",
        "a\x00b",
        "a\nb",
        "name. ",
        "dir./file",
        "AUX.txt",
        "CON .txt",
        "LPT²",
        "sub/.Git/config",
        ".taskmind/data",
        ".env.dev",
        "GIT~1/config",
        "a" * 256,
        "\ud800",
        None,
    ],
)
def test_invalid_names_rejected_before_authorization(value):
    with pytest.raises(ValueError):
        ws.normalize_target(value)


def test_identity_binds_location_and_directory_but_not_contents(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    identity = ws.workspace_identity(root)
    (root / "fresh").touch()
    assert ws.workspace_identity(root) == identity
    moved = root.rename(tmp_path / "moved")
    assert ws.workspace_identity(moved) != identity
    root.mkdir()
    assert ws.workspace_identity(root) != identity
    assert str(tmp_path) not in identity
    with pytest.raises(ValueError):
        ws.workspace_identity(moved / "fresh")


async def test_real_nonempty_only_metadata_no_listing(tmp_path, monkeypatch):
    target = tmp_path / "资料" / "登记表.pdf"
    target.parent.mkdir()
    target.write_bytes(b"synthetic contents must never reach observation")
    os.utime(target, (1_700_000_000, 1_700_000_000))
    size = target.stat().st_size
    name = r"资料\登记表.pdf"
    assert ws.normalize_target(name) == "资料/登记表.pdf"

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected content access or directory listing")

    with monkeypatch.context() as guard:
        for obj, fn in [
            (builtins, "open"),
            (io, "open"),
            (os, "read"),
            (os, "write"),
            (os, "listdir"),
            (os, "scandir"),
        ]:
            guard.setattr(obj, fn, forbidden)
        result = await ws.observe_file(tmp_path, ws.workspace_identity(tmp_path), name)
    assert result["status"] == "satisfied"
    assert result["size_bytes"] == size
    assert datetime.fromisoformat(result["modified_at"]) == datetime.fromtimestamp(
        1_700_000_000, UTC
    )
    assert set(result) == {"status", "reason", "size_bytes", "modified_at"}
    assert "synthetic" not in str(result)
    assert str(tmp_path) not in str(result)
    assert target.stat().st_size == size


@pytest.mark.parametrize("case", ["wrong-folder", "temporary", "empty", "directory"])
async def test_does_not_guess_an_alternative_target(tmp_path, case):
    target = tmp_path / "requested" / "a.pdf"
    if case == "wrong-folder":
        (tmp_path / "a.pdf").write_bytes(b"different")
    else:
        target.parent.mkdir()
        if case == "temporary":
            target.with_suffix(".pdf.part").write_bytes(b"in progress")
        elif case == "empty":
            target.touch()
        else:
            target.mkdir()
    result = await ws.observe_file(
        tmp_path, ws.workspace_identity(tmp_path), "requested/a.pdf"
    )
    assert result["status"] == "unsatisfied"
    assert result["size_bytes"] == (0 if case == "empty" else None)


def _link_directory(path, destination):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(destination), str(path))
    else:
        path.symlink_to(destination, target_is_directory=True)


async def test_no_descent_through_directory_link(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    root = tmp_path / "root"
    outside.mkdir()
    root.mkdir()
    (outside / "private.pdf").write_bytes(b"private")
    _link_directory(root / "shortcut", outside)
    opened = []
    original = ws._open_metadata

    def trace(parent, part):
        opened.append(part)
        return original(parent, part)

    monkeypatch.setattr(ws, "_open_metadata", trace)
    with pytest.raises(ValueError):
        ws.workspace_identity(root / "shortcut")
    result = await ws.observe_file(
        root, ws.workspace_identity(root), "shortcut/private.pdf"
    )
    assert result["status"] == "unknown"
    assert "private.pdf" not in opened
    assert str(outside) not in str(result)


async def test_link_inserted_during_walk_is_never_followed(tmp_path, monkeypatch):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    child = root / "allowed" / "sub"
    child.mkdir(parents=True)
    outside.mkdir()
    (outside / "outside.pdf").write_bytes(b"outside")
    identity = ws.workspace_identity(root)
    original = ws._open_metadata
    swapped = False

    def swap(parent, part):
        nonlocal swapped
        assert part != "outside.pdf"
        if part == "sub" and not swapped:
            child.rename(child.with_name("old"))
            _link_directory(child, outside)
            swapped = True
        return original(parent, part)

    monkeypatch.setattr(ws, "_open_metadata", swap)
    result = await ws.observe_file(root, identity, "allowed/sub/outside.pdf")
    assert swapped
    assert result["status"] == "unknown"
    assert result["size_bytes"] is result["modified_at"] is None


async def test_hardlink_is_not_assumed_to_be_a_private_file(tmp_path):
    target = tmp_path / "outside"
    target.write_bytes(b"private")
    root = tmp_path / "root"
    root.mkdir()
    (root / "alias").hardlink_to(target)
    result = await ws.observe_file(root, ws.workspace_identity(root), "alias")
    assert result["status"] == "unknown"
    assert result["size_bytes"] is None


@pytest.mark.parametrize("case", ["root-moved", "changed-root", "denied", "invalid"])
async def test_no_leaf_lookup_without_verified_root(tmp_path, monkeypatch, case):
    root = tmp_path / "workspace"
    root.mkdir()
    identity = ws.workspace_identity(root)
    if case in {"root-moved", "changed-root"}:
        root.rename(tmp_path / "old")
        if case == "changed-root":
            root.mkdir()
    original = ws._open_metadata

    def guard(parent, part):
        if case == "denied":
            raise PermissionError(str(tmp_path))
        assert part != "target"
        return original(parent, part)

    monkeypatch.setattr(ws, "_open_metadata", guard)
    path = "../target" if case == "invalid" else "target"
    result = await ws.observe_file(root, identity, path)
    assert result["status"] == "unknown"
    assert result["size_bytes"] is result["modified_at"] is None
    assert str(tmp_path) not in str(result)


@pytest.mark.parametrize("case", ["append", "replace", "swap-parent", "unlink"])
async def test_change_between_samples_never_confirms(tmp_path, monkeypatch, case):
    target = tmp_path / "sub" / "target.pdf"
    target.parent.mkdir()
    target.write_bytes(b"hello")
    identity = ws.workspace_identity(tmp_path)
    original = ws._sample
    samples = []

    def change_after_first_sample(*args):
        result = original(*args)
        samples.append(result)
        if len(samples) == 1:
            if case == "append":
                with target.open("ab") as f:
                    f.write(b" now")
            elif case == "replace":
                other = tmp_path / "replacement"
                other.write_bytes(b"world")
                mtime = target.stat().st_mtime_ns
                os.utime(other, ns=(mtime, mtime))
                other.replace(target)
            elif case == "swap-parent":
                old = target.parent.rename(tmp_path / "old")
                target.parent.mkdir()
                (old / target.name).rename(target)  # 相同文件 ID，不同父目录。
            else:
                target.unlink()
        return result

    monkeypatch.setattr(ws, "_sample", change_after_first_sample)
    result = await ws.observe_file(tmp_path, identity, "sub/target.pdf")
    assert len(samples) == 2
    assert result["status"] == "unknown"
    assert result["size_bytes"] is result["modified_at"] is None


@pytest.mark.skipif(os.name != "posix", reason="Linux O_PATH")
async def test_does_not_open_fifo_or_follow_leaf_symlink(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    assert stat.S_ISFIFO((tmp_path / "pipe").stat().st_mode)
    (tmp_path / "link").symlink_to(tmp_path / "pipe")
    for name in ["pipe", "link"]:
        result = await ws.observe_file(tmp_path, ws.workspace_identity(tmp_path), name)
        assert result["status"] == "unknown"


@pytest.mark.parametrize("revoke_at", [1, 2])
async def test_guard_rechecked_before_each_lookup(tmp_path, monkeypatch, revoke_at):
    identity = ws.workspace_identity(tmp_path)
    calls = []
    original = ws._sample

    async def guard():
        calls.append("check")
        if calls.count("check") == revoke_at:
            raise ConnectorError("已撤销")

    def read(*args):
        calls.append("read")
        return original(*args)

    monkeypatch.setattr(ws, "_sample", read)
    with pytest.raises(ConnectorError, match="已撤销"):
        await ws.observe_file(tmp_path, identity, "form.pdf", guard=guard)
    assert calls == ["check", "read"] * (revoke_at - 1) + ["check"]
