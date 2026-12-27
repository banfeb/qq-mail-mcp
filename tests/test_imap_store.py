"""Exercise real IMAPClient and imaplib over an in-memory scripted transport.

No network or credentials are required. Match entire command lines to catch
missing UID prefixes, unexpected writes or accidental BODY[] reads.
"""

import imaplib
import logging
import ssl
from collections import deque
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from io import BytesIO

import pytest
from imapclient import IMAPClient
from imapclient.imap_utf7 import encode

from qqmail.contracts import Fetched, Folder, MailError, Ref
from qqmail.imap_store import ImapStore, matches_append
from qqmail.mime import parse_message

_HEAD = b"Message-ID: <synthetic@example.test>\r\nSubject: generated test\r\n\r\n"
_MAIL = _HEAD + b"non-sensitive fixture\r\n"
_REF = Ref("INBOX", 81, 17)
_DST = Ref("Other", 91, 27)
_LIST = b'LIST "" "*"'
_CAPS = b"IMAP4rev1 MOVE UIDPLUS LITERAL+"
_FLAGS = b"\\Seen \\Flagged \\Deleted \\Answered \\Draft"


class _Script(imaplib.IMAP4):
    """Respond on the next read so imaplib may split writes however it likes."""

    def __init__(self, steps):
        self.steps = deque(steps)
        self.errors = []
        super().__init__()

    def open(self, *args):
        self.inbound = BytesIO(b"* OK ready\r\n")
        self.sock = self
        self.out = b""
        self.literal_tag = None
        self.closed = False

    def settimeout(self, timeout):
        assert timeout and timeout > 0

    def shutdown(self):
        self.closed = True

    def send(self, data):
        self.out += data

    def read(self, size):
        return self.inbound.read(size)

    def readline(self):
        if self.out:
            if self.literal_tag:
                tag, cmd = self.literal_tag, self.out[:-2]
            else:
                tag, _, cmd = self.out[:-2].partition(b" ")
            self.out = b""
            expected, reply = self.steps.popleft() if self.steps else (None, b"@ BAD unexpected")
            if cmd != expected:
                self.errors.append((cmd, expected))
            self.literal_tag = tag if reply.startswith(b"+ ") else None
            self.inbound = BytesIO(reply.replace(b"@ ", tag + b" ") + b"\r\n")
        return self.inbound.readline()


@pytest.fixture
def connect(monkeypatch):
    @contextmanager
    def replay(*steps, caps=_CAPS, reject_login=False):
        capability = (b"CAPABILITY", b"* CAPABILITY " + caps + b"\r\n@ OK done")
        login = (
            b'LOGIN person@example.test "fake"',
            b"@ NO fake login" if reject_login else b"@ OK done",
        )
        script = [capability, login, *steps]
        if not reject_login and not script[-1][1].startswith(b"* BYE"):
            script.append((b"LOGOUT", b"* BYE logout\r\n@ OK done"))
        wire = _Script(script)

        def factory(client):
            assert client.host == "imap.qq.com"
            assert client.port == 993 and client.ssl and client.use_uid
            assert client.ssl_context.check_hostname
            assert client.ssl_context.verify_mode == ssl.CERT_REQUIRED
            assert client.ssl_context.minimum_version >= ssl.TLSVersion.TLSv1_2
            return wire

        monkeypatch.setattr(IMAPClient, "_create_IMAP4", factory)
        try:
            with ImapStore("person@example.test", "fake") as store:
                assert not store._client.normalise_times
                yield store
        finally:
            assert not wire.errors
            assert not wire.steps
            assert wire.closed

    return replay


def _cap(caps=_CAPS):
    return (b"CAPABILITY", b"* CAPABILITY " + caps + b"\r\n@ OK done")


