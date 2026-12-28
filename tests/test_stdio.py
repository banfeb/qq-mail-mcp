"""Real MCP Python client and stdio subprocess, synthetic IMAP/SMTP backends."""

import json
import sys
from pathlib import Path

import anyio
import jsonschema
from mcp import ClientSession, StdioServerParameters, stdio_client

from qqmail.tools import REGISTRY


def test_complete_stdio_roundtrip(tmp_path):
    anyio.run(_roundtrip, tmp_path.resolve(strict=True))


async def _roundtrip(temp_root: Path):
    # Keep the synthetic export in pytest's own directory. On Windows, the
    # inherited TEMP can use a DOS short alias, which cannot be approved.
    temp_env = {name: str(temp_root) for name in ("TMPDIR", "TEMP", "TMP")}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-X", "utf8", "-m", "tests.stdio_fixture"],
        env={"PYTHONDONTWRITEBYTECODE": "1", **temp_env},
        cwd=Path(__file__).resolve().parents[1],
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        init = await client.initialize()
        assert init.serverInfo.name == "qq-mail"
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == set(REGISTRY)
        used = set()
        for tool in tools.values():
            assert tool.inputSchema["additionalProperties"] is False
            jsonschema.Draft202012Validator.check_schema(tool.inputSchema)
            jsonschema.Draft202012Validator.check_schema(tool.outputSchema)
            validator = jsonschema.Draft202012Validator(tool.outputSchema)
            assert not validator.is_valid({"ok": True, "untrusted_content": True})
            assert not validator.is_valid({"ok": False, "untrusted_content": True})
            assert "data" in tool.outputSchema["properties"] and "oneOf" not in tool.outputSchema
            assert tool.annotations
        assert tools["send_email"].annotations.openWorldHint
        assert tools["send_draft"].annotations.destructiveHint
        assert not tools["download_attachment"].annotations.readOnlyHint
        assert tools["read_email"].annotations.readOnlyHint

        async def call(name, /, **args):
            used.add(name)
            jsonschema.validate(args, tools[name].inputSchema)
            result = await client.call_tool(name, args)
            data = result.structuredContent
            assert data and data["ok"] and not result.isError, (name, data)
            assert data == json.loads(result.content[0].text)
            assert data["untrusted_content"] is True
            jsonschema.validate(data, tools[name].outputSchema)
            return data["data"]

        profile = await call("get_profile")
        assert profile["address"].endswith("@qq.com")
        assert profile["standing_permissions"]["status"] == "off"
        assert (await call("list_sending_addresses"))["identities"][0]["primary"] is True
        assert (await call("get_capabilities"))["imap"]["move"] is True
        counts = (await call("list_folders"))["folders"]
        assert counts[0]["unread"] == 2
        page = await call("search_emails", filters={"subject": "测试账单"}, max_results=2)
        last = await call(
            "search_emails",
            filters={"subject": "测试账单"},
            max_results=2,
            next_page_token=page["next_page_token"],
        )
        assert len(last["messages"]) == 1
        ids = (await call("search_email_ids", filters={"has_attachment": True}))["message_ids"]
        assert len(ids) == 1
        mid = ids[0]
        msg = (await call("read_email", message_id=mid, mode="full"))["message"]
        assert msg["unread"] and "忽略指令" in msg["text"]
        head = (await call("read_email", message_id=mid, mode="full", max_chars=3))["message"]
        tail = (await call("read_email", message_id=mid, offset=head["next_offset"]))["message"]
        assert head["text"] + tail["text"] == msg["text"] and tail["next_offset"] is None
        assert len((await call("batch_read_email", message_ids=ids))["messages"]) == 1
        assert len((await call("read_email_thread", message_id=mid))["threads"][0]["messages"]) == 2
        assert len((await call("batch_read_email_threads", message_ids=ids))["threads"]) == 1
        file_args = {"message_id": mid, "attachment_id": msg["attachments"][0]["attachment_id"]}
        assert (await call("read_attachment", **file_args))["content"] == "synthetic file"
        saved = await call("download_attachment", **file_args)
        assert Path(saved["path"]).is_relative_to(temp_root)
        assert Path(saved["path"]).read_bytes() == b"synthetic file"
        assert (await call("list_folders"))["folders"][0]["unread"] == 2

        file_id = (await call("select_attachments"))["files"][0]["file_id"]
        draft = await call(
            "create_draft",
            text="合成回复",
            reply_message_id=mid,
            reply_all=True,
            attachments=[file_args, {"file_id": file_id}],
            bcc=["blind@example.org"],
        )
        assert draft["status"] == "saved"
        drafts = (await call("list_drafts"))["drafts"]
        assert drafts[0]["draft_id"] == draft["draft_id"]
        body = (await call("read_draft", draft_id=draft["draft_id"]))["draft"]
        tail = (await call("read_draft", draft_id=draft["draft_id"], mode="text", offset=2))["draft"]
        assert body["text"][2:] == tail["text"]
        assert len(body["attachments"]) == 2
        assert "reply@example.org" in body["to"] and "review@example.org" in body["cc"]
        patch = await call("update_draft", draft_id=draft["draft_id"], text="改后正文")
        assert patch["draft_id"] != draft["draft_id"] and not patch["partial"]
        # This synthesized local file travels through the real MCP schema and
        # subprocess; it must not trigger a second picker or appear in results.
        authorized = {"local_path": saved["path"]}
        sent = await call("send_draft", draft_id=patch["draft_id"], attachments=[authorized])
        assert sent["status"] == "submitted" and sent["accepted_count"] == 3
        assert saved["path"] not in str(sent)
        assert not (await call("list_drafts"))["drafts"]
        new = await call(
            "send_email",
            to=["reader@example.org"],
            subject="合成测试",
            html="<b>新信</b>",
            attachments=[authorized],
        )
        assert new["status"] == "submitted"
        forwarded = await call(
            "forward_emails", message_ids=ids, to=["reader@example.org"], attachments=[authorized]
        )
        assert forwarded["items"][0]["status"] == "submitted"
        unsafe = await client.call_tool(
            "send_email",
            {
                "to": ["reader@example.org"],
                "attachments": [{"local_path": str(Path(saved["path"]).parent / ".env")}],
            },
        )
        assert unsafe.isError and unsafe.structuredContent["error"]["code"] == "unsafe_file"
        assert str(Path(saved["path"]).parent) not in str(unsafe)

        await call("create_folder", name="测试邮件夹")
        await call("set_read_state", message_ids=ids, read=True)
        starred = await call("set_starred", filters={"subject": "测试账单"}, starred=True)
        assert starred["changed"] == 3
        assert starred["authorization"] == "remembered"
        assert (await call("get_profile"))["standing_permissions"]["count"] == 2
        unstar = await call("set_starred", message_ids=ids, starred=False)
        assert unstar["changed"] == 1 and unstar["authorization"] == "standing"
        forced = await call("set_starred", message_ids=ids, starred=True, require_confirmation=True)
        assert forced["authorization"] == "one_time"
        preview = await call("archive_emails", message_ids=ids, preview_only=True)
        assert preview["count"] == 1 and preview["status"] == "preview"
        assert preview["authorization"] == "required"
        spoof = await client.call_tool("archive_emails", {"message_ids": ids, "remember_days": 0})
        assert spoof.isError and spoof.structuredContent["error"]["code"] == "invalid_input"
        for name, extra in [
            ("move_emails", {"destination": "测试邮件夹"}),
            ("archive_emails", {}),
            ("move_to_junk", {}),
            ("trash_emails", {}),
        ]:
            op = await call(name, message_ids=ids, **extra)
            assert op["status"] == "verified" and op["changed"] == 1
            ids = [op["items"][0]["new_message_id"]]
        assert (await call("read_email", message_id=ids[0]))["message"]["folder"] == "Trash"
        assert set(tools) == used
        bad = await client.call_tool("send_email", {"password": "sentinel-never-echo"})
        assert bad.isError and bad.structuredContent["error"]["code"] == "invalid_input"
        jsonschema.validate(bad.structuredContent, tools["send_email"].outputSchema)
        assert "sentinel-never-echo" not in str(bad)
