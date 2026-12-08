"""Engineering report and executive overview, against a realistic incident:
a checkout service throwing NullPointerExceptions 12 minutes after a deploy."""

import json
from datetime import datetime, timezone

import pytest

from pagerduty_mcp import reports

from .conftest import incident, oncall, page, user

NOW = datetime(2026, 1, 1, 3, 15, tzinfo=timezone.utc)  # 3h15m after the incident started
INC = "PINC001"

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
    r = reports.get_engineering_report(client, INC, now=NOW)

    traces = r["failure"]["stack_traces"]
    # Python trace from the trigger, Java trace from inside a JSON log line; the
    # duplicate Java trace from the second pod is dropped.
    assert [t["text"] for t in traces] == ["Payments failing upstream\n" + PY_TRACE, JAVA_TRACE]
    assert traces[1]["from"] == "alert '500s on POST /checkout' → log.stack_trace"
    assert {"from": "alert '500s on POST /checkout' → log.error", "message": "NullPointerException: user is null"} in r["failure"]["errors"]
    assert r["failure"]["sources"] == ["checkout-7f9c", "CartService"]
    assert r["failure"]["key_details"]["region"] == "us-east-1"
    assert r["failure"]["service"]["name"] == "Checkout"


def test_engineering_report_flags_the_change_just_before_the_incident(api, client):
    changes_route = _mock(api)
    r = reports.get_engineering_report(client, INC, now=NOW)

    params = changes_route.calls.last.request.url.params
    assert params["since"] == "2025-12-31T00:00:00Z"  # 24h lookback
    assert params["until"] == "2026-01-01T00:00:00Z"
    before = r["changes"]["on_service_before_incident"]
    assert before[0] == {"at": "2025-12-31T23:48:00Z", "summary": "Deploy checkout v2.3.1", "source": "GitHub Actions", "before_incident": "12m"}
    assert 'Change "Deploy checkout v2.3.1" landed 12m before it started.' in r["headline"]


def test_engineering_report_old_changes_are_listed_but_not_flagged(api, client):
    _mock(api, service_changes=[{"timestamp": "2025-12-31T20:00:00Z", "summary": "Config: raise pool size"}])
    r = reports.get_engineering_report(client, INC, now=NOW)
    assert r["changes"]["on_service_before_incident"][0]["before_incident"] == "4h 0m"
    assert "landed" not in r["headline"]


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
    assert r["correlation"] == {"other_open_incidents": [{"number": 7, "title": "Search latency high", "service": {"id": "PSRCH", "name": "Search"}, "status": "triggered", "urgency": "high", "age": "3h 15m ago"}]}
    assert {"text": "Checkout NPE runbook", "href": "https://runbooks/checkout-npe"} in r["links"]
    assert r["escalate_to"][1]["users"][0]["first_name"] == "Bob"
    assert "warnings" not in r


def test_engineering_report_timeline_is_technical_only(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC, now=NOW)
    events = [e["event"] for e in r["investigation_so_far"]["timeline"]]
    assert events == ["trigger", "acknowledge", "annotate"]  # no notify/assign/status_update noise
    assert r["investigation_so_far"]["notes"][0]["at"] == "2026-01-01T00:20:00Z"


def test_engineering_report_headline_and_follow_ups(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC, now=NOW)
    assert r["headline"].startswith('#1 "Checkout is down" on Checkout: TRIGGERED, high urgency, opened 3h 15m ago. 2 stack traces found.')
    assert r["headline"].endswith("1 other incident is open right now.")
    # The executive overview is offered first, then similar incidents.
    assert r["follow_ups"][0] == reports.EXEC_OVERVIEW_FOLLOW_UP
    assert "Would you like an executive overview" in r["follow_ups"][0]
    assert r["follow_ups"][1] == reports.SIMILAR_INCIDENTS_FOLLOW_UP


def test_engineering_report_truncates_huge_traces_and_points_to_alert_details(api, client):
    huge = JAVA_TRACE + "\n" + "\n".join(f"\tat com.shop.Frame{i}.call(Frame.java:{i})" for i in range(400))
    _mock(api, alerts=[_alert("A1", "boom", {"stack_trace": huge})])
    r = reports.get_engineering_report(client, INC, now=NOW)
    trace = r["failure"]["stack_traces"][-1]["text"]
    assert trace.startswith("java.lang.NullPointerException")  # top frames kept
    assert "[truncated" in trace
    assert any("get_alert_details" in f for f in r["follow_ups"])


