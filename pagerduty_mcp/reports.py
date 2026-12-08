"""Audience-specific incident reports.

Both reports return PagerDuty data only: fields from the API, selected,
trimmed, renamed and with timestamps in UTC. They do not estimate, infer or
recommend anything (no "likely cause", no predicted escalation, no next
steps). The model reasons over the data.

The only calculations are exact subtractions of timestamps, in whole seconds
(e.g. `seconds_to_first_acknowledge`); values measured against "now" are
reported with `as_of`. Values that need the full incident log are left out
when PagerDuty returned more log entries than were fetched.

- Engineering report: the data an engineer needs to find the root cause.
  Service and component names, trigger details, error messages and stack
  traces found in alert payloads, changes on the service before the incident,
  dependencies, related and other open incidents, notes, the timeline,
  links, the escalation policy and who is on call.
- Executive overview: status, impact, responders, stakeholder status
  updates and milestones. No payloads or stack traces.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any, Iterable

from .client import PagerDutyClient, PagerDutyError
from .incidents import (
    MAX_LOG_ENTRIES,
    SIMILAR_INCIDENTS_FOLLOW_UP,
    _NOT_AVAILABLE,
    _alert,
    _change_event,
    _log_event,
    _notified,
    _oldest_first,
    _Sections,
    _trigger,
    fetch_incident,
)
from .tools import _incident_summary, _oncall_for_policy, _parse_ts, _ref, iso, now_utc, seconds_between, to_utc

MAX_ALERTS = 20
MAX_STACK_TRACES = 5
MAX_STACK_TRACE_CHARS = 6000
MAX_ERRORS = 10
MAX_KEY_DETAILS = 25
MAX_DETAIL_VALUE_CHARS = 300
CHANGE_LOOKBACK = timedelta(hours=24)  # how far back to query service change events
MAX_OTHER_OPEN = 10

EXEC_OVERVIEW_FOLLOW_UP = (
    "Ask the user: 'Would you like an executive overview of this incident (impact, status and next steps)?' "
    "If they say yes, call get_executive_overview with this incident."
)
ENGINEERING_FOLLOW_UP = (
    "If the user wants technical detail (errors, stack traces, recent changes), call get_engineering_report."
)

# Log entry types shown in the engineering timeline (notifications and
# assignments are in `responders` instead).
_TECHNICAL_EVENTS = {
    "trigger", "acknowledge", "unacknowledge", "escalate", "annotate", "priority_change",
    "urgency_change", "resolve", "reopen", "merge", "link", "unlink",
}
# Log entry types shown as executive milestones.
_KEY_EVENTS = {"trigger", "acknowledge", "escalate", "priority_change", "urgency_change", "resolve", "reopen"}


# ------------------------------------------------------------ data gathering


def _gather(client: PagerDutyClient, incident: str, parts: set[str]) -> dict[str, Any]:
    """Fetch the incident, then the requested `parts` in parallel.

    Parts: alerts, notes, log, oncall, policy, service, related_changes,
    service_changes, related_incidents, open_incidents. Failed parts are None and add a warning;
    optional add-ons the account doesn't have are just None.
    """
    inc = fetch_incident(client, incident, {"include[]": ["first_trigger_log_entries"]})
    inc_id = inc["id"]
    service_id = (inc.get("service") or {}).get("id")
    policy_id = (inc.get("escalation_policy") or {}).get("id")
    created = _parse_ts(inc.get("created_at"))

    jobs: dict[str, tuple[Any, bool]] = {
        "alerts": (lambda: client.paginate(f"/incidents/{inc_id}/alerts", "alerts", max_items=MAX_ALERTS + 1), False),
        "notes": (lambda: client.get(f"/incidents/{inc_id}/notes").get("notes", []), False),
        "log": (
            lambda: client.paginate(
                f"/incidents/{inc_id}/log_entries", "log_entries", {"include[]": ["channels"]}, max_items=MAX_LOG_ENTRIES
            ),
            False,
        ),
        "related_changes": (
            lambda: client.get(f"/incidents/{inc_id}/related_change_events").get("change_events", []),
            True,
        ),
        "related_incidents": (
            lambda: client.get(f"/incidents/{inc_id}/related_incidents").get("related_incidents", []),
            True,
        ),
        "open_incidents": (
            lambda: client.paginate(
                "/incidents",
                "incidents",
                {"statuses[]": ["triggered", "acknowledged"], "date_range": "all", "sort_by": "created_at:desc"},
                max_items=MAX_OTHER_OPEN + 1,
            ),
            False,
        ),
    }
    if policy_id:
        jobs["oncall"] = (lambda: _oncall_for_policy(client, policy_id), False)
        jobs["policy"] = (lambda: client.get(f"/escalation_policies/{policy_id}")["escalation_policy"], False)
    if service_id:
        jobs["service"] = (lambda: _service_details(client, service_id), False)
        if created:
            jobs["service_changes"] = (
                lambda: client.get(
                    f"/services/{service_id}/change_events",
                    {
                        "since": (created - CHANGE_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "until": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    },
                ).get("change_events", []),
                True,
            )

    sections = _Sections()
    try:
        for name in parts & jobs.keys():
            fn, optional = jobs[name]
            sections.submit(name, fn, optional=optional)
        data = {name: sections.result(name) for name in parts & jobs.keys()}
    finally:
        sections.close()
    data["incident"] = inc
    data["warnings"] = sections.warnings
    return data


def _service_details(client: PagerDutyClient, service_id: str) -> dict[str, Any]:
    """Service, its alert sources, and both directions of its dependencies (with names)."""
    svc = client.get(f"/services/{service_id}", {"include[]": ["integrations"]})["service"]
    try:
        rels = client.get(f"/service_dependencies/technical_services/{service_id}").get("relationships", [])
    except PagerDutyError as exc:
        if exc.status_code not in _NOT_AVAILABLE:
            raise
        rels = []

    names: dict[str, str] = {}

    def name_of(ref: dict[str, Any]) -> str:
        rid, rtype = ref.get("id"), ref.get("type") or ""
        if rid not in names:
            path = f"/business_services/{rid}" if "business" in rtype else f"/services/{rid}"
            key = "business_service" if "business" in rtype else "service"
            try:
                names[rid] = client.get(path)[key]["name"]
            except PagerDutyError:
                names[rid] = rid
        return names[rid]

    depends_on, depended_on_by, business = [], [], []
    for rel in rels[:20]:
        supporting, dependent = rel.get("supporting_service") or {}, rel.get("dependent_service") or {}
        if dependent.get("id") == service_id:
            depends_on.append(name_of(supporting))
        elif "business" in (dependent.get("type") or ""):
            business.append(name_of(dependent))
        else:
            depended_on_by.append(name_of(dependent))

    return {
        "id": svc["id"],
        "name": svc.get("name"),
        "description": svc.get("description"),
        "alert_sources": [i.get("summary") or i.get("name") for i in svc.get("integrations") or []],
        "depends_on": depends_on,
        "depended_on_by": depended_on_by,
        "business_services_impacted": business,
        # Seconds after which an acknowledged incident re-triggers (None = never).
        "acknowledgement_timeout": svc.get("acknowledgement_timeout"),
    }


# ------------------------------------------------------------ shared pieces


def _events(log: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Log entries oldest first, with same-timestamp entries in their real order."""
    return sorted(_oldest_first(log or []), key=lambda e: to_utc(e.get("created_at")) or "")


