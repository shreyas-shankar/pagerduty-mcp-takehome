from datetime import datetime, timezone

import httpx
import pytest

from pagerduty_mcp import tools
from pagerduty_mcp.tools import ToolInputError

from .conftest import contact, incident, oncall, page, service, user

NOW = datetime(2026, 1, 1, 3, 15, tzinfo=timezone.utc)


# ------------------------------------------------------------------ helpers


@pytest.mark.parametrize(
    "full, expected",
    [
        ("Kyle Martinez", ("Kyle", "Martinez")),
        ("Mary Ann Smith", ("Mary", "Ann Smith")),
        ("Cher", ("Cher", "")),
        ("  Padded   Name ", ("Padded", "Name")),
        ("", ("", "")),
    ],
)
def test_split_name(full, expected):
    assert tools.split_name(full) == expected


def test_humanize_age():
    assert tools.humanize_age("2026-01-01T00:00:00Z", NOW) == "3h 15m ago"
    assert tools.humanize_age("2025-12-30T00:00:00Z", NOW) == "2d 3h ago"
    assert tools.humanize_age("2026-01-01T03:10:00Z", NOW) == "5m ago"
    assert tools.humanize_age(None, NOW) is None


# ------------------------------------------------------- service resolution


def test_resolve_service_prefers_exact_name_among_partial_matches(api, client):
    api.get("/services").respond(
        json=page("services", [service("P1", "Widget Pro 10"), service("P2", "Widget Pro 100")])
    )
    assert tools.resolve_service(client, "widget pro 10")["id"] == "P1"


def test_resolve_service_accepts_unique_partial_match(api, client):
    api.get("/services").respond(json=page("services", [service("P1", "Payments API")]))
    assert tools.resolve_service(client, "payments")["name"] == "Payments API"


def test_resolve_service_ambiguous_lists_candidates(api, client):
    api.get("/services").respond(json=page("services", [service("P1", "Pro 10"), service("P2", "Pro 20")]))
    with pytest.raises(ToolInputError, match=r"matches 2 services: Pro 10, Pro 20"):
        tools.resolve_service(client, "Pro")


def test_resolve_service_unknown_lists_available_services(api, client):
    api.get("/services", params={"query": "Payments"}).respond(json=page("services", []))
    api.get("/services").respond(json=page("services", [service("P1", "Checkout"), service("P2", "Search")]))
    with pytest.raises(ToolInputError, match=r"No service matches 'Payments'.*Checkout, Search"):
        tools.resolve_service(client, "Payments")


def test_resolve_service_by_id(api, client):
    api.get("/services/PSVC001").respond(json={"service": service()})
    assert tools.resolve_service(client, "PSVC001")["name"] == "Checkout"


def test_resolve_service_id_lookalike_falls_back_to_name_search(api, client):
    api.get("/services/PAYMENT").respond(404, json={"error": {"message": "Not Found"}})
    api.get("/services").respond(json=page("services", [service("P1", "PAYMENT")]))
    assert tools.resolve_service(client, "PAYMENT")["id"] == "P1"


def test_resolve_service_requires_input(client):
    with pytest.raises(ToolInputError, match="required"):
        tools.resolve_service(client, "  ")


# ------------------------------------------------------------------ on-call


def _mock_checkout_service(api):
    api.get("/services").respond(json=page("services", [service()]))


