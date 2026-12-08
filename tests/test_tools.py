from datetime import datetime, timezone

import pytest

from pagerduty_mcp import tools
from pagerduty_mcp.client import PagerDutyError
from pagerduty_mcp.tools import ToolInputError

from .conftest import contact, incident, not_a_service_id, oncall, page, service, user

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


def test_seconds_between_is_exact():
    assert tools.seconds_between("2026-01-01T00:00:00Z", NOW) == 11700
    assert tools.seconds_between("2026-01-01T00:00:00Z", "2026-01-01T00:00:59Z") == 59  # no rounding to minutes
    # Mixed offsets: same instant, zero seconds apart.
    assert tools.seconds_between("2025-12-31T16:00:00-08:00", "2026-01-01T00:00:00Z") == 0
    assert tools.seconds_between(None, NOW) is None


# ------------------------------------------------------- service resolution


def test_resolve_service_prefers_exact_name_among_partial_matches(api, client):
    api.get("/services").respond(
        json=page("services", [service("P1", "Widget Pro 10"), service("P2", "Widget Pro 100")])
    )
    assert tools.resolve_service(client, "widget pro 10")["id"] == "P1"


def test_resolve_service_accepts_unique_partial_match(api, client):
    not_a_service_id(api, "payments")
    api.get("/services").respond(json=page("services", [service("P1", "Payments API")]))
    assert tools.resolve_service(client, "payments")["name"] == "Payments API"


def test_resolve_service_ambiguous_lists_candidates(api, client):
    not_a_service_id(api, "Pro")
    api.get("/services").respond(json=page("services", [service("P1", "Pro 10"), service("P2", "Pro 20")]))
    with pytest.raises(ToolInputError, match=r"matches 2 services: Pro 10, Pro 20"):
        tools.resolve_service(client, "Pro")


def test_resolve_service_unknown_lists_available_services(api, client):
    not_a_service_id(api, "Payments")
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
    not_a_service_id(api, "Checkout")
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
    assert level1[0]["name"] == "Alice Smith"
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
    not_a_service_id(api, "Checkout")
    _mock_checkout_service(api)
    api.get("/oncalls").respond(json=page("oncalls", []))
    result = tools.get_oncall(client, "Checkout")
    assert result["on_call"] == []
    assert "note" not in result  # an empty list is PagerDuty's answer; no interpretation added


# ---------------------------------------------------------------- incidents


def test_list_incidents_defaults_to_open_across_all_time(api, client):
    route = api.get("/incidents").respond(json=page("incidents", []))
    result = tools.list_incidents(client)
    params = route.calls.last.request.url.params
    assert params.get_list("statuses[]") == ["triggered", "acknowledged"]
    # Regression: without date_range=all, open incidents older than ~30 days are silently dropped.
    assert params["date_range"] == "all"
    assert params["sort_by"] == "created_at:desc"
    assert result["filters"] == {"status": "open"}
    assert result["count"] == 0
    assert result["incidents"] == []
    assert result["as_of"]


def test_list_incidents_filters_and_summarizes(api, client):
    not_a_service_id(api, "Checkout")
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
    assert first["seconds_since_created"] == 11700  # 3h15m, relative to as_of
    assert result["as_of"] == "2026-01-01T03:15:00Z"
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


@pytest.mark.parametrize("service_id", ["PABC12", "P1", "pqrs123", "SVC00000001"])
def test_resolve_service_accepts_ids_of_any_length(api, client, service_id):
    api.get(f"/services/{service_id}").respond(json={"service": service(service_id, "Checkout")})
    assert tools.resolve_service(client, service_id)["id"] == service_id


def test_resolve_service_only_tries_single_alphanumeric_words_as_ids(api, client):
    # A multi-word name or one with punctuation never goes into a URL path.
    api.get("/services").respond(json=page("services", [service("P1", "web/api"), service("P2", "Widget Pro")]))
    assert tools.resolve_service(client, "web/api")["id"] == "P1"
    assert tools.resolve_service(client, "Widget Pro")["id"] == "P2"
    assert all(c.request.url.path == "/services" for c in api.calls)


def test_resolve_service_reports_real_errors_from_the_id_lookup(api, client):
    api.get("/services/PSVC001").respond(403, json={"error": {"message": "Forbidden"}})
    with pytest.raises(PagerDutyError, match="403"):
        tools.resolve_service(client, "PSVC001")
