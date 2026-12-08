"""Engineering report, against a realistic incident:
a checkout service throwing NullPointerExceptions 12 minutes after a deploy.

The report must keep "empty", "unknown" and "cut short" apart: an empty list
stays [], a value that could not be loaded is {"unavailable": reason}, and a
capped list says whether it was truncated."""

import json
from datetime import datetime, timezone

import pytest
import respx

from pagerduty_mcp import reports
from pagerduty_mcp.client import PagerDutyClient
from pagerduty_mcp.incidents import MAX_LOG_ENTRIES

from .conftest import BASE, incident, oncall, page, user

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


def _at(report, path):
    for key in path:
        report = report[key]
    return report


# ------------------------------------------------------- the healthy report


@pytest.fixture(scope="module")
def healthy():
    """The report for the realistic incident, built once, and the change-events request it made."""
    with respx.mock(base_url=BASE, assert_all_called=False) as api:
        changes = _mock(api)
        client = PagerDutyClient("test-token", sleep=lambda _: None)
        try:
            report = reports.get_engineering_report(client, INC, now=NOW)
        finally:
            client.close()
        return report, changes.calls.last.request.url.params


# One row per part of the report: {path in the report: expected value}.
HEALTHY = {
    "failure": {
        ("failure", "sources"): ["checkout-7f9c", "CartService"],
        ("failure", "service"): {"id": "PSVC001", "name": "Checkout", "description": "Takes customer payments"},
        ("failure", "trigger", "source"): "api",
        ("failure", "alerts_searched"): 2,
        ("failure", "stack_traces", "truncated"): False,
        ("failure", "errors", "truncated"): False,
        ("failure", "key_details", "items", "region"): "us-east-1",
        ("failure", "key_details", "truncated"): False,
    },
    "changes": {
        # newest first, with exact seconds before the incident; no "suspect" flag
        ("changes", "on_service_in_24h_before_incident"): {
            "items": [
                {"at": "2025-12-31T23:48:00Z", "summary": "Deploy checkout v2.3.1", "source": "GitHub Actions", "seconds_before_incident_created": 720},
                {"at": "2025-12-31T20:00:00Z", "summary": "Config: raise pool size", "seconds_before_incident_created": 14400},
            ],
            "truncated": False,
        },
        ("changes", "linked_to_incident"): {"items": [], "truncated": False},
    },
    "responders": {
        ("responders", "notified"): {"items": [{"at": "2026-01-01T00:01:00Z", "who": "Alice Smith", "summary": "Notified Alice Smith by phone."}], "truncated": False},
        ("responders", "assignment_events", "items"): [{"at": "2026-01-01T00:00:00Z", "assignees": ["Alice Smith"]}],
        ("responders", "acknowledge_events", "items"): [{"at": "2026-01-01T00:04:00Z", "by": "Alice Smith"}],
    },
    "escalation": {
        ("escalation_policy",): {
            "name": "Checkout EP",
            "levels": [
                {"level": 1, "escalation_delay_in_minutes": 30, "targets": [{"name": "Alice Smith", "type": "user"}]},
                {"level": 2, "escalation_delay_in_minutes": 30, "targets": [{"name": "Payments secondary", "type": "schedule"}]},
            ],
            "num_loops": 0,
            "service_acknowledgement_timeout_seconds": None,  # PagerDuty: never re-triggers
        },
        ("on_call_now", 1, "users", 0, "first_name"): "Bob",
    },
    "timings": {
        ("incident", "seconds_since_created"): 11700,
        ("incident", "seconds_to_first_acknowledge"): 240,
        ("incident", "escalation_count"): 0,
    },
    "dependencies and correlation": {
        ("dependencies",): {
            "alert_sources": ["Datadog"],
            "depends_on": ["payments-db"],
            "depended_on_by": ["web-frontend"],
            "business_services_impacted": ["Online Store"],
            "truncated": False,
        },
        # the incident itself is not listed as another open incident
        ("correlation", "other_open_incidents"): {
            "items": [
                {"number": 7, "title": "Search latency high", "service": {"id": "PSRCH", "name": "Search"}, "status": "triggered", "urgency": "high", "created_at": "2026-01-01T00:00:00Z", "seconds_since_created": 11700}
            ],
            "truncated": False,
        },
    },
    "links": {
        ("links", 0): {"text": "PagerDuty incident", "href": "https://example.pagerduty.com/incidents/PINC001"},
        ("links", 1): {"text": "Checkout NPE runbook", "href": "https://runbooks/checkout-npe"},
    },
    "investigation so far": {
        # the timeline leaves out notify, assign and status_update entries
        ("investigation_so_far", "timeline", "items"): [
            {"at": "2026-01-01T00:00:00Z", "event": "trigger", "summary": "Triggered through the API.", "by": "Datadog"},
            {"at": "2026-01-01T00:04:00Z", "event": "acknowledge", "summary": "Acknowledged by Alice Smith.", "by": "Alice Smith"},
            {"at": "2026-01-01T00:20:00Z", "event": "annotate", "summary": "Note added by Alice Smith.", "by": "Alice Smith"},
        ],
        ("investigation_so_far", "notes"): {"items": [{"at": "2026-01-01T00:20:00Z", "by": "Alice Smith", "content": "NPE started right after v2.3.1"}], "truncated": False, "total": 1},
        ("investigation_so_far", "status_updates", "items"): [{"at": "2026-01-01T00:30:00Z", "by": "Alice Smith", "message": "Checkout degraded; rollback in progress."}],
    },
    "nothing cut or missing": {
        ("follow_ups",): [],
        ("unavailable",): {"related_incidents": "related_incidents is not available on this PagerDuty account (402)."},
    },
}