def _select(ref=_REF, *, write=False, flags=_FLAGS):
    cmd = (b"SELECT " if write else b"EXAMINE ") + b'"' + encode(ref.folder) + b'"'
    status = b"READ-WRITE" if write else b"READ-ONLY"
    reply = (
        b"* FLAGS ("
        + _FLAGS
        + b")\r\n* 1 EXISTS\r\n* 0 RECENT\r\n"
        + b"* OK [PERMANENTFLAGS ("
        + flags
        + b")] allowed\r\n"
        + f"* OK [UIDVALIDITY {ref.uidvalidity}] valid\r\n* OK [UIDNEXT {ref.uid}] next\r\n".encode()
        + b"@ OK ["
        + status
        + b"] done"
    )
    return cmd, reply


def _fetch(ref=_REF, *, flags=b"", full=False, raw=None, ids=None, size=None):
    request = "BODY.PEEK[]" if full else "BODY.PEEK[HEADER]<0.524289>"
    body = "BODY[]" if full else "BODY[HEADER]<0>"
    data = raw if raw is not None else (_MAIL if full else _HEAD)
    count = size or len(_MAIL)
    cmd = f"UID FETCH {ids or ref.uid} (FLAGS INTERNALDATE RFC822.SIZE {request})".encode()
    reply = (
        f"* 1 FETCH (UID {ref.uid} FLAGS (".encode()
        + flags
        + b') INTERNALDATE "21-Mar-2024 12:12:12 +0800" '
        + f"RFC822.SIZE {count} {body} {{{len(data)}}}\r\n".encode()
        + data
        + b")\r\n@ OK done"
    )
    return cmd, reply


def _flags(flags=b""):
    return b"UID FETCH 17 (FLAGS)", b"* 1 FETCH (UID 17 FLAGS (" + flags + b"))\r\n@ OK done"


def _size(n):
    return b"UID FETCH 17 (RFC822.SIZE)", f"* 1 FETCH (UID 17 RFC822.SIZE {n})\r\n@ OK done".encode()


def test_discovery_does_not_guess_special_folders(connect):
    chinese = encode("垃圾箱")
    folders = (
        b'* LIST () "/" INBOX\r\n'
        b'* LIST (\\NoSelect) "/" Parent\r\n'
        b'* LIST (\\Trash) "/" Deleted\r\n'
        b'* LIST (\\Junk) "/" Spam\r\n'
        b'* LIST (\\Drafts \\Sent) "/" Confused\r\n'
        b'* LIST () "/" "' + chinese + b'"\r\n@ OK done'
    )
    with connect(
        _cap(),
        (_LIST, folders),
        (_LIST, folders),
        (b'STATUS "INBOX" (MESSAGES UNSEEN)', b"* STATUS INBOX (MESSAGES 20 UNSEEN 4)\r\n@ OK done"),
        *[
            (b'STATUS "' + name + b'" (MESSAGES UNSEEN)', b"@ NO denied")
            for name in (b"Deleted", b"Spam", b"Confused", chinese)
        ],
    ) as store:
        assert store.capabilities()["move"] is True
        assert store.folders(counts=False)[0].total is None
        assert store.folders() == [
            Folder("INBOX", "inbox", 20, 4),
            Folder("Parent", selectable=False),
            Folder("Deleted", "trash"),
            Folder("Spam", "junk"),
            Folder("Confused"),
            Folder("垃圾箱"),
        ]


def test_create_chinese_folder_round_trip(connect):
    wire_name = encode("出差")
    with connect(
        (b'CREATE "' + wire_name + b'"', b"@ OK done"),
        (_LIST, b'* LIST () "/" "' + wire_name + b'"\r\n@ OK done'),
    ) as store:
        store.create_folder("出差")


