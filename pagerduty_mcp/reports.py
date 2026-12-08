"""Audience-specific incident reports.

Both reports draw on the same PagerDuty data, gathered once per call in
parallel (`_gather`), but select and frame it differently:

- Engineering report: what failed and why. Service and component names,
  error messages, stack traces pulled out of alert payloads, changes deployed
  just before the incident, dependencies, other open incidents, what responders
  have found so far, runbook links and who to escalate to.
- Executive overview: impact, current status, who is on it, the latest
  stakeholder update and next steps. No payloads or stack traces.

Every report starts with a `headline`: one sentence built by code from the
data (not by the LLM), so the model always has a correct summary to start from.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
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
from .tools import (
    _incident_summary,
    _oncall_for_policy,
    _parse_ts,
    _ref,
    humanize_age,
    humanize_duration,
    seconds_between,
    to_utc,
)

MAX_ALERTS = 20
MAX_STACK_TRACES = 5
MAX_STACK_TRACE_CHARS = 6000
MAX_ERRORS = 10
MAX_KEY_DETAILS = 25
MAX_DETAIL_VALUE_CHARS = 300
CHANGE_LOOKBACK = timedelta(hours=24)
SUSPECT_CHANGE_WINDOW = timedelta(hours=1)
MAX_OTHER_OPEN = 10

EXEC_OVERVIEW_FOLLOW_UP = (
    "Ask the user: 'Would you like an executive overview of this incident (impact, status and next steps)?' "
    "If they say yes, call get_executive_overview with this incident."
)
ENGINEERING_FOLLOW_UP = (
    "If the user wants technical detail (errors, stack traces, recent changes), call get_engineering_report."
)

# Technical events an engineer cares about (vs. notifications/assignments).
_TECHNICAL_EVENTS = {
    "trigger", "acknowledge", "unacknowledge", "escalate", "annotate", "priority_change",
    "urgency_change", "resolve", "reopen", "merge", "link", "unlink",
}
# Milestones an executive cares about.
_KEY_EVENTS = {"trigger", "acknowledge", "escalate", "priority_change", "urgency_change", "resolve", "reopen"}


# ------------------------------------------------------------ data gathering


def _gather(client: PagerDutyClient, incident: str, parts: set[str]) -> dict[str, Any]:
    """Fetch the incident, then the requested `parts` in parallel.

    Parts: alerts, notes, log, oncall, service, related_changes, service_changes,
    related_incidents, open_incidents. Failed parts are None and add a warning;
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
    }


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
    d = _gather(
        client,
        incident,
        {"alerts", "notes", "log", "oncall", "service", "related_changes", "service_changes", "related_incidents", "open_incidents"},
    )
    inc = d["incident"]
    summary = _incident_summary(inc, now)
    service = d.get("service") or {**(_ref(inc.get("service")) or {})}
    alerts = (d.get("alerts") or [])[:MAX_ALERTS]
    follow_ups: list[str] = []

    # What failed: mine the trigger and every alert payload.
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
        origin = f"alert '{a.get('summary')}'"
        _analyze_payload(body.get("details") or cef.get("details"), origin, traces, errors, details)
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

    # What changed: linked changes, and anything deployed on the service shortly before.
    created = _parse_ts(inc.get("created_at"))
    before: list[dict[str, Any]] = []
    for ce in d.get("service_changes") or []:
        item = _change_event(ce)
        gap = seconds_between(item.get("at"), inc.get("created_at"))
        if gap is not None:
            item["before_incident"] = humanize_duration(gap)
        before.append(item)
    before.sort(key=lambda c: c.get("at") or "", reverse=True)
    suspect = None
    if before and created and (ts := _parse_ts(before[0].get("at"))) and created - ts <= SUSPECT_CHANGE_WINDOW:
        suspect = before[0]

    # Other things on fire right now.
    other_open = [
        {k: v for k, v in _incident_summary(i, now).items() if k in ("number", "title", "service", "status", "urgency", "age")}
        for i in d.get("open_incidents") or []
        if i["id"] != inc["id"]
    ][:MAX_OTHER_OPEN]
    related = [
        {"id": (r.get("incident") or {}).get("id"), "title": (r.get("incident") or {}).get("title")}
        for r in d.get("related_incidents") or []
    ]

    log = d.get("log")
    timeline = None
    if log is not None:
        timeline = sorted(
            (_log_event(e) for e in _oldest_first(log) if _short_type(e) in _TECHNICAL_EVENTS),
            key=lambda e: e.get("at") or "",
        )
        timeline = [{k: v for k, v in e.items() if k != "via"} for e in timeline]

    links = list(trigger.get("links") or [])
    for a in alerts:
        links += _alert(a, 0).get("links", [])
    links = _dedupe(links, "href")

    # Headline
    parts = [
        f'#{summary["number"]} "{summary["title"]}" on {service.get("name")}: {(summary["status"] or "").upper()}, '
        f'{summary["urgency"]} urgency, opened {summary["age"]}.'
    ]
    if traces:
        parts.append(f"{len(traces)} stack trace(s) found.")
    elif errors:
        parts.append(f"{len(errors)} error message(s) found, no stack traces.")
    else:
        parts.append("No alerts or stack traces attached; see failure.trigger_details.")
    if suspect:
        parts.append(f'Change "{suspect.get("summary")}" landed {suspect.get("before_incident")} before it started.')
    if other_open:
        parts.append(f"{len(other_open)} other incident(s) are open right now.")

    report: dict[str, Any] = {
        "headline": " ".join(parts),
        "incident": {
            "id": inc["id"],
            "number": summary["number"],
            "title": summary["title"],
            "status": summary["status"],
            "urgency": summary["urgency"],
            "priority": summary["priority"],
            "created_at": summary["created_at"],
            "age": summary["age"],
            "url": summary["url"],
        },
        "failure": {
            "service": {k: service.get(k) for k in ("id", "name", "description") if service.get(k)},
            "sources": sources,
            "trigger_details": trigger.get("details"),
            "errors": errors,
            "stack_traces": traces[:MAX_STACK_TRACES],
            "key_details": details,
        },
        "alerts": [
            {k: v for k, v in _alert(a, 0).items() if k not in ("details", "links")} | ({"dedup_key": a["alert_key"]} if a.get("alert_key") else {})
            for a in alerts
        ],
        "changes": {"linked_to_incident": [_change_event(c) for c in d.get("related_changes") or []], "on_service_before_incident": before},
        "dependencies": {
            "alert_sources": service.get("alert_sources", []),
            "depends_on": service.get("depends_on", []),
            "depended_on_by": service.get("depended_on_by", []),
            "business_services_impacted": service.get("business_services_impacted", []),
        },
        "correlation": {"related_by_pagerduty": related, "other_open_incidents": other_open},
        "investigation_so_far": {
            "notes": sorted(
                (
                    {"at": to_utc(n.get("created_at")), "by": (n.get("user") or {}).get("summary"), "content": n.get("content")}
                    for n in d.get("notes") or []
                ),
                key=lambda n: n["at"] or "",
            ),
            "timeline": timeline,
        },
        "links": [{"text": "PagerDuty incident", "href": summary["url"]}] + links,
        "escalate_to": d.get("oncall"),
    }
    if inc.get("conference_bridge"):
        report["links"].append({"text": "Conference bridge", "href": str(inc["conference_bridge"])})
    if (d.get("log") or []) and len(d["log"]) >= MAX_LOG_ENTRIES:
        follow_ups.append("The timeline may be incomplete: get_incident_timeline returns every event.")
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
    d = _gather(client, incident, {"notes", "log", "oncall", "service"})
    inc = d["incident"]
    now = now or datetime.now(timezone.utc)
    summary = _incident_summary(inc, now)
    service = d.get("service") or {**(_ref(inc.get("service")) or {})}
    log = d.get("log") or []
    events = sorted(_oldest_first(log), key=lambda e: to_utc(e.get("created_at")) or "")

    status = inc.get("status")
    created = inc.get("created_at")
    first_ack = next((e for e in events if _short_type(e) == "acknowledge"), None)
    resolve = next((e for e in reversed(events) if _short_type(e) == "resolve"), None)
    escalations = sum(1 for e in events if _short_type(e) == "escalate")
    notified = _notified(log)
    paged_people = list(dict.fromkeys(n["who"] for n in notified if n.get("who")))
    # PagerDuty clears assignments/acknowledgements on resolve, so fall back to the log.
    acked_by = [a["name"] for a in summary["acknowledged_by"]] or list(
        dict.fromkeys((e.get("agent") or {}).get("summary") for e in events if _short_type(e) == "acknowledge")
    )
    owners = summary["assigned_to"] or list(
        dict.fromkeys(a.get("summary") for e in events if _short_type(e) == "assign" for a in e.get("assignees") or [])
    )
    priority = inc.get("priority") or {}
    business = service.get("business_services_impacted") or []
    oncall = d.get("oncall")

    # Status
    state = {"triggered": "open, not acknowledged", "acknowledged": "open, being worked on", "resolved": "resolved"}.get(
        status, status
    )
    status_block: dict[str, Any] = {"state": state, "opened_at": to_utc(created)}
    if status == "resolved":
        status_block["duration"] = humanize_duration(seconds_between(created, inc.get("resolved_at")) or 0)
    else:
        status_block["open_for"] = humanize_duration((now - (_parse_ts(created) or now)).total_seconds())
    if first_ack:
        status_block["time_to_acknowledge"] = humanize_duration(seconds_between(created, first_ack.get("created_at")) or 0)
    if status == "resolved":
        status_block["resolved_at"] = to_utc(inc.get("resolved_at"))
        status_block["resolved_by"] = ((resolve or {}).get("agent") or {}).get("summary")

    # Latest stakeholder-facing update: a status update, else the newest note.
    updates = [e for e in events if _short_type(e) == "status_update" and e.get("message")]
    notes = sorted(d.get("notes") or [], key=lambda n: to_utc(n.get("created_at")) or "")
    latest_update = None
    if updates:
        u = updates[-1]
        latest_update = {"at": to_utc(u.get("created_at")), "by": (u.get("agent") or {}).get("summary"), "message": u.get("message"), "kind": "status update"}
    elif notes:
        n = notes[-1]
        latest_update = {"at": to_utc(n.get("created_at")), "by": (n.get("user") or {}).get("summary"), "message": n.get("content"), "kind": "responder note"}

    # Key milestones only.
    milestones = []
    for e in events:
        t = _short_type(e)
        if t in _KEY_EVENTS:
            milestones.append({"at": to_utc(e.get("created_at")), "event": t, "summary": e.get("summary")})
        elif t == "status_update" and e.get("message"):
            milestones.append({"at": to_utc(e.get("created_at")), "event": "status_update", "summary": e.get("message")})

    next_steps = _next_steps(inc, status, summary, notified, oncall, updates, notes, escalations, now)

    # Headline
    sev = f'{(summary["urgency"] or "").lower()} urgency' + (f', {priority.get("summary")}' if priority.get("summary") else "")
    if status == "resolved":
        state_phrase = f"was RESOLVED after {status_block['duration']}"
    elif status == "acknowledged":
        state_phrase = f"is being worked on by {', '.join(acked_by) or 'a responder'} (open {status_block['open_for']})"
    else:
        state_phrase = f"is OPEN and NOT acknowledged (open {status_block['open_for']}; {len(paged_people)} people paged)"
    impact_phrase = (
        f"Impacts {', '.join(business)}." if business else f"Affects {service.get('name')}."
    )
    headline = f'#{summary["number"]} "{summary["title"]}" ({sev}) {state_phrase}. {impact_phrase}'

    overview = {
        "headline": headline,
        "status": status_block,
        "impact": {
            "urgency": summary["urgency"],
            "priority": priority.get("summary"),
            "priority_meaning": priority.get("description"),
            "service": service.get("name"),
            "service_description": service.get("description"),
            "business_services_impacted": business,
            "customer_facing": bool(business) or None,
            "incident_type": (inc.get("incident_type") or {}).get("name"),
        },
        "response": {
            "owners": owners,
            "acknowledged_by": acked_by,
            "people_paged": paged_people,
            "escalations": escalations,
            "teams": [t.get("summary") for t in inc.get("teams") or []],
        },
        "latest_update": latest_update,
        "key_events": milestones,
        "next_steps": next_steps,
        "links": [{"text": "PagerDuty incident", "href": summary["url"]}],
        "follow_ups": [ENGINEERING_FOLLOW_UP],
    }
    if d["warnings"]:
        overview["warnings"] = d["warnings"]
    return _prune(overview)


