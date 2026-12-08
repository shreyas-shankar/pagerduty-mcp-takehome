"""End-to-end through the MCP layer, in-process: what an MCP client actually sees."""

import asyncio
import re

import pytest
from mcp import Client

import server

from .conftest import contact, incident, not_a_service_id, oncall, page, service, user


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
    named = set(re.findall(r"\b(?:get|list|find)_[a-z_]+", server.mcp.instructions))
    tools = {t.name for t in call(None).tools}
    assert named and named <= tools


# ------------------------------------------- the brief's two questions, end to end


def test_who_is_on_call_for_a_service(api):
    """ "Who's on call for Checkout?" """
    not_a_service_id(api, "Checkout")
    api.get("/services").respond(json=page("services", [service()]))
    alice = user("U1", "Alice Smith", [contact("email", "alice@work.com"), contact("phone", "4155550001", 1)])
    bob = user("U2", "Bob Jones", [contact("sms", "2025550100", 44)])
    api.get("/oncalls").respond(json=page("oncalls", [oncall(alice, 1, schedule="Primary"), oncall(bob, 2)]))

    result = call("get_oncall", {"service": "Checkout"})

    assert not result.is_error
    answer = result.structured_content
    assert answer["service"] == {"id": "PSVC001", "name": "Checkout"}
    assert answer["escalation_policy"] == {"id": "PEP0001", "name": "Checkout EP"}
    first = answer["on_call"][0]
    assert first["level"] == 1
    assert [(u["first_name"], u["last_name"]) for u in first["users"]] == [("Alice", "Smith")]
    assert first["users"][0]["contact_methods"] == {"email": ["alice@work.com"], "phone": ["+1 4155550001"], "sms": []}
    assert answer["on_call"][1]["users"][0]["contact_methods"]["sms"] == ["+44 2025550100"]


def test_open_high_urgency_incidents_and_who_acknowledged_them(api):
    """ "Any open high-urgency incidents, and has anyone acknowledged them?" """
    acked = incident(
        "PINC002", 2, "Search is slow", status="acknowledged",
        acknowledgements=[{"at": "2026-01-01T00:05:00Z", "acknowledger": {"id": "U1", "summary": "Alice Smith"}}],
    )
    route = api.get("/incidents").respond(json=page("incidents", [acked, incident()]))

    result = call("list_incidents", {"urgency": "high"})

    assert not result.is_error
    params = route.calls.last.request.url.params
    assert params.get_list("statuses[]") == ["triggered", "acknowledged"]  # open = not yet resolved
    assert params.get_list("urgencies[]") == ["high"]
    answer = result.structured_content
    assert answer["truncated"] is False
    by_number = {i["number"]: i for i in answer["incidents"]}
    assert by_number[2]["acknowledged_by"] == [{"name": "Alice Smith", "at": "2026-01-01T00:05:00Z"}]
    assert by_number[1]["status"] == "triggered"
    assert by_number[1]["acknowledged_by"] == []  # explicitly nobody, not missing


# ------------------------------------------------------------------- errors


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
