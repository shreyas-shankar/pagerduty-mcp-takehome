"""End-to-end through the MCP layer, in-process: what an MCP client actually sees."""

import asyncio

import pytest
from mcp import Client

import server

from .conftest import not_a_service_id, page, service


@pytest.fixture(autouse=True)
def fresh_client(monkeypatch):
    monkeypatch.setenv("PAGERDUTY_API_TOKEN", "test-token")
    monkeypatch.setattr(server, "_client", None)
    yield
    if server._client is not None:
        server._client.close()


def call(name, args=None):
    async def run():
        async with Client(server.mcp) as c:
            if name is None:
                return await c.list_tools()
            return await c.call_tool(name, args or {})

    return asyncio.run(run())


def test_exposes_all_tools():
    names = {t.name for t in call(None).tools}
    assert names == {
        "list_services",
        "get_oncall",
        "list_incidents",
        "get_engineering_report",
        "get_incident_timeline",
        "get_alert_details",
    }


def test_server_instructions_only_name_tools_that_exist():
    instructions = server.mcp.instructions
    assert "get_engineering_report" in instructions
    for dropped in ("get_executive_overview", "find_similar_incidents"):
        assert dropped not in instructions


def test_server_instructions_leave_reasoning_to_the_model():
    instructions = server.mcp.instructions
    assert "PagerDuty data only" in instructions
    assert "That reasoning is yours" in instructions
    assert "exact timestamp subtractions" in instructions
    assert "next_steps" not in instructions


def test_server_instructions_explain_unknown_and_truncated():
    instructions = server.mcp.instructions
    assert '{"unavailable": reason}` means unknown' in instructions
    assert "never present a truncated list as complete" in instructions


def test_expected_errors_reach_the_model_with_their_message(api):
    not_a_service_id(api, "Payments")
    api.get("/services", params={"query": "Payments"}).respond(json=page("services", []))
    api.get("/services").respond(json=page("services", [service("P1", "Checkout")]))

    result = call("get_oncall", {"service": "Payments"})

    assert result.is_error
    text = result.content[0].text
    assert "No service matches 'Payments'" in text
    assert "Checkout" in text


def test_missing_token_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("PAGERDUTY_API_TOKEN")
    result = call("list_services")
    assert result.is_error
    assert "PAGERDUTY_API_TOKEN" in result.content[0].text


def test_successful_call_returns_structured_content(api):
    api.get("/services").respond(json=page("services", [service("P1", "Checkout")]))
    result = call("list_services")
    assert not result.is_error
    assert result.structured_content["services"][0]["name"] == "Checkout"


def test_every_tool_call_gets_a_time_limit():
    assert server.get_client()._time_limit == server.TOOL_TIME_LIMIT_SECONDS


def test_a_path_like_incident_is_refused_with_a_clear_message(api):
    result = call("get_engineering_report", {"incident": "../users"})
    assert result.is_error
    assert "is not an incident number" in result.content[0].text
    assert not api.calls
