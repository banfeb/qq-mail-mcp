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
