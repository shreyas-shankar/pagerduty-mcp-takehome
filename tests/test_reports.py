"""Engineering report and executive overview, against a realistic incident:
a checkout service throwing NullPointerExceptions 12 minutes after a deploy.

The reports must return PagerDuty data only: nothing estimated, inferred or
recommended (see test_reports_contain_no_derived_fields)."""

import json
from datetime import datetime, timezone

import pytest

from pagerduty_mcp import reports

from .conftest import incident, oncall, page, user

INC = "PINC001"
NOW = datetime(2026, 1, 1, 3, 15, tzinfo=timezone.utc)  # "as_of" for exact elapsed seconds

JAVA_TRACE = (
    "java.lang.NullPointerException: Cannot invoke \"User.getCart()\" because \"user\" is null\n"
    "\tat com.shop.checkout.CartService.total(CartService.java:42)\n"
    "\tat com.shop.checkout.CheckoutController.submit(CheckoutController.java:88)\n"
    "\tat java.base/java.lang.Thread.run(Thread.java:833)"
)
PY_TRACE = (
    "Traceback (most recent call last):\n"
    '  File "/app/payments/gateway.py", line 57, in charge\n'
    "    resp = client.post(url, json=body, timeout=2)\n"
    "TimeoutError: payment gateway did not respond in 2s"
)


def _alert(id, summary, details, **cef):
    return {
        "id": id,
        "summary": summary,
        "status": "triggered",
        "severity": "critical",
        "created_at": "2026-01-01T00:00:05Z",
        "alert_key": f"checkout/{id}",
        "body": {
            "details": details,
            "cef_details": {"source_origin": "checkout-7f9c", "source_component": "CartService", **cef},
            "contexts": [{"type": "link", "href": "https://runbooks/checkout-npe", "text": "Checkout NPE runbook"}],
        },
    }


ALERTS = [
    _alert(
        "A1",
        "500s on POST /checkout",
        # A log shipper forwards the whole log line as a JSON string.
        {"log": json.dumps({"error": "NullPointerException: user is null", "stack_trace": JAVA_TRACE}), "region": "us-east-1", "error_rate": "34%"},
    ),
    # Same exception from a second pod: the trace must not be repeated.
    _alert("A2", "500s on POST /checkout (pod 2)", {"exception": {"stack": JAVA_TRACE}, "pod": "checkout-2"}),
]

LOG = [  # newest first, as the API returns it
    {"type": "status_update_log_entry", "created_at": "2026-01-01T00:30:00Z", "summary": "Status updated.", "message": "Checkout degraded; rollback in progress.", "agent": {"summary": "Alice Smith"}},
    {"type": "annotate_log_entry", "created_at": "2026-01-01T00:20:00Z", "summary": "Note added by Alice Smith.", "agent": {"summary": "Alice Smith"}},
    {"type": "acknowledge_log_entry", "created_at": "2026-01-01T00:04:00Z", "summary": "Acknowledged by Alice Smith.", "agent": {"summary": "Alice Smith"}},
    {"type": "notify_log_entry", "created_at": "2026-01-01T00:01:00Z", "summary": "Notified Alice Smith by phone.", "user": {"summary": "Alice Smith"}},
    {"type": "assign_log_entry", "created_at": "2026-01-01T00:00:00Z", "summary": "Assigned to Alice Smith.", "assignees": [{"summary": "Alice Smith"}]},
    {"type": "trigger_log_entry", "created_at": "2026-01-01T00:00:00Z", "summary": "Triggered through the API.", "agent": {"summary": "Datadog"}},
]


def _incident(**overrides):
    fields = dict(
        first_trigger_log_entry={
            "type": "trigger_log_entry",
            "channel": {"type": "api", "summary": "Checkout is down", "details": "Payments failing upstream\n" + PY_TRACE},
        },
        incident_type={"name": "incident_default"},
        priority={"summary": "P1", "description": "Urgent"},
        teams=[{"summary": "Payments"}],
    )
    fields.update(overrides)
    return incident(**fields)


TWO_LEVEL_POLICY = {
    "name": "Checkout EP",
    "num_loops": 0,
    "escalation_rules": [
        {"escalation_delay_in_minutes": 30, "targets": [{"type": "user_reference", "summary": "Alice Smith"}]},
        {"escalation_delay_in_minutes": 30, "targets": [{"type": "schedule_reference", "summary": "Payments secondary"}]},
    ],
}


