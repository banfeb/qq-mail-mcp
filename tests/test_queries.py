"""Offline tests. This fixture deliberately ignores IMAP search hints and reverses FETCH order."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email import policy
from email.message import EmailMessage

import pytest
from pydantic import ValidationError

from qqmail import queries
from qqmail.contracts import Fetched, Folder, MailError, Ref, Refs
from qqmail.queries import Queries, SearchFilter

NOW = datetime(2026, 1, 1, 16, 0, tzinfo=UTC)


class Mailbox:
    def __init__(self):
        self.rows = {}
        self.searches = []
        self.fetches = []
        self.no_search = False
        self.inaccessible = set()
        self.stale = set()
        self.lost = set()

    def add(
        self,
        uid,
        folder="INBOX",
        *,
        subject="会议安排",
        body="模拟邮箱",
        flags=(),
        attached=False,
        inline=False,
        html=False,
        received=None,
        sent=NOW,
        mid=None,
        reply=None,
        references=None,
    ):
        ref = Ref(folder, 3, uid)
        mail = EmailMessage(policy=policy.SMTP)
        mail["Subject"] = subject
        mail["From"] = "李明 <alice@example.org>"
        mail["To"] = "小王 <bob@example.org>"
        mail["Cc"] = "小红 <copy@example.org>"
        if sent:
            mail["Date"] = sent
        if mid is not False:
            mail["Message-ID"] = f"<{mid or str(uid)}@example.org>"
        if reply:
            mail["In-Reply-To"] = f"<{reply}@example.org>"
        if references:
            mail["References"] = " ".join(f"<{key}@example.org>" for key in references)
        mail.set_content(body, subtype="html" if html else "plain", charset="UTF-8")
        if attached or inline:
            mail.add_attachment(
                b"not a searchable body",
                maintype="image",
                subtype="png",
                filename="图片.png",
                disposition="inline" if inline else "attachment",
            )
        raw = mail.as_bytes()
        self.rows[ref] = Fetched(
            ref,
            frozenset(flags),
            received or NOW + timedelta(minutes=uid),
            len(raw),
            raw,
        )
        return ref

    def folders(self, counts=True):
        assert not counts
        return [
            Folder("INBOX", "inbox"),
            Folder("已发送", "sent"),
            Folder("父目录", selectable=False),
            Folder("存档"),
            Folder("草稿箱", "drafts"),
            Folder("垃圾箱", "junk"),
        ]

    def search(self, folder, criteria):
        self.searches.append((folder, criteria))
        if folder in self.inaccessible:
            raise MailError("folder_unavailable", "synthetic private detail")
        if self.no_search and criteria != ["ALL"]:
            raise MailError("search_unsupported", "synthetic private detail")
        return [ref for ref in self.rows if ref.folder == folder]

    def fetch(self, refs, *, headers_only=False, max_bytes=33_554_432):
        assert len({(ref.folder, ref.uidvalidity) for ref in refs}) == 1
        assert len(refs) == len(set(refs))
        self.fetches.append((refs, headers_only))
        if any(ref.folder in self.stale for ref in refs):
            raise MailError("stale_reference", "synthetic private detail")
        rows = []
        for ref in reversed(refs):
            if ref not in self.rows or ref in self.lost:
                continue
            record = self.rows[ref]
            if headers_only:
                head, sep, _ = record.raw.partition(b"\r\n\r\n")
                record = replace(record, raw=head + sep)
            elif record.size > max_bytes:
                raise MailError("message_too_large", "synthetic private detail")
            rows.append(record)
        return rows


@pytest.fixture()
def box():
    return Mailbox()


@pytest.fixture()
def q():
    return Queries(Refs())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"folders": []},
        {"folders": [" \t"]},
        {"folders": ["INBOX\r\nX"]},
        {"subject": ""},
        {"keyword": "  "},
        {"since": "2025-02-29"},
        {"before": "2026-04-31"},
        {"before": "2026-04-30T23:59:59+08:68"},
        {"since": "2026-01-01T00:00", "before": "2025-12-31T16:00Z"},
        {"since": "2026-01-01", "before": "2025-12-31"},
        {"unread": "false"},
        {"unread": 1},
        {"subject": "x" * 513},
        {"imap": "ALL"},
    ],
)
def test_invalid_filters_are_not_silently_ignored(kwargs):
    with pytest.raises(ValidationError):
        SearchFilter(**kwargs)


def test_unicode_headers_dates_and_flags_are_rechecked_locally(q, box):
    ref = box.add(1, subject="项目 ＡＢＣ 会议", flags=[r"\FLAGGED"])
    box.add(2, subject="项目 ＡＢＣ 会议", flags=[r"\Flagged", r"\Seen"])
    box.add(3, subject="项目 ABC 会议", flags=[r"\Deleted", r"\Flagged"])
    box.add(4, subject="项目 ＡＢＣ 会议")
    filters = SearchFilter(
        subject="abc",
        sender="李明",
        to="BOB@EXAMPLE",
        cc="小红",
        recipient="copy@",
        unread=True,
        starred=True,
        keyword="会议",
        since="2026-01-02",
        before="2026-01-03",
    )
    result = q.search(box, filters)
    assert not result["partial"]
    assert result["message_ids"] == [q.refs.issue(ref)]
    assert result["messages"][0]["subject"] == "项目 ＡＢＣ 会议"
    assert result["messages"][0]["starred"] and result["messages"][0]["unread"]
    assert "text" not in result["messages"][0]
    assert "bcc" not in result["messages"][0]
    assert "UNSEEN" in box.searches[0][1] and "FLAGGED" in box.searches[0][1]
    assert all(headers for _, headers in box.fetches)
    assert not q.search(box, SearchFilter(to="小红"))["messages"]
    assert not q.search(box, SearchFilter(sender="wrong"))["messages"]
    assert not q.search(box, SearchFilter(recipient="李明"))["messages"]


def test_date_boundaries_received_sent_and_search_fallback(q, box):
    box.no_search = True
    old = box.add(1, received=NOW - timedelta(microseconds=1), sent=NOW)
    recent = box.add(2, received=NOW, sent=NOW - timedelta(seconds=1))
    box.add(3, received=NOW + timedelta(days=1), sent=NOW + timedelta(days=1))
    filters = SearchFilter(since=date(2026, 1, 2), before="2026-01-03T00:00:00+08:00")
    result = q.search(box, filters)
    assert result["message_ids"] == [q.refs.issue(recent)]
    assert not result["partial"]
    assert box.searches[1] == ("INBOX", ["ALL"])
    sent = q.search(
        box,
        SearchFilter(since="2026-01-01T16:00Z", before="2026-01-02T16:00Z", date_field="sent"),
    )
    assert sent["message_ids"] == [q.refs.issue(old)]
    assert box.searches[2][1] == [
        "UNDELETED",
        "SENTSINCE",
        date(2025, 12, 31),
        "SENTBEFORE",
        date(2026, 1, 4),
    ]
    box.add(4, sent=False)
    missing = q.search(box, SearchFilter(since="2026-01-01", date_field="sent"))
    assert missing["partial"] and "invalid_sent_date" in missing["warnings"]


def test_attachments_and_html_do_not_expose_bodies_or_inline_as_attachment(q, box):
    first = box.add(1, attached=True, body="<b>特定关键词</b>", html=True)
    inline = box.add(2, body="特定关键词", inline=True)
    box.add(3, body="不相关", attached=True)
    result = q.search(box, SearchFilter(keyword="特定关键词", has_attachment=True))
    assert result["message_ids"] == [q.refs.issue(first)]
    assert result["messages"][0]["has_attachment"] is True
    assert "特定关键词" not in str(result)
    assert q.search(box, SearchFilter(has_attachment=False))["message_ids"] == [q.refs.issue(inline)]
    assert not q.search(box, SearchFilter(keyword="searchable body"))["messages"]
    ids = q.search(box, SearchFilter(keyword="特定关键词"), ids_only=True)
    assert "messages" not in ids
    assert ids["message_ids"] == [q.refs.issue(inline), q.refs.issue(first)]


def test_folder_scope_counts_and_errors(q, box):
    a = box.add(1)
    b = box.add(1, "已发送", received=NOW + timedelta(days=1))
    box.add(1, "父目录")
    box.inaccessible.add("存档")
    result = q.search(box, SearchFilter(folders=None))
    assert result["message_ids"] == [q.refs.issue(b), q.refs.issue(a)]
    assert "父目录" not in result["coverage"]["folders"]
    assert result["partial"] and "folder_unavailable" in result["warnings"]
    assert "synthetic private detail" not in str(result)
    with pytest.raises(MailError):
        q.search(box, SearchFilter(folders=["存档"]))
    assert q.search(box, SearchFilter())["message_ids"] == [q.refs.issue(a)]


def test_page_cursor_is_ephemeral_scoped_and_snapshot_based(q, box, monkeypatch):
    keys = [q.refs.issue(box.add(i)) for i in range(1, 5)]
    filters = SearchFilter()
    first = q.search(box, filters, max_results=1)
    token = first["next_page_token"]
    assert token and not first["partial"]
    assert first["message_ids"] == [keys[-1]]
    assert first["coverage"]["matched"] == 4
    box.add(5)
    second = q.search(box, filters, max_results=3, next_page_token=token)
    assert second["message_ids"] == keys[-2::-1]
    assert second["next_page_token"] is None
    assert len(box.searches) == 1
    assert "会议安排" not in str(q._pages)
    with pytest.raises(MailError) as err:
        q.search(box, SearchFilter(unread=True), next_page_token=token)
    assert err.value.code == "invalid_cursor"
    with pytest.raises(MailError):
        q.search(box, filters, ids_only=True, next_page_token=token)
    with pytest.raises(MailError):
        Queries(Refs()).search(box, filters, next_page_token=token)
    monkeypatch.setattr(queries.time, "monotonic", lambda: float("inf"))
    with pytest.raises(MailError):
        q.search(box, filters, next_page_token=token)


def test_stale_page_is_not_returned(q, box):
    box.add(1)
    box.add(2)
    first = q.search(box, SearchFilter(), max_results=1)
    box.stale.add("INBOX")
    result = q.search(box, SearchFilter(), next_page_token=first["next_page_token"])
    assert result["partial"] and not result["message_ids"]
    assert "stale_reference" in result["warnings"]


def test_limited_scan_continues_without_skips(q, box, monkeypatch):
    monkeypatch.setattr(queries, "_HEADER_WINDOW", 3)
    monkeypatch.setattr(queries, "_MAX_BODIES", 2)
    keys = [q.refs.issue(box.add(i, body="命中" if i < 4 else "未选中")) for i in range(1, 7)]
    filters = SearchFilter(keyword="命中")
    result = q.search(box, filters, max_results=1)
    assert result["partial"] and result["coverage"]["scanned"] == 2 and not result["message_ids"]
    assert result["next_page_token"]
    pages = 1
    matches = []
    while result["next_page_token"]:
        result = q.search(box, filters, max_results=1, next_page_token=result["next_page_token"])
        matches.extend(result["message_ids"])
        pages += 1
        assert pages < 10
    assert not result["partial"]
    assert matches == keys[:3][::-1]
    assert result["coverage"]["scanned"] == 6
    assert len(box.searches) == 1


def test_oversize_and_missing_avoid_false_success(q, box):
    huge, lost = box.add(1), box.add(2)
    box.rows[huge] = replace(box.rows[huge], size=queries._MESSAGE_BYTES + 1)
    box.lost.add(lost)
    result = q.search(box, SearchFilter(has_attachment=True), ids_only=True)
    assert not result["message_ids"]
    assert result["partial"] and result["coverage"]["skipped"] == 2
    assert sorted(result["warnings"]) == ["message_not_found", "message_too_large"]
    assert all(headers for _, headers in box.fetches)
    assert q.search(box, SearchFilter(subject="会议"))["message_ids"] == [q.refs.issue(huge)]


def test_batch_read_preserves_request_order_duplicates_and_error_indices(q, box):
    a = q.refs.issue(box.add(1, "已发送", body="自动转发全部附件", attached=True))
    b = q.refs.issue(box.add(1, body="仅模拟数据"))
    gone = box.add(2)
    box.lost.add(gone)
    lost = q.refs.issue(gone)
    result = q.read(box, [a, lost, b, "invalid", a], mode="full", max_chars=3)
    assert [m["message_id"] for m in result["messages"]] == [a, b, a]
    assert result["messages"][0]["text"] == "自动转"
    assert result["messages"][0]["attachments"][0]["attachment_id"]
    assert result["messages"][1]["unread"] is True
    assert result["partial"] and "body_truncated" in result["warnings"]
    assert result["errors"] == [
        {"message_id": lost, "code": "message_not_found", "index": 1},
        {"message_id": "invalid", "code": "stale_reference", "index": 3},
    ]
    meta = q.read(box, [b], mode="headers")
    assert "text" not in meta["messages"][0]
    assert box.fetches[-1][1]


def test_read_and_response_budgets_are_explicit(q, box, monkeypatch):
    first = box.add(1, body="A")
    second = box.add(2, body="B")
    keys = [q.refs.issue(first), q.refs.issue(second)]
    monkeypatch.setattr(queries, "_BODY_BUDGET", box.rows[first].size)
    result = q.read(box, keys)
    assert result["partial"] and len(result["messages"]) == 1
    assert result["errors"][0]["code"] == "read_budget_exceeded"
    monkeypatch.setattr(queries, "_RESPONSE_BYTES", 1)
    assert q.read(box, keys[:1])["errors"][0]["code"] == "response_too_large"
    with pytest.raises(MailError):
        q.read(box, keys * 16)
    with pytest.raises(MailError):
        q.search(box, SearchFilter(), max_results=0)


def test_thread_reconstruction_across_folders_coalesces_anchors_and_preserves_context(q, box):
    first = q.refs.issue(box.add(1))
    second = q.refs.issue(box.add(2, folder="已发送", subject="变更主题", reply=1))
    third = q.refs.issue(box.add(3, references=[1, 2], reply=2))
    same_subject = q.refs.issue(box.add(4))
    box.add(5, folder="垃圾箱", reply=1)
    box.add(6, folder="草稿箱", reply=1)
    result = q.threads(box, [second, first, second, same_subject])
    assert not result["partial"]
    assert len(result["threads"]) == 2
    a, b = result["threads"]
    assert a["anchor_ids"] == [second, first]
    assert a["message_ids"] == [first, second, third]
    assert b["message_ids"] == [same_subject]
    assert "垃圾箱" not in result["coverage"]["folders"]
    assert "草稿箱" not in result["coverage"]["folders"]
    clipped = q.threads(box, [first], max_messages=2)
    assert clipped["threads"][0]["message_ids"] == [first, third]
    assert "thread_truncated" in clipped["threads"][0]["warnings"]
    assert clipped["partial"]


def test_thread_ambiguity_cycles_missing_parent_and_no_id(q, box):
    a = q.refs.issue(box.add(1, reply=2))
    b = q.refs.issue(box.add(2, reply=1))
    dup = q.refs.issue(box.add(3, mid="duplicate"))
    box.add(4, mid="duplicate")
    linked = q.refs.issue(box.add(5, reply="duplicate"))
    missing = q.refs.issue(box.add(6, reply="missing"))
    no_id = q.refs.issue(box.add(7, mid=False))
    result = q.threads(box, [a, b, dup, linked, missing, no_id])
    assert result["partial"]
    first, ambiguous, child, absent, unidentified = result["threads"]
    assert first["message_ids"] == [a, b]
    assert "reference_cycle" in first["warnings"]
    assert ambiguous["message_ids"] == [dup] and child["message_ids"] == [linked]
    assert "duplicate_message_id" in child["warnings"]
    assert "missing_parent" in absent["warnings"]
    assert "missing_message_id" in unidentified["warnings"]


def test_omitted_ancient_seed_still_read_when_thread_search_is_bounded(q, box, monkeypatch):
    anchor = q.refs.issue(box.add(1))
    box.add(2)
    box.add(3)
    monkeypatch.setattr(queries, "_THREAD_HEADERS", 1)
    result = q.threads(box, [anchor, "stale"])
    assert result["threads"][0]["message_ids"] == [anchor]
    assert "thread_scan_limit" in result["warnings"]
    assert result["errors"][0]["code"] == "stale_reference"
    assert result["partial"]


def test_continuation_does_not_return_messages_after_flag_change(q, box):
    oldest = box.add(1, attached=True)
    box.add(2, attached=True)
    filters = SearchFilter(unread=True, has_attachment=True)
    first = q.search(box, filters, max_results=1)
    token = first["next_page_token"]
    assert q.search(box, filters, next_page_token=token)["messages"][0]["has_attachment"]
    box.rows[oldest] = replace(box.rows[oldest], flags=frozenset({r"\Seen"}))
    second = q.search(box, filters, next_page_token=token)
    assert second["partial"] and "flags_changed" in second["warnings"]
    assert not second["messages"]


def test_deleted_ref_read_and_malformed_email_are_isolated(q, box):
    gone = box.add(1, flags=[r"\Deleted"])
    malformed = box.add(2)
    box.rows[malformed] = replace(box.rows[malformed], raw=b"X-Invalid: " + b"x" * 65_540 + b"\r\n\r\n")
    ok = box.add(3)
    result = q.read(box, [q.refs.issue(ref) for ref in (gone, malformed, ok)])
    assert [item["code"] for item in result["errors"]] == [
        "pending_deletion",
        "mime_limit",
    ]
    assert [m["message_id"] for m in result["messages"]] == [q.refs.issue(ok)]
    assert result["partial"]


def test_one_huge_header_does_not_break_the_entire_batch(q, box, monkeypatch):
    refs = [box.add(i) for i in range(1, 6)]
    original_fetch = box.fetch
    attempts = []

    def reject(batch, **options):
        attempts.append(batch)
        if refs[1] in batch:
            raise MailError("message_too_large", "synthetic private detail")
        return original_fetch(batch, **options)

    monkeypatch.setattr(box, "fetch", reject)
    result = q.read(box, [q.refs.issue(r) for r in refs], mode="headers")
    assert result["partial"] and len(result["messages"]) == 4
    assert result["errors"] == [
        {"index": 1, "code": "message_too_large", "message_id": q.refs.issue(refs[1])}
    ]
    assert len(attempts) <= 7


def test_many_malformed_headers_cannot_trigger_unbounded_fetch_retries(q, box, monkeypatch):
    for i in range(1, 65):
        box.add(i)
    attempts = []

    def reject(batch, **_):
        attempts.append(batch)
        raise MailError("message_too_large", "synthetic private detail")

    monkeypatch.setattr(box, "fetch", reject)
    result = q.search(box, SearchFilter())
    assert result["partial"] and result["coverage"]["skipped"] == 64
    assert len(attempts) <= 17


def test_header_budget_can_resume_with_next_page(q, box, monkeypatch):
    refs = [box.add(i) for i in range(1, 4)]
    monkeypatch.setattr(queries, "_HEADER_BUDGET", len(box.rows[refs[0]].raw))
    token = None
    keys = []
    for _ in refs:
        page = q.search(box, SearchFilter(), next_page_token=token)
        keys.extend(page["message_ids"])
        token = page["next_page_token"]
    assert token is None and not page["partial"]
    assert keys == [q.refs.issue(r) for r in refs[::-1]]


def test_many_folders_preserve_small_mailboxes_in_snapshot(q, box):
    for folder in ("INBOX", "已发送", "存档"):
        for i in range(1, 8):
            box.add(i, folder)
    tiny = box.add(1, "归档")
    snapshot = queries._snapshot(
        box,
        SearchFilter(folders=["inbox", "INBOX", "已发送", "存档", "归档"]),
        ids_only=True,
        limit=10,
    )
    assert len(snapshot.refs) == 10
    assert snapshot.candidates == 22
    assert tiny in snapshot.refs
    assert snapshot.folders == ("INBOX", "已发送", "存档", "归档")
    assert not snapshot.coverage()["scan_complete"]
    assert all(sum(r.folder == folder for r in snapshot.refs) == 3 for folder in snapshot.folders[:3])


def test_thread_uses_header_lookup_for_old_parent_and_excludes_mapped_drafts(box, monkeypatch):
    q = Queries(Refs(), folder_roles={"drafts": "存档"})
    parent = box.add(1, folder="已发送")
    unrelated = box.add(2, folder="已发送")
    child = box.add(3, reply=1)
    box.add(4, folder="存档", reply=1)
    monkeypatch.setattr(queries, "_THREAD_HEADERS", 1)
    result = q.threads(box, [q.refs.issue(child)])
    assert result["threads"][0]["message_ids"] == [
        q.refs.issue(parent),
        q.refs.issue(child),
    ]
    assert any("HEADER" in criteria for _, criteria in box.searches)
    assert result["partial"] and "thread_scan_limit" in result["warnings"]
    assert "存档" not in result["coverage"]["folders"]
    assert all(unrelated not in refs for refs, headers in box.fetches if not headers)


def test_invalid_anchor_does_not_trigger_mailbox_scan(q, box):
    ref = box.add(1)
    result = q.threads(box, ["unknown"])
    assert result["errors"][0]["code"] == "stale_reference"
    assert not box.fetches and not box.searches
    box.stale.add(ref.folder)
    result = q.threads(box, [q.refs.issue(ref)])
    assert result["errors"][0]["code"] == "stale_reference"
    assert not box.searches
    assert box.fetches == [([ref], True)]


def test_bulk_selection_scans_all_windows_from_one_snapshot(q, box, monkeypatch):
    monkeypatch.setattr(queries, "_HEADER_WINDOW", 3)
    monkeypatch.setattr(queries, "_MAX_BODIES", 2)
    refs = [box.add(n, body="保留" if n % 2 else "整理") for n in range(1, 9)]
    filters = SearchFilter(keyword="整理")
    assert q.matching_ids(box, filters) == [q.refs.issue(ref) for ref in refs[::-2]]
    assert len(box.searches) == 1 and not q._pages
    assert q.matching_ids(box, SearchFilter(subject="不存在")) == []


@pytest.mark.parametrize(
    "case",
    ["skipped", "folder", "headers", "bodies", "byte_limit", "too_many", "timeout"],
)
def test_bulk_selection_never_returns_an_unverified_prefix(q, box, monkeypatch, case):
    a = box.add(1)
    box.add(2)
    filters = SearchFilter(keyword="模拟")
    if case == "skipped":
        box.lost.add(a)
    elif case == "folder":
        filters = SearchFilter(folders=None)
        box.inaccessible.add("已发送")
    elif case == "headers":
        monkeypatch.setattr(queries, "_SELECTION_HEADERS", 1)
    elif case == "bodies":
        monkeypatch.setattr(queries, "_SELECTION_BODIES", 1)
    elif case == "byte_limit":
        monkeypatch.setattr(queries, "_BODY_BUDGET", box.rows[a].size)
    elif case == "too_many":
        for n in range(3, 102):
            box.add(n)
    else:
        monkeypatch.setattr(queries, "_SELECTION_SECONDS", 0)
    with pytest.raises(MailError) as err:
        q.matching_ids(box, filters)
    assert err.value.code == "incomplete_selection"
    assert not q._pages


def test_attachment_hints_are_scoped_batched_and_only_requested_when_needed(q, box, monkeypatch):
    expected = [box.add(i, attached=True) for i in range(1, 36)]
    expected.append(box.add(1, "已发送", attached=True))
    excluded = box.add(36, subject="排除")
    for ref in expected:
        box.rows[ref] = replace(box.rows[ref], size=queries._MESSAGE_BYTES + 100)
    calls = []

    def hints(batch):
        assert len({(r.folder, r.uidvalidity) for r in batch}) == 1
        assert 1 <= len(batch) <= 32
        calls.append(batch)
        return {r: True for r in batch}

    monkeypatch.setattr(box, "attachment_hints", hints, raising=False)
    assert q.search(box, SearchFilter())["message_ids"]
    assert not calls
    filters = SearchFilter(folders=["INBOX", "已发送"], subject="会议", has_attachment=True)
    result = q.search(box, filters, max_results=100)
    assert not result["partial"]
    assert set(result["message_ids"]) == {q.refs.issue(ref) for ref in expected}
    assert all(m["has_attachment"] for m in result["messages"])
    assert len(calls) == 3 and excluded not in {r for call in calls for r in call}
    assert q.matching_ids(box, filters) == result["message_ids"]
    assert all(headers for _, headers in box.fetches)


def test_attachment_false_and_missing_hints_use_only_necessary_mime(q, box, monkeypatch):
    absent = box.add(1, inline=True)
    large = box.add(2, attached=True)
    box.rows[large] = replace(box.rows[large], size=queries._MESSAGE_BYTES + 100)
    missing = box.add(3)
    ambiguous = box.add(4, attached=True)

    def hints(batch):
        return {
            absent: False,
            large: True,
            ambiguous: 0,
            Ref("INBOX", 7, missing.uid): True,
        }

    monkeypatch.setattr(box, "attachment_hints", hints, raising=False)
    page = q.search(box, SearchFilter(has_attachment=False))
    assert not page["partial"]
    assert page["message_ids"] == [q.refs.issue(missing), q.refs.issue(absent)]
    assert all(m["has_attachment"] is False for m in page["messages"])
    assert {r for refs, headers in box.fetches if not headers for r in refs} == {
        missing,
        ambiguous,
    }


def test_body_keyword_still_verified_after_positive_attachment_hint(q, box, monkeypatch):
    huge = box.add(1, attached=True)
    box.rows[huge] = replace(box.rows[huge], size=queries._MESSAGE_BYTES + 1)
    yes = box.add(2, attached=True, body="匹配正文")
    no = box.add(3, attached=True)
    box.add(4, body="匹配正文")
    monkeypatch.setattr(
        box,
        "attachment_hints",
        lambda batch: {r: r in {huge, yes, no} for r in batch},
        raising=False,
    )
    filters = SearchFilter(has_attachment=True, keyword="匹配正文")
    page = q.search(box, filters)
    assert page["partial"] and "message_too_large" in page["warnings"]
    assert page["message_ids"] == [q.refs.issue(yes)]
    assert {r for refs, headers in box.fetches if not headers for r in refs} == {
        no,
        yes,
    }
    with pytest.raises(MailError) as error:
        q.matching_ids(box, filters)
    assert error.value.code == "incomplete_selection"


@pytest.mark.parametrize("code", ["unsupported", "stale_reference", "network_error"])
def test_only_unsupported_attachment_probe_falls_back_to_mime(q, box, monkeypatch, code):
    ref = box.add(1, attached=True)

    def hints(_):
        raise MailError(code, "probe failure")

    monkeypatch.setattr(box, "attachment_hints", hints, raising=False)
    filters = SearchFilter(has_attachment=True)
    if code == "unsupported":
        assert q.matching_ids(box, filters) == [q.refs.issue(ref)]
        assert any(not headers for _, headers in box.fetches)
    else:
        with pytest.raises(MailError) as error:
            q.matching_ids(box, filters)
        assert error.value.code == code
        assert all(headers for _, headers in box.fetches)