def test_get_oncall_groups_by_level_with_contact_methods(api, client):
    _mock_checkout_service(api)
    alice = user(
        "U1",
        "Alice Smith",
        [
            contact("email", "alice@work.com"),
            contact("phone", "4155550001", 1),
            contact("sms", "4155550002", 1),
            {"type": "push_notification_contact_method", "address": "iPhone"},
        ],
    )
    bob = user("U2", "Bob Jones", [contact("phone", "2025550100", 44)])
    route = api.get("/oncalls").respond(
        json=page(
            "oncalls",
            [
                oncall(bob, 2),
                oncall(alice, 1, schedule="Primary", end="2026-01-02T00:00:00Z"),
                oncall(alice, 1),  # same person via a second rule: should be de-duplicated
            ],
        )
    )

    result = tools.get_oncall(client, "Checkout")

    params = route.calls.last.request.url.params
    assert params.get_list("escalation_policy_ids[]") == ["PEP0001"]
    assert set(params.get_list("include[]")) == {"users", "contact_methods"}

    assert result["service"] == {"id": "PSVC001", "name": "Checkout"}
    assert result["escalation_policy"] == {"id": "PEP0001", "name": "Checkout EP"}
    assert [lvl["level"] for lvl in result["on_call"]] == [1, 2]

    level1 = result["on_call"][0]["users"]
    assert len(level1) == 1
    assert level1[0]["first_name"] == "Alice"
    assert level1[0]["last_name"] == "Smith"
    assert level1[0]["contact_methods"] == {
        "email": ["alice@work.com"],
        "phone": ["+1 4155550001"],
        "sms": ["+1 4155550002"],
    }
    assert level1[0]["via_schedule"] == "Primary"
    assert level1[0]["on_call_until"] == "2026-01-02T00:00:00Z"

    bob_out = result["on_call"][1]["users"][0]
    # No email contact method: falls back to the user's login email.
    assert bob_out["contact_methods"]["email"] == ["bob.jones@example.com"]
    assert bob_out["contact_methods"]["phone"] == ["+44 2025550100"]
    assert "note" not in result


def test_get_oncall_reports_when_nobody_is_on_call(api, client):
    _mock_checkout_service(api)
    api.get("/oncalls").respond(json=page("oncalls", []))
    result = tools.get_oncall(client, "Checkout")
    assert result["on_call"] == []
    assert "Nobody is currently on call" in result["note"]


# ---------------------------------------------------------------- incidents


def test_list_incidents_defaults_to_open_across_all_time(api, client):
    route = api.get("/incidents").respond(json=page("incidents", []))
    result = tools.list_incidents(client)
    params = route.calls.last.request.url.params
    assert params.get_list("statuses[]") == ["triggered", "acknowledged"]
    # Regression: without date_range=all, open incidents older than ~30 days are silently dropped.
    assert params["date_range"] == "all"
    assert params["sort_by"] == "created_at:desc"
    assert result == {"filters": {"status": "open"}, "count": 0, "truncated": False, "incidents": []}


def test_list_incidents_filters_and_summarizes(api, client):
    _mock_checkout_service(api)
    acked = incident(
        "PINC002",
        2,
        status="acknowledged",
        priority={"summary": "P1"},
        assignments=[{"assignee": {"id": "U1", "summary": "Alice Smith"}}],
        acknowledgements=[{"at": "2026-01-01T00:05:00Z", "acknowledger": {"id": "U1", "summary": "Alice Smith"}}],
    )
    route = api.get("/incidents").respond(json=page("incidents", [acked, incident()]))

    result = tools.list_incidents(client, service="Checkout", urgency="high", now=NOW)

    params = route.calls.last.request.url.params
    assert params.get_list("service_ids[]") == ["PSVC001"]
    assert params.get_list("urgencies[]") == ["high"]
    assert result["filters"] == {"status": "open", "urgency": "high", "service": "Checkout"}

    first, second = result["incidents"]
    assert first["number"] == 2
    assert first["priority"] == "P1"
    assert first["assigned_to"] == ["Alice Smith"]
    assert first["acknowledged_by"] == [{"name": "Alice Smith", "at": "2026-01-01T00:05:00Z"}]
    assert first["age"] == "3h 15m ago"
    assert second["acknowledged_by"] == []


def test_list_incidents_marks_truncated_results(api, client):
    api.get("/incidents").respond(
        json=page("incidents", [incident(f"P{i}", i) for i in range(3)], more=True)
    )
    result = tools.list_incidents(client, limit=2)
    assert result["count"] == 2
    assert result["truncated"] is True


