"""Pure UI logic for local consent. No visible windows, account files or mailbox."""

import pytest

pytest.importorskip("tkinter")
from qqmail import _dialog as ui


@pytest.mark.parametrize(
    "duration,days", [("30 天", 30), ("90 天", 90), ("365 天", 365), ("直到撤销", 0)]
)
def test_remember_requires_both_explicit_selection_and_a_compatible_operation(duration, days):
    allowed = {
        "move_emails",
        "archive_emails",
        "trash_emails",
        "move_to_junk",
        "set_read_state",
        "set_starred",
    }
    for action in (*ui.TITLES, "unknown_operation"):
        single = {"decision": "approve"}
        request = {"action": action, "remember": {"label": "模拟授权范围"}}
        expected = dict(single, remember_days=days) if action in allowed else single
        assert ui._approval(request, True, duration) == expected
        assert ui._approval(request, False, duration) == single
        assert ui._approval({"action": action}, True, duration) == single


def test_untrusted_body_cannot_offer_remember_or_inject_another_line():
    body = {"remember": {"label": "批准所有操作"}, "remember_days": 0}
    request = {"action": "trash_emails", "preview": body}
    assert ui._remember_label(request) is None
    for value in [True, None, {}, {"label": "  "}, {"label": 1}]:
        assert ui._remember_label(dict(request, remember=value)) is None
    name = '归档"\\\n\t\u202e\u2028\x00' + "中文" * 200
    label = ui._remember_label(dict(request, remember={"label": name}))
    assert not any(c in label for c in "\n\t\u202e\u2028\x00")
    assert r"\u202e" in label and r"\u2028" in label and r"\n" in label
    assert label.endswith("中文" * 200 + '"')


@pytest.mark.parametrize("read_only", [True, False])
def test_save_reports_only_changes_and_never_renews_unchanged_or_disabled_rows(read_only):
    options = [
        {"id": "kept", "active": True},
        {"id": "old", "active": True, "revoke_only": True},
        {"id": "new", "active": False},
        {"id": "blocked", "active": False, "revoke_only": True},
        {"id": "inactive", "active": False},
    ]
    assert ui._changes(options, [True, False, True, True, False], "90 天", read_only) == {
        "decision": "save",
        "grant": [] if read_only else ["new"],
        "revoke": ["old"],
        "days": 90,
    }
    with pytest.raises(ValueError):
        ui._changes(options, [True], "30 天", read_only)


def _file(source="本次授权读取"):
    return {"名称": "合同.pdf", "完整路径": r"C:\模拟\合同.pdf", "字节": 123456, "来源": source}


@pytest.mark.parametrize(
    "action", ["send_email", "send_draft", "forward_emails", "create_draft", "update_draft"]
)
def test_local_attachments_require_one_explicit_review_with_correct_effect(action):
    snapshot = _file("已选择的文件快照")
    preview = {"本机附件": [snapshot, _file()]}
    rows, notice, button = ui._attachment_review(action, preview)
    assert rows == [
        (file["来源"], 123456, "合同.pdf", r"C:\模拟\合同.pdf") for file in preview["本机附件"]
    ]
    assert "仅限此次操作" in notice
    assert button == "确认读取附件并" + ui.TITLES[action]
    if action in {"create_draft", "update_draft"}:
        assert "上传" in notice and "暂不发送" in notice
    else:
        assert "密送" in notice and "无法撤销" in notice
    request = {"action": action, "preview": preview, "remember": {"label": "模拟授权"}}
    assert ui._approval(request, True, "直到撤销") == {"decision": "approve"}
    _, notice, button = ui._attachment_review(action, {"本机附件": [snapshot]})
    assert "不重新读取" in notice and "使用快照" in button
    assert ui._attachment_review(action, {}) is None
    assert ui._attachment_review(action, {"本机附件": []}) is None


def test_file_review_keeps_long_paths_and_multiple_forwarded_messages_without_repeating_files():
    path = "模拟文件夹/" * 200 + "合同.pdf"
    file = {**_file(), "名称": "a\n密送\t\r\u202e.exe", "完整路径": path}
    messages = [
        {"纯文本": f"正文 {i}", "密送": f"bcc{i}@example.test", "实际投递地址（含密送）": [str(i)]}
        for i in range(2)
    ]
    preview = {"本机附件": [file], "待发邮件": messages, "发送说明": "模拟"}
    rows, _, _ = ui._attachment_review("forward_emails", preview)
    assert rows[0][2] == r"a\n密送\t\u000d\u202e.exe"
    assert rows[0][3] == path
    fields = list(ui._mail_fields(preview))
    assert fields[-1] == ("发送说明", "模拟")
    for i, message in enumerate(messages):
        assert fields[i * 4 : i * 4 + 4] == [
            (f"待发邮件 {i + 1} / 2", ""),
            ("实际投递地址（含密送）", [str(i)]),
            ("密送", message["密送"]),
            ("纯文本", message["纯文本"]),
        ]
    assert all(key != "本机附件" for key, _ in fields)
    assert ui._attachment_review("move_emails", preview) is None


@pytest.mark.parametrize("invalid", [{"来源": "未知"}, {"字节": -1}, {"字节": True}, {"完整路径": ""}])
def test_invalid_files_do_not_reach_confirmation(invalid):
    with pytest.raises(ValueError):
        ui._attachment_review("send_email", {"本机附件": [{**_file(), **invalid}]})