def _mock(api, *, inc=None, log=None, oncall_levels=None, service_changes=None, alerts=None, policy=None):
    api.get(f"/incidents/{INC}").respond(json={"incident": inc or _incident()})
    api.get(f"/incidents/{INC}/alerts").respond(json=page("alerts", ALERTS if alerts is None else alerts))
    api.get(f"/incidents/{INC}/notes").respond(
        json={"notes": [{"created_at": "2025-12-31T16:20:00-08:00", "user": {"summary": "Alice Smith"}, "content": "NPE started right after v2.3.1"}]}
    )
    api.get(f"/incidents/{INC}/log_entries").respond(json=page("log_entries", LOG if log is None else log))
    api.get(f"/incidents/{INC}/related_change_events").respond(json={"change_events": []})
    api.get(f"/incidents/{INC}/related_incidents").respond(402, json={"error": {"message": "not entitled"}})
    api.get("/incidents").respond(
        json=page("incidents", [inc or _incident(), incident("POTHER", 7, "Search latency high", service={"id": "PSRCH", "summary": "Search"})])
    )
    levels = oncall_levels if oncall_levels is not None else [
        oncall(user("U1", "Alice Smith"), 1),
        oncall(user("U2", "Bob Jones"), 2),
    ]
    api.get("/oncalls").respond(json=page("oncalls", levels))
    api.get("/escalation_policies/PEP0001").respond(json={"escalation_policy": policy or TWO_LEVEL_POLICY})
    api.get("/services/PSVC001").respond(
        json={"service": {"id": "PSVC001", "name": "Checkout", "description": "Takes customer payments", "integrations": [{"summary": "Datadog"}]}}
    )
    api.get("/service_dependencies/technical_services/PSVC001").respond(
        json={
            "relationships": [
                {"supporting_service": {"id": "PDB0001", "type": "technical_service_reference"}, "dependent_service": {"id": "PSVC001", "type": "technical_service_reference"}},
                {"supporting_service": {"id": "PSVC001", "type": "technical_service_reference"}, "dependent_service": {"id": "PWEB001", "type": "technical_service_reference"}},
                {"supporting_service": {"id": "PSVC001", "type": "technical_service_reference"}, "dependent_service": {"id": "PBIZ001", "type": "business_service_reference"}},
            ]
        }
    )
    api.get("/services/PDB0001").respond(json={"service": {"name": "payments-db"}})
    api.get("/services/PWEB001").respond(json={"service": {"name": "web-frontend"}})
    api.get("/business_services/PBIZ001").respond(json={"business_service": {"name": "Online Store"}})
    changes = api.get("/services/PSVC001/change_events").respond(
        json={
            "change_events": service_changes
            if service_changes is not None
            else [
                {"timestamp": "2025-12-31T20:00:00Z", "summary": "Config: raise pool size"},
                {"timestamp": "2025-12-31T23:48:00Z", "summary": "Deploy checkout v2.3.1", "integration": {"summary": "GitHub Actions"}},
            ]
        }
    )
    return changes


# ------------------------------------------------------- engineering report


def test_engineering_report_extracts_stack_traces_and_errors(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC)

    traces = r["failure"]["stack_traces"]
    # Python trace from the trigger, Java trace from inside a JSON log line; the
    # duplicate Java trace from the second pod is dropped.
    assert [t["text"] for t in traces] == ["Payments failing upstream\n" + PY_TRACE, JAVA_TRACE]
    assert traces[1]["from"] == "alert '500s on POST /checkout' → log.stack_trace"
    assert {"from": "alert '500s on POST /checkout' → log.error", "message": "NullPointerException: user is null"} in r["failure"]["errors"]
    assert r["failure"]["sources"] == ["checkout-7f9c", "CartService"]
    assert r["failure"]["key_details"]["region"] == "us-east-1"
    assert r["failure"]["service"]["name"] == "Checkout"
    assert r["failure"]["trigger"]["source"] == "api"


def test_engineering_report_lists_changes_with_exact_offsets(api, client):
    changes_route = _mock(api)
    r = reports.get_engineering_report(client, INC, now=NOW)

    params = changes_route.calls.last.request.url.params
    assert params["since"] == "2025-12-31T00:00:00Z"  # 24h before the incident was created
    assert params["until"] == "2026-01-01T00:00:00Z"
    # Newest first, with exact seconds before the incident; no "suspect" flag.
    assert r["changes"]["on_service_in_24h_before_incident"] == [
        {"at": "2025-12-31T23:48:00Z", "summary": "Deploy checkout v2.3.1", "source": "GitHub Actions", "seconds_before_incident_created": 720},
        {"at": "2025-12-31T20:00:00Z", "summary": "Config: raise pool size", "seconds_before_incident_created": 14400},
    ]


