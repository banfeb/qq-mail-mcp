import getpass
import json
import secrets
import sys

import pytest

from qqmail import cli, settings
from qqmail.consent import manage_permissions
from qqmail.context import Context
from qqmail.contracts import MailError

from .fakes import ACCOUNT, MemoryStore, Sink


def _cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["qq-mail", *args])
    return cli.main()


@pytest.fixture
def local(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: ACCOUNT)
    secret = secrets.token_hex(8)
    monkeypatch.setattr(getpass, "getpass", lambda _: secret)
    captured = {}
    monkeypatch.setattr(
        settings, "save_secret", lambda account, value: captured.update({account: value})
    )
    return secret, captured


def test_interactive_setup_keeps_authorization_out_of_terminal(local, monkeypatch, capsys):
    marker, captured = local
    assert _cli(monkeypatch, "setup", "--read-only") == 0
    assert captured == {ACCOUNT: marker} and settings.read_profile().read_only
    assert (
        _cli(
            monkeypatch,
            "configure",
            "--no-read-only",
            "--alias",
            "alias@example.net",
            "--folder",
            "drafts=Drafts",
        )
        == 0
    )
    profile = settings.read_profile()
    assert not profile.read_only and profile.identities[-1] == "alias@example.net"
    assert profile.folders == {"drafts": "Drafts"}
    assert _cli(monkeypatch, "configure", "--clear-aliases", "--folder", "drafts=") == 0
    assert settings.read_profile().identities == [ACCOUNT] and not settings.read_profile().folders
    assert marker not in str(capsys.readouterr())


def test_untrusted_pipe_does_not_prompt_or_write(local, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert _cli(monkeypatch, "setup") == 1
    assert not local[1]


def test_hidden_entry_unavailable_fails_closed(local, monkeypatch):
    def fail(*args):
        raise getpass.GetPassWarning

    monkeypatch.setattr(getpass, "getpass", fail)
    assert _cli(monkeypatch, "setup") == 1
    assert not local[1]


def test_probe_cannot_access_body_or_send(local, monkeypatch, capsys):
    assert _cli(monkeypatch, "setup") == 0
    capsys.readouterr()
    store = MemoryStore()
    store.fetch = lambda *args, **kw: pytest.fail("probe must not read messages")
    store.search = lambda *args, **kw: pytest.fail("probe must not scan messages")
    monkeypatch.setattr(Context, "store", property(lambda self: store))
    assert _cli(monkeypatch, "doctor", "--probe") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["roles"]["trash"] == "Trash" and result["imap"]["move"] is True
    assert not store.writes


def test_smtp_diagnostic_is_opt_in_and_never_submits(local, monkeypatch, capsys):
    assert _cli(monkeypatch, "setup", "--read-only") == 0
    capsys.readouterr()
    sender = Sink()
    requested = []

    def get_sender(self):
        requested.append(True)
        return sender

    monkeypatch.setattr(Context, "sender", property(get_sender))
    monkeypatch.setattr(Context, "store", property(lambda _: pytest.fail("unexpected IMAP access")))
    assert _cli(monkeypatch, "doctor") == 0
    assert json.loads(capsys.readouterr().out)["smtp"] == "not_tested"
    assert not requested
    assert _cli(monkeypatch, "doctor", "--smtp") == 0
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["smtp"] == {"authenticated": True, "method": "LOGIN", "code": 235}
    assert result["imap"] == "not_tested"
    assert len(requested) == 1 and not sender.mails
    assert local[0] not in output and ACCOUNT not in output


def test_choose_unmapped_folders(local, monkeypatch):
    store = MemoryStore()
    store.roles = {"INBOX": "inbox", "已删除": None, "垃圾箱": None, "归档": None}
    answers = iter([ACCOUNT, "", "", "1", "1", "2", "3", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(Context, "store", property(lambda self: store))
    assert _cli(monkeypatch, "setup", "--guide") == 0
    assert settings.read_profile().folders == {"trash": "已删除", "junk": "垃圾箱", "archive": "归档"}


def test_profile_switch_requires_logout(local, monkeypatch):
    assert _cli(monkeypatch, "setup") == 0
    monkeypatch.setattr("builtins.input", lambda _: "changed@qq.com")
    assert _cli(monkeypatch, "setup") == 1
    assert settings.read_profile().address == ACCOUNT


def test_rebinding_same_legacy_account_invalidates_first_permission_dialog(local, monkeypatch):
    from types import SimpleNamespace

    settings.save_profile(settings.Profile(address=ACCOUNT))
    old = Context.local()
    assert old.grants.snapshot() == (0, {})
    monkeypatch.setattr(settings, "_backend", lambda: SimpleNamespace(get_password=lambda *_: None))

    def rebind(req):
        settings.forget(old.profile)
        assert _cli(monkeypatch, "setup") == 0
        return {"decision": "save", "grant": [req["options"][0]["id"]], "revoke": [], "days": 0}

    with pytest.raises(MailError) as error:
        manage_permissions(old, rebind)
    assert error.value.code == "permissions_changed"
    assert not Context.local().grants.snapshot()[1]


def test_logout_decline_and_accept(local, monkeypatch):
    assert _cli(monkeypatch, "setup") == 0
    forgotten = []
    monkeypatch.setattr(settings, "forget", lambda profile: forgotten.append(profile.address))
    assert _cli(monkeypatch, "logout") == 1
    assert not forgotten
    monkeypatch.setattr("builtins.input", lambda _: "REMOVE")
    assert _cli(monkeypatch, "logout") == 0
    assert forgotten == [ACCOUNT]