def test_sent_folder_with_chinese_and_spaces_across_mailbox_switches(connect):
    name = "已发送 Sent Items"
    ref = Ref(name, _DST.uidvalidity, _DST.uid)
    mailbox = b'"&XfJT0ZAB- Sent Items"'
    trace = b"Received: from mail.example.test\r\n by relay.example.test\r\nX-QQ-MID: trace\r\n"
    with connect(
        (_LIST, b'* LIST (\\Sent) "/" ' + mailbox + b"\r\n@ OK done"),
        (
            b"STATUS " + mailbox + b" (MESSAGES UNSEEN)",
            b"* STATUS " + mailbox + b" (MESSAGES 26 UNSEEN 0)\r\n@ OK done",
        ),
        _select(write=True),
        _flags(),
        (rb"UID STORE 17 +FLAGS.SILENT (\Seen)", b"@ OK done"),
        _select(),
        _fetch(flags=rb"\seen $custom 1"),
        _select(ref),
        (b"APPEND " + mailbox + rb" (\Seen) {" + str(len(_MAIL)).encode() + b"}", b"+ send now"),
        (_MAIL, b"@ OK [APPENDUID 91 27] appended"),
        _select(ref),
        _fetch(ref, flags=rb"\Seen", raw=trace + _HEAD, size=len(trace + _MAIL)),
        _select(),
        _fetch(flags=rb"\Seen"),
    ) as store:
        assert store.folders() == [Folder(name, "sent", 26, 0)]
        assert store.set_flags(_REF, {r"\Seen": True}).flags == {r"\Seen", "$custom", "1"}
        assert store.append(name, _MAIL, [r"\Seen"]) == ref
        assert store.fetch([_REF], headers_only=True)[0].ref == _REF


def _expected(ref, flags=()):
    return Fetched(ref, frozenset(flags), datetime(2026, 1, 1, tzinfo=UTC), len(_MAIL), _HEAD)


def _flag_set(ids, rows):
    cmd = f"UID FETCH {ids} (FLAGS)".encode()
    answer = b"".join(
        f"* {seq} FETCH (UID {uid} FLAGS ({flags}))\r\n".encode()
        for seq, (uid, flags) in enumerate(rows, 1)
    )
    return cmd, answer + b"@ OK done"


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("flag", [r"\Seen", r"\Flagged"])
def test_bulk_store_sends_only_confirmed_uids_and_checks_each_after_reselect(connect, flag, enabled):
    refs = [Ref("INBOX", 81, uid) for uid in (17, 20, 23, 24, 28)]
    previous = [] if enabled else [flag]
    state = "" if enabled else flag
    target = flag if enabled else ""
    sign = "+" if enabled else "-"
    before = [
        (17, state + r" \Recent" if state else r"\Recent"),
        (18, state),  # unsolicited, never a target
        (20, r"\Answered"),  # changed elsewhere
        (23, r"\Deleted"),
        # UID 24 disappeared
        (28, state),
    ]
    with connect(
        _select(write=True),
        _flag_set("17,20,23,24,28", before),
        (f"UID STORE 17,28 {sign}FLAGS.SILENT ({flag})".encode(), b"@ OK done"),
        _select(),
        _flag_set("17,28", [(17, target), (18, target), (28, target)]),
    ) as store:
        result = store.set_flags_many([_expected(r, previous) for r in refs], flag, enabled)
    assert result.skipped == set(refs[1:4])
    assert set(result.observed) == {refs[0], refs[-1]}
    assert all((flag in flags) == enabled for flags in result.observed.values())


def test_bulk_store_never_sends_a_delete_or_mixed_folder_command(connect):
    with connect() as store:
        for records, flag in [
            ([_expected(_REF)], r"\Deleted"),
            ([_expected(_REF), _expected(_DST)], r"\Seen"),
            ([_expected(_REF), _expected(Ref("INBOX", 82, 18))], r"\Seen"),
            ([_expected(_REF), _expected(_REF)], r"\Flagged"),
            ([], r"\Seen"),
        ]:
            with pytest.raises(MailError) as error:
                store.set_flags_many(records, flag, True)
            assert error.value.code == "invalid_input"


