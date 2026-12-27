"""Synthetic mail only. No accounts, attachments from disk, or network access."""

from __future__ import annotations

import base64
from email import policy
from email.header import Header
from email.message import EmailMessage
from email.parser import BytesParser

import pytest

from qqmail.contracts import Attachment, MailError
from qqmail.mime import compose, get_attachment, parse_message, prepare_send

ME = "me@example.test"
OTHER = "other@example.test"
BLIND = "blind@example.test"
ALIAS = "alias@example.test"
FILE = Attachment("报告.txt", "text/plain", "保留字节".encode())


def draft(fields: dict, files=(), **kwargs) -> bytes:
    return compose(sender=ME, fields=fields, attachments=list(files), **kwargs)


def parsed(raw: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw)


def parent() -> EmailMessage:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = f"发件人 <{OTHER}>"
    msg["To"] = f"{ME}, {ALIAS}, first@example.test"
    msg["Cc"] = "copy@example.test, FIRST@example.test"
    msg["Bcc"] = BLIND
    msg["Reply-To"] = "reply@example.test"
    msg["Message-ID"] = "<parent@example.test>"
    msg["References"] = "<root@example.test> <prior@example.test>"
    msg["Subject"] = "上月报表"
    msg["Date"] = "Sun, 20 Dec 2026 23:58:30 +0800"
    msg.set_content("原信 <b>不是 HTML</b>\n第二行")
    return msg


def test_gb2312_quoted_printable_headers_and_body():
    subject = Header("开票通知", "gb2312").encode()
    payload = "中文内容".encode("gbk")
    encoded = "".join(f"={octet:02X}" for octet in payload)
    raw = (
        f"Subject: {subject}\r\n"
        "Content-Type: text/plain; charset=gb2312\r\n"
        "Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        f"{encoded}\r\n"
    ).encode()
    mail = parse_message(raw)
    assert mail["subject"] == "开票通知"
    assert mail["text"].strip() == "中文内容"
    assert mail["attachments"] == []


def test_headers_only_never_expose_payload_and_keep_thread_ids():
    src = parent()
    src["In-Reply-To"] = "<prior@example.test>"
    result = parse_message(src.as_bytes(), mode="headers")
    assert result["subject"] == "上月报表"
    assert result["from"] == f"发件人 <{OTHER}>"
    assert result["bcc"] == BLIND
    assert result["reply_to"] == "reply@example.test"
    assert result["date"].endswith("+0800")
    assert result["header_message_id"] == "<parent@example.test>"
    assert result["in_reply_to"] == "<prior@example.test>"
    assert result["references"] == ["<root@example.test>", "<prior@example.test>"]
    assert not {"html", "text", "attachments", "mime_tree"} & result.keys()


def test_unknown_charset_falls_back_to_utf8_or_gb18030():
    raw = b"Content-Type: text/plain; charset=unknown-charset\r\n\r\n"
    assert parse_message(raw + "测试".encode("gb18030"))["text"] == "测试"
    assert parse_message(raw + "测试".encode())["text"] == "测试"


def test_mime_charset_does_not_interpret_python_escape_sequences():
    raw = b"Content-Type: text/plain; charset=unicode_escape\r\n\r\n\\ud800"
    assert parse_message(raw)["text"].encode("utf-8") == b"\\ud800"


def test_non_ascii_unencoded_header_is_readable():
    raw = "Subject: 摘要\r\nFrom: 显示名 <other@example.test>\r\n\r\n正文".encode()
    summary = parse_message(raw, mode="headers")
    assert summary["from"] == "显示名 <other@example.test>"
    assert summary["subject"] == "摘要"