@pytest.mark.parametrize("checks", HEALTHY.values(), ids=HEALTHY.keys())
def test_healthy_report(healthy, checks):
    for path, expected in checks.items():
        assert _at(healthy[0], path) == expected, path


def test_stack_traces_are_found_in_payloads_and_deduplicated(healthy):
    failure = healthy[0]["failure"]
    # Python trace from the trigger, Java trace from inside a JSON log line; the
    # duplicate Java trace from the second pod is dropped.
    assert [t["text"] for t in failure["stack_traces"]["items"]] == ["Payments failing upstream\n" + PY_TRACE, JAVA_TRACE]
    assert failure["stack_traces"]["items"][1]["from"] == "alert '500s on POST /checkout' → log.stack_trace"
    assert {"from": "alert '500s on POST /checkout' → log.error", "message": "NullPointerException: user is null"} in failure["errors"]["items"]


def test_service_changes_are_read_from_the_24h_before_the_incident(healthy):
    params = healthy[1]
    assert params["since"] == "2025-12-31T00:00:00Z"
    assert params["until"] == "2026-01-01T00:00:00Z"


# ------------------------------------------------------- other scenarios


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
    assert r["incident"]["seconds_to_resolve"] == 5400  # exact: 1h30m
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


FORBIDDEN = dict(status_code=403, json={"error": {"message": "Forbidden"}})
# The client turns any bad response into the same PagerDutyError, so one section is
# enough to show a malformed body is handled like a refused request.
MALFORMED = dict(status_code=200, text="<html>maintenance</html>")
FAILURE_CASES = [pytest.param(*row, FORBIDDEN, id=row[0]) for row in FAILED_SECTIONS] + [
    pytest.param(*next(row for row in FAILED_SECTIONS if row[0] == "policy"), MALFORMED, id="policy, malformed body"),
]


@pytest.mark.parametrize("section, path, fields, response", FAILURE_CASES)
def test_a_failed_section_is_marked_unavailable(api, client, section, path, fields, response):
    _mock(api)
    api.get(path).respond(**response)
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


# ------------------------------------------------------------- cut short is flagged

FILLER = {"type": "annotate_log_entry", "created_at": "2026-01-01T02:00:00Z", "summary": "Note added."}


def _open_incidents(others):
    def setup(api):
        _mock(api)
        listed = [_incident()] + [incident(f"PO{i:05d}", 100 + i, f"other {i}") for i in range(others)]
        api.get("/incidents").respond(json=page("incidents", listed))
    return setup


def _dependencies(api):
    _mock(api)
    rels = [
        {"supporting_service": {"id": f"PDEP{i:03d}", "type": "technical_service_reference"}, "dependent_service": {"id": "PSVC001", "type": "technical_service_reference"}}
        for i in range(reports.MAX_DEPENDENCIES + 1)
    ]
    api.get("/service_dependencies/technical_services/PSVC001").respond(json={"relationships": rels})
    api.get(path__regex=r"^/services/PDEP\d+$").respond(json={"service": {"name": "dep"}})


def _linked_changes(api):
    # Unpaginated endpoint: PagerDuty's own `more` flag says there are more.
    _mock(api)
    events = [{"timestamp": "2025-12-31T23:00:00Z", "summary": f"c{i}"} for i in range(3)]
    api.get(f"/incidents/{INC}/related_change_events").respond(json={"change_events": events, "more": True})


def _notes(n):
    def setup(api):
        _mock(api)
        notes = [{"created_at": f"2026-01-01T01:{i:02d}:00Z", "user": {"summary": "Alice Smith"}, "content": f"note {i}"} for i in range(n)]
        api.get(f"/incidents/{INC}/notes").respond(json={"notes": notes})
    return setup


def _log(entries):
    return lambda api: _mock(api, log=entries)


def _alert_details(details):
    return lambda api: _mock(api, alerts=[_alert("A1", "noisy", details)])