def test_bulk_store_aborts_on_missing_permission_and_skips_gone_targets(connect):
    with connect(_select(write=True, flags=rb"\Flagged")) as store:
        with pytest.raises(MailError) as error:
            store.set_flags_many([_expected(_REF)], r"\Seen", True)
        assert error.value.code == "unsupported"
    with connect(_select(write=True), _flag_set("17", [])) as store:
        result = store.set_flags_many([_expected(_REF)], r"\Seen", True)
        assert not result.observed and result.skipped == {_REF}


def test_bulk_store_unknown_after_disconnect_does_not_retry(connect):
    with connect(
        _select(write=True),
        _flags(),
        (rb"UID STORE 17 +FLAGS.SILENT (\Flagged)", b"* BYE lost"),
    ) as store:
        with pytest.raises(MailError) as error:
            store.set_flags_many([_expected(_REF)], r"\Flagged", True)
        assert error.value.code == "outcome_unknown"


def test_append_full_verification_tolerates_only_trace_fields_and_line_endings():
    stored = b"Received: by relay.example.test\r\n" + _MAIL.replace(
        b"Subject:", b"X-QQ-MID: trace\r\nSubject:"
    )
    assert matches_append(_MAIL, stored)
    assert matches_append(_MAIL.replace(b"\r\n", b"\n"), stored)
    assert not matches_append(_MAIL, b"Bcc: person@example.test\r\n" + stored)
    assert not matches_append(_MAIL, stored.replace(b"generated test", b"other subject"))
    assert not matches_append(_MAIL, stored.replace(b"fixture", b"changed"))


def test_search_uid_dates_and_utf8_without_logging(connect, caplog):
    caplog.set_level(logging.DEBUG)
    with connect(
        _select(),
        _cap(),
        (b"UID SEARCH UNDELETED SINCE 21-Mar-2024", b"* SEARCH 17 99\r\n@ OK done"),
        _select(),
        (b"UID SEARCH CHARSET UTF-8 SUBJECT {6+}\r\n" + "发票".encode(), b"* SEARCH 17\r\n@ OK done"),
        _select(),
        (b"UID SEARCH UNSEEN", b"@ BAD private_error"),
    ) as store:
        assert store.search("INBOX", ["UNDELETED", "SINCE", date(2024, 3, 21)]) == [
            _REF,
            Ref("INBOX", 81, 99),
        ]
        assert store.search("INBOX", ["SUBJECT", "发票"]) == [_REF]
        with pytest.raises(MailError) as error:
            store.search("INBOX", ["UNSEEN"])
        assert error.value.code == "search_unsupported"
        assert "private_error" not in str(error.value)
    assert "fake" not in caplog.text
    assert "person@example.test" not in caplog.text
    assert "private_error" not in caplog.text


def test_rejected_credentials_redacted(connect):
    with pytest.raises(MailError) as error, connect(reject_login=True):
        pytest.fail("Login was rejected")
    assert error.value.code == "auth_failed"
    assert "fake" not in str(error.value)


def test_no_protocol_injection_or_unscoped_delete(connect):
    with connect() as store:
        for operation in (
            lambda: store.search("INBOX", ["SUBJECT", "foo\r\nbar"]),
            lambda: store.create_folder("bar\x00"),
            lambda: store.set_flags(_REF, {r"\Deleted": True}),
            lambda: store.append("Other", _MAIL, [r"\Deleted"]),
            lambda: store.move(_REF, "inbox"),
            lambda: store.fetch([_REF, _DST]),
        ):
            with pytest.raises(MailError) as error:
                operation()
            assert error.value.code == "invalid_input"