def test_html_only_yields_text_and_no_active_or_remote_resources():
    raw = EmailMessage()
    raw.set_content(
        "<p>第一行 &amp; 末尾<br>第二行</p><script>SECRET</script><style>BAD</style>"
        '<img src="https://tracker.invalid/p" onload="run()" alt="图">'
        '<iframe src="https://tracker.invalid/page">FRAME</iframe>'
        '<a href="jav&#x61;script:bad()">危险</a><a href="//tracker.invalid">匿名</a>'
        '<a href="https://docs.example.test">网页</a><svg onload="bad()">SVG</svg>'
        '<object data="bad">OBJECT</object>',
        subtype="html",
    )
    result = parse_message(raw.as_bytes(), mode="html")
    assert "第一行 & 末尾\n第二行" in result["text"]
    assert "网页" in result["text"]
    assert 'href="https://docs.example.test"' in result["html"]
    for mark in (
        "SECRET",
        "FRAME",
        "BAD",
        "SVG",
        "OBJECT",
        "bad()",
        "tracker.invalid",
        "onload",
    ):
        assert mark not in result["html"]
        assert mark not in result["text"]
    assert "html" not in parse_message(raw.as_bytes())


def test_missing_attachment_names_duplicate_names_and_text_body():
    mail = parent()
    mail.add_attachment(b"alpha", maintype="text", subtype="plain", filename="../note.txt")
    mail.add_attachment(b"beta", maintype="text", subtype="plain", filename="note.txt")
    mail.add_attachment(b"\xff\xfe", maintype="application", subtype="octet-stream")
    raw = mail.as_bytes()
    result = parse_message(raw, mode="full")
    files = result["attachments"]
    assert "alpha" not in result["text"]
    assert [f["filename"] for f in files] == [
        "note.txt",
        "note.txt",
        "attachment-4.bin",
    ]
    assert [f["size_bytes"] for f in files] == [5, 4, 2]
    assert [get_attachment(raw, f["attachment_id"]).data for f in files] == [
        b"alpha",
        b"beta",
        b"\xff\xfe",
    ]
    assert result["mime_tree"]["parts"][2]["attachment_id"] == files[1]["attachment_id"]
    for bad_id in ("note.txt", "1", "2.1", "../3", "4\x00"):
        with pytest.raises(MailError) as caught:
            get_attachment(raw, bad_id)
        assert caught.value.code == "attachment_not_found"


def test_related_inline_images_are_not_normal_attachments():
    src = parent()
    src.add_alternative('<p>html</p><img src="cid:logo"><img src="cid:stamp">', subtype="html")
    rich = src.get_payload(1)
    for cid in ("logo", "stamp"):
        rich.add_related(cid.encode(), maintype="image", subtype="png", cid=f"<{cid}>")
    src.add_attachment(b"one", maintype="application", subtype="pdf", filename="a.pdf")
    raw = src.as_bytes()
    result = parse_message(raw, mode="full")
    assert "cid:logo" in result["html"]
    assert result["text"].startswith("原信")
    assert [item["inline"] for item in result["attachments"]] == [True, True, False]
    assert [item["content_id"] for item in result["attachments"]] == [
        "logo",
        "stamp",
        "",
    ]
    assert [item["attachment_id"] for item in result["attachments"]] == [
        "1.2.2",
        "1.2.3",
        "2",
    ]
    assert get_attachment(raw, "1.2.2").data == b"logo"
    updated = draft({"subject": "新标题"}, existing=raw)
    sent, _ = prepare_send(updated, sender=ME)
    assert [item["attachment_id"] for item in parse_message(sent)["attachments"]] == [
        "1.2.2",
        "1.2.3",
        "2",
    ]
    assert get_attachment(sent, "1.2.3").data == b"stamp"


def test_related_start_picks_explicit_root():
    raw = (
        b'Content-Type: multipart/related; boundary="test"; start="<html>"\r\n\r\n'
        b"--test\r\nContent-ID: <inline>\r\nContent-Type: text/plain\r\n\r\nignore me\r\n"
        b"--test\r\nContent-ID: <html>\r\nContent-Type: text/html\r\n\r\n<p>real</p>\r\n--test--\r\n"
    )
    result = parse_message(raw)
    assert result["text"] == "real"
    assert result["attachments"][0]["inline"]


