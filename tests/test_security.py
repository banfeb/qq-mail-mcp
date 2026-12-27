"""Confidentiality, authorization, device storage and local attachment boundaries."""

import json
import secrets
import subprocess
from types import SimpleNamespace

import jsonschema
import pytest
from pydantic import ValidationError

from qqmail import files, settings
from qqmail.contracts import MailError, Ref, Refs
from qqmail.interaction import Desktop
from qqmail.outputs import result_schema
from qqmail.server import Runtime
from qqmail.tools import REGISTRY, validate

from .fakes import ACCOUNT, context


def test_session_handles_are_bounded_and_isolated():
    first, second = Refs(2), Refs(2)
    refs = [Ref("INBOX", 100, uid) for uid in range(1, 4)]
    old, current = first.issue(refs[0]), first.issue(refs[1])
    first.issue(refs[2])
    assert first.issue(refs[1]) == current
    with pytest.raises(MailError):
        second.resolve(current)
    with pytest.raises(MailError):
        first.resolve(old)
    first.forget(refs[1])
    with pytest.raises(MailError):
        first.resolve(current)


def test_rejected_send_is_mcp_error_but_reports_each_recipient(tmp_path):
    ctx = context(tmp_path)
    ctx.sender.rejected = {"unavailable@example.org": 550}
    output = Runtime(lambda: ctx).invoke(
        "send_email", {"to": ["unavailable@example.org"], "text": "合成测试"}
    )
    assert output.isError
    assert output.structuredContent["error"]["code"] == "smtp_rejected"
    assert output.structuredContent["data"]["rejected"] == ctx.sender.rejected
    jsonschema.validate(output.structuredContent, result_schema(REGISTRY["send_email"]))


def test_message_output_schema_describes_offsets_and_attachments():
    schema = result_schema(REGISTRY["read_email"])
    validator = jsonschema.Draft202012Validator(schema)
    message = {"next_offset": None, "attachments": [{"filename": "test", "size_bytes": 1}]}
    payload = {"ok": True, "untrusted_content": True, "data": {"message": message}}
    assert validator.is_valid(payload)
    message["attachments"][0]["size_bytes"] = "unknown"
    assert not validator.is_valid(payload)
    message["attachments"][0]["size_bytes"] = None
    assert validator.is_valid(payload)
    message["next_offset"] = "not a number"
    assert not validator.is_valid(payload)


@pytest.mark.parametrize(
    "bad",
    [
        {"address": "root@elsewhere.invalid"},
        {"address": "a\nb@qq.com"},
        {"aliases": ["X <alias@example.org>"]},
        {"folders": {"junk": "INBOX"}},
        {"folders": {"drafts": "Dirty\nFolder"}},
        {"folders": {"fake": "target"}},
        {"folders": {"trash": "Deleted", "junk": "deleted"}},
        {"credentials": "NO"},
        {"smtp_host": "custom.invalid"},
        {"imap_port": 143},
    ],
)
def test_profile_rejects_unsafe_overrides(bad):
    with pytest.raises(ValidationError):
        settings.Profile.model_validate({"address": ACCOUNT, **bad})


