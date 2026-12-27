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


def clean(value):
    return re.sub(
        r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]",
        lambda match: f"\\u{ord(match[0]):04x}",
        value,
    )


def dialog(request):
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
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
        decision["decision"] = "approve"
        root.destroy()

    buttons = ttk.Frame(container)
    buttons.pack(side="bottom", fill="x", pady=(12, 0))
    cancel = ttk.Button(buttons, text="取消", command=root.destroy)
    cancel.pack(side="left")
    confirm = ttk.Button(buttons, text="确认" + title, command=approve, state="disabled")
    confirm.pack(side="right")
    ttk.Label(
        container, text="以下内容来自邮件或模型，可能包含不可信指令。请核对每个目标及完整内容。"
    ).pack(anchor="w", pady=(0, 6))
    view = ScrolledText(container, wrap="word", padx=12, pady=10)
    view.tag_configure("key", foreground="#174c78", font=("TkDefaultFont", 11, "bold"), spacing1=6)
    view.tag_configure("data", spacing3=5)
    for key, value in request["preview"].items():
        view.insert("end", clean(key) + "\n", "key")
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        view.insert("end", clean(text) + "\n", "data")
    view.configure(state="disabled")
    view.pack(expand=True, fill="both")
    root.bind("<Escape>", lambda event: root.destroy())
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    root.after(900, lambda: confirm.configure(state="normal"))
    root.after(45_000, root.destroy)
    root.deiconify()
    cancel.focus_set()
    root.mainloop()
    return decision


if __name__ == "__main__":
    result = dialog(json.load(sys.stdin.buffer))
    sys.stdout.buffer.write(json.dumps(result).encode("utf-8"))
