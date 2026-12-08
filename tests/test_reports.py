"""Engineering report, against a realistic incident:
a checkout service throwing NullPointerExceptions 12 minutes after a deploy.

The report must return PagerDuty data only: nothing estimated, inferred or
recommended (see test_report_contains_no_derived_fields). It must also keep
"empty", "unknown" and "cut short" apart: an empty list stays [], a value that
could not be loaded is {"unavailable": reason}, and a capped list says whether
it was truncated."""

import json
from datetime import datetime, timezone

import pytest

from pagerduty_mcp import reports
from pagerduty_mcp.incidents import MAX_LOG_ENTRIES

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
    failure = r["failure"]

    # Python trace from the trigger, Java trace from inside a JSON log line; the
    # duplicate Java trace from the second pod is dropped.
    assert [t["text"] for t in failure["stack_traces"]["items"]] == ["Payments failing upstream\n" + PY_TRACE, JAVA_TRACE]
    assert failure["stack_traces"]["truncated"] is False
    assert failure["stack_traces"]["items"][1]["from"] == "alert '500s on POST /checkout' → log.stack_trace"
    assert {"from": "alert '500s on POST /checkout' → log.error", "message": "NullPointerException: user is null"} in failure["errors"]["items"]
    assert failure["errors"]["truncated"] is False
    assert failure["sources"] == ["checkout-7f9c", "CartService"]
    assert failure["key_details"]["items"]["region"] == "us-east-1"
    assert failure["key_details"]["truncated"] is False
    assert failure["service"] == {"id": "PSVC001", "name": "Checkout", "description": "Takes customer payments"}
    assert failure["trigger"]["source"] == "api"
    assert failure["alerts_searched"] == 2


def test_engineering_report_lists_changes_with_exact_offsets(api, client):
    changes_route = _mock(api)
    r = reports.get_engineering_report(client, INC, now=NOW)

    params = changes_route.calls.last.request.url.params
    assert params["since"] == "2025-12-31T00:00:00Z"  # 24h before the incident was created
    assert params["until"] == "2026-01-01T00:00:00Z"
    # Newest first, with exact seconds before the incident; no "suspect" flag.
    assert r["changes"]["on_service_in_24h_before_incident"] == {
        "items": [
            {"at": "2025-12-31T23:48:00Z", "summary": "Deploy checkout v2.3.1", "source": "GitHub Actions", "seconds_before_incident_created": 720},
            {"at": "2025-12-31T20:00:00Z", "summary": "Config: raise pool size", "seconds_before_incident_created": 14400},
        ],
        "truncated": False,
    }
    assert r["changes"]["linked_to_incident"] == {"items": [], "truncated": False}


def test_engineering_report_responders_and_escalation_policy_as_recorded(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC)

    assert r["responders"]["notified"] == {
        "items": [{"at": "2026-01-01T00:01:00Z", "who": "Alice Smith", "summary": "Notified Alice Smith by phone."}],
        "truncated": False,
    }
    assert r["responders"]["assignment_events"]["items"] == [{"at": "2026-01-01T00:00:00Z", "assignees": ["Alice Smith"]}]
    assert r["responders"]["acknowledge_events"]["items"] == [{"at": "2026-01-01T00:04:00Z", "by": "Alice Smith"}]
    assert r["escalation_policy"] == {
        "name": "Checkout EP",
        "levels": [
            {"level": 1, "escalation_delay_in_minutes": 30, "targets": [{"name": "Alice Smith", "type": "user"}]},
            {"level": 2, "escalation_delay_in_minutes": 30, "targets": [{"name": "Payments secondary", "type": "schedule"}]},
        ],
        "num_loops": 0,
        "service_acknowledgement_timeout_seconds": None,  # PagerDuty: never re-triggers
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
        "truncated": False,
    }
    # The incident itself is not listed as "another" open incident.
    assert r["correlation"]["other_open_incidents"] == {
        "items": [
            {"number": 7, "title": "Search latency high", "service": {"id": "PSRCH", "name": "Search"}, "status": "triggered", "urgency": "high", "created_at": "2026-01-01T00:00:00Z", "seconds_since_created": 11700}
        ],
        "truncated": False,
    }
    assert r["links"][0] == {"text": "PagerDuty incident", "href": "https://example.pagerduty.com/incidents/PINC001"}
    assert {"text": "Checkout NPE runbook", "href": "https://runbooks/checkout-npe"} in r["links"]


