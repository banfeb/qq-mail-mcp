"""Real smtplib dialogue using a fake SMTP_SSL socket and synthetic data."""

import logging
import secrets
import smtplib
import ssl
from base64 import b64encode
from io import BytesIO

import pytest

from qqmail.contracts import Delivery, MailError
from qqmail.smtp_sender import SmtpSender

_ACCOUNT = "owner@example.test"
_ALIAS = "alias@example.test"
_TO = "recipient@example.test"
_HIDDEN = "blind@example.test"
_MAIL = (
    b"From: alias@example.test\r\nTo: recipient@example.test\r\n"
    b"Subject: Synthetic SMTP test\r\n\r\n.First line\r\n"
)
_EHLO = b"250-relay.example.test\r\n250 AUTH LOGIN"
_MULTI_AUTH = b"250-relay.example.test\r\n250 AUTH LOGIN PLAIN XOAUTH2 LOGIN"
_PLAIN_ONLY = b"250-relay.example.test\r\n250 AUTH PLAIN"
_LOGIN_CHALLENGES = (b"334 " + b64encode(b"Username:"), b"334 " + b64encode(b"Password:"))
_OK = b"250 OK"
_READY = b"354 send data"
_GREETING = b"220 ready"


class _Wire:
    def __init__(self):
        self.secret = secrets.token_hex(8)
        self.commands = []
        self.connections = 0
        self.closed = False
        self.close_error = False
        self.connect_error = None
        self.debug = []

    def replies(self, *lines):
        self.script = BytesIO(b"".join(line + b"\r\n" for line in lines))

    def authenticated(self, *rest, size=None, login=b"235 welcome"):
        hello = _EHLO
        if size is not None:
            hello = b"250-relay.example.test\r\n250-AUTH LOGIN\r\n250 SIZE " + str(size).encode()
        self.replies(
            _GREETING,
            hello,
            *_LOGIN_CHALLENGES,
            login,
            *rest,
        )

    def makefile(self, mode):
        assert mode == "rb"
        return self.script

    def sendall(self, command):
        self.commands.append(command)

    def close(self):
        self.closed = True
        if self.close_error:
            raise OSError("synthetic close failure")

    def submit(self, *recipients):
        return SmtpSender(_ACCOUNT, self.secret).submit(_ALIAS, list(recipients), _MAIL)


@pytest.fixture
def wire(monkeypatch):
    fake = _Wire()

    class LocalSMTP(smtplib.SMTP_SSL):
        def _get_socket(self, host, port, timeout):
            fake.connections += 1
            assert host == "smtp.qq.com" and port == 465 and 0 < timeout <= 60
            assert self.context.check_hostname
            assert self.context.verify_mode == ssl.CERT_REQUIRED
            assert self.context.minimum_version >= ssl.TLSVersion.TLSv1_2
            if fake.connect_error:
                raise fake.connect_error
            return fake

        def set_debuglevel(self, level):
            fake.debug.append(level)
            super().set_debuglevel(level)

    monkeypatch.setattr(smtplib, "SMTP_SSL", LocalSMTP)
    yield fake
    assert fake.connections == 1
    assert fake.closed or fake.connect_error


@pytest.mark.parametrize("size", [None, "", 0, len(_MAIL), len(_MAIL) + 1])
def test_tls_ehlo_challenge_login_exact_size_and_dot_stuffing(wire, size):
    wire.authenticated(_OK, _OK, _OK, _READY, _OK, size=size)
    assert wire.submit(_TO, _HIDDEN) == Delivery([_TO, _HIDDEN], {})
    option = b"" if size is None else f" size={len(_MAIL)}".encode()
    assert wire.debug == [0]
    assert wire.commands == [
        b"ehlo [127.0.0.1]\r\n",
        b"AUTH LOGIN\r\n",
        b64encode(_ACCOUNT.encode()) + b"\r\n",
        b64encode(wire.secret.encode()) + b"\r\n",
        b"mail FROM:<alias@example.test>" + option + b"\r\n",
        b"rcpt TO:<recipient@example.test>\r\n",
        b"rcpt TO:<blind@example.test>\r\n",
        b"data\r\n",
        _MAIL.replace(b".First", b"..First") + b".\r\n",
    ]
    assert _HIDDEN.encode() not in wire.commands[-1]


