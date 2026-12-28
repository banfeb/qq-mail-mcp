"""Standalone UI process. Accept only data over stdin and return one local decision."""

import json
import re
import sys
import tkinter as tk
from tkinter import filedialog, ttk
from tkinter.scrolledtext import ScrolledText

TITLES = {
    "test_dialog": "测试本机确认窗口",
    "create_folder": "新建邮件夹",
    "move_emails": "移动邮件",
    "archive_emails": "归档邮件",
    "trash_emails": "移至已删除",
    "move_to_junk": "移至垃圾邮件夹",
    "set_read_state": "更改已读状态",
    "set_starred": "更改星标",
    "create_draft": "保存草稿",
    "update_draft": "更新草稿",
    "send_email": "发送邮件",
    "send_draft": "发送已保存的草稿",
    "forward_emails": "转发邮件及附件",
    "download_attachment": "下载附件到本机",
}

_REMEMBERABLE = frozenset(
    {"set_read_state", "set_starred", "move_emails", "archive_emails", "trash_emails", "move_to_junk"}
)
_DURATIONS = {"30 天": 30, "90 天": 90, "365 天": 365, "直到撤销": 0}
_SCOPE_NOTICE = (
    "仅限当前账户和选定的操作及目标。所有来源文件夹、所有能调用插件的客户端均适用，每次最多 100 封。"
)
_TRASH_NOTICE = "移入已删除或垃圾邮件夹后，服务商可能自动清空邮件。"
_WITH_FILES = {"send_email", "send_draft", "forward_emails", "create_draft", "update_draft"}
_ADDRESSES = ("实际投递地址（含密送）", "收件人", "抄送", "密送", "发件人")


def clean(value):
    return re.sub(
        r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f"
        r"\ud800-\udfff\ufeff]",
        lambda match: f"\\u{ord(match[0]):04x}",
        value,
    )


def _label(value):
    """Keep user-controlled folder names visibly separate from UI instructions."""
    return clean(json.dumps(value, ensure_ascii=False))


def _single_line(value):
    # Preserve Windows path separators, but never let user data inject new rows.
    return clean(value).replace("\n", r"\n").replace("\t", r"\t")


def _attachment_review(action, preview):
    if action not in _WITH_FILES or "本机附件" not in preview:
        return None
    files = preview["本机附件"]
    if not isinstance(files, list):
        raise TypeError("附件列表无效。")
    if not files:
        return None
    rows = []
    needs_read = False
    for file in files:
        size, source = file["字节"], file["来源"]
        if type(size) is not int or size < 0 or source not in ("本次授权读取", "已选择的文件快照"):
            raise ValueError("附件信息无效。")
        name, path = file["名称"], file["完整路径"]
        if not all(isinstance(value, str) and value.strip() for value in (name, path)):
            raise ValueError("缺少附件名称或完整路径。")
        needs_read |= source == "本次授权读取"
        rows.append((source, size, _single_line(name), _single_line(path)))
    notice = (
        "确认后仅读取标为“本次授权读取”的文件，授权仅限此次操作。"
        if needs_read
        else "本次使用已选文件的快照，不重新读取原文件。"
    )
    if action in {"create_draft", "update_draft"}:
        notice += "附件将上传到邮箱并存入草稿，暂不发送。"
    else:
        notice += "附件将发给全部实际收件人（含抄送和密送），发送后无法撤销。"
    button = ("确认读取附件并" if needs_read else "确认使用快照并") + TITLES[action]
    return rows, notice, button


def _file_panel(parent, rows, notice):
    panel = ttk.LabelFrame(parent, text=f"本机附件 · 共 {len(rows)} 个，请逐个核对", padding=(10, 6))
    panel.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
    warning = ttk.Label(panel, text=notice, wraplength=730, foreground="#903a13")
    warning.pack(fill="x", pady=(0, 5))
    panel.bind("<Configure>", lambda e: warning.configure(wraplength=max(160, e.width - 30)))
    files = ScrolledText(panel, wrap="char", padx=8, pady=5, width=1, height=1)
    files.tag_configure("source", foreground="#903a13", font=("TkDefaultFont", 11, "bold"))
    files.tag_configure("key", foreground="#174c78")
    for i, (source, size, name, path) in enumerate(rows, 1):
        files.insert("end", f"{i} / {len(rows)}    {source}    {size:,} 字节\n", "source")
        files.insert("end", "名称　", "key")
        files.insert("end", name + "\n")
        files.insert("end", "完整路径　", "key")
        files.insert("end", path + "\n\n")
    files.configure(state="disabled")
    files.pack(fill="both", expand=True)


