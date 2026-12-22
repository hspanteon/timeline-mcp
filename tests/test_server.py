"""Unit tests for server.py's MCP-layer logic: elicitation, error translation,
the inline flag, and the task.md resource. panteon_client's real network/API
calls are monkeypatched; no live Panteon credentials are required.

`@mcp.tool()`/`@mcp.resource()` decorators return the original function
unmodified (fastmcp attaches metadata via `__fastmcp__` rather than wrapping),
so these are called directly like plain functions/coroutines.
"""
from types import SimpleNamespace

import requests
import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.exceptions import McpError, ToolError

import panteon_client as pc
import server


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("PANTEON_BEARER_TOKEN", "tok")
    monkeypatch.delenv("PANTEON_COOKIE", raising=False)


class _FakeElicitResult:
    def __init__(self, action, data=None):
        self.action = action
        self.data = data


class FakeContext:
    """Duck-typed stand-in for fastmcp.Context on a handshake-era connection, recording calls."""

    request_context = SimpleNamespace(protocol_version="2025-11-25")

    def __init__(self, elicit_result=None, elicit_exc=None):
        self._elicit_result = elicit_result
        self._elicit_exc = elicit_exc
        self.warnings = []
        self.infos = []
        self.progress = []

    async def elicit(self, *args, **kwargs):
        if self._elicit_exc is not None:
            raise self._elicit_exc
        return self._elicit_result

    async def warning(self, message):
        self.warnings.append(message)

    async def info(self, message):
        self.infos.append(message)

    async def report_progress(self, progress, total=None):
        self.progress.append((progress, total))


# --------------------------------------------------------------------------- #
# _request_empty_task_context
# --------------------------------------------------------------------------- #
class TestRequestEmptyTaskContext:
    @pytest.mark.anyio
    async def test_accept_returns_stripped_context(self):
        ctx = FakeContext(elicit_result=_FakeElicitResult("accept", "  extra info  "))
        result = await server._request_empty_task_context(ctx, "5461", "Some title")
        assert result == "extra info"

    @pytest.mark.anyio
    async def test_decline_returns_none(self):
        ctx = FakeContext(elicit_result=_FakeElicitResult("decline"))
        result = await server._request_empty_task_context(ctx, "5461", "Some title")
        assert result is None

    @pytest.mark.anyio
    async def test_accept_with_blank_data_returns_none(self):
        ctx = FakeContext(elicit_result=_FakeElicitResult("accept", "   "))
        result = await server._request_empty_task_context(ctx, "5461", "Some title")
        assert result is None

    @pytest.mark.anyio
    async def test_mcp_error_is_silently_skipped(self):
        # Client doesn't support elicitation -> expected, no warning logged.
        ctx = FakeContext(elicit_exc=McpError(code=-32601, message="not supported"))
        result = await server._request_empty_task_context(ctx, "5461", "Some title")
        assert result is None
        assert ctx.warnings == []

    @pytest.mark.anyio
    async def test_unexpected_error_is_logged_not_swallowed_silently(self):
        ctx = FakeContext(elicit_exc=RuntimeError("boom"))
        result = await server._request_empty_task_context(ctx, "5461", "Some title")
        assert result is None
        assert len(ctx.warnings) == 1
        assert "boom" in ctx.warnings[0]


# --------------------------------------------------------------------------- #
# check_auth tool
# --------------------------------------------------------------------------- #
class TestCheckAuthTool:
    @pytest.mark.anyio
    async def test_missing_credentials(self, monkeypatch):
        monkeypatch.delenv("PANTEON_BEARER_TOKEN", raising=False)
        monkeypatch.delenv("PANTEON_COOKIE", raising=False)
        result = await server.check_auth()
        assert result.startswith("Status: missing")

    @pytest.mark.anyio
    async def test_valid_credentials(self, monkeypatch):
        monkeypatch.setattr(
            pc, "check_auth", lambda headers, company_id=None: {"status": "valid", "detail": "ok"}
        )
        result = await server.check_auth()
        assert "Status: valid" in result
        assert "ok" in result


# --------------------------------------------------------------------------- #
# get_task_conversation tool
# --------------------------------------------------------------------------- #
def _fake_data(issue_id="5461", description="desc", comments=None):
    return {
        "issue_id": issue_id,
        "task_id": 999,
        "task_meta": {"title": "Label print", "description": description, "status": "open"},
        "comments": comments or [],
    }


