from datetime import datetime, timezone

import pytest

from pagerduty_mcp import incidents
from pagerduty_mcp.tools import ToolInputError

from .conftest import incident, page

NOW = datetime(2026, 1, 1, 3, 15, tzinfo=timezone.utc)
INC = "PINC001"


# The API returns log entries newest first; several share one timestamp.
LOG_NEWEST_FIRST = [
    {"type": "annotate_log_entry", "created_at": "2026-01-01T00:10:00Z", "summary": "Note added by Alice Smith.", "agent": {"summary": "Alice Smith"}, "channel": {"type": "note"}},
    {"type": "acknowledge_log_entry", "created_at": "2026-01-01T00:05:00Z", "summary": "Acknowledged by Alice Smith.", "agent": {"summary": "Alice Smith"}, "channel": {"type": "website"}},
    {"type": "notify_log_entry", "created_at": "2026-01-01T00:01:00Z", "summary": "Notified Alice Smith by phone.", "user": {"summary": "Alice Smith"}, "channel": {"type": "auto"}},
    {"type": "notify_log_entry", "created_at": "2026-01-01T00:00:30Z", "summary": "Notified Alice Smith by email.", "user": {"summary": "Alice Smith"}, "channel": {"type": "auto"}},
    {"type": "assign_log_entry", "created_at": "2026-01-01T00:00:00Z", "summary": "Assigned to Alice Smith.", "agent": {"summary": "Checkout"}, "channel": {"type": "auto"}},
    {"type": "trigger_log_entry", "created_at": "2026-01-01T00:00:00Z", "summary": "Triggered through the API.", "agent": {"summary": "Monitoring"}, "channel": {"type": "api"}},
]


# ----------------------------------------------------------------- timeline


def test_timeline_returns_every_event_in_order(api, client):
    api.get("/incidents/1").respond(json={"incident": incident()})
    route = api.get(f"/incidents/{INC}/log_entries").respond(json=page("log_entries", LOG_NEWEST_FIRST))

    tl = incidents.get_incident_timeline(client, "1")

    assert route.calls.last.request.url.params.get_list("include[]") == ["channels"]
    assert [e["event"] for e in tl["events"]] == ["trigger", "assign", "notify", "notify", "acknowledge", "annotate"]
    notify = tl["events"][2]
    assert notify["to"] == "Alice Smith"
    assert notify["via"] == "auto"
    assert tl["truncated"] is False


def test_timeline_limit_keeps_the_most_recent_events(api, client):
    api.get("/incidents/1").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/log_entries").respond(json=page("log_entries", LOG_NEWEST_FIRST))

    tl = incidents.get_incident_timeline(client, "1", limit=2)

    assert [e["event"] for e in tl["events"]] == ["acknowledge", "annotate"]
    assert tl["truncated"] is True


# ------------------------------------------------------------ alert details


FULL_ALERT = {
    "id": "A1",
    "alert_key": "web-1/cpu",
    "summary": "CPU > 95% on web-1",
    "status": "triggered",
    "severity": "critical",
    "created_at": "2026-01-01T00:00:00Z",
    "integration": {"summary": "Datadog"},
    "body": {
        "details": {"trace": "y" * 5000},
        "cef_details": {"source_origin": "web-1", "event_class": "cpu"},
        "contexts": [{"type": "link", "href": "https://dash", "text": "Dashboard"}],
    },
}


def test_alert_details_returns_untrimmed_payloads(api, client):
    api.get("/incidents/1").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/alerts").respond(json=page("alerts", [FULL_ALERT]))

    result = incidents.get_alert_details(client, "1")

    (alert,) = result["alerts"]
    assert alert["details"] == {"trace": "y" * 5000}  # well under the 20k cap: not trimmed
    assert alert["alert_key"] == "web-1/cpu"
    assert alert["integration"] == "Datadog"
    assert alert["source"] == "web-1"
    assert alert["links"] == [{"text": "Dashboard", "href": "https://dash"}]


def test_alert_details_single_alert(api, client):
    api.get("/incidents/1").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/alerts/A1").respond(json={"alert": FULL_ALERT})
    assert incidents.get_alert_details(client, "1", alert_id="A1")["alerts"][0]["id"] == "A1"


def test_alert_details_unknown_alert(api, client):
    api.get("/incidents/1").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/alerts/NOPE").respond(404, json={"error": {"message": "Not Found"}})
    with pytest.raises(ToolInputError, match="has no alert 'NOPE'"):
        incidents.get_alert_details(client, "1", alert_id="NOPE")