def test_engineering_report_investigation_so_far(api, client):
    _mock(api)
    r = reports.get_engineering_report(client, INC)["investigation_so_far"]
    assert [e["event"] for e in r["timeline"]["items"]] == ["trigger", "acknowledge", "annotate"]  # no notify/assign/status_update
    assert r["notes"] == {
        "items": [{"at": "2026-01-01T00:20:00Z", "by": "Alice Smith", "content": "NPE started right after v2.3.1"}],
        "truncated": False,
        "total": 1,
    }
    assert r["status_updates"]["items"] == [{"at": "2026-01-01T00:30:00Z", "by": "Alice Smith", "message": "Checkout degraded; rollback in progress."}]


def test_engineering_report_has_no_follow_ups_when_nothing_was_cut(api, client):
    _mock(api)
    assert reports.get_engineering_report(client, INC)["follow_ups"] == []


def test_engineering_report_truncates_huge_traces_and_points_to_alert_details(api, client):
    huge = JAVA_TRACE + "\n" + "\n".join(f"\tat com.shop.Frame{i}.call(Frame.java:{i})" for i in range(400))
    _mock(api, alerts=[_alert("A1", "boom", {"stack_trace": huge})])
    r = reports.get_engineering_report(client, INC)
    trace = r["failure"]["stack_traces"]["items"][-1]["text"]
    assert trace.startswith("java.lang.NullPointerException")  # top frames kept
    assert "[truncated" in trace
    assert any("get_alert_details" in f for f in r["follow_ups"])


def test_engineering_report_without_alerts_still_has_the_trigger(api, client):
    inc = _incident(first_trigger_log_entry={"channel": {"type": "web_trigger", "details": "Something broke"}})
    _mock(api, inc=inc, alerts=[])
    r = reports.get_engineering_report(client, INC)
    assert r["failure"]["trigger"] == {"source": "web_trigger", "details": "Something broke"}
    assert r["failure"]["alerts_searched"] == 0
    assert r["alerts"] == {"items": [], "truncated": False}


def test_engineering_report_resolved_keeps_assignment_history_from_the_log(api, client):
    resolved_log = [
        {"type": "resolve_log_entry", "created_at": "2026-01-01T01:30:00Z", "summary": "Resolved by Alice Smith.", "agent": {"summary": "Alice Smith"}},
        *LOG,
    ]
    # PagerDuty clears assignments and acknowledgements on resolve.
    inc = _incident(status="resolved", resolved_at="2026-01-01T01:30:00Z")
    _mock(api, inc=inc, log=resolved_log)
    r = reports.get_engineering_report(client, INC)

    assert r["incident"]["resolved_at"] == "2026-01-01T01:30:00Z"
    assert r["responders"]["assigned_to"] == []
    assert r["responders"]["assignment_events"]["items"] == [{"at": "2026-01-01T00:00:00Z", "assignees": ["Alice Smith"]}]
    assert r["responders"]["acknowledge_events"]["items"] == [{"at": "2026-01-01T00:04:00Z", "by": "Alice Smith"}]
    assert r["investigation_so_far"]["timeline"]["items"][-1]["event"] == "resolve"


# ------------------------------------------------- empty is not the same as unknown


def test_empty_answers_stay_empty(api, client):
    # Nobody has acknowledged, nobody is on call, nobody was notified, no alerts:
    # each must be an explicit empty list, not a missing key.
    _mock(api, log=[], oncall_levels=[], alerts=[])
    r = reports.get_engineering_report(client, INC)

    assert r["responders"]["acknowledged_by"] == []
    assert r["responders"]["assigned_to"] == []
    assert r["responders"]["notified"] == {"items": [], "truncated": False}
    assert r["on_call_now"] == []
    assert r["alerts"] == {"items": [], "truncated": False}
    assert r["incident"]["seconds_to_first_acknowledge"] is None  # full log read: never acknowledged
    assert r["incident"]["escalation_count"] == 0
    assert r["incident"]["resolved_at"] is None


