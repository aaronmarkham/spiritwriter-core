"""The MCP server, driven the way a client does: a real process over stdio."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

pytest.importorskip("mcp")

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from spiritwriter.fabric import ShardStore, read_events_since, verify_chain  # noqa: E402

TOOLS = {
    "get_shard", "put_shard", "set_ref", "delete_ref", "list_refs", "list_scopes",
    "store_stats", "write_checkpoint", "write_result", "get_resume_stage",
}


def _talk(tmp_path, conversation):
    """Start the server and run ``conversation(session)`` against it."""
    async def go():
        server = StdioServerParameters(command=sys.executable, args=[
            "-m", "spiritwriter_mcp.server",
            "--store", str(tmp_path / "shards"), "--trace", str(tmp_path / "trace.jsonl"),
        ])
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await conversation(session)
    return asyncio.run(asyncio.wait_for(go(), 60))


def _answer(result):
    return json.loads(result.content[0].text)


def test_a_client_can_store_a_shard_and_read_it_back(tmp_path):
    async def conversation(session):
        assert {t.name for t in (await session.list_tools()).tools} == TOOLS
        put = _answer(await session.call_tool("put_shard", {
            "atoms_json": json.dumps([{"text": "Retry limit is 3"}]), "scope": "project:x"}))
        await session.call_tool("set_ref", {"name": "latest", "shard_id": put["shard_id"]})
        return put["shard_id"], _answer(await session.call_tool("get_shard", {"ref": "latest"}))

    shard_id, got = _talk(tmp_path, conversation)
    assert got["shard_id"] == shard_id and "Retry limit is 3" in got["context"]
    assert ShardStore(tmp_path / "shards").get_ref("latest") == shard_id


def test_calls_made_at_once_leave_one_unbroken_trace(tmp_path):
    async def conversation(session):
        return await asyncio.gather(*(
            session.call_tool("set_ref", {"name": f"r{i}", "shard_id": "a" * 64}) for i in range(40)))

    assert len(_talk(tmp_path, conversation)) == 40
    events, _ = read_events_since(tmp_path / "trace.jsonl")
    assert verify_chain(events)
    assert sum(e["type"] == "mcp_result" for e in events) == 40


def test_an_incomplete_last_line_starts_a_new_trace_file(tmp_path):
    trace = tmp_path / "trace.jsonl"
    trace.write_text('{"type": "mcp_call", "run', encoding="utf-8")
    original = trace.read_bytes()

    started = subprocess.run(
        [sys.executable, "-m", "spiritwriter_mcp.server",
         "--store", str(tmp_path / "shards"), "--trace", str(trace)],
        input=b"", capture_output=True, timeout=60,
    )
    recovered = tmp_path / "trace-recovered.jsonl"
    assert started.returncode == 0, started.stderr.decode()
    assert trace.read_bytes() == original
    assert str(recovered) in started.stderr.decode()
    events, _ = read_events_since(recovered)
    assert verify_chain(events)
    assert events[0]["type"] == "mcp_server_started"

    again = subprocess.run(
        [sys.executable, "-m", "spiritwriter_mcp.server",
         "--store", str(tmp_path / "shards"), "--trace", str(trace)],
        input=b"", capture_output=True, timeout=60,
    )
    assert again.returncode == 0, again.stderr.decode()
    assert trace.read_bytes() == original
    assert set(tmp_path.glob("trace*.jsonl")) == {trace, recovered}
    events, _ = read_events_since(recovered)
    assert verify_chain(events)
    assert sum(event["type"] == "mcp_server_started" for event in events) == 2


def test_a_restart_carries_the_trace_on(tmp_path):
    async def conversation(session):
        await session.call_tool("list_scopes", {})

    _talk(tmp_path, conversation)
    _talk(tmp_path, conversation)
    traces = list(tmp_path.glob("trace*.jsonl"))
    assert all(verify_chain(read_events_since(t)[0]) for t in traces)
    assert sum(e["type"] == "mcp_result" for t in traces for e in read_events_since(t)[0]) == 2


@pytest.mark.parametrize("arguments, reason", [
    ({"atoms_json": "[{}]", "scope": "p"}, "text"),
    ({"atoms_json": "nonsense", "scope": "p"}, "Expecting value"),
    ({"atoms_json": "[]", "scope": "p", "decay_class": "forever"}, "forever"),
])
def test_bad_arguments_are_explained(tmp_path, arguments, reason):
    async def conversation(session):
        return await session.call_tool("put_shard", arguments)

    result = _talk(tmp_path, conversation)
    assert reason in result.content[0].text
    assert getattr(result, "is_error", None) or getattr(result, "isError", None)


def test_the_trace_never_holds_what_the_shards_say(tmp_path):
    secret = "hunter2-do-not-log"

    async def conversation(session):
        put = _answer(await session.call_tool("put_shard", {
            "atoms_json": json.dumps([{"text": secret}]), "scope": "p"}))
        await session.call_tool("get_shard", {"ref": put["shard_id"]})
        await session.call_tool("write_result", {"pipeline": "x", "outputs_json": json.dumps({"k": secret})})
        await session.call_tool("get_shard", {"ref": secret})
        await session.call_tool("set_ref", {"name": "oops", "shard_id": secret})
        # The error message repeats the argument, for the caller only.
        bad = await session.call_tool("put_shard", {"atoms_json": "[]", "scope": "p", "decay_class": secret})
        assert secret in bad.content[0].text
        return put["shard_id"]

    shard_id = _talk(tmp_path, conversation)
    assert secret not in (tmp_path / "trace.jsonl").read_text()
    events, _ = read_events_since(tmp_path / "trace.jsonl")
    assert verify_chain(events)
    assert shard_id in [e.get("shard_id") for e in events]
    assert [e["error_type"] for e in events if e["type"] == "mcp_error"] == ["ValueError"]