def test_non_mutating_reads_preserve_flags_and_offset(connect):
    with connect(
        _select(),
        _fetch(ids="3,17", flags=rb"\SEEN", size=40_000_000),
        _select(),
        _size(len(_MAIL)),
        _fetch(full=True),
    ) as store:
        missing = Ref("INBOX", 81, 3)
        (header,) = store.fetch([missing, _REF], headers_only=True, max_bytes=1)
        assert header.raw == _HEAD and header.size == 40_000_000
        assert header.flags == {r"\Seen"}
        assert header.internaldate.utcoffset() == timedelta(hours=8)
        (mail,) = store.fetch([_REF])
        assert mail.raw == _MAIL
        assert not mail.flags


def test_server_rejects_partial_header_but_peek_stays_non_mutating(connect):
    cmd, reply = _fetch()
    with connect(
        _select(),
        (cmd, b"@ BAD no partials"),
        (cmd.replace(b"<0.524289>", b""), reply.replace(b"HEADER]<0>", b"HEADER]")),
    ) as store:
        assert store.fetch([_REF], headers_only=True)[0].raw == _HEAD


def test_incomplete_message_must_not_be_sent_onward(connect):
    with (
        connect(_select(), _size(len(_MAIL)), _fetch(full=True, raw=_MAIL[:-1])) as store,
        pytest.raises(MailError) as error,
    ):
        store.fetch([_REF])
    assert error.value.code == "invalid_message"


def test_preflight_blocks_oversize_and_stale_uid(connect):
    with connect(_select(), _size(1500), _select()) as store:
        with pytest.raises(MailError) as error:
            store.fetch([_REF], max_bytes=1499)
        assert error.value.code == "message_too_large"
        with pytest.raises(MailError) as error:
            store.fetch([Ref("INBOX", 45, 17)])
        assert error.value.code == "stale_reference"


def test_flag_permissions_verified_then_round_tripped(connect):
    with connect(
        _select(write=True, flags=rb"\Seen"),
        _select(write=True),
        _flags(rb"\Flagged \Answered"),
        (rb"UID STORE 17 +FLAGS.SILENT (\Seen)", b"@ OK done"),
        (rb"UID STORE 17 -FLAGS.SILENT (\Flagged)", b"@ OK done"),
        _select(),
        _fetch(flags=rb"\Seen \Answered"),
    ) as store:
        with pytest.raises(MailError) as error:
            store.set_flags(_REF, {r"\Flagged": True})
        assert error.value.code == "unsupported"
        assert store.set_flags(_REF, {r"\Seen": True, r"\Flagged": False}).flags == {
            r"\Seen",
            r"\Answered",
        }


def test_ok_without_mutation_is_not_success(connect):
    with (
        connect(
            _select(write=True),
            _flags(),
            (rb"UID STORE 17 +FLAGS.SILENT (\Seen)", b"@ OK done"),
            _select(),
            _fetch(),
        ) as store,
        pytest.raises(MailError) as error,
    ):
        store.set_flags(_REF, {r"\Seen": True})
    assert error.value.code == "outcome_unknown"


def test_noop_rechecks_an_already_set_flag(connect):
    with (
        connect(_select(write=True), _flags(rb"\Seen"), _select(), _fetch()) as store,
        pytest.raises(MailError) as error,
    ):
        store.set_flags(_REF, {r"\Seen": True})
    assert error.value.code == "stale_reference"


def test_write_disconnect_does_not_trigger_replay(connect):
    with (
        connect(
            _select(write=True), _flags(), (rb"UID STORE 17 +FLAGS.SILENT (\Seen)", b"* BYE terminated")
        ) as store,
        pytest.raises(MailError) as error,
    ):
        store.set_flags(_REF, {r"\Seen": True})
    assert error.value.code == "outcome_unknown" and not error.value.retryable


def _move_preflight(caps=_CAPS):
    return _cap(caps), _select(), _fetch(), _select(_DST), _select(write=True), _flags()