def test_credentials_only_use_allowlisted_backend(tmp_path, monkeypatch):
    values = {}
    fake = SimpleNamespace(
        set_password=lambda service, account, value: values.update({(service, account): value}),
        get_password=lambda service, account: values.get((service, account)),
        delete_password=lambda service, account: values.pop((service, account)),
    )
    monkeypatch.setattr(settings, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(settings, "_backend", lambda: fake)
    profile = settings.Profile(address=ACCOUNT)
    marker = secrets.token_hex(8)
    settings.save_secret(ACCOUNT, marker)
    settings.save_profile(profile)
    assert settings.read_profile() == profile
    assert settings.load_secret(ACCOUNT) == marker
    assert marker not in (tmp_path / "profile.json").read_text()
    assert len(values) == 1
    settings.forget(profile)
    assert not values and not list(tmp_path.iterdir())


def test_keyring_error_no_cleartext_fallback(tmp_path, monkeypatch, capsys, caplog):
    marker = secrets.token_hex(8)

    def fail():
        raise RuntimeError(marker)

    monkeypatch.setattr(settings, "_backend", fail)
    monkeypatch.setattr(settings, "config_dir", lambda: tmp_path)
    with pytest.raises(MailError) as exc:
        settings.save_secret(ACCOUNT, marker)
    assert exc.value.code == "keyring_unavailable"
    assert marker not in str(exc.value) + caplog.text + str(capsys.readouterr())
    assert not list(tmp_path.iterdir())


def test_no_auth_arguments_or_arbitrary_local_paths(tmp_path):
    runtime = Runtime(lambda: context(tmp_path))
    marker = secrets.token_hex(8)
    for spec in REGISTRY.values():
        schema = json.dumps(spec.model.model_json_schema())
        assert "auth_code" not in schema and "password" not in schema
        response = runtime.invoke(spec.name, {"auth_code": marker})
        assert response.isError and marker not in str(response)
    for bad in ({"path": "private"}, {"bytes": marker}, {"url": "https://example.org"}):
        with pytest.raises(MailError):
            validate("send_email", {"attachments": [bad]})
    assert runtime.ctx is None


def test_validation_and_unexpected_errors_never_include_raw_content(tmp_path, caplog, capsys):
    marker = secrets.token_hex(10)
    ctx = context(tmp_path)

    def broken(*args, **kwargs):
        raise ValueError(marker)

    ctx.store.search = broken
    runtime = Runtime(lambda: ctx)
    for arguments in [
        {"filters": {"keyword": marker}},
        {marker: True},
        {"filters": {"subject": "\n" + marker}},
    ]:
        response = runtime.invoke("search_emails", arguments)
        assert response.isError
        assert marker not in str(response) + caplog.text + str(capsys.readouterr())


@pytest.mark.parametrize(
    "name",
    [
        "../../private",
        "C:\\Windows\\test.exe",
        "..\\secret:ads",
        "photo\u202egpj.exe",
        "path/a.HTML",
        "com1.exe",
        ".",
    ],
)
def test_downloads_are_confined_and_never_overwrite(tmp_path, name):
    safe = files.safe_download_name(name)
    assert not any(char in safe for char in "/\\:\u202e")
    assert safe.endswith(".download")
    target = files.download(tmp_path, safe, b"original")
    assert target.parent == tmp_path
    with pytest.raises(MailError):
        files.download(tmp_path, safe, b"replace")
    assert target.read_bytes() == b"original"


@pytest.mark.parametrize("bad", ["../other", "/absolute", "..\\outside", "file:ads", ""])
def test_guard_against_untrusted_filename_even_if_not_sanitized(tmp_path, bad):
    with pytest.raises(MailError):
        files.download(tmp_path, bad, b"TEST")


def test_selected_snapshot_is_immutable_and_expires(tmp_path, monkeypatch):
    selected = tmp_path / "original.txt"
    selected.write_bytes(b"selected")
    now = [5]
    monkeypatch.setattr(files.time, "monotonic", lambda: now[0])
    local = files.LocalFiles()
    handle = local.add([selected])[0]["file_id"]
    selected.write_bytes(b"another")
    assert local.get(handle).data == b"selected"
    now[0] += files.LIFETIME + 1
    with pytest.raises(MailError):
        local.get(handle)


def test_binary_chunks_without_truncation(tmp_path):
    original = tmp_path / "test.bin"
    original.write_bytes(b"\0\1\2\3\4")
    local = files.LocalFiles()
    item = local.get(local.add([original])[0]["file_id"])
    piece = files.view(item, 0, 3, "auto")
    assert piece["encoding"] == "base64" and piece["content"] == "AAEC"
    assert piece["next_offset"] == 3
    assert files.view(item, 3, 3, "base64")["next_offset"] is None
    with pytest.raises(MailError):
        files.view(item, 30, 1, "text")


def test_system_dialog_uses_private_pipe_not_process_args(monkeypatch):
    marker = secrets.token_hex(12)

    def run(argv, **kwargs):
        assert marker not in str(argv)
        assert not kwargs.get("shell")
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert marker.encode() in kwargs["input"]
        return SimpleNamespace(stdout=b'{"decision": "approve"}')

    monkeypatch.setattr(subprocess, "run", run)
    Desktop().approve("send_email", ACCOUNT, {"text": marker})


@pytest.mark.parametrize("exception", [OSError("error"), subprocess.TimeoutExpired("test", 1)])
def test_unavailable_ui_never_sends(tmp_path, monkeypatch, exception):
    def fail(*a, **kw):
        raise exception

    monkeypatch.setattr(subprocess, "run", fail)
    ctx = context(tmp_path)
    ctx.ui = Desktop()
    response = Runtime(lambda: ctx).invoke("send_email", {"to": ["r@example.org"], "text": "模拟内容"})
    assert response.isError and not ctx.sender.mails
    assert response.structuredContent["error"]["code"] in {
        "confirmation_unavailable",
        "confirmation_expired",
    }


def test_read_only_account_and_profile_replacement(tmp_path):
    original = context(tmp_path, read_only=True)
    active = [original]
    original._check_profile = lambda: active[0].profile
    runtime = Runtime(lambda: active[0])
    result = runtime.invoke("search_emails", {})
    assert result.structuredContent["ok"]
    mid = result.structuredContent["data"]["message_ids"][0]
    for name, payload in [
        ("select_attachments", {}),
        ("create_folder", {"name": "folder"}),
        ("set_starred", {"message_ids": [mid], "starred": True}),
        ("create_draft", {"text": "test"}),
        ("send_email", {"text": "test"}),
        ("send_draft", {"draft_id": mid}),
        ("forward_emails", {"message_ids": [mid]}),
    ]:
        result = runtime.invoke(name, payload)
        assert result.isError and result.structuredContent["error"]["code"] == "read_only"
    assert not original.ui.approvals and not original.store.writes and not original.sender.mails
    active[0] = context(tmp_path, read_only=False)
    changed = runtime.invoke("get_profile", {})
    assert changed.structuredContent["error"]["code"] == "profile_changed"
    assert runtime.invoke("read_email", {"message_id": mid}).isError
