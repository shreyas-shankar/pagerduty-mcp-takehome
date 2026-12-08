from datetime import datetime, timezone

import pytest

from pagerduty_mcp import incidents
from pagerduty_mcp.tools import ToolInputError

from .conftest import incident, oncall, page, user

NOW = datetime(2026, 1, 1, 3, 15, tzinfo=timezone.utc)
INC = "PINC001"


def _trigger_entry(details="Full write-up of what broke", contexts=None):
    return {
        "type": "trigger_log_entry",
        "channel": {"type": "web_trigger", "summary": "Checkout is down", "details": details},
        "contexts": contexts or [],
    }


# The API returns log entries newest first; several share one timestamp.
LOG_NEWEST_FIRST = [
    {"type": "annotate_log_entry", "created_at": "2026-01-01T00:10:00Z", "summary": "Note added by Alice Smith.", "agent": {"summary": "Alice Smith"}, "channel": {"type": "note"}},
    {"type": "acknowledge_log_entry", "created_at": "2026-01-01T00:05:00Z", "summary": "Acknowledged by Alice Smith.", "agent": {"summary": "Alice Smith"}, "channel": {"type": "website"}},
    {"type": "notify_log_entry", "created_at": "2026-01-01T00:01:00Z", "summary": "Notified Alice Smith by phone.", "user": {"summary": "Alice Smith"}, "channel": {"type": "auto"}},
    {"type": "notify_log_entry", "created_at": "2026-01-01T00:00:30Z", "summary": "Notified Alice Smith by email.", "user": {"summary": "Alice Smith"}, "channel": {"type": "auto"}},
    {"type": "assign_log_entry", "created_at": "2026-01-01T00:00:00Z", "summary": "Assigned to Alice Smith.", "agent": {"summary": "Checkout"}, "channel": {"type": "auto"}},
    {"type": "trigger_log_entry", "created_at": "2026-01-01T00:00:00Z", "summary": "Triggered through the API.", "agent": {"summary": "Monitoring"}, "channel": {"type": "api"}},
]


def _mock_context(api, *, alerts=None, notes=None, log=None, changes=None, relationships=None):
    detail = api.get(f"/incidents/{INC}").respond(
        json={"incident": incident(first_trigger_log_entry=_trigger_entry(), incident_type={"name": "incident_default"})}
    )
    api.get(f"/incidents/{INC}/alerts").respond(json=page("alerts", alerts or []))
    api.get(f"/incidents/{INC}/notes").respond(json={"notes": notes or []})
    api.get(f"/incidents/{INC}/log_entries").respond(json=page("log_entries", LOG_NEWEST_FIRST if log is None else log))
    api.get("/oncalls").respond(json=page("oncalls", [oncall(user("U1", "Alice Smith"), 1)]))
    api.get("/services/PSVC001").respond(
        json={"service": {"id": "PSVC001", "name": "Checkout", "description": "Takes customer payments"}}
    )
    api.get("/service_dependencies/technical_services/PSVC001").respond(
        json={
            "relationships": relationships
            if relationships is not None
            else [
                {
                    "supporting_service": {"id": "PSVC001", "type": "technical_service_reference"},
                    "dependent_service": {"id": "PBIZ001", "type": "business_service_reference"},
                }
            ]
        }
    )
    api.get("/business_services/PBIZ001").respond(json={"business_service": {"id": "PBIZ001", "name": "Online Store"}})
    api.get(f"/incidents/{INC}/related_change_events").respond(json={"change_events": changes or []})
    return detail


# --------------------------------------------------------- incident context


def test_context_includes_trigger_details_service_impact_and_responders(api, client):
    detail = _mock_context(api)

    ctx = incidents.get_incident_context(client, INC, now=NOW)

    assert detail.calls.last.request.url.params.get_list("include[]") == ["first_trigger_log_entries"]
    assert ctx["incident"]["number"] == 1
    assert ctx["incident"]["type"] == "incident_default"
    assert ctx["incident"]["age"] == "3h 15m ago"
    # The original description lives in the trigger, not in description/alerts.
    assert ctx["trigger"] == {"source": "web_trigger", "summary": "Checkout is down", "details": "Full write-up of what broke"}
    assert ctx["service"] == {
        "id": "PSVC001",
        "name": "Checkout",
        "description": "Takes customer payments",
        "business_services_impacted": ["Online Store"],
    }
    assert ctx["responders"]["notified"] == [
        {"at": "2026-01-01T00:00:30Z", "who": "Alice Smith", "how": "email"},
        {"at": "2026-01-01T00:01:00Z", "who": "Alice Smith", "how": "phone"},
    ]
    assert ctx["on_call_now"][0]["users"][0]["first_name"] == "Alice"
    assert "warnings" not in ctx