def test_native_move_untagged_copyuid_and_source_disappearance(connect):
    with connect(
        *_move_preflight(),
        (b'UID MOVE 17 "Other"', b"* OK [COPYUID 91 17 27] copied\r\n* 1 EXPUNGE\r\n@ OK moved"),
        _select(_DST),
        _fetch(_DST),
        _select(),
        (b"UID FETCH 17 (UID)", b"@ OK done"),
    ) as store:
        assert store.move(_REF, "Other") == _DST


def test_move_ok_does_not_hide_a_surviving_source_uid(connect):
    with (
        connect(
            *_move_preflight(),
            (b'UID MOVE 17 "Other"', b"@ OK [COPYUID 91 17 27] copied"),
            _select(_DST),
            _fetch(_DST),
            _select(),
            (b"UID FETCH 17 (UID)", b"* 1 FETCH (UID 17)\r\n@ OK done"),
        ) as store,
        pytest.raises(MailError) as error,
    ):
        store.move(_REF, "Other")
    assert error.value.code == "outcome_unknown"


def test_uidplus_verifies_copy_before_targeted_source_removal(connect):
    caps = b"IMAP4rev1 UIDPLUS"
    with connect(
        *_move_preflight(caps),
        (b'UID COPY 17 "Other"', b"@ OK [COPYUID 91 17 27] copied"),
        _select(_DST),
        _fetch(_DST),
        _select(write=True),
        _flags(),
        (rb"UID STORE 17 +FLAGS.SILENT (\Deleted)", b"@ OK done"),
        (b"UID EXPUNGE 17", b"* 1 EXPUNGE\r\n@ OK done"),
        _select(),
        (b"UID FETCH 17 (UID)", b"@ OK done"),
        caps=caps,
    ) as store:
        assert store.move(_REF, "Other") == _DST


@pytest.mark.parametrize(
    "mapping", [b"", b"[COPYUID 90 17 27]", b"[COPYUID 91 17 25]", b"[COPYUID 91 18 27]"]
)
def test_unsafe_or_missing_copyuid_leaves_original_intact(connect, mapping):
    caps = b"IMAP4rev1 UIDPLUS"
    with (
        connect(
            *_move_preflight(caps),
            (b'UID COPY 17 "Other"', b"@ OK " + mapping + b" copied"),
            caps=caps,
        ) as store,
        pytest.raises(MailError) as error,
    ):
        store.move(_REF, "Other")
    assert error.value.code == "outcome_unknown"


def test_other_message_in_destination_never_authorizes_uidplus_deletion(connect):
    caps = b"IMAP4rev1 UIDPLUS"
    with (
        connect(
            *_move_preflight(caps),
            (b'UID COPY 17 "Other"', b"@ OK [COPYUID 91 17 27] copied"),
            _select(_DST),
            _fetch(_DST, raw=_HEAD.replace(b"synthetic", b"different")),
            caps=caps,
        ) as store,
        pytest.raises(MailError) as error,
    ):
        store.move(_REF, "Other")
    assert error.value.code == "outcome_unknown"


def test_no_move_without_required_extensions(connect):
    with connect(_cap(b"IMAP4rev1")) as store, pytest.raises(MailError) as error:
        store.move(_REF, "Other")
    assert error.value.code == "unsupported"


@pytest.mark.parametrize("uidplus", [False, True])
def test_append_verified_by_uid_or_new_message_window(connect, uidplus):
    reply = b"@ OK [APPENDUID 91 27] appended" if uidplus else b"@ OK appended"
    search = (
        []
        if uidplus
        else [_select(_DST), _cap(), (b"UID SEARCH UID 27:*", b"* SEARCH 27\r\n@ OK done")]
    )
    with connect(
        _select(_DST),
        (rb'APPEND "Other" (\Draft) {' + str(len(_MAIL)).encode() + b"}", b"+ send now"),
        (_MAIL, reply),
        *search,
        _select(_DST),
        _fetch(_DST, flags=rb"\Draft"),
    ) as store:
        assert store.append("Other", _MAIL, [r"\Draft"]) == _DST


