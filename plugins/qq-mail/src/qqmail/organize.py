"""Plan exact operations, resolve consent, recheck state, then mutate by UID."""

from __future__ import annotations

from collections import defaultdict

from . import consent, inputs
from .context import Context
from .contracts import BulkFlags, Fetched, MailError, Ref, Store
from .mime import parse_message
from .permissions import Scope
from .settings import safe_name


def create_folder(ctx: Context, arg: inputs.NewFolder) -> dict:
    ctx.require_write()
    try:
        name = safe_name(arg.name)
    except ValueError:
        raise MailError("invalid_folder", "请输入有效文件夹名称。") from None
    if name.casefold() == "inbox" or any(f.name == name for f in ctx.folders().listed):
        raise MailError("already_exists", "该文件夹已存在。")
    ctx.approve("create_folder", {"新建文件夹": name})
    ctx.store.create_folder(name)
    return {"status": "created", "folder": name}


def _destination(
    ctx: Context, action: str, arg: inputs.Targets
) -> tuple[str | None, dict[str, bool], Scope | None]:
    if isinstance(arg, inputs.MarkRead):
        return None, {r"\Seen": arg.read}, Scope("set_read_state")
    if isinstance(arg, inputs.MarkStar):
        return None, {r"\Flagged": arg.starred}, Scope("set_starred")
    if not ctx.store.capabilities().get("move"):
        raise MailError("unsupported", "此服务器未提供可安全使用的定向移动能力。")
    index = ctx.folders()
    destination = (
        index.require(arg.destination)
        if isinstance(arg, inputs.Move)
        else index.role(consent.ROLES[action])
    )
    return destination, {}, consent.scope_for(action, destination, index)


def _targets(ctx: Context, arg: inputs.Targets) -> list[Ref]:
    ids = arg.message_ids
    if arg.filters is not None:
        ids = ctx.queries.matching_ids(ctx.store, arg.filters)
    return list(dict.fromkeys(ctx.refs.resolve(mid) for mid in (ids or [])))


def _snapshot(store: Store, refs: list[Ref]) -> dict[Ref, Fetched]:
    grouped: dict[str, list[Ref]] = defaultdict(list)
    for ref in refs:
        grouped[ref.folder].append(ref)
    result = {}
    for group in grouped.values():
        for item in store.fetch(group, headers_only=True):
            if r"\deleted" not in {flag.lower() for flag in item.flags}:
                result[item.ref] = item
    return result


def _unchanged(before: Fetched, after: Fetched | None) -> bool:
    if after is None:
        return False

    def stable_flags(item: Fetched) -> set[str]:
        return {f.lower() for f in item.flags} - {r"\recent"}

    return (
        before.ref == after.ref
        and before.raw == after.raw
        and before.size == after.size
        and stable_flags(before) == stable_flags(after)
    )


def _apply_batch(
    store: BulkFlags,
    group: list[Ref],
    after: dict[Ref, Fetched],
    changes: dict[str, bool],
    results: dict[Ref, dict],
) -> bool:
    """Return whether to stop before another write. A tagged OK alone proves nothing."""
    flag, value = next(iter(changes.items()))
    batch = store.set_flags_many([after[ref] for ref in group], flag, value)
    stop = False
    for ref in group:
        flags = batch.observed.get(ref)
        if ref in batch.skipped and flags is None:
            results[ref].update(status="skipped", code="changed_since_preview")
        elif (
            flags is not None
            and ref not in batch.skipped
            and r"\Deleted" not in flags
            and (flag in flags) == value
        ):
            results[ref]["status"] = "updated"
        else:
            results[ref].update(status="unknown", code="outcome_unknown")
            stop = True
    return stop