def test_truncation_limits_visible_result_and_preserves_full_attachment():
    raw = draft({"html": "<div><p>" + "中文" * 90 + "</p></div>"}, [FILE])
    result = parse_message(raw, mode="full", max_chars=32)
    assert len(result["text"]) == 32
    assert len(result["html"]) <= 32
    assert result["truncated"]
    assert get_attachment(raw, result["attachments"][0]["attachment_id"]) == FILE
    assert parse_message(raw, max_chars=0)["text"] == ""
    assert not parse_message(raw)["truncated"]


@pytest.mark.parametrize("initial_mode", ["text", "html", "full"])
def test_body_continuation_is_unicode_safe_and_can_pass_the_single_read_limit(initial_mode):
    raw = draft({"text": "中文📮" * 38000}, [FILE])
    first = parse_message(raw, mode=initial_mode, max_chars=99_998)
    assert first["next_offset"] == 99_998 and first["truncated"]
    last = parse_message(raw, mode="text", max_chars=16_000, offset=first["next_offset"])
    assert not last["truncated"] and last["next_offset"] is None
    assert first["text"] + last["text"] == "中文📮" * 38000 + "\n"
    assert first["attachments"] == last["attachments"]


@pytest.mark.parametrize("mode,offset", [("full", 1), ("html", 2), ("text", -1), ("text", 1000)])
def test_invalid_body_continuation_is_explicit(mode, offset):
    with pytest.raises(MailError) as error:
        parse_message(draft({"text": "短文"}), mode=mode, offset=offset)
    assert error.value.code == "invalid_offset"


def test_mime_resource_limits_do_not_disclose_content():
    many = b"Content-Type: multipart/mixed; boundary=b\n\n" + 520 * b"--b\n\nSECRET\n" + b"--b--\n"
    deep = b"Content-Type: message/rfc822\n\n" * 30 + b"Subject: SECRET\n\nbody"
    huge_header = b"Subject: " + b"SECRET" * 12000 + b"\n\nbody"
    for raw in (many, deep, huge_header):
        with pytest.raises(MailError) as caught:
            parse_message(raw, mode="full")
        assert caught.value.code == "mime_limit"
        assert "SECRET" not in str(caught.value)


def test_compose_text_html_and_bcc_then_prepare_send():
    raw = draft(
        {
            "to": [f"测试收件人 <{OTHER}>"],
            "cc": ["copy@example.test", OTHER],
            "bcc": [BLIND, BLIND],
            "subject": "传输协议测试",
            "text": "文本",
            "html": "<b>格式</b>",
        },
        [FILE],
    )
    assert parse_message(raw)["bcc"] == BLIND
    assert parsed(raw).get_content_type() == "multipart/mixed"
    data, envelope = prepare_send(raw, sender=ME)
    assert envelope == [OTHER, "copy@example.test", BLIND]
    assert BLIND.encode() not in data
    assert b"\r\nBcc:" not in data
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert parsed(raw)["Message-ID"] == parsed(data)["Message-ID"]
    result = parse_message(data, mode="full")
    assert result["text"].strip() == "文本"
    assert result["html"].strip() == "<b>格式</b>"
    assert result["from"] == ME
    assert result["subject"] == "传输协议测试"
    assert get_attachment(data, result["attachments"][0]["attachment_id"]) == FILE


def test_blind_only_send_and_empty_draft():
    sent, recipients = prepare_send(draft({"bcc": [BLIND], "text": "hi"}), sender=ME)
    assert recipients == [BLIND]
    assert BLIND.encode() not in sent
    raw = draft({})
    assert parse_message(raw)["subject"] == ""
    with pytest.raises(MailError, match="收件人"):
        prepare_send(raw, sender=ME)