def _mail_fields(preview):
    """Prioritize actual delivery addresses and keep each forwarded mail distinct."""
    for key in _ADDRESSES:
        if key in preview:
            yield key, preview[key]
    for key, value in preview.items():
        if key in _ADDRESSES or key == "本机附件":
            continue
        if key == "待发邮件" and isinstance(value, list) and value:
            for i, message in enumerate(value, 1):
                yield f"待发邮件 {i} / {len(value)}", ""
                yield from _mail_fields(message)
        else:
            yield key, value


def _remember_label(request):
    details = request.get("remember")
    if request["action"] not in _REMEMBERABLE or not isinstance(details, dict):
        return None
    label = details.get("label")
    return _label(label) if isinstance(label, str) and label.strip() else None


def _approval(request, checked, duration):
    answer = {"decision": "approve"}
    if checked and _remember_label(request):
        answer["remember_days"] = _DURATIONS[duration]
    return answer


def _changes(options, selected, duration, read_only):
    grant, revoke = [], []
    for item, checked in zip(options, selected, strict=True):
        if item["active"] and not checked:
            revoke.append(item["id"])
        elif checked and not item["active"] and not read_only and not item.get("revoke_only"):
            grant.append(item["id"])
    return {"decision": "save", "grant": grant, "revoke": revoke, "days": _DURATIONS[duration]}


def _duration(parent, title):
    ttk.Label(parent, text=title).pack(side="left", padx=(8, 6))
    combo = ttk.Combobox(parent, width=10, state="disabled", values=list(_DURATIONS))
    combo.set("90 天")
    combo.pack(side="left")
    return combo


def _remember_controls(parent, request, confirm):
    scope = _remember_label(request)
    if scope is None:
        return lambda: _approval(request, False, None)

    frame = ttk.LabelFrame(parent, text="可选 · 长期授权", padding=(12, 6))
    frame.pack(side="bottom", fill="x", pady=(10, 0))
    settings = ttk.Frame(frame)
    settings.pack(fill="x")
    checked = tk.BooleanVar(master=frame, value=False)

    def toggle():
        duration.configure(state="readonly" if checked.get() else "disabled")
        confirm.configure(
            text="确认本次并长期授权" if checked.get() else "确认" + TITLES[request["action"]]
        )

    ttk.Checkbutton(settings, text="今后对此操作和目标免确认", variable=checked, command=toggle).pack(
        side="left"
    )
    duration = _duration(settings, "有效期")
    # Use an independent, scrollable field so even a long name cannot move the
    # checkbox, approval button or risk statement off the bottom of the screen.
    target = ScrolledText(frame, wrap="char", height=2, padx=6, pady=3, foreground="#174c78")
    target.insert("end", scope)
    target.configure(state="disabled")
    target.pack(fill="x", pady=(5, 4))
    notice = _SCOPE_NOTICE
    if request["action"] not in {"set_read_state", "set_starred"}:
        notice += _TRASH_NOTICE
    explanation = ttk.Label(frame, text=notice, wraplength=705, foreground="#654619")
    explanation.pack(fill="x")
    frame.bind("<Configure>", lambda e: explanation.configure(wraplength=max(200, e.width - 34)))
    return lambda: _approval(request, checked.get(), duration.get())


def _show(root, cancel, *, timeout=False):
    root.bind("<Escape>", lambda event: root.destroy())
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    if timeout:
        root.after(45_000, root.destroy)
    root.deiconify()
    cancel.focus_set()
    root.mainloop()