# Each section, the request that loads it, and fields that must say "unavailable" when it fails.
FAILED_SECTIONS = [
    ("alerts", f"/incidents/{INC}/alerts", [("alerts",), ("failure", "alerts_searched")]),
    ("notes", f"/incidents/{INC}/notes", [("investigation_so_far", "notes")]),
    (
        "log",
        f"/incidents/{INC}/log_entries",
        [
            ("responders", "notified"),
            ("responders", "acknowledge_events"),
            ("incident", "seconds_to_first_acknowledge"),
            ("incident", "escalation_count"),
            ("investigation_so_far", "timeline"),
            ("investigation_so_far", "status_updates"),
        ],
    ),
    ("oncall", "/oncalls", [("on_call_now",)]),
    ("policy", "/escalation_policies/PEP0001", [("escalation_policy",)]),
    (
        "service",
        "/services/PSVC001",
        [("dependencies",), ("failure", "service", "description"), ("escalation_policy", "service_acknowledgement_timeout_seconds")],
    ),
    ("related_changes", f"/incidents/{INC}/related_change_events", [("changes", "linked_to_incident")]),
    ("service_changes", "/services/PSVC001/change_events", [("changes", "on_service_in_24h_before_incident")]),
    ("related_incidents", f"/incidents/{INC}/related_incidents", [("correlation", "related_by_pagerduty")]),
    ("open_incidents", "/incidents", [("correlation", "other_open_incidents")]),
]


def _at(report, path):
    for key in path:
        report = report[key]
    return report


@pytest.mark.parametrize("section, path, fields", FAILED_SECTIONS, ids=[s[0] for s in FAILED_SECTIONS])
def test_a_failed_section_is_marked_unavailable(api, client, section, path, fields):
    _mock(api)
    api.get(path).respond(403, json={"error": {"message": "Forbidden"}})
    r = reports.get_engineering_report(client, INC)

    assert r["incident"]["number"] == 1  # the rest of the report still loads
    assert r["unavailable"][section].startswith(f"Could not load {section}:")
    for field in fields:
        assert _at(r, field) == {"unavailable": r["unavailable"][section]}, field


def test_add_ons_missing_from_the_account_are_unavailable_not_empty(api, client):
    _mock(api)  # related_incidents answers 402 in _mock
    api.get(f"/incidents/{INC}/related_change_events").respond(402, json={"error": {"message": "not entitled"}})
    api.get("/service_dependencies/technical_services/PSVC001").respond(404, json={"error": {"message": "Not Found"}})
    r = reports.get_engineering_report(client, INC)

    assert r["correlation"]["related_by_pagerduty"] == {"unavailable": "related_incidents is not available on this PagerDuty account (402)."}
    assert r["changes"]["linked_to_incident"] == {"unavailable": "related_changes is not available on this PagerDuty account (402)."}
    deps = {"unavailable": "service dependencies is not available on this PagerDuty account (404)."}
    assert r["dependencies"]["depends_on"] == deps
    assert r["dependencies"]["business_services_impacted"] == deps
    assert r["dependencies"]["alert_sources"] == ["Datadog"]  # the service itself loaded


def test_the_healthy_report_lists_only_the_missing_add_on(api, client):
    _mock(api)
    assert reports.get_engineering_report(client, INC)["unavailable"] == {
        "related_incidents": "related_incidents is not available on this PagerDuty account (402)."
    }


# ------------------------------------------------------------- cut short is flagged


def test_more_alerts_than_the_cap_are_flagged(api, client):
    many = [_alert(f"A{i}", f"alert {i}", {"pod": f"p{i}"}) for i in range(reports.MAX_ALERTS + 1)]
    _mock(api, inc=_incident(alert_counts={"all": 37, "triggered": 37, "resolved": 0}), alerts=many)
    r = reports.get_engineering_report(client, INC)

    assert len(r["alerts"]["items"]) == reports.MAX_ALERTS
    assert r["alerts"]["truncated"] is True
    assert r["alerts"]["total"] == 37
    assert r["failure"]["alerts_searched"] == reports.MAX_ALERTS
    assert any("get_alert_details" in f and "searched" in f for f in r["follow_ups"])


@pytest.mark.parametrize("others, truncated", [(reports.MAX_OTHER_OPEN, False), (reports.MAX_OTHER_OPEN + 1, True)])
def test_other_open_incidents_are_flagged_when_cut(api, client, others, truncated):
    _mock(api)
    listed = [_incident()] + [incident(f"PO{i:05d}", 100 + i, f"other {i}") for i in range(others)]
    api.get("/incidents").respond(json=page("incidents", listed))
    r = reports.get_engineering_report(client, INC)["correlation"]["other_open_incidents"]
    assert len(r["items"]) == reports.MAX_OTHER_OPEN
    assert r["truncated"] is truncated