def test_reply_reply_all_and_explicit_overrides():
    src = parent().as_bytes()
    one = parse_message(draft({"text": "回复"}, parent=src))
    assert one["to"] == "reply@example.test"
    assert one["cc"] == one["bcc"] == ""
    assert one["subject"] == "Re: 上月报表"
    assert one["in_reply_to"] == "<parent@example.test>"
    assert one["references"] == [
        "<root@example.test>",
        "<prior@example.test>",
        "<parent@example.test>",
    ]
    assert "> 原信" in one["text"]
    assert "> 第二行" in one["text"]
    reply = draft(
        {"html": "<p>回复</p>"},
        parent=src,
        reply_all=True,
        own_addresses=[ALIAS.upper()],
    )
    result = parse_message(reply, mode="full")
    assert result["cc"] == "first@example.test, copy@example.test"
    assert result["bcc"] == ""
    assert "&lt;b&gt;" in result["html"]
    assert BLIND not in result["text"]
    custom = draft(
        {"to": [OTHER], "cc": [], "text": "好"},
        parent=src,
        reply_all=True,
        quote_parent=False,
    )
    custom_result = parse_message(custom)
    assert custom_result["to"] == OTHER
    assert custom_result["cc"] == ""
    assert custom_result["text"].strip() == "好"
    patched = draft({"text": "只改正文"}, existing=reply)
    assert parse_message(patched)["references"] == one["references"]
    assert parse_message(patched)["in_reply_to"] == "<parent@example.test>"


def test_reply_defaults_fallback_and_no_duplicate_prefix():
    src = parent()
    del src["Reply-To"]
    del src["References"]
    src["In-Reply-To"] = "<fallback@example.test>"
    src.replace_header("Subject", "Re: 会议")
    result = parse_message(draft({}, parent=src.as_bytes()))
    assert OTHER in result["to"]
    assert result["references"] == ["<fallback@example.test>", "<parent@example.test>"]
    assert result["subject"] == "Re: 会议"
    del src["Message-ID"]
    result = parse_message(draft({}, parent=src.as_bytes()))
    assert result["in_reply_to"] == ""


def test_reply_to_own_mail_targets_other_participants_in_reply_all():
    src = parent()
    src.replace_header("Reply-To", ME)
    result = parse_message(draft({}, parent=src.as_bytes(), reply_all=True, own_addresses=[ALIAS]))
    assert result["to"] == "first@example.test"
    assert result["cc"] == "copy@example.test"


def test_patch_preserves_omitted_fields_replaces_body_and_removes_attachments_explicitly():
    raw = draft(
        {
            "to": [OTHER],
            "bcc": [BLIND],
            "subject": "初稿",
            "text": "old",
            "html": "<p>stale</p>",
        },
        [FILE],
    )
    mid = parse_message(raw)["header_message_id"]
    updated = draft({"text": "new", "subject": "新标题"}, existing=raw)
    result = parse_message(updated, mode="full")
    assert result["header_message_id"] != mid
    assert result["to"] == OTHER
    assert result["bcc"] == BLIND
    assert result["subject"] == "新标题"
    assert result["text"].strip() == "new"
    assert result["html"] == ""
    assert get_attachment(updated, result["attachments"][0]["attachment_id"]) == FILE
    replaced = draft(
        {"bcc": [], "html": "<i>new html</i>"},
        existing=updated,
        keep_attachments=False,
    )
    result = parse_message(replaced, mode="full")
    assert result["bcc"] == ""
    assert result["text"].strip() == "new html"
    assert result["html"].strip() == "<i>new html</i>"
    assert result["attachments"] == []


def test_forward_preserves_nested_payloads_without_recipient_or_thread_inheritance():
    src = parent()
    src["Resent-Bcc"] = "SECRET@example.test"
    src["Delivered-To"] = BLIND
    src.add_attachment(FILE.data, maintype="text", subtype="plain", filename=FILE.name)
    forwarded = draft({"to": ["new@example.test"], "text": "供参考"}, forward=src.as_bytes())
    sent, recipients = prepare_send(forwarded, sender=ME)
    assert recipients == ["new@example.test"]
    assert BLIND.encode() not in sent
    assert b"SECRET" not in sent
    result = parse_message(sent)
    assert result["subject"] == "Fwd: 上月报表"
    assert not result["in_reply_to"] and not result["references"]
    assert result["text"].strip() == "供参考"
    eml = get_attachment(sent, result["attachments"][0]["attachment_id"])
    assert eml.content_type == "message/rfc822"
    nested = parse_message(eml.data)
    assert nested["text"].startswith("原信")
    assert get_attachment(eml.data, nested["attachments"][0]["attachment_id"]) == FILE