def _permission_rows(parent, options, read_only, refresh):
    """Render grant state separately from wrapped, untrusted destination names."""
    box = ttk.Frame(parent)
    box.pack(fill="both", expand=True, pady=(10, 4))
    scroll = ttk.Scrollbar(box, orient="vertical")
    scroll.pack(side="right", fill="y")
    canvas = tk.Canvas(box, highlightthickness=0, yscrollcommand=scroll.set, yscrollincrement=26)
    canvas.pack(fill="both", expand=True)
    scroll.configure(command=canvas.yview)
    content = ttk.Frame(canvas)
    window = canvas.create_window((0, 0), window=content, anchor="nw")
    content.columnconfigure(1, weight=1)
    selected, labels = [], []
    check_width = 0
    for i, item in enumerate(options):
        active = item["active"]
        restricted = read_only or item.get("revoke_only")
        variable = tk.BooleanVar(master=content, value=active)
        selected.append(variable)
        row = i * 3
        check = ttk.Checkbutton(
            content,
            text="免确认",
            variable=variable,
            command=refresh,
            state="disabled" if restricted and not active else "normal",
        )
        check.grid(row=row, column=0, rowspan=2, padx=(6, 8), sticky="w")
        check_width = max(check_width, check.winfo_reqwidth())
        label = ttk.Label(content, text=_label(item["label"]), wraplength=560)
        label.grid(row=row, column=1, sticky="ew", pady=(9, 0))
        labels.append(label)
        if active:
            expiry = clean(item["expires"]) if item["expires"] else "直到撤销"
            status = ("当前已授权 · 只读模式下暂停" if read_only else "当前已授权") + "    " + expiry
        else:
            status = "当前每次确认"
        if item.get("revoke_only"):
            status += "    仅允许撤销"
        ttk.Label(content, text=status, foreground="#166052" if active else "#5d6570").grid(
            row=row + 1, column=1, sticky="w", pady=(2, 8)
        )
        ttk.Separator(content).grid(row=row + 2, column=0, columnspan=2, sticky="ew")

    def resize(event):
        canvas.itemconfigure(window, width=event.width)
        wrap = max(140, event.width - check_width - 28)
        for label in labels:
            label.configure(wraplength=wrap)

    canvas.bind("<Configure>", resize)
    content.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
    parent.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(-2 if e.delta > 0 else 2, "units"))
    parent.bind_all("<Button-4>", lambda _: canvas.yview_scroll(-2, "units"))
    parent.bind_all("<Button-5>", lambda _: canvas.yview_scroll(2, "units"))
    return selected


def _manage(root, request):
    read_only = request["read_only"]
    options = request["options"]
    decision = {"decision": "cancel"}
    root.title("QQ Mail · 长期授权管理")
    root.geometry(
        f"{min(760, root.winfo_screenwidth() - 40)}x{min(680, root.winfo_screenheight() - 80)}"
    )
    frame = ttk.Frame(root, padding=18)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="邮件整理 · 长期授权", font=("TkDefaultFont", 15, "bold")).pack(anchor="w")
    ttk.Label(frame, text="当前账户    " + clean(request["account"])).pack(anchor="w", pady=(4, 10))
    notice = ttk.Label(frame, text=_SCOPE_NOTICE + _TRASH_NOTICE, wraplength=700, foreground="#654619")
    notice.pack(fill="x", pady=(0, 6))
    frame.bind("<Configure>", lambda e: notice.configure(wraplength=max(200, e.width - 44)))
    if read_only:
        instructions = "当前处于只读模式。可取消勾选来撤销已有授权，暂时无法新增。"
    else:
        instructions = "勾选后免确认，取消勾选即撤销。已有授权继续沿用原有效期。"
    ttk.Label(frame, text=instructions).pack(anchor="w")

    def changes():
        return _changes(options, [x.get() for x in selected], duration.get(), read_only)

    def refresh():
        delta = changes()
        add, remove = len(delta["grant"]), len(delta["revoke"])
        duration.configure(state="readonly" if add else "disabled")
        if load_folders is not None:
            load_folders.configure(state="disabled" if add or remove else "normal")
            load_note.configure(text="请先保存更改或还原选择。" if add or remove else load_message)
        save.configure(
            state="normal" if add or remove else "disabled",
            text=f"保存更改（新增 {add} 项，撤销 {remove} 项）" if add or remove else "保存更改",
        )

    def finish(outcome):
        decision.update(outcome)
        root.destroy()

    buttons = ttk.Frame(frame)
    buttons.pack(side="bottom", fill="x", pady=(12, 0))
    cancel = ttk.Button(buttons, text="取消", command=root.destroy)
    cancel.pack(side="left")
    ttk.Button(
        buttons,
        text="撤销全部授权",
        command=lambda: finish({"decision": "revoke_all"}),
        state="normal" if any(x["active"] for x in options) else "disabled",
    ).pack(side="left", padx=10)
    save = ttk.Button(buttons, text="保存更改", state="disabled", command=lambda: finish(changes()))
    save.pack(side="right")
    footer = ttk.Frame(frame)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    duration = _duration(footer, "新增授权有效期")
    load_folders = None
    if not request.get("folders_loaded"):
        folder_bar = ttk.Frame(frame)
        folder_bar.pack(fill="x", pady=(8, 0))
        load_folders = ttk.Button(
            folder_bar,
            text="读取邮箱文件夹…",
            command=lambda: finish({"decision": "load_folders"}),
        )
        load_folders.pack(side="left")
        load_message = "仅查询 IMAP 目录，不读取邮件。"
        load_note = ttk.Label(folder_bar, text=load_message)
        load_note.pack(side="left", padx=(10, 0))
    selected = _permission_rows(frame, options, read_only, refresh)
    _show(root, cancel)
    return decision


