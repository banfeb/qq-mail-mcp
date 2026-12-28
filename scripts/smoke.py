"""Exercise the actual installed Codex transport without opening an account."""

import json
import time

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

if __package__:
    from .manage import codex, command
else:
    from manage import codex, command


async def check(cfg):
    transport = cfg["transport"]
    assert transport["type"] == "stdio" and cfg["enabled"]
    assert transport["command"] == "uv"
    start = time.monotonic()
    params = StdioServerParameters(
        command=command("uv"),
        args=transport["args"],
        cwd=transport["cwd"],
        env={**transport["env"], "UV_OFFLINE": "1"},
    )
    with anyio.fail_after(30):
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "qq-mail"
            tools = (await session.list_tools()).tools
            assert len({tool.name for tool in tools}) == len(tools)
            assert {"send_email", "create_draft", "search_emails", "read_email", "get_profile"} <= {
                tool.name for tool in tools
            }
            assert all(t.inputSchema and t.outputSchema and t.annotations for t in tools)
            schemas = {tool.name: tool.inputSchema["properties"] for tool in tools}
            assert all("offset" in schemas[name] for name in ("read_email", "read_draft"))
            assert "require_confirmation" in schemas["trash_emails"]
            assert not any("remember_days" in schema for schema in schemas.values())
            for tool in tools:
                if tool.name in {
                    "send_email",
                    "send_draft",
                    "forward_emails",
                    "create_draft",
                    "update_draft",
                }:
                    assert "attachments" in schemas[tool.name]
                    assert "local_path" in tool.inputSchema["$defs"]["PathFile"]["properties"]
            invalid = await session.call_tool("read_email", {})
            assert invalid.isError and invalid.structuredContent["error"]["code"] == "invalid_input"
            print(
                json.dumps(
                    {
                        "installed_version": init.serverInfo.version,
                        "tools": len(tools),
                        "seconds": round(time.monotonic() - start, 2),
                        "mailbox_access": False,
                    }
                )
            )


if __name__ == "__main__":
    config = codex("mcp", "get", "qq-mail")
    anyio.run(check, config)