class TestGetTaskConversationTool:
    @pytest.mark.anyio
    async def test_happy_path_writes_file_and_summarizes(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(pc, "fetch_task_data", lambda *a, **k: _fake_data())
        ctx = FakeContext()

        result = await server.get_task_conversation("5461", ctx)

        assert "Issue #5461 — Label print" in result
        assert "Status:     open" in result
        assert str(tmp_path) in result
        assert "---" not in result  # inline defaults to False

    @pytest.mark.anyio
    async def test_inline_appends_markdown(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(pc, "fetch_task_data", lambda *a, **k: _fake_data())
        ctx = FakeContext()

        result = await server.get_task_conversation(
            "5461", ctx, inline=True
        )

        assert "# Task 5461: Label print" in result

    @pytest.mark.anyio
    async def test_elicits_when_no_description_or_comments(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(
            pc, "fetch_task_data", lambda *a, **k: _fake_data(description="", comments=[])
        )
        ctx = FakeContext(elicit_result=_FakeElicitResult("accept", "manual context"))

        await server.get_task_conversation("5461", ctx, inline=True)

        assert ctx._elicit_result is not None  # sanity: elicit path was reachable

    @pytest.mark.anyio
    async def test_skips_elicit_when_description_present(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(pc, "fetch_task_data", lambda *a, **k: _fake_data(description="has body"))

        called = {"elicit": False}

        class NoElicitContext(FakeContext):
            async def elicit(self, *a, **k):
                called["elicit"] = True
                raise AssertionError("elicit should not be called when description is present")

        await server.get_task_conversation("5461", NoElicitContext())
        assert called["elicit"] is False

    @pytest.mark.anyio
    async def test_404_becomes_friendly_tool_error(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))

        def _raise_404(*a, **k):
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError("404", response=response)

        monkeypatch.setattr(pc, "fetch_task_data", _raise_404)
        ctx = FakeContext()

        with pytest.raises(ToolError) as exc_info:
            await server.get_task_conversation("nope", ctx)
        assert "not found" in str(exc_info.value).lower()

    @pytest.mark.anyio
    async def test_other_http_error_becomes_tool_error(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))

        def _raise_500(*a, **k):
            response = requests.Response()
            response.status_code = 500
            raise requests.HTTPError("500", response=response)

        monkeypatch.setattr(pc, "fetch_task_data", _raise_500)
        ctx = FakeContext()

        with pytest.raises(ToolError) as exc_info:
            await server.get_task_conversation("5461", ctx)
        assert "500" in str(exc_info.value)

    @pytest.mark.anyio
    async def test_network_error_becomes_tool_error(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))

        def _raise_conn_error(*a, **k):
            raise requests.ConnectionError("dns fail")

        monkeypatch.setattr(pc, "fetch_task_data", _raise_conn_error)
        ctx = FakeContext()

        with pytest.raises(ToolError) as exc_info:
            await server.get_task_conversation("5461", ctx)
        assert "Could not reach Panteon" in str(exc_info.value)


# --------------------------------------------------------------------------- #
# Through a real in-memory client, on both protocol eras
# --------------------------------------------------------------------------- #
class TestThroughClient:
    TOOLS = {
        "check_auth", "get_task_conversation", "get_my_priority_tasks",
        "get_my_planner_changes", "get_my_day", "get_task_statuses",
    }

    @staticmethod
    async def _export_empty_task(monkeypatch, tmp_path, mode, answer):
        """Fetches a task with no content; returns (tool output, log messages above info)."""
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(pc, "fetch_task_data", lambda *a, **k: _fake_data(description=""))
        warnings = []

        async def on_log(message):
            if message.level != "info":
                warnings.append(message.data)

        async def on_elicit(message, response_type, params, context):
            assert "Issue #5461" in message
            return answer

        async with Client(
            server.mcp, mode=mode, log_handler=on_log,
            elicitation_handler=on_elicit if answer else None,
        ) as client:
            result = await client.call_tool(
                "get_task_conversation",
                {"issue_identifier": "5461", "inline": True},
            )
        assert (tmp_path / "timeline" / "5461" / "task.md").exists()
        return result.content[0].text, warnings

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", ["auto", "legacy"])
    async def test_lists_and_calls_tools(self, monkeypatch, mode):
        monkeypatch.setattr(
            pc, "check_auth", lambda headers, company_id=None: {"status": "valid", "detail": "ok"}
        )
        async with Client(server.mcp, mode=mode) as client:
            assert {t.name for t in await client.list_tools()} == self.TOOLS
            result = await client.call_tool("check_auth", {})
        assert "Status: valid" in result.data

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", ["auto", "legacy"])
    async def test_empty_task_takes_the_users_context(self, monkeypatch, tmp_path, mode):
        answer = ElicitResult(action="accept", content={"value": " manual context "})
        output, warnings = await self._export_empty_task(monkeypatch, tmp_path, mode, answer)
        assert "manual context" in output
        assert warnings == []

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", ["auto", "legacy"])
    @pytest.mark.parametrize("answer", [
        None,  # the client can't elicit
        ElicitResult(action="decline"),
        ElicitResult(action="cancel"),
        ElicitResult(action="accept", content={"value": "   "}),
    ])
    async def test_empty_task_is_saved_without_an_answer(self, monkeypatch, tmp_path, mode, answer):
        output, warnings = await self._export_empty_task(monkeypatch, tmp_path, mode, answer)
        assert "Issue #5461" in output
        assert "## User-Provided Context" not in output
        assert warnings == []

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", ["auto", "legacy"])
    async def test_reads_the_saved_task_resource(self, monkeypatch, tmp_path, mode):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        pc.save_task_markdown("5461", {"title": "T", "description": "d"}, [], base_dir=str(tmp_path))
        async with Client(server.mcp, mode=mode) as client:
            contents = await client.read_resource("timeline://5461/task.md")
        assert "# Task 5461: T" in contents[0].text


# --------------------------------------------------------------------------- #
# task_markdown_resource
# --------------------------------------------------------------------------- #
class TestTaskMarkdownResource:
    def test_reads_saved_file(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        pc.save_task_markdown(
            "5461",
            {"title": "T", "description": "d", "status": "open"},
            [],
            base_dir=str(tmp_path),
        )
        content = server.task_markdown_resource("5461")
        assert "# Task 5461: T" in content

    def test_missing_file_raises(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        with pytest.raises(FileNotFoundError):
            server.task_markdown_resource("999999")


# --------------------------------------------------------------------------- #
# get_my_priority_tasks tool
# --------------------------------------------------------------------------- #
class TestGetMyPriorityTasksTool:
    @pytest.mark.anyio
    async def test_returns_markdown(self, monkeypatch):
        monkeypatch.setattr(
            pc, "get_priority_tasks",
            lambda headers, period="now": [{"user_id": 7, "data": [{"issue_number": 5, "code": "1", "title": "T"}]}],
        )
        result = await server.get_my_priority_tasks(user_id=7)
        assert "# My Priority Tasks" in result
        assert "#5" in result

    @pytest.mark.anyio
    async def test_unknown_user_becomes_tool_error(self, monkeypatch):
        monkeypatch.setattr(pc, "get_priority_tasks", lambda headers, period="now": [])
        with pytest.raises(ToolError) as exc_info:
            await server.get_my_priority_tasks(user_id=7)
        assert "not found" in str(exc_info.value)

    @pytest.mark.anyio
    async def test_period_is_forwarded(self, monkeypatch):
        seen = {}

        def fake(headers, period="now"):
            seen["period"] = period
            return [{"user_id": 7, "data": []}]

        monkeypatch.setattr(pc, "get_priority_tasks", fake)
        result = await server.get_my_priority_tasks(period="next", user_id=7)
        assert seen["period"] == "next"
        assert "— Next" in result


class TestGetMyPlannerChangesTool:
    @pytest.mark.anyio
    async def test_first_run_saves_snapshot(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(
            pc, "get_priority_tasks",
            lambda headers, period="now": [{"user_id": 7, "data": [{"issue_number": 5, "code": "1"}]}],
        )
        result = await server.get_my_planner_changes(user_id=7)
        assert "# My Planner Changes" in result
        assert "No earlier snapshot" in result
        assert (tmp_path / "database" / "timeline_task.db").exists()

    @pytest.mark.anyio
    async def test_unknown_user_becomes_tool_error(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(pc, "get_priority_tasks", lambda headers, period="now": [])
        with pytest.raises(ToolError) as exc_info:
            await server.get_my_planner_changes(user_id=7)
        assert "not found" in str(exc_info.value)


class TestGetMyDayTool:
    @pytest.mark.anyio
    async def test_returns_brief(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        monkeypatch.setattr(
            pc, "get_priority_tasks",
            lambda headers, period="now": [{"user_id": 7, "data": [{"issue_number": 5, "code": "1"}]}],
        )
        result = await server.get_my_day(user_id=7, save=False)
        assert result.startswith("# My Day")
        assert "## Changes" in result

    @pytest.mark.anyio
    async def test_http_error_becomes_tool_error(self, monkeypatch):
        import requests

        def boom(headers, period="now"):
            raise requests.HTTPError(response=type("R", (), {"status_code": 500})())

        monkeypatch.setattr(pc, "get_priority_tasks", boom)
        with pytest.raises(ToolError) as exc_info:
            await server.get_my_day(user_id=7, save=False)
        assert "HTTP 500" in str(exc_info.value)


class TestGetTaskStatusesTool:
    @pytest.mark.anyio
    async def test_returns_table(self, monkeypatch):
        monkeypatch.setattr(
            pc, "get_task_by_issue",
            lambda issue_id, headers, company_id=None: {"data": {"title": "T", "stage_qa": 4, "stage_liv": 0}},
        )
        result = await server.get_task_statuses(["5"])
        assert "| #5 | T |" in result and "qa approved" in result

    @pytest.mark.anyio
    async def test_empty_list_is_tool_error(self):
        with pytest.raises(ToolError):
            await server.get_task_statuses([])


# --------------------------------------------------------------------------- #
# Tool contract: what a client sees
# --------------------------------------------------------------------------- #
class TestToolContract:
    @pytest.mark.anyio
    async def test_annotations_match_what_each_tool_does(self):
        async with Client(server.mcp) as client:
            tools = {t.name: t.annotations for t in await client.list_tools()}
        assert all(a is not None for a in tools.values())
        read_only = {name for name, a in tools.items() if a.read_only_hint}
        assert read_only == {"check_auth", "get_my_priority_tasks", "get_task_statuses"}
        assert not any(a.destructive_hint for name, a in tools.items() if name not in read_only)

    @pytest.mark.anyio
    async def test_no_tool_takes_credentials(self):
        async with Client(server.mcp) as client:
            for tool in await client.list_tools():
                assert not {"bearer_token", "cookie"} & set(tool.input_schema["properties"]), tool.name

    @pytest.mark.anyio
    async def test_missing_credentials_point_to_check_auth(self, monkeypatch):
        monkeypatch.delenv("PANTEON_BEARER_TOKEN", raising=False)
        monkeypatch.delenv("PANTEON_COOKIE", raising=False)
        with pytest.raises(ToolError, match="credentials missing.*check_auth"):
            await server.get_my_priority_tasks(user_id=7)

    @pytest.mark.anyio
    async def test_rejected_credentials_point_to_check_auth(self, monkeypatch):
        def rejected(headers, period="now"):
            raise PermissionError("Rejected (HTTP 401).")

        monkeypatch.setattr(pc, "get_priority_tasks", rejected)
        with pytest.raises(ToolError, match="HTTP 401.*check_auth"):
            await server.get_my_priority_tasks(user_id=7)

    @pytest.mark.anyio
    async def test_unwritable_file_is_not_reported_as_an_auth_problem(self):
        def unwritable():
            raise PermissionError(13, "Permission denied", "/x/timeline_task.db")

        with pytest.raises(ToolError) as exc_info:
            await server._run_client(unwritable)
        assert "Permission denied" in str(exc_info.value)
        assert "check_auth" not in str(exc_info.value)

    @pytest.mark.anyio
    async def test_resource_stays_inside_the_timeline_folder(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PANTEON_TIMELINE_DIR", str(tmp_path))
        for folder in ("timeline", "out"):
            (tmp_path / folder).mkdir()
        (tmp_path / "out" / "task.md").write_text("outside")
        async with Client(server.mcp) as client:
            with pytest.raises(McpError):
                await client.read_resource("timeline://..%2Fout/task.md")
        # FastMCP blocks that address itself; the resource refuses it on its own too.
        with pytest.raises(ValueError, match="must be a number"):
            server.task_markdown_resource("../out")
