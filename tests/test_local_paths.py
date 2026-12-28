"""Only synthetic files. No system addresses, remote shares or account configuration."""

import os
import stat
from dataclasses import FrozenInstanceError

import pytest

from qqmail import local_paths
from qqmail.contracts import Attachment, MailError
from qqmail.files import MAX_ATTACHMENT_BYTES
from qqmail.local_paths import inspect_path


@pytest.fixture
def document(tmp_path):
    target = tmp_path / "会议 纪要.txt"
    target.write_bytes(b"synthetic")
    return target


def test_no_content_before_approval(document, monkeypatch):
    with monkeypatch.context() as patch:
        if os.name == "nt":
            patch.setattr(local_paths.win, "ReadFile", lambda *_: pytest.fail("early read"))
        else:
            patch.setattr(os, "fdopen", lambda *_: pytest.fail("early read"))
        item = inspect_path(str(document))
        assert (item.path, item.size, item.content_type) == (document, 9, "text/plain")
        assert str(document) not in repr(item)
        with pytest.raises(FrozenInstanceError):
            item.path = document
    assert item.read(9) == Attachment(document.name, "text/plain", b"synthetic")


def test_codex_output_and_empty_file(tmp_path):
    target = tmp_path / ".codex" / "visualizations" / "2026" / "图表.PDF"
    target.parent.mkdir(parents=True)
    target.touch()
    assert inspect_path(target.as_posix()).read(0) == Attachment(target.name, "application/pdf", b"")


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "relative.txt",
        "~/file.txt",
        "C:relative.txt",
        "https://example.invalid/file",
        "file:///file",
        "//example.invalid/share/file",
        r"\\example.invalid\share\file",
        r"\\?\C:\file",
        r"\\.\pipe\example",
        "/dev/null",
        "/proc/self/environ",
        "/etc/shadow",
    ],
)
def test_reject_nonlocal_or_special_paths_before_access(value, monkeypatch):
    monkeypatch.setattr(local_paths, "_access", lambda *_: pytest.fail("unexpected access"))
    with pytest.raises(MailError) as error:
        inspect_path(value)
    assert error.value.code == "unsafe_file"


@pytest.mark.parametrize(
    "name",
    [
        "../file.txt",
        "./document.pdf",
        "double//separators",
        "name:stream",
        "name::$DATA",
        "NUL.txt",
        "CON .txt",
        "LPT¹.txt",
        "report.pdf ",
        "report.",
        "a~1.txt",
        "x\x00.pdf",
        "x\r\nBcc",
        "a\u202etxt.exe",
        "a\u200b.pdf",
        "a?.pdf",
        "a*.pdf",
        "x／y.txt",
        ".ssh/id_rsa",
        ".codex/auth.json",
        ".codex/sessions/session.txt",
        ".env.local",
        ".git/config",
        "QQMailMCP/profile.json",
        "credentials.json",
        "id_ed25519",
        "private-key.txt",
        "secret.PEM.txt",
        "client.pfx",
        "backup.kdbx",
        "note.pdf.lnk",
        "photo.jpg.exe",
        "login data",
    ],
)
def test_reject_unsafe_names_before_access(tmp_path, name, monkeypatch):
    monkeypatch.setattr(local_paths, "_access", lambda *_: pytest.fail("unexpected access"))
    with pytest.raises(MailError) as error:
        inspect_path(tmp_path.as_posix() + "/" + name)
    assert error.value.code == "unsafe_file"
    assert str(tmp_path) not in str(error.value.public())


def test_missing_and_directory_are_not_files(tmp_path):
    for target in (tmp_path, tmp_path / "unavailable.txt"):
        with pytest.raises(MailError) as error:
            inspect_path(str(target))
        assert error.value.code in {"unsafe_file", "file_unavailable"}
        assert str(target) not in str(error.value.public())


def test_limit_applied_before_read(document, monkeypatch):
    item = inspect_path(str(document))
    with monkeypatch.context() as patch:
        patch.setattr(local_paths, "_access", lambda *_: pytest.fail("unexpected access"))
        for budget in (item.size - 1, -1, True, 9.5):
            with pytest.raises(MailError) as error:
                item.read(budget)
            assert error.value.code == "attachment_limit"
    with document.open("wb") as stream:
        stream.truncate(MAX_ATTACHMENT_BYTES + 1)
    with pytest.raises(MailError) as error:
        inspect_path(str(document))
    assert error.value.code == "attachment_limit"