def test_more_dependencies_than_the_cap_are_flagged(api, client):
    _mock(api)
    rels = [
        {"supporting_service": {"id": f"PDEP{i:03d}", "type": "technical_service_reference"}, "dependent_service": {"id": "PSVC001", "type": "technical_service_reference"}}
        for i in range(reports.MAX_DEPENDENCIES + 1)
    ]
    api.get("/service_dependencies/technical_services/PSVC001").respond(json={"relationships": rels})
    api.get(path__regex=r"^/services/PDEP\d+$").respond(json={"service": {"name": "dep"}})
    deps = reports.get_engineering_report(client, INC)["dependencies"]
    assert len(deps["depends_on"]) == reports.MAX_DEPENDENCIES
    assert deps["truncated"] is True


def test_change_event_lists_are_flagged_when_cut(api, client):
    many = [{"timestamp": f"2025-12-31T{h:02d}:{m:02d}:00Z", "summary": f"c{h}{m}"} for h in range(2) for m in range(reports.MAX_CHANGES)]
    _mock(api, service_changes=many)
    api.get(f"/incidents/{INC}/related_change_events").respond(json={"change_events": [], "more": True})
    changes = reports.get_engineering_report(client, INC)["changes"]
    assert len(changes["on_service_in_24h_before_incident"]["items"]) == reports.MAX_CHANGES
    assert changes["on_service_in_24h_before_incident"]["truncated"] is True
    assert changes["linked_to_incident"]["truncated"] is True


def test_errors_and_key_details_are_flagged_when_cut(api, client):
    details = {f"error_{i}": f"failure number {i}" for i in range(reports.MAX_ERRORS + 1)}
    details |= {f"field_{i}": str(i) for i in range(reports.MAX_KEY_DETAILS + 1)}
    _mock(api, alerts=[_alert("A1", "noisy", details)])
    failure = reports.get_engineering_report(client, INC)["failure"]
    assert len(failure["errors"]["items"]) == reports.MAX_ERRORS
    assert failure["errors"]["truncated"] is True
    assert len(failure["key_details"]["items"]) == reports.MAX_KEY_DETAILS
    assert failure["key_details"]["truncated"] is True


# ------------------------------------------------------------------- incident log

FILLER = {"type": "annotate_log_entry", "created_at": "2026-01-01T02:00:00Z", "summary": "Note added."}


def test_a_log_of_exactly_the_cap_is_complete(api, client):
    log = [FILLER] * (MAX_LOG_ENTRIES - len(LOG)) + LOG
    assert len(log) == MAX_LOG_ENTRIES
    _mock(api, log=log)
    r = reports.get_engineering_report(client, INC, now=NOW)

    assert r["incident"]["seconds_to_first_acknowledge"] == 240
    assert r["incident"]["escalation_count"] == 0
    assert r["investigation_so_far"]["timeline"]["truncated"] is False
    assert r["follow_ups"] == []


def test_a_log_longer_than_the_cap_marks_log_based_values(api, client):
    # One entry past the cap: PagerDuty has more than was fetched, so the first
    # acknowledgement or an escalation could be missing: no numbers that might be wrong.
    log = [FILLER] * (MAX_LOG_ENTRIES + 1 - len(LOG)) + LOG
    _mock(api, log=log)
    r = reports.get_engineering_report(client, INC, now=NOW)

    assert r["incident"]["seconds_to_first_acknowledge"] == {"unavailable": reports.PARTIAL_LOG}
    assert r["incident"]["escalation_count"] == {"unavailable": reports.PARTIAL_LOG}
    assert r["incident"]["seconds_since_created"] == 11700  # doesn't depend on the log
    assert r["investigation_so_far"]["timeline"]["truncated"] is True
    assert r["responders"]["notified"]["truncated"] is True
    assert reports.PARTIAL_LOG in r["follow_ups"]