def test_alert_details_explains_incidents_without_alerts(api, client):
    api.get("/incidents/1").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/alerts").respond(json=page("alerts", []))
    result = incidents.get_alert_details(client, "1")
    assert result["alerts"] == []
    assert "trigger" in result["note"]


# --------------------------------------------------------- similar incidents


def test_similar_incidents_combines_aiops_and_service_history(api, client):
    api.get("/incidents/6").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/past_incidents").respond(
        json={"past_incidents": [{"incident": {"id": "POLD1", "title": "Checkout is down", "created_at": "2025-12-01T00:00:00Z"}, "score": 0.92}]}
    )
    api.get(f"/incidents/{INC}/outlier_incident").respond(
        json={"outlier_incident": {"incident": {"id": INC, "occurrence": {"count": 3, "category": "frequent", "since": "a", "until": "b"}}}}
    )
    history = api.get("/incidents").respond(
        json=page("incidents", [incident(), incident("POLD2", 2, "Checkout slow", status="resolved")])
    )

    for iid in ("POLD1", "POLD2"):
        api.get(f"/incidents/{iid}/notes").respond(json={"notes": []})
        api.get(f"/incidents/{iid}/log_entries").respond(json=page("log_entries", []))

    result = incidents.find_similar_incidents(client, "6")

    params = history.calls.last.request.url.params
    assert params.get_list("service_ids[]") == ["PSVC001"]
    assert params["date_range"] == "all"
    assert result["frequency"]["category"] == "frequent"
    assert result["similar_by_pagerduty"][0] == {
        "id": "POLD1",
        "title": "Checkout is down",
        "created_at": "2025-12-01T00:00:00Z",
        "score": 0.92,
    }
    # The incident itself is excluded from its own history.
    assert [i["id"] for i in result["recent_on_same_service"]] == ["POLD2"]


def test_similar_incidents_without_aiops_falls_back_to_service_history(api, client):
    api.get("/incidents/6").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/past_incidents").respond(402, json={"error": {"message": "not entitled"}})
    api.get(f"/incidents/{INC}/outlier_incident").respond(402, json={"error": {"message": "not entitled"}})
    api.get("/incidents").respond(json=page("incidents", [incident()]))

    result = incidents.find_similar_incidents(client, "6")

    assert "frequency" not in result
    assert "similar_by_pagerduty" not in result
    assert result["recent_on_same_service"] == []
    assert "past_incidents API" in result["note"]  # says where the data comes from, no conclusion
    assert "warnings" not in result


def test_similar_incidents_include_the_resolution_record(api, client):
    api.get("/incidents/6").respond(json={"incident": incident()})
    api.get(f"/incidents/{INC}/past_incidents").respond(402, json={"error": {"message": "not entitled"}})
    api.get(f"/incidents/{INC}/outlier_incident").respond(402, json={"error": {"message": "not entitled"}})
    api.get("/incidents").respond(
        json=page("incidents", [incident(), incident("POLD", 2, "Checkout down", status="resolved"), incident("POPEN", 3, "Still open")])
    )
    api.get("/incidents/POLD/notes").respond(
        json={
            "notes": [
                {"created_at": "2025-12-01T00:20:00Z", "user": {"summary": "Bob"}, "content": "Resolution: restarted the payment worker pool"},
                {"created_at": "2025-12-01T00:05:00Z", "user": {"summary": "Bob"}, "content": "Looking"},
            ]
        }
    )
    api.get("/incidents/POLD/log_entries").respond(
        json=page(
            "log_entries",
            [
                {"type": "resolve_log_entry", "created_at": "2025-12-01T00:30:00Z", "agent": {"summary": "Bob"}},
                {"type": "status_update_log_entry", "created_at": "2025-12-01T00:25:00Z", "message": "Checkout restored"},
            ],
        )
    )

    result = incidents.find_similar_incidents(client, "6")

    old, still_open = result["recent_on_same_service"]
    # Every note and status update, oldest first; no choosing which note "is" the resolution.
    assert old["resolution_record"] == {
        "resolved_by": "Bob",
        "resolved_at": "2025-12-01T00:30:00Z",
        "notes": [
            {"at": "2025-12-01T00:05:00Z", "by": "Bob", "content": "Looking"},
            {"at": "2025-12-01T00:20:00Z", "by": "Bob", "content": "Resolution: restarted the payment worker pool"},
        ],
        "status_updates": [{"at": "2025-12-01T00:25:00Z", "message": "Checkout restored"}],
    }
    assert "resolution_record" not in still_open  # only resolved incidents are looked up