def test_engineering_report_without_alerts_points_to_trigger_details(api, client):
    inc = _incident(first_trigger_log_entry={"channel": {"type": "web_trigger", "details": "Something broke"}})
    _mock(api, inc=inc, alerts=[])
    r = reports.get_engineering_report(client, INC, now=NOW)
    assert "No alerts or stack traces attached; see failure.trigger_details." in r["headline"]
    assert r["failure"]["trigger_details"] == "Something broke"


# ------------------------------------------------------- executive overview


def test_exec_overview_open_and_unacknowledged(api, client):
    log = [e for e in LOG if e["type"] in ("notify_log_entry", "assign_log_entry", "trigger_log_entry")]
    _mock(api, log=log)
    o = reports.get_executive_overview(client, INC, now=NOW)

    assert o["headline"] == (
        '#1 "Checkout is down" (high urgency, P1) is OPEN and NOT acknowledged '
        "(open 3h 15m; 1 person paged). Impacts Online Store."
    )
    assert o["status"] == {"state": "open, not acknowledged", "opened_at": "2026-01-01T00:00:00Z", "open_for": "3h 15m"}
    assert o["impact"]["business_services_impacted"] == ["Online Store"]
    assert o["impact"]["customer_facing"] is True
    assert o["impact"]["priority_meaning"] == "Urgent"
    assert o["next_steps"] == [
        "Nobody has acknowledged it yet. Alice Smith was paged (3h 14m ago); confirm someone is responding.",
        # Level 1's 30 minutes ran out long ago, and the log shows no escalation.
        "Escalation to level 2 (Payments secondary (schedule)) was due 2h 45m ago but no escalation "
        "is recorded; escalate manually.",
        "No stakeholder status update has been posted yet; ask the owner for one.",
    ]


def test_exec_overview_has_no_technical_payloads(api, client):
    _mock(api)
    o = reports.get_executive_overview(client, INC, now=NOW)
    text = json.dumps(o)
    assert "NullPointerException" not in text
    assert "Traceback" not in text
    assert "CartService.java" not in text  # no stack frames
    assert "checkout-7f9c" not in text  # no hosts
    assert o["follow_ups"] == [reports.ENGINEERING_FOLLOW_UP]


def test_exec_overview_acknowledged_with_status_update(api, client):
    inc = _incident(
        status="acknowledged",
        acknowledgements=[{"at": "2026-01-01T00:04:00Z", "acknowledger": {"summary": "Alice Smith"}}],
        assignments=[{"assignee": {"summary": "Alice Smith"}}],
    )
    _mock(api, inc=inc)
    o = reports.get_executive_overview(client, INC, now=NOW)

    assert "is being worked on by Alice Smith (open 3h 15m)" in o["headline"]
    assert o["status"]["time_to_acknowledge"] == "4m"
    assert o["latest_update"] == {
        "at": "2026-01-01T00:30:00Z",
        "by": "Alice Smith",
        "message": "Checkout degraded; rollback in progress.",
        "kind": "status update",
    }
    assert o["next_steps"] == ["Being worked on by Alice Smith."]
    assert [e["event"] for e in o["key_events"]] == ["trigger", "acknowledge", "status_update"]


def test_exec_overview_resolved_uses_log_for_owners_and_asks_for_postmortem(api, client):
    resolved_log = [
        {"type": "resolve_log_entry", "created_at": "2026-01-01T01:30:00Z", "summary": "Resolved by Alice Smith.", "agent": {"summary": "Alice Smith"}},
        *LOG,
    ]
    # PagerDuty clears assignments and acknowledgements on resolve.
    inc = _incident(status="resolved", resolved_at="2026-01-01T01:30:00Z")
    _mock(api, inc=inc, log=resolved_log)
    o = reports.get_executive_overview(client, INC, now=NOW)

    assert "was RESOLVED after 1h 30m" in o["headline"]
    assert o["status"]["resolved_by"] == "Alice Smith"
    assert o["response"]["owners"] == ["Alice Smith"]
    assert o["response"]["acknowledged_by"] == ["Alice Smith"]
    assert o["next_steps"] == ["Resolved high-severity incident: schedule a postmortem."]