@pytest.mark.parametrize("change", ["removed", "grown", "rewrite", "replaced", "hardlink"])
def test_recheck_identity_and_change_times(document, change, monkeypatch):
    item = inspect_path(str(document))
    before = document.stat()
    if change == "removed":
        document.unlink()
    elif change == "grown":
        document.write_bytes(b"more synthetic data")
    elif change == "hardlink":
        try:
            (document.parent / "second.txt").hardlink_to(document)
        except PermissionError:
            if os.name != "nt":
                raise
            # Some Windows sandboxes deny link creation. Exercise the same link-count guard.
            win = local_paths.win
            original = win.GetFileInformationByHandle

            def linked(handle):
                info = list(original(handle))
                info[7] = 2
                return tuple(info)

            monkeypatch.setattr(win, "GetFileInformationByHandle", linked)
        with pytest.raises(MailError):
            inspect_path(str(document))
    else:
        if change == "replaced":
            document.rename(document.parent / "original.txt")
        document.write_bytes(b"rewritten")
        os.utime(document, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(MailError) as error:
        item.read(item.size)
    assert error.value.code == "file_changed"
    assert str(document) not in str(error.value.public())


def test_recheck_ancestor_identity_even_if_file_is_moved_back(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    target = folder / "document.txt"
    target.write_bytes(b"synthetic")
    item = inspect_path(str(target))
    old = folder.rename(tmp_path / "old")
    folder.mkdir()
    (old / target.name).rename(target)
    with pytest.raises(MailError) as error:
        item.read(item.size)
    assert error.value.code == "file_changed"


def test_path_substitution_after_handle_read(document, monkeypatch):
    item = inspect_path(str(document))
    original = local_paths._access

    def replace_after_close(path, expected):
        result = original(path, expected)
        if expected is not None:
            path.rename(path.parent / "old.txt")
            path.write_bytes(b"synthetic")
        return result

    monkeypatch.setattr(local_paths, "_access", replace_after_close)
    with pytest.raises(MailError) as error:
        item.read(item.size)
    assert error.value.code == "file_changed"


@pytest.mark.parametrize("parent", [False, True])
def test_reject_symlinks_including_ancestors(document, parent):
    link = document.parent / "link"
    try:
        link.symlink_to(document.parent if parent else document, target_is_directory=parent)
    except OSError:
        pytest.skip("No symlink privilege")
    with pytest.raises(MailError):
        inspect_path(str(link / document.name if parent else link))


@pytest.mark.skipif(os.name == "nt", reason="POSIX named pipes")
def test_fifo_cannot_block_inspection(tmp_path):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    with pytest.raises(MailError):
        inspect_path(str(pipe))


@pytest.mark.skipif(os.name != "nt", reason="Windows drive types")
def test_reject_network_drive_without_opening(document, monkeypatch):
    win = local_paths.win
    monkeypatch.setattr(win, "GetDriveType", lambda _: 4)
    monkeypatch.setattr(win, "CreateFile", lambda *_: pytest.fail("unexpected open"))
    with pytest.raises(MailError) as error:
        inspect_path(str(document))
    assert error.value.code == "unsafe_file"


@pytest.mark.skipif(os.name != "nt", reason="Windows file attributes")
@pytest.mark.parametrize(
    ("tag", "extra", "allowed"),
    [
        (0xA0000003, 0, False),  # Junction
        (0xA000000C, 0, False),  # Symlink
        (0x9000001A, stat.FILE_ATTRIBUTE_OFFLINE, False),
        (0x9000001A, 0x400000, False),
        (0x9000001A, 0, True),
        (0x9000301A, 0, True),
    ],
)
def test_only_local_cloud_files_allowed(document, monkeypatch, tag, extra, allowed):
    win = local_paths.win
    original = win.GetFileInformationByHandle

    def info(handle):
        attributes, *rest = original(handle)
        return (attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT | extra, *rest)

    monkeypatch.setattr(win, "GetFileInformationByHandle", info)
    monkeypatch.setattr(win, "GetFileInformationByHandleEx", lambda *_: {"ReparseTag": tag})
    if allowed:
        assert inspect_path(str(document)).read(9).data == b"synthetic"
    else:
        with pytest.raises(MailError) as error:
            inspect_path(str(document))
        assert error.value.code == "unsafe_file"
