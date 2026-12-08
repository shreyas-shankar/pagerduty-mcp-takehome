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


# Each row: a user's contact methods as /oncalls returns them, and how they are reported.
@pytest.mark.parametrize(
    "methods, email, expected",
    [
        pytest.param(
            [{"type": "email_contact_method_reference", "id": "PC1"}, {"type": "phone_contact_method_reference", "id": "PC2"}],
            "login@example.com", {"email": ["login@example.com"], "phone": [], "sms": []}, id="not expanded: login email only",
        ),
        pytest.param(
            [contact("email", "a@work.com"), contact("email", "a@work.com"), contact("phone", "4155550001", 1), contact("phone", "4155550001", 1)],
            None, {"email": ["a@work.com"], "phone": ["+1 4155550001"], "sms": []}, id="duplicates listed once",
        ),
        pytest.param([contact("sms", "4155550002")], None, {"email": [], "phone": [], "sms": ["4155550002"]}, id="SMS without country code"),
        pytest.param(
            [{"type": "push_notification_contact_method", "address": "iPhone"}, {"type": "email_contact_method", "address": ""}],
            None, {"email": [], "phone": [], "sms": []}, id="push and empty addresses skipped",
        ),
    ],
)
def test_contact_methods(methods, email, expected):
    assert tools._contact_methods({"contact_methods": methods, "email": email}) == expected


def test_list_services_sends_the_query(api, client):
    route = api.get("/services").respond(json=page("services", [service("P1", "Checkout")]))
    result = tools.list_services(client, "check")
    assert route.calls.last.request.url.params["query"] == "check"
    assert result["services"][0]["name"] == "Checkout"


# ------------------------------------------------------- service resolution

NOT_FOUND = dict(status_code=404, json={"error": {"message": "Not Found"}})
FORBIDDEN = dict(status_code=403, json={"error": {"message": "Forbidden"}})


def found(id, name="Checkout"):
    return dict(json={"service": service(id, name)})


# Each row: what the user typed; PagerDuty's answer to trying it as an ID (None = never tried:
# any request to an unmocked path fails the test); the services a name search returns; the
# full service list (only when the search finds nothing); and the service ID or error expected.
@pytest.mark.parametrize(
    "query, id_lookup, search, every, expected",
    [
        pytest.param("widget pro 10", None, [service("P1", "Widget Pro 10"), service("P2", "Widget Pro 100")], None, "P1", id="exact over partial"),
        pytest.param("payments", NOT_FOUND, [service("P1", "Payments API")], None, "P1", id="unique partial"),
        pytest.param("Pro", NOT_FOUND, [service("P1", "Pro 10"), service("P2", "Pro 20")], None, (ToolInputError, r"matches 2 services: Pro 10, Pro 20"), id="ambiguous"),
        pytest.param("Payments", NOT_FOUND, [], [service("P1", "Checkout"), service("P2", "Search")], (ToolInputError, r"No service matches 'Payments'.*Checkout, Search"), id="unknown"),
        pytest.param("PSVC001", found("PSVC001"), None, None, "PSVC001", id="by ID"),
        pytest.param("SVC00000001", found("SVC00000001"), None, None, "SVC00000001", id="long ID"),
        pytest.param("PAYMENT", NOT_FOUND, [service("P1", "PAYMENT")], None, "P1", id="ID-shaped name"),
        pytest.param("web/api", None, [service("P1", "web/api")], None, "P1", id="punctuation never tried as ID"),
        pytest.param("PSVC001", FORBIDDEN, None, None, (PagerDutyError, "403"), id="403 passed through"),
        pytest.param("  ", None, None, None, (ToolInputError, "required"), id="empty"),
    ],
)
def test_resolve_service(api, client, query, id_lookup, search, every, expected):
    if id_lookup is not None:
        api.get(f"/services/{query.strip()}").respond(**id_lookup)
    if every is not None:
        api.get("/services", params={"query": query}).respond(json=page("services", search))
        api.get("/services").respond(json=page("services", every))
    elif search is not None:
        api.get("/services").respond(json=page("services", search))

    if isinstance(expected, str):
        assert tools.resolve_service(client, query)["id"] == expected
    else:
        cls, match = expected
        with pytest.raises(cls, match=match):
            tools.resolve_service(client, query)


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


def test_get_oncall_for_a_service_without_an_escalation_policy(api, client):
    # No policy means nobody can be on call: say so, and don't ask PagerDuty.
    not_a_service_id(api, "Checkout")
    api.get("/services").respond(json=page("services", [service() | {"escalation_policy": None}]))
    oncalls = api.get("/oncalls").respond(json=page("oncalls", []))
    result = tools.get_oncall(client, "Checkout")
    assert result["escalation_policy"] is None
    assert result["on_call"] == []
    assert oncalls.call_count == 0


# ---------------------------------------------------------------- incidents


@pytest.mark.parametrize(
    "kwargs, statuses, service_ids, urgencies, filters",
    [
        pytest.param({}, ["triggered", "acknowledged"], [], [], {"status": "open"}, id="defaults to open"),
        pytest.param({"status": "triggered"}, ["triggered"], [], [], {"status": "triggered"}, id="triggered"),
        pytest.param({"status": "resolved"}, ["resolved"], [], [], {"status": "resolved"}, id="resolved"),
        pytest.param({"status": "any"}, ["triggered", "acknowledged", "resolved"], [], [], {"status": "any"}, id="any"),
        pytest.param(
            {"service": "Checkout", "urgency": "high"}, ["triggered", "acknowledged"], ["PSVC001"], ["high"],
            {"status": "open", "urgency": "high", "service": "Checkout"}, id="service and urgency",
        ),
    ],
)
def test_list_incidents_request(api, client, kwargs, statuses, service_ids, urgencies, filters):
    not_a_service_id(api, "Checkout")
    _mock_checkout_service(api)
    route = api.get("/incidents").respond(json=page("incidents", []))

    result = tools.list_incidents(client, **kwargs)

    params = route.calls.last.request.url.params
    assert params.get_list("statuses[]") == statuses
    assert params.get_list("service_ids[]") == service_ids
    assert params.get_list("urgencies[]") == urgencies
    # Regression: without date_range=all, open incidents older than ~30 days are silently dropped.
    assert params["date_range"] == "all"
    assert params["sort_by"] == "created_at:desc"
    assert result["filters"] == filters


def test_list_incidents_summarizes_each_incident(api, client):
    acked = incident(
        "PINC002",
        2,
        status="acknowledged",
        priority={"summary": "P1"},
        assignments=[{"assignee": {"id": "U1", "summary": "Alice Smith"}}],
        acknowledgements=[{"at": "2026-01-01T00:05:00Z", "acknowledger": {"id": "U1", "summary": "Alice Smith"}}],
    )
    api.get("/incidents").respond(json=page("incidents", [acked, incident()]))

    result = tools.list_incidents(client, now=NOW)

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