def test_exec_overview_nobody_on_call(api, client):
    log = [e for e in LOG if e["type"] == "trigger_log_entry"]
    _mock(api, log=log, oncall_levels=[])
    o = reports.get_executive_overview(client, INC, now=NOW)
    assert "No one is currently on call for this service; escalate manually." in o["next_steps"]
    assert o["next_steps"][0] == "Nobody has acknowledged it and no one has been paged; find an owner now."


@pytest.mark.parametrize("report", [reports.get_engineering_report, reports.get_executive_overview])
def test_reports_survive_a_failing_section(api, client, report):
    _mock(api)
    api.get(f"/incidents/{INC}/notes").respond(403, json={"error": {"message": "Forbidden"}})
    r = report(client, INC, now=NOW)
    assert r["headline"]
    assert any("Could not load notes" in w for w in r["warnings"])


# ------------------------------------------------------------ next steps


def test_engineering_next_steps_are_ordered_with_evidence(api, client):
    _mock(api)
    steps = reports.get_engineering_report(client, INC, now=NOW)["next_steps"]

    assert [s["action"] for s in steps] == [
        "Acknowledge the incident if you are taking it, so responders know it is being handled.",
        'Inspect change "Deploy checkout v2.3.1" and consider rolling it back.',
        "Follow the linked runbook or dashboard: Checkout NPE runbook.",
        "Start from the stack trace in trigger → details.",
        "Read the latest responder finding before starting.",
    ]
    ack, change, runbook, trace, note = steps
    assert ack["why"].startswith("Nobody has acknowledged it; it is assigned to Alice Smith.")
    assert "Escalation to level 2" in ack["why"]
    assert change["why"] == "It landed 12m before the incident started (from GitHub Actions)."
    assert runbook["link"] == "https://runbooks/checkout-npe"
    assert trace["why"] == (
        "TimeoutError: payment gateway did not respond in 2s "
        '(top frame: File "/app/payments/gateway.py", line 57, in charge)'
    )
    assert note["why"] == 'Alice Smith at 2026-01-01T00:20:00Z: "NPE started right after v2.3.1"'


def test_engineering_next_steps_flag_an_upstream_cascade(api, client):
    _mock(api)
    api.get("/incidents").respond(
        json=page("incidents", [incident("PDBINC", 9, "DB connections exhausted", service={"id": "PDB0001", "summary": "payments-db"})])
    )
    steps = reports.get_engineering_report(client, INC, now=NOW)["next_steps"]
    cascade = steps[1]
    assert cascade == {
        "action": "Check incident #9 on payments-db first.",
        "why": "payments-db is a dependency of Checkout and also has an open incident; this may be a cascade.",
    }


def test_engineering_next_steps_when_acknowledged(api, client):
    inc = _incident(status="acknowledged", acknowledgements=[{"at": "2026-01-01T00:04:00Z", "acknowledger": {"summary": "Alice Smith"}}])
    _mock(api, inc=inc)
    r = reports.get_engineering_report(client, INC, now=NOW)
    assert r["next_steps"][0] == {"action": "Coordinate with Alice Smith before changing anything.", "why": "Alice Smith acknowledged it and own the response."}
    assert r["escalation"]["summary"] == "Acknowledged: automatic escalation is paused until it is resolved or un-acknowledged."


def test_engineering_next_steps_without_machine_data_ask_the_reporter(api, client):
    inc = _incident(first_trigger_log_entry={"channel": {"type": "web_trigger", "details": "Site feels slow"}})
    _mock(api, inc=inc, alerts=[], service_changes=[])
    api.get(f"/incidents/{INC}/notes").respond(json={"notes": []})
    steps = reports.get_engineering_report(client, INC, now=NOW)["next_steps"]
    assert steps[1] == {
        "action": "Ask Datadog for details (symptoms, scope, when it started).",
        "why": "No alerts or machine data are attached; the only description is the text entered when it was "
        "created on the PagerDuty website.",
    }