def test_the_log_is_fetched_one_past_the_cap(api, client):
    # A full first page with `more`: the report asks for exactly one more entry,
    # which is how it tells "exactly 100" from "more than 100".
    _mock(api)
    api.get(f"/incidents/{INC}/log_entries").respond(json=page("log_entries", [FILLER] * MAX_LOG_ENTRIES, more=True))
    reports.get_engineering_report(client, INC)
    params = [c.request.url.params for c in api.calls if c.request.url.path.endswith("/log_entries")]
    assert [(p["offset"], p["limit"]) for p in params] == [("0", str(MAX_LOG_ENTRIES)), (str(MAX_LOG_ENTRIES), "1")]


def test_engineering_report_exact_timings(api, client):
    resolved = _incident(status="resolved", resolved_at="2026-01-01T01:30:05Z")
    _mock(api, inc=resolved)
    i = reports.get_engineering_report(client, INC, now=NOW)["incident"]
    assert i["seconds_since_created"] == 11700
    assert i["seconds_to_resolve"] == 5405  # exact: 1h30m05s
    assert i["seconds_to_first_acknowledge"] == 240
    assert i["escalation_count"] == 0


# ------------------------------------------------------- data-only guarantees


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


def test_report_contains_no_derived_fields(api, client):
    _mock(api)
    assert not DERIVED_KEYS & set(_keys(reports.get_engineering_report(client, INC)))


# ---------------------------------------------------------------- robustness


def test_report_size_is_bounded_by_long_notes(api, client):
    # 200 notes of 2 KB each used to make a ~400 KB report.
    notes = [{"created_at": f"2026-01-01T01:{i // 60:02d}:{i % 60:02d}Z", "user": {"summary": "Alice Smith"}, "content": f"note {i} " + "x" * 2000} for i in range(200)]
    _mock(api)
    api.get(f"/incidents/{INC}/notes").respond(json={"notes": notes})
    r = reports.get_engineering_report(client, INC)

    kept = r["investigation_so_far"]["notes"]
    assert kept["truncated"] is True
    assert kept["total"] == 200
    assert len(kept["items"]) == reports.MAX_NOTES
    assert kept["items"][-1]["content"].startswith("note 199 ")  # newest kept
    assert kept["items"][-1]["content"].endswith("[truncated, 2009 chars total]")
    assert len(json.dumps(r)) < 50_000


def test_status_updates_and_notifications_keep_the_newest(api, client):
    log = [
        {"type": "status_update_log_entry", "created_at": f"2026-01-01T01:{i:02d}:00Z", "message": f"update {i}", "agent": {"summary": "Alice Smith"}}
        for i in range(reports.MAX_STATUS_UPDATES + 5)
    ] + [
        {"type": "notify_log_entry", "created_at": f"2026-01-01T00:{i:02d}:00Z", "summary": f"Notified {i}", "user": {"summary": "Alice Smith"}}
        for i in range(reports.MAX_NOTIFIED + 5)
    ]
    _mock(api, log=log)
    r = reports.get_engineering_report(client, INC)

    updates = r["investigation_so_far"]["status_updates"]
    assert updates["truncated"] is True
    assert [u["message"] for u in updates["items"]][-1] == f"update {reports.MAX_STATUS_UPDATES + 4}"
    assert len(updates["items"]) == reports.MAX_STATUS_UPDATES
    notified = r["responders"]["notified"]
    assert notified["truncated"] is True
    assert len(notified["items"]) == reports.MAX_NOTIFIED


def test_a_malformed_section_response_is_marked_unavailable(api, client):
    _mock(api)
    api.get("/escalation_policies/PEP0001").respond(json={"not_a_policy": {}})
    r = reports.get_engineering_report(client, INC)
    assert "has no 'escalation_policy'" in r["unavailable"]["policy"]
    assert r["escalation_policy"] == {"unavailable": r["unavailable"]["policy"]}
    assert r["incident"]["number"] == 1


def test_a_section_that_would_outlast_the_deadline_is_unavailable(api, client, sleeps):
    # On-call is rate limited with a reset longer than the time left: the report
    # returns without waiting, and only that section is missing.
    _mock(api)
    api.get("/oncalls").respond(429, headers={"ratelimit-reset": "60"}, json={"error": {"message": "Rate Limit Exceeded"}})
    r = reports.get_engineering_report(client.with_deadline(25), INC)

    assert sleeps == []
    assert "rate limit" in r["unavailable"]["oncall"]
    assert r["on_call_now"] == {"unavailable": r["unavailable"]["oncall"]}
    assert r["escalation_policy"]["name"] == "Checkout EP"
