"""Standing approval for specific local organization actions, never for external delivery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .context import Context, FolderIndex
from .contracts import MailError
from .permissions import Scope

ACTIONS = {
    "set_read_state": "设为已读或未读",
    "set_starred": "添加或取消星标",
    "archive_emails": "归档",
    "trash_emails": "移至已删除",
    "move_to_junk": "移至垃圾邮件夹",
    "move_emails": "移动邮件",
}
ROLES = {"archive_emails": "archive", "trash_emails": "trash", "move_to_junk": "junk"}


def label(scope: Scope) -> str:
    title = ACTIONS[scope.action]
    if scope.destination is not None:
        title += "  →  " + scope.destination
    return title


def scope_for(action: str, destination: str | None, index: FolderIndex | None = None) -> Scope | None:
    """Generic moves never inherit grants to special folders, even after remapping."""
    if destination is not None:
        if index is None or destination not in index.selectable:
            return None
        if action == "move_emails":
            role = index.selectable[destination].role
            if role not in (None, "inbox") or destination in index.mappings.values():
                return None
        elif action not in ROLES or index.mappings.get(ROLES[action]) != destination:
            return None
    try:
        return Scope(action, destination)
    except ValueError:
        # A provider may list names outside the narrower, persistable subset.
        return None


@dataclass(frozen=True)
class Consent:
    scope: Scope | None
    revision: int | None
    mode: str
    days: int | None = None

    def authorize(self, ctx: Context, action: str, preview: dict) -> Consent:
        ctx.require_write()
        ctx.check_current()
        if self.mode == "standing":
            self.check(ctx)
            return self
        remember = label(self.scope) if self.scope and self.revision is not None else None
        days = ctx.approve(action, preview, remember=remember)
        if days is None:
            return Consent(None, None, "one_time")
        if not remember or type(days) is not int or days not in (0, 30, 90, 365):
            raise MailError("invalid_confirmation", "授权选项无效，未执行。")
        return Consent(self.scope, self.revision, "remembered", days)

    def persist(self, ctx: Context) -> Consent:
        """Save only after rechecking the approved mailbox and destination."""
        if self.mode != "remembered":
            return self
        ctx.require_write()
        ctx.check_current()
        if self.scope is None or self.revision is None or self.days is None:
            raise MailError("invalid_confirmation", "本机授权不完整，未执行。")
        revision = ctx.grants.change(self.revision, grant=[self.scope], revoke=[], days=self.days)
        return Consent(self.scope, revision, "remembered")

    def check(self, ctx: Context) -> None:
        ctx.require_write()
        ctx.check_current()
        if self.mode == "one_time":
            return
        revision, active = ctx.grants.snapshot()
        if (
            self.mode not in {"standing", "remembered"}
            or revision != self.revision
            or self.scope not in active
        ):
            raise MailError("permissions_changed", "长期授权已过期或发生变化，已停止后续操作。")


def plan_consent(ctx: Context, scope: Scope | None, *, force: bool) -> Consent:
    if ctx.profile.read_only:
        return Consent(None, None, "blocked")
    if scope is None or force:
        return Consent(None, None, "required")
    try:
        revision, grants = ctx.grants.snapshot()
    except MailError:
        # A storage error must never silently authorize a write. Manual approval
        # also keeps organization available while the user repairs their settings.
        return Consent(None, None, "required")
    return Consent(scope, revision, "standing" if scope in grants else "required")


def summary(ctx: Context) -> dict:
    """Expose no folder names, authorization handles or configuration-changing tools."""
    try:
        _, active = ctx.grants.snapshot()
    except MailError:
        return {"status": "unavailable", "count": 0, "actions": []}
    return {
        "status": "read_only" if ctx.profile.read_only else "configured" if active else "off",
        "count": len(active),
        "actions": sorted({s.action for s in active}),
    }


def _choices(ctx: Context, index: FolderIndex | None) -> list[Scope]:
    options = [Scope("set_read_state"), Scope("set_starred")]
    roles = ctx.profile.folders if index is None else index.mappings
    for action, role in ROLES.items():
        if role in roles:
            try:
                options.append(Scope(action, roles[role]))
            except ValueError:
                continue
    if index is not None:
        for name in index.selectable:
            if scope := scope_for("move_emails", name, index):
                options.append(scope)
    return options


def _invalid() -> MailError:
    return MailError("invalid_confirmation", "本次设置与显示的授权选项不一致，请重新打开。")


def _selected(ids: object, by_id: dict[str, Scope]) -> list[Scope]:
    if not isinstance(ids, list) or any(type(k) is not str or k not in by_id for k in ids):
        raise _invalid()
    return [by_id[k] for k in ids]


def manage_permissions(ctx: Context, show) -> str:
    """Local CLI only. The dialog returns indices into server-built options, never actions."""
    index = None
    while True:
        ctx.check_current()
        revision, active = ctx.grants.snapshot()
        selectable = _choices(ctx, index)
        known = list(dict.fromkeys([*selectable, *active]))
        by_id = {str(i): scope for i, scope in enumerate(known)}
        options = []
        for key, scope in by_id.items():
            expiry = active.get(scope)
            options.append(
                {
                    "id": key,
                    "label": label(scope),
                    "active": scope in active,
                    "expires": datetime.fromtimestamp(expiry).strftime("%Y-%m-%d %H:%M")
                    if expiry
                    else None,
                    "revoke_only": scope not in selectable,
                }
            )
        decision = show(
            {
                "action": "manage_permissions",
                "account": ctx.profile.address,
                "read_only": ctx.profile.read_only,
                "folders_loaded": index is not None,
                "options": options,
            }
        )
        if not isinstance(decision, dict):
            raise _invalid()
        kind = decision.get("decision")
        if kind == "cancel":
            return "已取消，未更改授权。"
        ctx.check_current()
        if kind == "load_folders" and index is None:
            index = ctx.folders(counts=False)
            continue
        if kind == "revoke_all":
            ctx.grants.clear()
            return "已撤销当前邮箱的全部长期授权。"
        if kind != "save":
            raise _invalid()

        grant = _selected(decision.get("grant"), by_id)
        revoke = _selected(decision.get("revoke"), by_id)
        if grant:
            ctx.require_write()
        if any(s not in selectable or s in active for s in grant) or any(
            s not in active for s in revoke
        ):
            raise _invalid()
        if not (grant or revoke):
            return "授权未更改。"
        try:
            ctx.grants.change(revision, grant=grant, revoke=revoke, days=decision.get("days"))
        except ValueError:
            raise _invalid() from None
        return f"已新增 {len(grant)} 项长期授权，撤销 {len(revoke)} 项。"