def _login_commands(wire):
    return [
        b"ehlo [127.0.0.1]\r\n",
        b"AUTH LOGIN\r\n",
        b64encode(_ACCOUNT.encode()) + b"\r\n",
        b64encode(wire.secret.encode()) + b"\r\n",
    ]


@pytest.mark.parametrize("operation", ["submit", "probe"])
@pytest.mark.parametrize("method", ["LOGIN", "PLAIN"])
def test_prefer_challenge_login_and_use_initial_plain_only_as_fallback(wire, operation, method):
    if method == "LOGIN":
        # Match the duplicated mechanism in QQ's EHLO. PLAIN must never precede LOGIN.
        negotiation = (_MULTI_AUTH, *_LOGIN_CHALLENGES)
        expected = _login_commands(wire)
    else:
        negotiation = (_PLAIN_ONLY,)
        credentials = b64encode(b"\0" + _ACCOUNT.encode() + b"\0" + wire.secret.encode())
        expected = [b"ehlo [127.0.0.1]\r\n", b"AUTH PLAIN " + credentials + b"\r\n"]
    rest = (_OK, _OK, _READY, _OK) if operation == "submit" else ()
    wire.replies(_GREETING, *negotiation, b"235 private details", *rest)
    if operation == "probe":
        result = SmtpSender(_ACCOUNT, wire.secret).probe()
        assert result == {"authenticated": True, "method": method, "code": 235}
        assert wire.commands == expected
    else:
        assert wire.submit(_TO) == Delivery([_TO], {})
        assert wire.commands[: len(expected) + 1] == [
            *expected,
            b"mail FROM:<alias@example.test>\r\n",
        ]
        assert wire.commands.count(b"data\r\n") == 1
    assert wire.closed


