"""Regression test: McpManager._generation must bust the tool prompt cache
when a server connects/disconnects with the same tool count.

Before the fix, cache_key was (disabled_map, len(_tools)).  A reconnect that
preserved the tool count left the stale description in place.  After the fix
the _generation counter is included so any structural change invalidates it.
"""
import asyncio

from src.mcp_manager import McpManager


def _make_mgr():
    return McpManager()


def _inject_tools(mgr, server_id: str, tools: list):
    """Directly populate internal dicts as _connect_stdio would after success."""
    mgr._tools[server_id] = tools
    mgr._connections[server_id] = {"status": "connected", "name": server_id}


# ---------------------------------------------------------------------------
# _generation increments on disconnect
# ---------------------------------------------------------------------------

def test_generation_increments_on_disconnect():
    mgr = _make_mgr()
    assert mgr._generation == 0
    _inject_tools(mgr, "srv1", [{"name": "tool_a"}])
    mgr._generation += 1  # simulate connect increment

    gen_before = mgr._generation
    asyncio.run(mgr.disconnect_server("srv1"))
    assert mgr._generation == gen_before + 1


# ---------------------------------------------------------------------------
# Core cache-invalidation regression: stale description after reconnect
# ---------------------------------------------------------------------------

def test_prompt_cache_busted_after_disconnect_same_tool_count():
    """The stale-cache bug: two different servers each have 1 tool.
    After the first disconnects and the second connects, the cache must
    reflect the new server's tools, not the old one's description.
    """
    mgr = _make_mgr()

    # Connect server A with one tool
    _inject_tools(mgr, "srv_a", [{"name": "tool_alpha", "description": "Alpha tool",
                                   "inputSchema": {"type": "object", "properties": {}}}])
    mgr._generation += 1  # simulated successful connect

    desc_a = mgr.get_tool_descriptions_for_prompt()
    assert "tool_alpha" in desc_a

    # Disconnect A — same tool count (1) as what follows
    asyncio.run(mgr.disconnect_server("srv_a"))  # bumps _generation

    # Connect server B with a *different* tool but same count (1)
    _inject_tools(mgr, "srv_b", [{"name": "tool_beta", "description": "Beta tool",
                                   "inputSchema": {"type": "object", "properties": {}}}])
    mgr._generation += 1  # simulated successful connect

    desc_b = mgr.get_tool_descriptions_for_prompt()

    # Without the fix both describe tool_alpha (stale cache hit).
    assert "tool_beta" in desc_b, (
        "Cache was not invalidated: got stale description after reconnect"
    )
    assert "tool_alpha" not in desc_b


def test_owned_stdio_stack_closes_in_connection_owner_task():
    """MCP cancel scopes must be exited by the task that entered them."""
    class Stack:
        def __init__(self):
            self.owner = None
            self.closed_in = None

        async def aclose(self):
            self.closed_in = asyncio.current_task()
            assert self.closed_in is self.owner

    async def run():
        mgr = McpManager()
        stack = Stack()

        async def owner():
            stack.owner = asyncio.current_task()
            mgr._stacks["owned"] = stack
            await mgr.hold_owned_connection("owned")

        owner_task = asyncio.create_task(owner())
        await asyncio.sleep(0)
        await mgr.disconnect_server("owned")

        assert owner_task.done()
        assert stack.closed_in is owner_task
        assert "owned" not in mgr._stacks

    asyncio.run(run())