def _responders(summary: dict[str, Any], log: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Assignees and acknowledgers from the incident, and notifications from the log.

    PagerDuty clears assignments and acknowledgements when an incident is
    resolved; the log's assign and acknowledge entries still have them, so
    those are listed too (with their timestamps).
    """
    events = _events(log)
    out: dict[str, Any] = {
        "assigned_to": summary["assigned_to"],
        "acknowledged_by": summary["acknowledged_by"],
        "notified": _notified(log or []) if log is not None else None,
    }
    if log is not None:
        out["assignment_events"] = [
            {"at": to_utc(e.get("created_at")), "assignees": [a.get("summary") for a in e.get("assignees") or []]}
            for e in events
            if _short_type(e) == "assign"
        ]
        out["acknowledge_events"] = [
            {"at": to_utc(e.get("created_at")), "by": (e.get("agent") or {}).get("summary")}
            for e in events
            if _short_type(e) == "acknowledge"
        ]
    return out


def _policy(policy: dict[str, Any] | None, ack_timeout: Any) -> dict[str, Any] | None:
    """The escalation policy as PagerDuty defines it: levels, delays, targets, repeats."""
    if not policy:
        return None
    return {
        "name": policy.get("name"),
        "levels": [
            {
                "level": i + 1,
                "escalation_delay_in_minutes": r.get("escalation_delay_in_minutes"),
                "targets": [{"name": t.get("summary"), "type": (t.get("type") or "").removesuffix("_reference")} for t in r.get("targets") or []],
            }
            for i, r in enumerate(policy.get("escalation_rules") or [])
        ],
        "num_loops": policy.get("num_loops"),
        "service_acknowledgement_timeout_seconds": ack_timeout,
    }


def _log_complete(log: list[dict[str, Any]] | None) -> bool:
    """True when every log entry was fetched (paginate stops at MAX_LOG_ENTRIES)."""
    return log is not None and len(log) < MAX_LOG_ENTRIES


def _timing(inc: dict[str, Any], log: list[dict[str, Any]] | None, now: datetime) -> dict[str, Any]:
    """Exact elapsed times, in seconds, from timestamps PagerDuty returned."""
    created = inc.get("created_at")
    out: dict[str, Any] = {
        "seconds_since_created": seconds_between(created, now),
        "seconds_to_resolve": seconds_between(created, inc.get("resolved_at")),
    }
    if _log_complete(log):
        events = _events(log)
        first_ack = next((e for e in events if _short_type(e) == "acknowledge"), None)
        out["seconds_to_first_acknowledge"] = seconds_between(created, (first_ack or {}).get("created_at"))
        out["escalation_count"] = sum(1 for e in events if _short_type(e) == "escalate")
    return out


def _status_updates(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"at": to_utc(e.get("created_at")), "by": (e.get("agent") or {}).get("summary"), "message": e.get("message")}
        for e in events
        if _short_type(e) == "status_update" and e.get("message")
    ]


def _notes(notes: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return sorted(
        (
            {"at": to_utc(n.get("created_at")), "by": (n.get("user") or {}).get("summary"), "content": n.get("content")}
            for n in notes or []
        ),
        key=lambda n: n["at"] or "",
    )


# --------------------------------------------------- error / trace extraction

_STACK_KEY = re.compile(r"stack|trace|traceback|backtrace", re.I)
_ERROR_KEY = re.compile(r"error|exception|message|msg|reason|fault|cause", re.I)
_STACK_TEXT = re.compile(
    r"Traceback \(most recent call last\)"  # Python
    r"|^\s+at [\w$.<>/\[\]-]+\(.*\)\s*$"  # Java / .NET
    r"|^\s+at .+:\d+:\d+\)?\s*$"  # Node.js
    r"|^\s+File \".+\", line \d+"  # Python frames
    r"|^goroutine \d+ \["  # Go
    r"|^panic: "  # Go / Rust
    r"|^\s*#\d+ .+ in .+",  # gdb / native
    re.M,
)


def _looks_like_stack(key: str, text: str) -> bool:
    if "\n" not in text.strip():
        return False
    return bool(_STACK_KEY.search(key) or _STACK_TEXT.search(text))


def _walk(value: Any, path: str = "") -> Iterable[tuple[str, Any]]:
    """Yield (dotted.path, scalar) for every leaf of a nested payload.

    JSON embedded in string fields (common when log shippers forward a whole
    log line) is parsed and walked too, so a stack trace inside it is found.
    """
    value = _maybe_json(value)
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _walk(v, f"{path}[{i}]")
    else:
        yield path, value


def _maybe_json(value: Any) -> Any:
    """Alert payloads often embed JSON as a string; parse it so we can look inside."""
    if isinstance(value, str) and value.lstrip()[:1] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _analyze_payload(payload: Any, origin: str, traces: list, errors: list, details: dict) -> None:
    """Sort one payload's leaves into stack traces, error messages and other key details."""
    for path, value in _walk(_maybe_json(payload)):
        if value is None or value == "":
            continue
        key = path.rsplit(".", 1)[-1]
        text = value if isinstance(value, str) else json.dumps(value)
        if isinstance(value, str) and _looks_like_stack(key, value):
            traces.append({"from": f"{origin} → {path or 'details'}", "text": text})
        elif isinstance(value, str) and _ERROR_KEY.search(key) and len(text) <= 500:
            errors.append({"from": f"{origin} → {path}", "message": text})
        elif len(details) < MAX_KEY_DETAILS and path:
            details[path] = text if len(text) <= MAX_DETAIL_VALUE_CHARS else text[:MAX_DETAIL_VALUE_CHARS] + "…"


def _dedupe(items: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    seen, out = set(), []
    for item in items:
        if item[key] not in seen:
            seen.add(item[key])
            out.append(item)
    return out


# ------------------------------------------------------- engineering report


def get_engineering_report(client: PagerDutyClient, incident: str, now: datetime | None = None) -> dict[str, Any]:
    now = now or now_utc()
    d = _gather(
        client,
        incident,
        {"alerts", "notes", "log", "oncall", "policy", "service", "related_changes", "service_changes", "related_incidents", "open_incidents"},
    )
    inc = d["incident"]
    summary = _incident_summary(inc, now)
    service = d.get("service") or {**(_ref(inc.get("service")) or {})}
    alerts = (d.get("alerts") or [])[:MAX_ALERTS]
    log = d.get("log")
    events = _events(log)
    follow_ups: list[str] = []

    # Errors and stack traces found in the trigger and alert payloads.
    traces: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    details: dict[str, Any] = {}
    trigger = _trigger(inc) or {}
    raw_trigger = ((inc.get("first_trigger_log_entry") or {}).get("channel") or {}).get("details")
    if raw_trigger:
        _analyze_payload(raw_trigger, "trigger", traces, errors, details)
    sources: list[str] = []
    for a in alerts:
        body = a.get("body") or {}
        cef = body.get("cef_details") or {}
        _analyze_payload(body.get("details") or cef.get("details"), f"alert '{a.get('summary')}'", traces, errors, details)
        for field in ("source_origin", "source_component", "source_location", "service_group", "event_class"):
            if cef.get(field) and cef[field] not in sources:
                sources.append(cef[field])
    traces = _dedupe(traces, "text")
    for t in traces:
        if len(t["text"]) > MAX_STACK_TRACE_CHARS:
            t["text"] = t["text"][:MAX_STACK_TRACE_CHARS] + f"\n… [truncated, {len(t['text'])} chars total]"
            follow_ups.append("A stack trace was cut short: get_alert_details returns the full payload.")
    if len(traces) > MAX_STACK_TRACES:
        follow_ups.append(f"{len(traces) - MAX_STACK_TRACES} more stack traces: get_alert_details has them all.")
    errors = _dedupe(errors, "message")[:MAX_ERRORS]

    links = list(trigger.get("links") or [])
    for a in alerts:
        links += _alert(a, 0).get("links", [])
    links = _dedupe([{"text": "PagerDuty incident", "href": summary["url"]}] + links, "href")
    if inc.get("conference_bridge"):
        links.append({"text": "Conference bridge", "href": str(inc["conference_bridge"])})

    def with_offset(change: dict[str, Any]) -> dict[str, Any]:
        gap = seconds_between(change.get("at"), inc.get("created_at"))
        return change | ({"seconds_before_incident_created": gap} if gap is not None else {})

    report: dict[str, Any] = {
        "as_of": iso(now),
        "incident": {
            "id": inc["id"],
            "number": summary["number"],
            "title": summary["title"],
            "status": summary["status"],
            "urgency": summary["urgency"],
            "priority": summary["priority"],
            "created_at": summary["created_at"],
            "last_status_change_at": to_utc(inc.get("last_status_change_at")),
            "resolved_at": summary["resolved_at"],
            **_timing(inc, log, now),
            "alert_counts": inc.get("alert_counts"),
            "url": summary["url"],
        },
        "responders": _responders(summary, log),
        "escalation_policy": _policy(d.get("policy"), service.get("acknowledgement_timeout")),
        "on_call_now": d.get("oncall"),
        "failure": {
            "service": {k: service.get(k) for k in ("id", "name", "description") if service.get(k)},
            "sources": sources,
            "trigger": trigger,
            "errors": errors,
            "stack_traces": traces[:MAX_STACK_TRACES],
            "key_details": details,
        },
        "alerts": [
            {k: v for k, v in _alert(a, 0).items() if k not in ("details", "links")}
            | ({"dedup_key": a["alert_key"]} if a.get("alert_key") else {})
            for a in alerts
        ],
        "changes": {
            "linked_to_incident": [with_offset(_change_event(c)) for c in d.get("related_changes") or []],
            "on_service_in_24h_before_incident": sorted(
                (with_offset(_change_event(c)) for c in d.get("service_changes") or []),
                key=lambda c: c.get("at") or "",
                reverse=True,
            ),
        },
        "dependencies": {
            "alert_sources": service.get("alert_sources", []),
            "depends_on": service.get("depends_on", []),
            "depended_on_by": service.get("depended_on_by", []),
            "business_services_impacted": service.get("business_services_impacted", []),
        },
        "correlation": {
            "related_by_pagerduty": [
                {"id": (r.get("incident") or {}).get("id"), "title": (r.get("incident") or {}).get("title")}
                for r in d.get("related_incidents") or []
            ],
            "other_open_incidents": [
                {k: v for k, v in _incident_summary(i, now).items() if k in ("number", "title", "service", "status", "urgency", "created_at", "seconds_since_created")}
                for i in d.get("open_incidents") or []
                if i["id"] != inc["id"]
            ][:MAX_OTHER_OPEN],
        },
        "investigation_so_far": {
            "notes": _notes(d.get("notes")),
            "status_updates": _status_updates(events),
            "timeline": [
                {k: v for k, v in _log_event(e).items() if k != "via"} for e in events if _short_type(e) in _TECHNICAL_EVENTS
            ] if log is not None else None,
        },
        "links": links,
    }
    if log is not None and not _log_complete(log):
        follow_ups.append(
            "The incident has more log entries than were fetched, so the timeline is partial and "
            "log-based timings are omitted: get_incident_timeline returns every event."
        )
    follow_ups += [EXEC_OVERVIEW_FOLLOW_UP, SIMILAR_INCIDENTS_FOLLOW_UP]
    report["follow_ups"] = list(dict.fromkeys(follow_ups))
    if d["warnings"]:
        report["warnings"] = d["warnings"]
    return _prune(report)


def _short_type(entry: dict[str, Any]) -> str:
    return (entry.get("type") or "").removesuffix("_log_entry")


def _prune(value: Any) -> Any:
    """Drop None / empty values recursively so the model only sees what exists."""
    if isinstance(value, dict):
        out = {k: _prune(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_prune(v) for v in value]
    return value


# ------------------------------------------------------- executive overview


def get_executive_overview(client: PagerDutyClient, incident: str, now: datetime | None = None) -> dict[str, Any]:
    now = now or now_utc()
    d = _gather(client, incident, {"notes", "log", "oncall", "policy", "service"})
    inc = d["incident"]
    summary = _incident_summary(inc)
    service = d.get("service") or {**(_ref(inc.get("service")) or {})}
    log = d.get("log")
    events = _events(log)
    priority = inc.get("priority") or {}

    overview = {
        "as_of": iso(now),
        "incident": {
            "id": inc["id"],
            "number": summary["number"],
            "title": summary["title"],
            "url": summary["url"],
        },
        "status": {
            "status": inc.get("status"),
            "created_at": to_utc(inc.get("created_at")),
            "last_status_change_at": to_utc(inc.get("last_status_change_at")),
            "last_status_change_by": (inc.get("last_status_change_by") or {}).get("summary"),
            "resolved_at": to_utc(inc.get("resolved_at")),
            **_timing(inc, log, now),
        },
        "impact": {
            "urgency": inc.get("urgency"),
            "priority": priority.get("summary"),
            "priority_description": priority.get("description"),
            "incident_type": (inc.get("incident_type") or {}).get("name"),
            "service": service.get("name"),
            "service_description": service.get("description"),
            "business_services_impacted": service.get("business_services_impacted"),
        },
        "response": {
            **_responders(summary, log),
            "teams": [t.get("summary") for t in inc.get("teams") or []],
            "escalation_policy": _policy(d.get("policy"), service.get("acknowledgement_timeout")),
            "on_call_now": [
                {"level": lvl["level"], "people": [f"{u['first_name']} {u['last_name']}".strip() for u in lvl["users"]]}
                for lvl in d.get("oncall") or []
            ],
        },
        "status_updates": _status_updates(events),
        "notes": _notes(d.get("notes")),
        "key_events": [
            {"at": to_utc(e.get("created_at")), "event": _short_type(e), "summary": e.get("summary")}
            for e in events
            if _short_type(e) in _KEY_EVENTS
        ],
        "follow_ups": [ENGINEERING_FOLLOW_UP]
        + (
            []
            if log is None or _log_complete(log)
            else ["The incident has more log entries than were fetched, so log-based timings are omitted: get_incident_timeline returns every event."]
        ),
    }
    if d["warnings"]:
        overview["warnings"] = d["warnings"]
    return _prune(overview)