def test_missing_uidnext_and_reversed_range_do_not_match_an_old_draft(connect):
    cmd, reply = _select(_DST)
    with (
        connect(
            (cmd, reply.replace(b"* OK [UIDNEXT 27] next\r\n", b"")),
            _cap(),
            (b"UID SEARCH UID *", b"* SEARCH 26\r\n@ OK done"),
            (rb'APPEND "Other" (\Draft) {' + str(len(_MAIL)).encode() + b"}", b"+ send now"),
            (_MAIL, b"@ OK appended"),
            _select(_DST),
            (b"UID SEARCH UID 27:*", b"* SEARCH 26\r\n@ OK done"),
        ) as store,
        pytest.raises(MailError) as error,
    ):
        store.append("Other", _MAIL, [r"\Draft"])
    assert error.value.code == "outcome_unknown"


_TEXT = b'("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL "7BIT" 3 1 NIL NIL NIL NIL)'
_PDF = b'("APPLICATION" "PDF" NIL NIL NIL "BASE64" 40000000 NIL ("attachment" ("filename" "test.pdf")))'
_IMAGE = b'("image" "png" NIL NIL NIL "BASE64" 8 NIL NIL)'


def _structures(first_uid, *trees):
    # Missing replies and out-of-order responses are valid on UID FETCH.
    ids = ",".join(str(first_uid + i) for i in range(len(trees)))
    response = [
        f"* {i + 1} FETCH (UID {first_uid + i} BODYSTRUCTURE ".encode() + tree + b")\r\n"
        for i, tree in enumerate(trees)
        if tree is not None
    ]
    return f"UID FETCH {ids} (BODYSTRUCTURE)".encode(), b"".join(reversed(response)) + b"@ OK done"


def _multi(subtype, *children):
    return b"(" + b"".join(children) + b' "' + subtype + b'" ("BOUNDARY" "b") NIL NIL)'


@pytest.mark.parametrize(
    "structure,headers,expected",
    [
        (_TEXT, b"Content-Type: text/plain", False),
        (
            _PDF,
            b"Content-Type: application/pdf\r\nContent-Disposition: attachment; filename=test.pdf",
            True,
        ),
        (_IMAGE, b"Content-Type: image/png", True),
        (
            b'("image" "png" NIL "<icon>" NIL "BASE64" 8 NIL NIL)',
            b"Content-Type: image/png\r\nContent-ID: <icon>",
            False,
        ),
        (
            b'("image" "png" NIL NIL NIL "BASE64" 8 NIL ("inline" ("FILENAME" "logo.png")))',
            b"Content-Type: image/png\r\nContent-Disposition: inline; filename=logo.png",
            False,
        ),
        (
            b'("image" "png" NIL "<icon>" NIL "BASE64" 8 NIL ("attachment" NIL))',
            b"Content-Type: image/png\r\nContent-ID: <icon>\r\nContent-Disposition: attachment",
            True,
        ),
        (
            b'("text" "html" ("NAME" "test.html") NIL NIL "7BIT" 4 1 NIL NIL)',
            b"Content-Type: text/html; name=test.html",
            True,
        ),
        (
            b'("text" "plain" NIL NIL NIL "7BIT" 4 1 NIL ("inline" ("filename" "a.txt")))',
            b"Content-Type: text/plain\r\nContent-Disposition: inline; filename=a.txt",
            True,
        ),
    ],
)
def test_bodystructure_disposition_agrees_with_full_mime(connect, structure, headers, expected):
    parsed = parse_message(headers + b"\r\n\r\nsample\r\n", mode="text")
    assert any(not file["inline"] for file in parsed["attachments"]) is expected
    with connect(_select(), _structures(17, structure)) as store:
        assert store.attachment_hints([_REF]) == {_REF: expected}