@pytest.mark.parametrize("operation", ["submit", "probe"])
@pytest.mark.parametrize(("code", "challenges"), [(502, 0), (535, 2), (454, 1), (503, 0)])
def test_auth_rejection_never_retries_or_submits(wire, operation, code, challenges, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    refusal = f"{code} private details {_ACCOUNT} {wire.secret}".encode()
    wire.replies(_GREETING, _MULTI_AUTH, *_LOGIN_CHALLENGES[:challenges], refusal)
    with pytest.raises(MailError) as error:
        if operation == "probe":
            SmtpSender(_ACCOUNT, wire.secret).probe()
        else:
            wire.submit(_TO)
    assert error.value.code == "authentication_failed"
    assert str(code) in error.value.message
    assert error.value.retryable == (400 <= code < 500)
    assert wire.commands == _login_commands(wire)[: 2 + challenges]
    output = capsys.readouterr()
    visible = str(error.value.public()) + caplog.text + output.out + output.err
    for sensitive in (
        _ACCOUNT,
        wire.secret,
        "private details",
        b64encode(wire.secret.encode()).decode(),
    ):
        assert sensitive not in visible


def test_too_large_rejected_before_mail_from(wire):
    wire.authenticated(size=len(_MAIL) - 1)
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "message_too_large"
    assert len(wire.commands) == 4


def test_partial_acceptance_reports_only_addresses_and_status_codes(wire):
    other = "other@example.test"
    wire.authenticated(_OK, b"251 forwarded", b"550 private reason", b"252 accepted", _READY, _OK)
    result = wire.submit(_TO, _HIDDEN, other)
    assert result == Delivery([_TO, other], {_HIDDEN: 550})
    assert wire.commands.count(b"data\r\n") == 1


def test_all_rejected_skips_data(wire):
    wire.authenticated(_OK, b"450 temporary", b"550 rejected")
    wire.close_error = True
    assert wire.submit(_TO, _HIDDEN) == Delivery([], {_TO: 450, _HIDDEN: 550})
    assert b"data\r\n" not in wire.commands


@pytest.mark.parametrize(
    ("replies", "code", "after_data"),
    [
        ([b"552 over quota"], 552, False),
        ([_OK, _OK, b"421 closing"], 421, False),
        ([_OK, _OK, _OK, b"554 data denied"], 554, False),
        ([_OK, _OK, _OK, _READY, b"451 temporary failure"], 451, True),
        ([_OK, _OK, _OK, _READY, b"550 policy"], 550, True),
    ],
)
def test_definitive_smtp_errors_are_distinct_from_disconnects(wire, replies, code, after_data):
    wire.authenticated(*replies)
    with pytest.raises(MailError) as error:
        wire.submit(_TO, _HIDDEN)
    assert error.value.code == "smtp_rejected"
    assert str(code) in error.value.message
    assert error.value.retryable == (400 <= code < 500)
    assert any(command.startswith(b"From:") for command in wire.commands) == after_data


@pytest.mark.parametrize("reply", [b"500 unsupported", b"unexpected response"])
def test_ehlo_refusal_never_attempts_login(wire, reply):
    wire.replies(_GREETING, reply)
    wire.close_error = True
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "smtp_rejected"
    assert wire.commands == [b"ehlo [127.0.0.1]\r\n"]


def test_rejected_greeting_never_attempts_ehlo(wire):
    wire.replies(b"421 rate limited")
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "smtp_rejected" and error.value.retryable
    assert not wire.commands


def test_server_without_auth_never_receives_mail(wire):
    wire.replies(_GREETING, b"250 relay.example.test")
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "smtp_unavailable"
    assert wire.commands == [b"ehlo [127.0.0.1]\r\n"]


@pytest.mark.parametrize(
    ("failure", "expected"),
    [(ssl.SSLCertVerificationError("test"), "tls_failed"), (TimeoutError(), "smtp_unavailable")],
)
def test_connection_failure_cannot_send_credentials(wire, failure, expected):
    wire.connect_error = failure
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == expected
    assert not wire.commands


def test_auth_error_does_not_echo_credentials_or_server_text(wire, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    wire.authenticated(login=b"535 private details " + wire.secret.encode())
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "authentication_failed"
    output = capsys.readouterr()
    visible = str(error.value.public()) + caplog.text + output.err + output.out
    for sensitive in (
        wire.secret,
        b64encode(wire.secret.encode()).decode(),
        _ACCOUNT,
        "private details",
    ):
        assert sensitive not in visible
    assert len(wire.commands) == 4


def test_disconnect_before_data_has_not_submitted_any_content(wire):
    wire.authenticated(_OK)
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "smtp_unavailable" and error.value.retryable
    assert b"data\r\n" not in wire.commands


@pytest.mark.parametrize("response", [b"250 not a challenge", b"680 invalid code"])
def test_invalid_data_challenge_does_not_transmit_message(wire, response):
    wire.authenticated(_OK, _OK, response)
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "outcome_unknown" and not error.value.retryable
    assert wire.commands[-1] == b"data\r\n"


@pytest.mark.parametrize(
    "final",
    [(), (b"not a reply",), (b"250 " + b"!" * (smtplib._MAXLINE + 1),), (b"600 unexpected",)],
    ids=["eof", "malformed", "overlong", "invalid_code"],
)
def test_missing_or_malformed_ack_is_unknown_and_never_retried(wire, final):
    wire.authenticated(_OK, _OK, _READY, *final)
    with pytest.raises(MailError) as error:
        wire.submit(_TO)
    assert error.value.code == "outcome_unknown" and not error.value.retryable
    assert wire.commands.count(b"data\r\n") == 1
    assert wire.commands[-1].endswith(b"\r\n.\r\n")


def test_acknowledged_submission_survives_failed_close_without_logging(wire, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    wire.authenticated(_OK, _OK, _READY, _OK)
    wire.close_error = True
    assert wire.submit(_TO) == Delivery([_TO], {})
    output = capsys.readouterr()
    visible = caplog.text + output.out + output.err
    for sensitive in (wire.secret, _ACCOUNT, _TO, "Synthetic SMTP test", "First line"):
        assert sensitive not in visible