def test_engineering_next_steps_flag_stale_incidents(api, client):
    _mock(api)
    later = datetime(2026, 1, 3, 0, 0, tzinfo=timezone.utc)
    steps = reports.get_engineering_report(client, INC, now=later)["next_steps"]
    assert steps[-1] == {"action": "Confirm the problem is still happening; if not, resolve the incident.", "why": "It has been open for 2d 0h."}


@pytest.mark.parametrize(
    "trace, expected",
    [
        (JAVA_TRACE, 'java.lang.NullPointerException: Cannot invoke "User.getCart()" because "user" is null '
                     "(top frame: at com.shop.checkout.CartService.total(CartService.java:42))"),
        (PY_TRACE, 'TimeoutError: payment gateway did not respond in 2s (top frame: File "/app/payments/gateway.py", line 57, in charge)'),
        ("panic: runtime error\ngoroutine 1 [running]:\nmain.main()", "panic: runtime error"),
    ],
)
def test_trace_headline(trace, expected):
    assert reports._trace_headline(trace) == expected


# ------------------------------------------------------------ escalation

ONE_LEVEL = {"name": "EP", "num_loops": 0, "escalation_rules": [{"escalation_delay_in_minutes": 30, "targets": [{"summary": "Kyle"}]}]}
TRIGGER = {"type": "trigger_log_entry", "created_at": "2026-01-01T00:00:00Z"}


def test_escalation_upcoming():
    now = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
    e = reports._escalation(TWO_LEVEL_POLICY, incident(), [TRIGGER], None, now)
    assert e["current_level"] == 1
    assert e["next_escalation"] == {"level": 2, "targets": ["Payments secondary (schedule)"], "at": "2026-01-01T00:30:00Z"}
    assert e["summary"] == "If nobody acknowledges, PagerDuty escalates to level 2 (Payments secondary (schedule)) in 20m."


def test_escalation_after_reaching_the_last_level():
    log = [{"type": "escalate_log_entry", "created_at": "2026-01-01T00:30:00Z"}, TRIGGER]
    e = reports._escalation(TWO_LEVEL_POLICY, incident(), log, None, NOW)
    assert e["current_level"] == 2
    assert e["next_escalation"] is None
    assert e["summary"] == "Level 2 is the last level and the policy does not repeat: PagerDuty will not page anyone else automatically."


def test_escalation_single_level_policy():
    e = reports._escalation(ONE_LEVEL, incident(), [TRIGGER], None, NOW)
    assert e["summary"].startswith("Level 1 is the last level and the policy does not repeat")


def test_escalation_repeating_policy_wraps_back_to_level_1():
    policy = {**TWO_LEVEL_POLICY, "num_loops": 1}
    log = [{"type": "escalate_log_entry", "created_at": "2026-01-01T00:30:00Z"}, TRIGGER]
    now = datetime(2026, 1, 1, 0, 45, tzinfo=timezone.utc)
    e = reports._escalation(policy, incident(), log, None, now)
    assert e["current_level"] == 2
    assert e["next_escalation"]["level"] == 1
    assert e["summary"] == "If nobody acknowledges, PagerDuty escalates to level 1 (Alice Smith) in 15m."


def test_escalation_paused_while_acknowledged_with_timeout():
    e = reports._escalation(TWO_LEVEL_POLICY, incident(status="acknowledged"), [TRIGGER], 1800, NOW)
    assert e["summary"] == "Acknowledged: escalation is paused, but the incident re-triggers after 30m without being resolved."
    assert "current_level" not in e


def test_escalation_counts_only_since_the_latest_trigger():
    log = [
        {"type": "trigger_log_entry", "created_at": "2026-01-01T02:00:00Z"},  # reopened later
        {"type": "escalate_log_entry", "created_at": "2026-01-01T00:30:00Z"},
        TRIGGER,
    ]
    now = datetime(2026, 1, 1, 2, 5, tzinfo=timezone.utc)
    e = reports._escalation(TWO_LEVEL_POLICY, incident(), log, None, now)
    assert e["current_level"] == 1


def test_join_and_plural():
    assert reports._join([]) == ""
    assert reports._join(["A"]) == "A"
    assert reports._join(["A", "B"]) == "A and B"
    assert reports._join(["A", "B", "A", "C"]) == "A, B and C"
    assert reports._plural(1, "person", "people") == "1 person"
    assert reports._plural(3, "stack trace") == "3 stack traces"