def test_list_incidents_rejects_unknown_status(client):
    with pytest.raises(ToolInputError, match="status must be one of"):
        tools.list_incidents(client, status="closed")


# ---------------------------------------------------------- incident context


def _mock_incident_subresources(api, inc_id="PINC001"):
    api.get(f"/incidents/{inc_id}/alerts").respond(
        json=page(
            "alerts",
            [
                {
                    "summary": "CPU > 95% on web-1",
                    "status": "triggered",
                    "severity": "critical",
                    "created_at": "2026-01-01T00:00:00Z",
                    "body": {
                        "cef_details": {"source_origin": "web-1"},
                        "details": {"cpu": 97, "blob": "x" * 5000},
                    },
                }
            ],
        )
    )
    # PagerDuty returns notes newest-first and in the account's local offset.
    api.get(f"/incidents/{inc_id}/notes").respond(
        json={
            "notes": [
                {"created_at": "2025-12-31T16:10:00-08:00", "user": {"summary": "Alice Smith"}, "content": "Rolling back"},
                {"created_at": "2025-12-31T16:02:00-08:00", "user": {"summary": "Alice Smith"}, "content": "Looking"},
            ]
        }
    )
    api.get(f"/incidents/{inc_id}/log_entries").respond(
        json=page(
            "log_entries",
            [
                {"type": "acknowledge_log_entry", "created_at": "2026-01-01T00:05:00Z", "summary": "Acknowledged by Alice", "agent": {"summary": "Alice Smith"}},
                {"type": "trigger_log_entry", "created_at": "2026-01-01T00:00:00Z", "summary": "Triggered via API"},
            ],
        )
    )
    api.get("/oncalls").respond(json=page("oncalls", [oncall(user("U1", "Alice Smith"), 1)]))


def test_get_incident_context_by_number(api, client):
    detail = api.get("/incidents/1").respond(json={"incident": incident(alert_counts={"all": 1})})
    _mock_incident_subresources(api)

    ctx = tools.get_incident_context(client, "#1", now=NOW)

    assert detail.called
    assert ctx["id"] == "PINC001"
    assert ctx["title"] == "Checkout is down"
    assert "description" not in ctx  # identical to the title, so dropped
    assert ctx["escalation_policy"] == {"id": "PEP0001", "name": "Checkout EP"}

    (alert,) = ctx["alerts"]
    assert alert["source"] == "web-1"
    assert alert["severity"] == "critical"
    assert alert["details"].endswith("[truncated]")

    # Normalised to UTC and ordered oldest-first, like the timeline.
    assert ctx["notes"] == [
        {"at": "2026-01-01T00:02:00Z", "by": "Alice Smith", "content": "Looking"},
        {"at": "2026-01-01T00:10:00Z", "by": "Alice Smith", "content": "Rolling back"},
    ]
    assert [e["event"] for e in ctx["timeline"]] == ["trigger", "acknowledge"]  # chronological
    assert ctx["currently_on_call"][0]["users"][0]["first_name"] == "Alice"
    assert "warnings" not in ctx


def test_get_incident_context_survives_a_failing_section(api, client):
    api.get("/incidents/PINC001").respond(json={"incident": incident()})
    _mock_incident_subresources(api)
    api.get("/incidents/PINC001/notes").respond(403, json={"error": {"message": "Forbidden"}})

    ctx = tools.get_incident_context(client, "PINC001")

    assert "notes" not in ctx
    assert ctx["alerts"]
    assert ctx["timeline"]
    assert any("Could not load notes" in w for w in ctx["warnings"])


def test_get_incident_context_unknown_incident(api, client):
    api.get("/incidents/999").respond(404, json={"error": {"message": "Not Found"}})
    with pytest.raises(ToolInputError, match="No incident '999' found"):
        tools.get_incident_context(client, "999")