def organize(ctx: Context, action: str, arg: inputs.Targets) -> dict:
    if not arg.preview_only:
        ctx.require_write()
    destination, changes, scope = _destination(ctx, action, arg)
    refs = _targets(ctx, arg)
    if not refs:
        return {"status": "no_matches", "matched": 0, "items": [], "scope": "imap_visible"}
    before = _snapshot(ctx.store, refs)
    if set(before) != set(refs):
        raise MailError("stale_reference", "部分目标已经消失，未执行。请刷新后重试。")

    rows = []
    for ref in refs:
        header = parse_message(before[ref].raw, mode="headers")
        rows.append(
            {
                "folder": ref.folder,
                "from": header["from"][:256],
                "subject": header["subject"][:256],
                "message_id": ctx.refs.issue(ref),
            }
        )
    permission = consent.plan_consent(ctx, scope, force=arg.require_confirmation)
    plan = {"count": len(refs), "destination": destination, "flags": changes, "messages": rows}
    if arg.preview_only:
        return {"status": "preview", "authorization": permission.mode, **plan}
    preview = {"范围": f"仅本次选中的 {len(refs)} 封，限当前 IMAP 可见范围。"}
    if destination is not None:
        preview["目标文件夹"] = destination
        preview["说明"] = "移动不会举报邮件。若移入已删除或垃圾邮件夹，服务商可能自动清空。"
    else:
        if r"\Seen" in changes:
            preview["新状态"] = "已读" if changes[r"\Seen"] else "未读"
        else:
            preview["新状态"] = "添加星标" if changes[r"\Flagged"] else "取消星标"
    preview["目标邮件"] = rows
    permission = permission.authorize(ctx, action, preview)
    if destination is not None and _destination(ctx, action, arg) != (destination, changes, scope):
        raise MailError("folder_changed", "目标文件夹发生变化，未执行。")

    after = _snapshot(ctx.store, refs)
    if permission.mode == "remembered" and any(
        not _unchanged(before[ref], after.get(ref)) for ref in refs
    ):
        raise MailError("stale_reference", "确认期间目标邮件已变化，未保存授权或修改邮件。")
    permission = permission.persist(ctx)
    results = {ref: {"message_id": ctx.refs.issue(ref)} for ref in refs}
    bulk = len(changes) == 1 and len(refs) > 1 and isinstance(ctx.store, BulkFlags)
    groups: dict[tuple, list[Ref]] = defaultdict(list)
    for ref in refs:
        item = results[ref]
        if not _unchanged(before[ref], after.get(ref)):
            item.update(status="skipped", code="changed_since_preview")
            continue
        flags = {f.lower() for f in after[ref].flags}
        if destination == ref.folder or (
            changes and all((k.lower() in flags) == v for k, v in changes.items())
        ):
            item["status"] = "unchanged"
            continue
        key = (ref.folder, ref.uidvalidity) if bulk else (ref,)
        groups[key].append(ref)
    stopped = False
    for group in groups.values():
        if stopped:
            for ref in group:
                results[ref].update(status="skipped", code="interrupted")
            continue
        try:
            permission.check(ctx)
            if len(group) > 1:
                stopped = _apply_batch(ctx.store, group, after, changes, results)
                continue
            ref = group[0]
            item = results[ref]
            if destination is not None:
                moved = ctx.store.move(ref, destination)
                if moved.folder != destination:
                    raise MailError("outcome_unknown", "无法核实移动目标。")
                ctx.refs.forget(ref)
                item["new_message_id"] = ctx.refs.issue(moved)
            else:
                updated = ctx.store.set_flags(ref, changes)
                actual = {flag.lower() for flag in updated.flags}
                if updated.ref != ref or any(
                    (name.lower() in actual) != value for name, value in changes.items()
                ):
                    raise MailError("outcome_unknown", "无法核实标记结果。")
            item["status"] = "updated"
        except MailError as exc:
            for ref in group:
                results[ref].update(
                    status="unknown" if exc.code == "outcome_unknown" else "failed", code=exc.code
                )
            stopped = exc.code in {
                "network_error",
                "auth_failed",
                "outcome_unknown",
                "imap_error",
                "profile_changed",
                "not_configured",
                "invalid_config",
                "permissions_changed",
                "permissions_unavailable",
            }
    items = list(results.values())
    partial = any(item["status"] not in {"updated", "unchanged"} for item in items)
    return {
        "status": "partial" if partial else "verified",
        "authorization": permission.mode,
        "partial": partial,
        "matched": len(refs),
        "changed": sum(item["status"] == "updated" for item in items),
        "destination": destination,
        "items": items,
    }