def test_context_timeline_is_chronological_and_excludes_notifications(api, client):
    _mock_context(api)
    events = [e["event"] for e in incidents.get_incident_context(client, INC)["timeline"]]
    # trigger and assign share a timestamp: the trigger must still come first.
    assert events == ["trigger", "assign", "acknowledge", "annotate"]


def test_context_always_offers_similar_incidents_follow_up(api, client):
    _mock_context(api)
    ctx = incidents.get_incident_context(client, INC)
    assert ctx["follow_ups"] == [incidents.SIMILAR_INCIDENTS_FOLLOW_UP]
    assert "Do you want to see similar past incidents?" in incidents.SIMILAR_INCIDENTS_FOLLOW_UP


def test_context_points_to_alert_details_when_alert_data_is_trimmed(api, client):
    big = {"summary": "OOM", "body": {"details": {"trace": "x" * 5000}, "contexts": [{"type": "link", "href": "https://runbook", "text": "Runbook"}]}}
    _mock_context(api, alerts=[big])

    ctx = incidents.get_incident_context(client, INC)

    (alert,) = ctx["alerts"]
    assert "[truncated" in alert["details"]
    assert alert["links"] == [{"text": "Runbook", "href": "https://runbook"}]
    assert any("get_alert_details" in f for f in ctx["follow_ups"])


def test_context_condenses_long_timelines_and_points_to_full_timeline(api, client):
    many = [
        {"type": "annotate_log_entry", "created_at": f"2026-01-01T{h:02d}:{m:02d}:00Z", "summary": f"note {h}:{m}"}
        for h in range(2)
        for m in range(30)
    ]
    _mock_context(api, log=list(reversed(many)))

    ctx = incidents.get_incident_context(client, INC)

    assert len(ctx["timeline"]) == incidents.MAX_TIMELINE
    assert ctx["timeline"][0]["summary"] == "note 0:0"  # keeps how it started
    assert ctx["timeline"][-1]["summary"] == "note 1:29"  # and the latest activity
    assert any("get_incident_timeline" in f for f in ctx["follow_ups"])


def test_context_includes_related_changes(api, client):
    _mock_context(
        api,
        changes=[{"timestamp": "2025-12-31T23:50:00Z", "summary": "Deploy checkout v2.3", "integration": {"summary": "GitHub"}, "links": [{"href": "https://gh/pr/1", "text": "PR"}]}],
    )
    ctx = incidents.get_incident_context(client, INC)
    assert ctx["recent_changes"] == [
        {"at": "2025-12-31T23:50:00Z", "summary": "Deploy checkout v2.3", "source": "GitHub", "links": [{"text": "PR", "href": "https://gh/pr/1"}]}
    ]


def test_context_treats_missing_add_ons_as_absent_not_as_errors(api, client):
    _mock_context(api)
    api.get(f"/incidents/{INC}/related_change_events").respond(402, json={"error": {"message": "not entitled"}})
    api.get("/service_dependencies/technical_services/PSVC001").respond(404, json={"error": {"message": "Not Found"}})

    ctx = incidents.get_incident_context(client, INC)

    assert "recent_changes" not in ctx
    assert "business_services_impacted" not in ctx["service"]
    assert "warnings" not in ctx


def test_context_reports_a_failing_section_and_keeps_the_rest(api, client):
    _mock_context(api)
    api.get(f"/incidents/{INC}/notes").respond(403, json={"error": {"message": "Forbidden"}})

    ctx = incidents.get_incident_context(client, INC)

    assert "notes" not in ctx
    assert ctx["timeline"]
    assert any("Could not load notes" in w for w in ctx["warnings"])


def test_context_unknown_incident(api, client):
    api.get("/incidents/999").respond(404, json={"error": {"message": "Not Found"}})
    with pytest.raises(ToolInputError, match="No incident '#999' found"):
        incidents.get_incident_context(client, "#999")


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

    result = incidents.find_similar_incidents(client, "6", now=NOW)

    params = history.calls.last.request.url.params
    assert params.get_list("service_ids[]") == ["PSVC001"]
    assert params["date_range"] == "all"
    assert result["frequency"]["category"] == "frequent"
    assert result["similar_by_pagerduty"][0] == {
        "id": "POLD1",
        "title": "Checkout is down",
        "created_at": "2025-12-01T00:00:00Z",
        "age": "31d 3h ago",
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
    assert result["note"] == "No similar or earlier incidents found for this service."
    assert "warnings" not in result