def test_draft_send_rebuilds_header_allowlist_and_strips_resent():
    src = parent()
    src["Resent-From"] = "forged@example.test"
    src["Resent-Bcc"] = "hidden@example.test"
    src["Return-Path"] = "<forged@example.test>"
    src["Disposition-Notification-To"] = "forged@example.test"
    sent, envelope = prepare_send(src.as_bytes(), sender=ME)
    assert parsed(sent)["From"] == ME
    assert "hidden@example.test" not in envelope
    assert b"forged" not in sent
    assert b"Resent-" not in sent
    assert BLIND in envelope and BLIND.encode() not in sent


@pytest.mark.parametrize(
    "field,value",
    [
        ("subject", "first\r\nBcc: SECRET@example.test"),
        ("subject", "first\u2028Bcc: SECRET@example.test"),
        ("to", [f"{OTHER}\nBcc: SECRET@example.test"]),
        ("cc", [f"{OTHER}, SECRET@example.test"]),
        ("bcc", ["SECRET@invalid..example"]),
        ("to", ["SECRET@test@domain"]),
        ("to", ["SECRET"]),
        ("to", [f"LIST: SECRET@example.test, {OTHER};"]),
        ("to", ["SECRET <safe@example.test> <hidden@example.test>"]),
        ("to", ["SECRET <SECRET@bad local>"]),
        ("from", ["SECRET@example.test"]),
    ],
)
def test_injection_and_ambiguous_addresses_rejected_without_echoing_input(field, value):
    with pytest.raises(MailError) as caught:
        draft({field: value})
    assert "SECRET" not in str(caught.value)


def test_duplicate_draft_recipients_and_ambiguous_reply_to_rejected():
    raw = b"To: alice@example.test\r\nTo: hidden@example.test\r\n\r\ntext"
    with pytest.raises(MailError):
        prepare_send(raw, sender=ME)
    ambiguous = b"Reply-To: a@example.test\nReply-To: b@example.test\n\ntext"
    with pytest.raises(MailError):
        draft({}, parent=ambiguous)
    assert parse_message(draft({"to": [OTHER]}, parent=ambiguous))["to"] == OTHER


def test_rfc2047_header_newline_and_bad_filename_rejected():
    payload = base64.b64encode(b"bad\nBcc: SECRET@example.test").decode()
    with pytest.raises(MailError):
        draft({"to": [f"=?utf-8?b?{payload}?= <{OTHER}>"]})
    with pytest.raises(MailError):
        draft({"subject": f"=?utf-8?b?{payload}?="})
    for unsafe in ("../invoice.csv", "bad\r\nBcc: bad@example.test", "bad\udfff"):
        with pytest.raises(MailError):
            draft({}, [Attachment(unsafe, "text/plain", b"none")])


@pytest.mark.parametrize("kind", ["multipart/signed", "multipart/encrypted", "application/pkcs7-mime"])
def test_protected_draft_not_rewritten_or_sent(kind):
    raw = f"To: {OTHER}\r\nContent-Type: {kind}\r\n\r\nsigned".encode()
    with pytest.raises(MailError) as caught:
        draft({"text": "overwrite"}, existing=raw)
    assert caught.value.code == "protected_draft"
    with pytest.raises(MailError) as caught:
        prepare_send(raw, sender=ME)
    assert caught.value.code == "protected_draft"


def test_attached_rfc822_base64_decoded_for_read_and_private_headers_removed_on_forward():
    original = parent().as_bytes()
    raw = (
        b"Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(original)
    )
    assert get_attachment(raw, "1").data == original
    fwd = draft({"to": [OTHER]}, forward=raw)
    assert BLIND.encode() not in fwd
    wrapped = get_attachment(fwd, "2").data
    nested = parse_message(get_attachment(wrapped, "1").data)
    assert nested["bcc"] == ""
    assert nested["text"].startswith("原信")