def _next_steps(inc, status, summary, notified, oncall, updates, notes, escalations, now) -> list[str]:
    """Plain, rule-based next steps: predictable and testable, no LLM guesswork."""
    steps: list[str] = []
    high = (inc.get("urgency") == "high") or ((inc.get("priority") or {}).get("summary") in ("P1", "P2"))
    created = _parse_ts(inc.get("created_at"))
    open_seconds = (now - created).total_seconds() if created else 0

    if status == "triggered":
        if notified:
            last = notified[-1]
            names = ", ".join(dict.fromkeys(n["who"] for n in notified if n.get("who")))
            steps.append(
                f"Nobody has acknowledged it yet. {names} were paged "
                f"({humanize_age(last['at'], now)}); confirm someone is responding."
            )
        else:
            steps.append("Nobody has acknowledged it and no one has been paged; find an owner now.")
        if oncall and len(oncall) > 1:
            nxt = ", ".join(f"{p['first_name']} {p['last_name']}".strip() for p in oncall[1]["users"])
            steps.append(f"If there is still no response, escalate to level {oncall[1]['level']}: {nxt}.")
        elif not oncall:
            steps.append("No one is currently on call for this service; escalate manually.")
    elif status == "acknowledged":
        steps.append(f"Being worked on by {', '.join(a['name'] for a in summary['acknowledged_by']) or 'the assignee'}.")
    if status != "resolved":
        if not updates:
            steps.append("No stakeholder status update has been posted yet; ask the owner for one.")
        if high and open_seconds > 86400:
            steps.append(
                f"A {inc.get('urgency')}-urgency incident has been open for {humanize_duration(open_seconds)}; "
                "confirm it is still real, or resolve it."
            )
    else:
        if high:
            steps.append("Resolved high-severity incident: schedule a postmortem.")
        if not any((n.get("content") or "").lower().startswith("resolution") for n in notes) and not updates:
            steps.append("No resolution note or status update was recorded; ask the resolver to document the cause.")
    if escalations:
        steps.append(f"It escalated {escalations} time(s); review whether the first responders were reachable.")
    return steps