def test_bodystructure_related_and_nested_files_without_downloading_payloads(connect):
    related = _multi(b"RELATED", _TEXT, _IMAGE)
    trees = [
        _multi(b"MIXED", related, _PDF),
        _multi(b"alternative", _TEXT, related),
        _multi(b"related", _TEXT, _PDF),
        _multi(b"mixed", _TEXT, _IMAGE),
        related,
        _PDF.replace(b'"test.pdf"', b"{8}\r\ntest.pdf"),
    ]
    refs = [Ref("INBOX", 81, 17 + i) for i in range(len(trees))]
    with connect(_select(), _structures(17, *trees)) as store:
        result = store.attachment_hints([*refs, refs[0]])
    assert [result[ref] for ref in refs] == [True, False, True, True, False, True]


def test_incomplete_and_ambiguous_structures_are_omitted_not_classified(connect):
    partial = b'("text" "plain" NIL NIL NIL "7BIT" 9 1)'
    deep = _PDF
    for _ in range(17):
        deep = _multi(b"mixed", deep)
    trees = [
        _TEXT,
        partial,
        _multi(b"mixed", _PDF, partial),
        _multi(b"related", _TEXT, _IMAGE).replace(b'"BOUNDARY"', b'"START" "<x>" "BOUNDARY"'),
        _multi(b"mixed", _TEXT).replace(b'"b") NIL NIL)', b'"b") ("attachment" NIL) NIL)'),
        deep,
        _multi(b"mixed", *[_TEXT] * 256),
        b'("message" "rfc822" NIL NIL NIL "7BIT" 9 NIL NIL 2 NIL NIL)',
        _IMAGE.replace(b" 8 ", b" NIL "),
        _IMAGE.replace(b"NIL NIL)", b'NIL ("inline"))'),
        _TEXT.replace(b'"CHARSET"', b'"NAME*0*"'),
        _TEXT.replace(b'"CHARSET" "UTF-8"', b'"NAME"'),
        _TEXT.replace(b'"CHARSET"', b'"NAME" "first" "NAME"'),
        b'("text" "plain" NIL NIL NIL "7BIT" 9 1 NIL ("unknown" NIL))',
        None,
        _PDF,
    ]
    refs = [Ref("INBOX", 81, 17 + i) for i in range(len(trees))]
    with connect(_select(), _structures(17, *trees)) as store:
        assert store.attachment_hints(refs) == {refs[0]: False, refs[-1]: True}


@pytest.mark.parametrize(
    "reply",
    [b"@ NO unsupported", b"@ BAD invalid", b"* 1 FETCH (UID 17 BODYSTRUCTURE NIL)\r\n@ OK done"],
)
def test_unusable_bodystructure_replies_leave_mime_fallback_available(connect, reply):
    with connect(_select(), (b"UID FETCH 17 (BODYSTRUCTURE)", reply)) as store:
        assert store.attachment_hints([_REF]) == {}


def test_bodystructure_connection_loss_is_not_an_empty_result(connect):
    with (
        connect(_select(), (b"UID FETCH 17 (BODYSTRUCTURE)", b"* BYE terminated")) as store,
        pytest.raises(MailError) as error,
    ):
        store.attachment_hints([_REF])
    assert error.value.code == "network_error" and error.value.retryable


def test_structure_hints_keep_uid_scope_and_use_bounded_batches(connect):
    refs = [Ref("INBOX", 81, 17 + i) for i in range(33)]
    with connect(_select(), _select(), _structures(17, *[_TEXT] * 32), _structures(49, _PDF)) as store:
        assert store.attachment_hints([]) == {}
        with pytest.raises(MailError) as error:
            store.attachment_hints([_REF, _DST])
        assert error.value.code == "invalid_input"
        with pytest.raises(MailError) as error:
            store.attachment_hints([Ref("INBOX", 80, 17)])
        assert error.value.code == "stale_reference"
        hints = store.attachment_hints(refs)
        assert len(hints) == 33 and hints[refs[-1]] and sum(hints.values()) == 1