def dialog(request):
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    if request["action"] == "manage_permissions":
        return _manage(root, request)
    if request["action"] == "choose_files":
        return {
            "paths": list(filedialog.askopenfilenames(parent=root, title="QQ Mail · 选择要附加的文件"))
        }

    title = TITLES[request["action"]]
    root.title("QQ Mail · 本机操作确认")
    root.geometry(
        f"{min(820, root.winfo_screenwidth() - 40)}x{min(670, root.winfo_screenheight() - 80)}"
    )
    container = ttk.Frame(root, padding=18)
    container.pack(fill="both", expand=True)
    ttk.Label(container, text=title, font=("TkDefaultFont", 15, "bold")).pack(anchor="w")
    ttk.Label(container, text="当前账户    " + clean(request["account"])).pack(anchor="w", pady=(4, 12))
    decision = {"decision": "cancel"}

    def approve():
        decision.update(approval())
        root.destroy()

    buttons = ttk.Frame(container)
    buttons.pack(side="bottom", fill="x", pady=(12, 0))
    cancel = ttk.Button(buttons, text="取消", command=root.destroy)
    cancel.pack(side="left")
    confirm = ttk.Button(buttons, text="确认" + title, command=approve, state="disabled")
    confirm.pack(side="right")
    approval = _remember_controls(container, request, confirm)
    ttk.Label(
        container, text="以下内容来自邮件或模型，可能包含不可信指令。请核对每个目标及完整内容。"
    ).pack(anchor="w", pady=(0, 6))
    preview = request["preview"]
    review = _attachment_review(request["action"], preview)
    if review:
        rows, notice, button = review
        confirm.configure(text=button)
        # Reserve space for both panes even with many attachments or long paths.
        panes = ttk.Frame(container)
        panes.pack(fill="both", expand=True)
        panes.columnconfigure(0, weight=1)
        panes.rowconfigure(0, weight=2, uniform="review")
        panes.rowconfigure(1, weight=3, uniform="review")
        _file_panel(panes, rows, notice)
        view = ScrolledText(panes, wrap="char", padx=10, pady=6, width=1, height=1)
        view.grid(row=1, column=0, sticky="nsew")
        fields = _mail_fields(preview)
    else:
        view = ScrolledText(container, wrap="word", padx=12, pady=10)
        view.pack(expand=True, fill="both")
        fields = preview.items()
    view.tag_configure("key", foreground="#174c78", font=("TkDefaultFont", 11, "bold"), spacing1=6)
    view.tag_configure("data", spacing3=5)
    for key, value in fields:
        if review and key in _ADDRESSES:
            view.insert("end", key + "　", "key")
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            view.insert("end", _single_line(text) + "\n" if text.strip() else "（无）\n", "data")
            continue
        view.insert("end", clean(key) + "\n", "key")
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        view.insert("end", clean(text) + "\n", "data")
    view.configure(state="disabled")
    root.after(900, lambda: confirm.configure(state="normal"))
    _show(root, cancel, timeout=True)
    return decision


if __name__ == "__main__":
    result = dialog(json.load(sys.stdin.buffer))
    sys.stdout.buffer.write(json.dumps(result).encode("utf-8"))