def test_engineering_report_responders_and_escalation_policy_as_recorded(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC)

    assert r["responders"]["notified"] == [
        {"at": "2026-01-01T00:01:00Z", "who": "Alice Smith", "summary": "Notified Alice Smith by phone."}
    ]
    assert r["responders"]["assignment_events"] == [{"at": "2026-01-01T00:00:00Z", "assignees": ["Alice Smith"]}]
    assert r["responders"]["acknowledge_events"] == [{"at": "2026-01-01T00:04:00Z", "by": "Alice Smith"}]
    assert r["escalation_policy"] == {
        "name": "Checkout EP",
        "levels": [
            {"level": 1, "escalation_delay_in_minutes": 30, "targets": [{"name": "Alice Smith", "type": "user"}]},
            {"level": 2, "escalation_delay_in_minutes": 30, "targets": [{"name": "Payments secondary", "type": "schedule"}]},
        ],
        "num_loops": 0,
    }
    assert r["on_call_now"][1]["users"][0]["first_name"] == "Bob"


def test_engineering_report_dependencies_correlation_and_links(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC, now=NOW)

    assert r["dependencies"] == {
        "alert_sources": ["Datadog"],
        "depends_on": ["payments-db"],
        "depended_on_by": ["web-frontend"],
        "business_services_impacted": ["Online Store"],
    }
    # The incident itself is not listed as "another" open incident; AIOps 402 is silent.
    assert r["correlation"] == {
        "other_open_incidents": [
            {"number": 7, "title": "Search latency high", "service": {"id": "PSRCH", "name": "Search"}, "status": "triggered", "urgency": "high", "created_at": "2026-01-01T00:00:00Z", "seconds_since_created": 11700}
        ]
    }
    assert r["links"][0] == {"text": "PagerDuty incident", "href": "https://example.pagerduty.com/incidents/PINC001"}
    assert {"text": "Checkout NPE runbook", "href": "https://runbooks/checkout-npe"} in r["links"]
    assert "warnings" not in r


def test_engineering_report_investigation_so_far(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC)["investigation_so_far"]
    assert [e["event"] for e in r["timeline"]] == ["trigger", "acknowledge", "annotate"]  # no notify/assign/status_update
    assert r["notes"] == [{"at": "2026-01-01T00:20:00Z", "by": "Alice Smith", "content": "NPE started right after v2.3.1"}]
    assert r["status_updates"] == [{"at": "2026-01-01T00:30:00Z", "by": "Alice Smith", "message": "Checkout degraded; rollback in progress."}]


def test_engineering_report_follow_ups(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC)
    assert r["follow_ups"] == [reports.EXEC_OVERVIEW_FOLLOW_UP, reports.SIMILAR_INCIDENTS_FOLLOW_UP]
    assert "Would you like an executive overview" in r["follow_ups"][0]


def test_engineering_report_truncates_huge_traces_and_points_to_alert_details(api, client):
    huge = JAVA_TRACE + "\n" + "\n".join(f"\tat com.shop.Frame{i}.call(Frame.java:{i})" for i in range(400))
    _mock(api, alerts=[_alert("A1", "boom", {"stack_trace": huge})])
    r = reports.get_engineering_report(client, INC)
    trace = r["failure"]["stack_traces"][-1]["text"]
    assert trace.startswith("java.lang.NullPointerException")  # top frames kept
    assert "[truncated" in trace
    assert any("get_alert_details" in f for f in r["follow_ups"])


def test_engineering_report_without_alerts_still_has_the_trigger(api, client):
    inc = _incident(first_trigger_log_entry={"channel": {"type": "web_trigger", "details": "Something broke"}})
    _mock(api, inc=inc, alerts=[])
    r = reports.get_engineering_report(client, INC)
    assert r["failure"]["trigger"] == {"source": "web_trigger", "details": "Something broke"}
    assert "alerts" not in r


# ------------------------------------------------------- executive overview


def test_exec_overview_returns_status_impact_and_response(api, client):
    _mock(api)
    o = reports.get_executive_overview(client, INC, now=NOW)

    assert o["as_of"] == "2026-01-01T03:15:00Z"
    assert o["incident"] == {"id": INC, "number": 1, "title": "Checkout is down", "url": "https://example.pagerduty.com/incidents/PINC001"}
    assert o["status"] == {
        "status": "triggered",
        "created_at": "2026-01-01T00:00:00Z",
        "seconds_since_created": 11700,
        "seconds_to_first_acknowledge": 240,
        "escalation_count": 0,
    }
    assert o["impact"] == {
        "urgency": "high",
        "priority": "P1",
        "priority_description": "Urgent",
        "incident_type": "incident_default",
        "service": "Checkout",
        "service_description": "Takes customer payments",
        "business_services_impacted": ["Online Store"],
    }
    assert o["response"]["teams"] == ["Payments"]
    assert o["response"]["on_call_now"] == [{"level": 1, "people": ["Alice Smith"]}, {"level": 2, "people": ["Bob Jones"]}]
    assert o["response"]["escalation_policy"]["levels"][1]["targets"] == [{"name": "Payments secondary", "type": "schedule"}]
    assert o["status_updates"] == [{"at": "2026-01-01T00:30:00Z", "by": "Alice Smith", "message": "Checkout degraded; rollback in progress."}]
    assert [e["event"] for e in o["key_events"]] == ["trigger", "acknowledge"]
    assert o["follow_ups"] == [reports.ENGINEERING_FOLLOW_UP]