# Each row: how to overfill the list, where its items are, where its `truncated` flag is,
# how many items it keeps, and whether it says it was cut.
CUT_SHORT = [
    pytest.param(
        lambda api: _mock(api, alerts=[_alert(f"A{i}", f"alert {i}", {"pod": f"p{i}"}) for i in range(reports.MAX_ALERTS + 1)]),
        ("alerts", "items"), ("alerts", "truncated"), reports.MAX_ALERTS, True, id="alerts",
    ),
    pytest.param(
        _open_incidents(reports.MAX_OTHER_OPEN),
        ("correlation", "other_open_incidents", "items"), ("correlation", "other_open_incidents", "truncated"), reports.MAX_OTHER_OPEN, False,
        id="other open incidents at the limit",
    ),
    pytest.param(
        _open_incidents(reports.MAX_OTHER_OPEN + 1),
        ("correlation", "other_open_incidents", "items"), ("correlation", "other_open_incidents", "truncated"), reports.MAX_OTHER_OPEN, True,
        id="other open incidents over the limit",
    ),
    pytest.param(_dependencies, ("dependencies", "depends_on"), ("dependencies", "truncated"), reports.MAX_DEPENDENCIES, True, id="dependencies"),
    pytest.param(
        lambda api: _mock(api, service_changes=[{"timestamp": f"2025-12-31T23:{i:02d}:00Z", "summary": f"c{i}"} for i in range(reports.MAX_CHANGES + 1)]),
        ("changes", "on_service_in_24h_before_incident", "items"), ("changes", "on_service_in_24h_before_incident", "truncated"), reports.MAX_CHANGES, True,
        id="changes on the service",
    ),
    pytest.param(_linked_changes, ("changes", "linked_to_incident", "items"), ("changes", "linked_to_incident", "truncated"), 3, True, id="changes linked to the incident"),
    pytest.param(
        _alert_details({f"error_{i}": f"failure number {i}" for i in range(reports.MAX_ERRORS + 1)}),
        ("failure", "errors", "items"), ("failure", "errors", "truncated"), reports.MAX_ERRORS, True, id="errors",
    ),
    pytest.param(
        _alert_details({f"field_{i}": str(i) for i in range(reports.MAX_KEY_DETAILS + 1)}),
        ("failure", "key_details", "items"), ("failure", "key_details", "truncated"), reports.MAX_KEY_DETAILS, True, id="key details",
    ),
    pytest.param(_notes(reports.MAX_NOTES + 1), ("investigation_so_far", "notes", "items"), ("investigation_so_far", "notes", "truncated"), reports.MAX_NOTES, True, id="notes"),
    pytest.param(
        _log([{"type": "status_update_log_entry", "created_at": f"2026-01-01T01:{i:02d}:00Z", "message": f"update {i}"} for i in range(reports.MAX_STATUS_UPDATES + 1)]),
        ("investigation_so_far", "status_updates", "items"), ("investigation_so_far", "status_updates", "truncated"), reports.MAX_STATUS_UPDATES, True,
        id="status updates",
    ),
    pytest.param(
        _log([{"type": "notify_log_entry", "created_at": f"2026-01-01T00:{i:02d}:00Z", "summary": f"Notified {i}", "user": {"summary": "Alice Smith"}} for i in range(reports.MAX_NOTIFIED + 1)]),
        ("responders", "notified", "items"), ("responders", "notified", "truncated"), reports.MAX_NOTIFIED, True, id="notifications",
    ),
    pytest.param(
        _log([FILLER] * (MAX_LOG_ENTRIES + 1)),
        ("investigation_so_far", "timeline", "items"), ("investigation_so_far", "timeline", "truncated"), MAX_LOG_ENTRIES, True, id="timeline",
    ),
]


@pytest.mark.parametrize("setup, items, flag, kept, truncated", CUT_SHORT)
def test_lists_cut_short_are_flagged(api, client, setup, items, flag, kept, truncated):
    setup(api)
    r = reports.get_engineering_report(client, INC)
    assert len(_at(r, items)) == kept
    assert _at(r, flag) is truncated


def test_cut_alerts_keep_the_total_and_say_how_many_were_searched(api, client):
    many = [_alert(f"A{i}", f"alert {i}", {"pod": f"p{i}"}) for i in range(reports.MAX_ALERTS + 1)]
    _mock(api, inc=_incident(alert_counts={"all": 37, "triggered": 37, "resolved": 0}), alerts=many)
    r = reports.get_engineering_report(client, INC)

    assert r["alerts"]["total"] == 37
    assert r["failure"]["alerts_searched"] == reports.MAX_ALERTS
    assert any("get_alert_details" in f and "searched" in f for f in r["follow_ups"])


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


# ------------------------------------------------------------------- incident log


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


# ---------------------------------------------------------------- time limit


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


# ------------------------------------------------------------ unexpected errors


def test_an_unexpected_error_in_one_section_costs_only_that_section(api, client, monkeypatch, caplog):
    # A bug or an unforeseen response shape in one section must not lose the whole report.
    _mock(api)

    def broken(client, policy_id):
        raise KeyError("escalation_level")

    monkeypatch.setattr(reports, "_oncall_for_policy", broken)
    r = reports.get_engineering_report(client, INC)

    assert r["unavailable"]["oncall"] == "Could not load oncall: unexpected KeyError ('escalation_level')."
    assert r["on_call_now"] == {"unavailable": r["unavailable"]["oncall"]}
    assert r["escalation_policy"]["name"] == "Checkout EP"  # the rest still loads
    assert "Unexpected error loading the oncall section" in caplog.text  # the bug is still visible