def test_eml_binary_attachment_from_third_party_strips_bcc_on_forward_and_send():
    msg = parent()
    msg.add_attachment(
        parent().as_bytes(),
        maintype="application",
        subtype="octet-stream",
        filename="note.eml",
    )
    forward = draft({"to": [OTHER]}, forward=msg.as_bytes())
    nested = get_attachment(get_attachment(forward, "2").data, "2")
    assert nested.content_type == "message/rfc822"
    assert BLIND.encode() not in nested.data
    wire, _ = prepare_send(msg.as_bytes(), sender=ME)
    assert BLIND.encode() not in get_attachment(wire, "2").data


def test_patch_with_same_parent_preserves_custom_subject_and_quotes_once():
    src = parent().as_bytes()
    old = draft({"subject": "自拟主题", "to": [OTHER], "text": "已回复"}, parent=src)
    patched = draft({"cc": [ALIAS]}, existing=old, parent=src)
    content = parse_message(patched)
    assert content["subject"] == "自拟主题"
    assert content["to"] == OTHER
    assert content["cc"] == ALIAS
    assert content["text"].count("原信") == 1


def test_draft_with_inline_signed_body_not_rewritten():
    raw = b"To: other@example.test\r\n\r\n-----BEGIN PGP SIGNED MESSAGE-----\r\n"
    with pytest.raises(MailError) as caught:
        draft({"text": "replacement"}, existing=raw)
    assert caught.value.code == "protected_draft"


def test_named_inline_pdf_counts_as_an_ordinary_attachment():
    src = parent()
    src.add_attachment(
        b"document",
        maintype="application",
        subtype="pdf",
        filename="invoice.pdf",
        disposition="inline",
    )
    assert parse_message(src.as_bytes())["attachments"][0]["inline"] is False


def test_raw_utf8_reply_address_and_idna_domains():
    raw = "From: 作者 <other@example.test>\r\nSubject: 题目\r\n\r\nbody".encode()
    src = draft({"cc": ["user@例子.测试"]}, parent=raw)
    _, targets = prepare_send(src, sender=ME)
    assert targets == [OTHER, "user@xn--fsqu00a.xn--0zwm56d"]


def test_legacy_period_in_display_name_and_encoded_chinese_filename():
    raw = (
        b"From: Dr. Zhang <other@example.test>\r\n"
        b"Content-Type: application/octet-stream\r\n"
        b'Content-Disposition: attachment; filename="=?gbk?b?1tDOxA==?=.txt"\r\n'
        b"\r\nbytes"
    )
    assert get_attachment(raw, "1").name == "中文.txt"
    _, recipients = prepare_send(draft({"text": "thank you"}, parent=raw), sender=ME)
    assert recipients == [OTHER]


def test_malformed_base64_never_reported_as_successful_download():
    raw = (
        b"Content-Type: multipart/mixed; boundary=x\r\n\r\n--x\r\n\r\nbody\r\n--x\r\n"
        b"Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        b"a\r\n--x--\r\n"
    )
    result = parse_message(raw)
    assert result["text"] == "body"
    assert result["attachments"][0]["error"] == "invalid_attachment"
    assert result["attachments"][0]["size_bytes"] is None
    with pytest.raises(MailError) as caught:
        get_attachment(raw, "2")
    assert caught.value.code == "invalid_attachment"


def test_external_draft_binary_part_preserved_without_requiring_8bitmime():
    raw = (
        b"To: other@example.test\r\nContent-Type: multipart/mixed; boundary=x\r\n\r\n"
        b"--x\r\n\r\nbody\r\n--x\r\nContent-Type: application/octet-stream\r\n"
        b'Content-Disposition: attachment; filename="data.bin"\r\n'
        b"Content-Transfer-Encoding: 8bit\r\n\r\n\xff\xfe\x00\x80\r\n--x--\r\n"
    )
    sent, _ = prepare_send(raw, sender=ME)
    assert sent.isascii()
    assert get_attachment(sent, "2").data == b"\xff\xfe\x00\x80"