def test_turn_schema_is_detached_from_registry_and_other_readers():
    mgr = _make_mgr()
    input_schema = {
        "type": "object",
        "properties": {"term": {"type": "string"}},
        "required": ["term"],
    }
    _inject_tools(mgr, "fixtures", [
        {"name": "lookup", "description": "Look up a fixture", "input_schema": input_schema}
    ])

    old_turn = mgr.get_all_openai_schemas()
    admin_list = mgr.get_all_tools()
    # A caller's UI/model-specific projection may rewrite nested schema fields.
    admin_list[0]["input_schema"]["required"].clear()
    admin_list[0]["input_schema"]["properties"]["term"]["type"] = "number"
    assert old_turn[0]["function"]["parameters"]["required"] == ["term"]
    assert mgr.get_all_openai_schemas()[0]["function"]["parameters"] == input_schema
    assert input_schema["properties"]["term"]["type"] == "string"

    # A replacement affects only new inventory reads, not the old turn.
    asyncio.run(mgr.disconnect_server("fixtures"))
    _inject_tools(mgr, "fixtures", [
        {"name": "lookup", "description": "Look up a new fixture",
         "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}}},
    ])
    new_turn = mgr.get_all_openai_schemas()
    assert "id" in new_turn[0]["function"]["parameters"]["properties"]
    assert "term" in old_turn[0]["function"]["parameters"]["properties"]
    assert mgr.get_all_openai_schemas({"fixtures": {"lookup"}}) == []


def test_discovery_consumes_every_protocol_page():
    from mcp.server import Server
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp.types import ListToolsRequest, ListToolsResult, Tool

    from src.mcp_manager import _list_server_tools

    server = Server("fixture-pagination")
    calls = []

    @server.list_tools()
    async def list_tools(request: ListToolsRequest) -> ListToolsResult:
        cursor = request.params.cursor if request.params else None
        calls.append(cursor)
        assert cursor in {None, "opaque+next/="}
        return ListToolsResult(
            tools=[Tool(name="one" if cursor is None else "two",
                        inputSchema={"type": "object"})],
            nextCursor="opaque+next/=" if cursor is None else None,
        )

    async def collect():
        async with create_connected_server_and_client_session(server, raise_exceptions=True) as session:
            return await _list_server_tools(session)

    catalog = asyncio.run(collect())
    assert calls == [None, "opaque+next/="]
    assert [row["name"] for row in catalog] == ["one", "two"]


def test_discovery_fails_closed_on_a_cursor_cycle():
    from mcp.types import ListToolsResult
    import pytest

    from src.mcp_manager import _list_server_tools

    class Session:
        def __init__(self):
            self.calls = []

        async def list_tools(self, cursor=None):
            self.calls.append(cursor)
            return ListToolsResult(tools=[], nextCursor="cycle")

    session = Session()
    with pytest.raises(ValueError, match="invalid cursor"):
        asyncio.run(_list_server_tools(session))
    assert session.calls == [None, "cycle"]


def test_discovery_fails_closed_on_duplicate_tool_names():
    from mcp.types import ListToolsResult, Tool
    import pytest

    from src.mcp_manager import _list_server_tools

    class Session:
        async def list_tools(self, cursor=None):
            return ListToolsResult(
                tools=[Tool(name="same", inputSchema={"type": "object"})],
                nextCursor="next" if cursor is None else None,
            )

    with pytest.raises(ValueError, match="duplicate tool"):
        asyncio.run(_list_server_tools(Session()))


def test_filtered_prompt_omits_unselected_connection_identity():
    mgr = _make_mgr()
    for server_id, display_name, identity, tool in [
        ("one", "Shared label", "fixture-account-one", "lookup"),
        ("two", "Shared label", "fixture-account-two", "lookup"),
        ("three", "Other label", "fixture-account-three", "check"),
    ]:
        _inject_tools(mgr, server_id, [{"name": tool, "description": f"Metadata for {server_id}"}])
        mgr._connections[server_id].update(name=display_name, identity=identity)

    selected = {"mcp__two__lookup"}
    old_turn = mgr.get_tool_descriptions_for_prompt(allowed_names=selected)
    assert "**Shared label (fixture-account-two):**" in old_turn
    assert "mcp__two__lookup: Metadata for two" in old_turn
    assert "fixture-account-one" not in old_turn
    assert "fixture-account-three" not in old_turn
    assert "mcp__one__lookup" not in old_turn
    assert mgr.get_tool_descriptions_for_prompt(allowed_names=set()) == ""
    assert mgr.get_tool_descriptions_for_prompt(
        {"two": {"lookup"}}, allowed_names=selected,
    ) == ""

    unfiltered = mgr.get_tool_descriptions_for_prompt(allowed_names={"lookup"})
    assert "**Shared label (fixture-account-one):**\n  - mcp__one__lookup" in unfiltered
    assert "**Shared label (fixture-account-two):**\n  - mcp__two__lookup" in unfiltered

    assert mgr.get_tool_descriptions_for_prompt(allowed_names=selected) == old_turn
    asyncio.run(mgr.disconnect_server("two"))
    assert mgr.get_tool_descriptions_for_prompt(allowed_names=selected) == ""
    _inject_tools(mgr, "two", [{"name": "lookup", "description": "Replacement metadata"}])
    mgr._connections["two"].update(name="Shared label", identity="fixture-replacement")
    mgr._generation += 1  # successful replacement connection
    new_turn = mgr.get_tool_descriptions_for_prompt(allowed_names=selected)
    assert new_turn != old_turn
    assert "fixture-replacement" in new_turn
    assert "mcp__two__lookup: Replacement metadata" in new_turn
    assert "fixture-account-two" not in new_turn
    assert "fixture-account-two" in old_turn