def test_exec_overview_has_no_technical_payloads(api, client):
    _mock(api)
    text = json.dumps(reports.get_executive_overview(client, INC))
    assert "NullPointerException" not in text
    assert "Traceback" not in text
    assert "CartService.java" not in text  # no stack frames
    assert "checkout-7f9c" not in text  # no hosts


def test_exec_overview_resolved_keeps_assignment_history_from_the_log(api, client):
    resolved_log = [
        {"type": "resolve_log_entry", "created_at": "2026-01-01T01:30:00Z", "summary": "Resolved by Alice Smith.", "agent": {"summary": "Alice Smith"}},
        *LOG,
    ]
    # PagerDuty clears assignments and acknowledgements on resolve.
    inc = _incident(status="resolved", resolved_at="2026-01-01T01:30:00Z", last_status_change_by={"summary": "Alice Smith"})
    _mock(api, inc=inc, log=resolved_log)
    o = reports.get_executive_overview(client, INC)

    assert o["status"]["resolved_at"] == "2026-01-01T01:30:00Z"
    assert o["status"]["last_status_change_by"] == "Alice Smith"
    assert "assigned_to" not in o["response"]
    assert o["response"]["assignment_events"] == [{"at": "2026-01-01T00:00:00Z", "assignees": ["Alice Smith"]}]
    assert o["response"]["acknowledge_events"] == [{"at": "2026-01-01T00:04:00Z", "by": "Alice Smith"}]
    assert o["key_events"][-1]["event"] == "resolve"


def test_exec_overview_nobody_on_call(api, client):
    _mock(api, oncall_levels=[])
    o = reports.get_executive_overview(client, INC)
    assert "on_call_now" not in o["response"]


# ------------------------------------------------------------ both reports


DERIVED_KEYS = {
    "headline", "next_steps", "age", "open_for", "duration", "time_to_acknowledge", "before_incident",
    "current_level", "next_escalation", "summary_of_escalation", "escalation_outlook", "customer_facing",
    "latest_update", "how", "why",
}


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _keys(v)


@pytest.mark.parametrize("report", [reports.get_engineering_report, reports.get_executive_overview])
def test_reports_contain_no_derived_fields(api, client, report):
    _mock(api)
    assert not DERIVED_KEYS & set(_keys(report(client, INC)))


@pytest.mark.parametrize("report", [reports.get_engineering_report, reports.get_executive_overview])
def test_reports_survive_a_failing_section(api, client, report):
    _mock(api)
    api.get(f"/incidents/{INC}/notes").respond(403, json={"error": {"message": "Forbidden"}})
    r = report(client, INC)
    assert r["incident"]["number"] == 1
    assert any("Could not load notes" in w for w in r["warnings"])


def test_engineering_report_exact_timings(api, client):
    resolved = _incident(status="resolved", resolved_at="2026-01-01T01:30:05Z")
    _mock(api, inc=resolved)
    i = reports.get_engineering_report(client, INC, now=NOW)["incident"]
    assert i["seconds_since_created"] == 11700
    assert i["seconds_to_resolve"] == 5405  # exact: 1h30m05s
    assert i["seconds_to_first_acknowledge"] == 240
    assert i["escalation_count"] == 0


@pytest.mark.parametrize("report", [reports.get_engineering_report, reports.get_executive_overview])
def test_log_based_timings_are_omitted_when_the_log_is_partial(api, client, report):
    # 100 entries fetched = PagerDuty may have more, so the first acknowledgement or an
    # escalation could be missing: don't report numbers that might be wrong.
    full_page = [{"type": "annotate_log_entry", "created_at": f"2026-01-01T01:{m:02d}:00Z"} for m in range(50)] * 2
    _mock(api, log=full_page)
    r = report(client, INC, now=NOW)
    block = r.get("incident", {}) | r.get("status", {})
    assert "seconds_to_first_acknowledge" not in block
    assert "escalation_count" not in block
    assert block["seconds_since_created"] == 11700  # doesn't depend on the log
    assert any("log-based timings are omitted" in f for f in r["follow_ups"])
