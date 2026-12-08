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


def _join(names: Iterable[str]) -> str:
    """['A'] -> 'A'; ['A', 'B'] -> 'A and B'; ['A', 'B', 'C'] -> 'A, B and C'."""
    items = [n for n in dict.fromkeys(names) if n]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _plural(n: int, word: str, plural: str | None = None) -> str:
    return f"{n} {word if n == 1 else (plural or word + 's')}"


def _events(log: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Log entries oldest first, with same-timestamp entries in their real order."""
    return sorted(_oldest_first(log or []), key=lambda e: to_utc(e.get("created_at")) or "")


def _responders(summary: dict[str, Any], log: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Who owns it, who acknowledged, who was paged.

    PagerDuty clears assignments and acknowledgements when an incident is
    resolved, so fall back to the log for those.
    """
    events = _events(log)
    acked = [a["name"] for a in summary["acknowledged_by"]] or list(
        dict.fromkeys((e.get("agent") or {}).get("summary") for e in events if _short_type(e) == "acknowledge")
    )
    owners = summary["assigned_to"] or list(
        dict.fromkeys(a.get("summary") for e in events if _short_type(e) == "assign" for a in e.get("assignees") or [])
    )
    return {
        "assigned_to": [o for o in owners if o],
        "acknowledged_by": [a for a in acked if a],
        "notified": _notified(log or []) if log is not None else None,
    }


def _escalation(
    policy: dict[str, Any] | None,
    inc: dict[str, Any],
    log: list[dict[str, Any]] | None,
    ack_timeout: int | None,
    now: datetime,
) -> dict[str, Any] | None:
    """Where the incident is on its escalation policy, and what PagerDuty will do next on its own.

    PagerDuty doesn't expose the current level directly; it is derived from the
    escalate entries in the log since the incident (re)triggered.
    """
    if not policy:
        return None
    rules = policy.get("escalation_rules") or []
    levels = [
        {
            "level": i + 1,
            "escalates_after_minutes": r.get("escalation_delay_in_minutes"),
            "targets": [
                t.get("summary") + (" (schedule)" if "schedule" in (t.get("type") or "") else "")
                for t in r.get("targets") or []
            ],
        }
        for i, r in enumerate(rules)
    ]
    loops = policy.get("num_loops") or 0
    out: dict[str, Any] = {"policy": policy.get("name"), "levels": levels, "repeats": loops}
    status = inc.get("status")
    if status == "resolved" or not rules:
        return out
    if status == "acknowledged":
        if ack_timeout:
            out["summary"] = (
                f"Acknowledged: escalation is paused, but the incident re-triggers after "
                f"{humanize_duration(ack_timeout)} without being resolved."
            )
        else:
            out["summary"] = "Acknowledged: automatic escalation is paused until it is resolved or un-acknowledged."
        return out

    events = _events(log)
    start_idx = max(
        (i for i, e in enumerate(events) if _short_type(e) in ("trigger", "reopen", "unacknowledge")), default=-1
    )
    escalations = [e for e in events[start_idx + 1:] if _short_type(e) == "escalate"]
    total_steps = len(rules) * (loops + 1)
    step = min(len(escalations), total_steps - 1)
    level_idx = step % len(rules)
    out["current_level"] = level_idx + 1
    started = _parse_ts((escalations[-1] if escalations else {}).get("created_at")) or _parse_ts(inc.get("created_at"))

    if step + 1 >= total_steps:
        out["next_escalation"] = None
        out["summary"] = (
            f"Level {level_idx + 1} is the last level"
            + (" and the policy does not repeat" if not loops else f" and the policy's {_plural(loops, 'repeat')} are used up")
            + ": PagerDuty will not page anyone else automatically."
        )
        return out

    nxt = levels[(step + 1) % len(rules)]
    delay = rules[level_idx].get("escalation_delay_in_minutes") or 0
    due = started + timedelta(minutes=delay) if started else None
    out["next_escalation"] = {
        "level": nxt["level"],
        "targets": nxt["targets"],
        "at": due.strftime("%Y-%m-%dT%H:%M:%SZ") if due else None,
    }
    if due and due > now:
        out["summary"] = (
            f"If nobody acknowledges, PagerDuty escalates to level {nxt['level']} "
            f"({_join(nxt['targets'])}) in {humanize_duration((due - now).total_seconds())}."
        )
    else:
        out["summary"] = (
            f"Escalation to level {nxt['level']} ({_join(nxt['targets'])}) was due "
            f"{humanize_age(out['next_escalation']['at'], now)} but no escalation is recorded; escalate manually."
        )
    return out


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
        {"alerts", "notes", "log", "oncall", "policy", "service", "related_changes", "service_changes", "related_incidents", "open_incidents"},
    )
    inc = d["incident"]
    now = now or datetime.now(timezone.utc)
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

    notes = sorted(
        (
            {"at": to_utc(n.get("created_at")), "by": (n.get("user") or {}).get("summary"), "content": n.get("content")}
            for n in d.get("notes") or []
        ),
        key=lambda n: n["at"] or "",
    )
    responders = _responders(summary, log)
    escalation = _escalation(d.get("policy"), inc, log, service.get("acknowledgement_timeout"), now)
    trigger_event = next((e for e in _events(log) if _short_type(e) == "trigger"), {})
    next_steps = _engineering_next_steps(
        inc=inc,
        summary=summary,
        service=service,
        responders=responders,
        escalation=escalation,
        suspect=suspect,
        runbooks=links,
        traces=traces,
        errors=errors,
        alerts=alerts,
        other_open=other_open,
        notes=notes,
        trigger=trigger,
        triggered_by=(trigger_event.get("agent") or {}).get("summary"),
        now=now,
    )

    # Headline
    parts = [
        f'#{summary["number"]} "{summary["title"]}" on {service.get("name")}: {(summary["status"] or "").upper()}, '
        f'{summary["urgency"]} urgency, opened {summary["age"]}.'
    ]
    if traces:
        parts.append(f"{_plural(len(traces), 'stack trace')} found.")
    elif errors:
        parts.append(f"{_plural(len(errors), 'error message')} found, no stack traces.")
    else:
        parts.append("No alerts or stack traces attached; see failure.trigger_details.")
    if suspect:
        parts.append(f'Change "{suspect.get("summary")}" landed {suspect.get("before_incident")} before it started.')
    if other_open:
        parts.append(f"{_plural(len(other_open), 'other incident')} {'is' if len(other_open) == 1 else 'are'} open right now.")

    report: dict[str, Any] = {
        "headline": " ".join(parts),
        "next_steps": next_steps,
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
        "responders": responders,
        "escalation": escalation,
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
        "investigation_so_far": {"notes": notes, "timeline": timeline},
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


_CHANNEL_WORDS = {
    "web_trigger": "on the PagerDuty website",
    "api": "through the API",
    "email": "by email",
    "nagios": "by Nagios",
    "auto": "automatically",
}

_FRAME = re.compile(r"^\s*(at |File \"|#\d+ )", re.M)


def _trace_headline(text: str) -> str:
    """The exception line and the top frame: where to start reading a stack trace."""
    lines = [l.rstrip() for l in text.splitlines() if l.strip()]
    frames = [l.strip() for l in lines if _FRAME.match(l)]
    # Python prints the exception last and the innermost frame last; most other
    # runtimes print both first. The traceback may follow other log text.
    if any(l.lstrip().startswith("Traceback (most recent call last)") for l in lines):
        exception = lines[-1]
        top = frames[-1] if frames else ""
    else:
        exception = lines[0] if lines else ""
        top = frames[0] if frames else ""
    return f"{exception.strip()} (top frame: {top})" if top else exception.strip()


def _engineering_next_steps(
    *, inc, summary, service, responders, escalation, suspect, runbooks, traces, errors, alerts,
    other_open, notes, trigger, triggered_by, now,
) -> list[dict[str, str]]:
    """Ordered, rule-based next steps for a responder, each with the evidence behind it."""
    steps: list[dict[str, str]] = []
    status = inc.get("status")
    owners = _join(responders.get("assigned_to") or [])
    acked = _join(responders.get("acknowledged_by") or [])
    esc_summary = (escalation or {}).get("summary")

    # 1. Ownership: is anyone on it?
    if status == "triggered":
        why = "Nobody has acknowledged it" + (f"; it is assigned to {owners}." if owners else " and it is not assigned to anyone.")
        if esc_summary:
            why += f" {esc_summary}"
        steps.append({"action": "Acknowledge the incident if you are taking it, so responders know it is being handled.", "why": why})
    elif status == "acknowledged":
        steps.append({"action": f"Coordinate with {acked or owners or 'the responder'} before changing anything.", "why": f"{acked or 'They'} acknowledged it and own the response."})
    elif status == "resolved":
        steps.append({
            "action": "Read how it was resolved before investigating further.",
            "why": "The incident is already resolved; responder notes and the timeline are in investigation_so_far.",
        })

    # 2. Is this a symptom of an upstream incident?
    upstream = set(service.get("depends_on") or [])
    for o in other_open:
        svc_name = (o.get("service") or {}).get("name")
        if svc_name in upstream:
            steps.append({
                "action": f"Check incident #{o.get('number')} on {svc_name} first.",
                "why": f"{svc_name} is a dependency of {service.get('name')} and also has an open incident; this may be a cascade.",
            })

    # 3. Did something just change?
    if suspect:
        step = {
            "action": f'Inspect change "{suspect.get("summary")}" and consider rolling it back.',
            "why": f"It landed {suspect.get('before_incident')} before the incident started"
            + (f" (from {suspect['source']})." if suspect.get("source") else "."),
        }
        if suspect.get("links"):
            step["link"] = suspect["links"][0]["href"]
        steps.append(step)

    # 4. Is there a runbook?
    for link in [l for l in runbooks if "pagerduty" not in l["href"]][:2]:
        steps.append({"action": f"Follow the linked runbook or dashboard: {link['text']}.", "why": "Linked from the alert or trigger.", "link": link["href"]})

    # 5. Where does the evidence point?
    if traces:
        steps.append({
            "action": f"Start from the stack trace in {traces[0]['from']}.",
            "why": _trace_headline(traces[0]["text"]),
        })
    elif errors:
        steps.append({"action": f"Investigate the error: {errors[0]['message']}", "why": f"Reported by {errors[0]['from']}."})
    elif not alerts:
        steps.append({
            "action": f"Ask {triggered_by or 'whoever opened it'} for details (symptoms, scope, when it started).",
            "why": "No alerts or machine data are attached; the only description is the text entered when it was "
            f"created {_CHANNEL_WORDS.get(trigger.get('source'), 'manually')}.",
        })

    # 6. Don't redo work someone has already done.
    if notes:
        latest = notes[-1]
        content = (latest.get("content") or "").strip()
        steps.append({
            "action": "Read the latest responder finding before starting.",
            "why": f'{latest.get("by")} at {latest.get("at")}: "{content[:200]}{"…" if len(content) > 200 else ""}"',
        })

    # 7. Stale incidents.
    created = _parse_ts(inc.get("created_at"))
    if status != "resolved" and created and (now - created).total_seconds() > 86400:
        steps.append({
            "action": "Confirm the problem is still happening; if not, resolve the incident.",
            "why": f"It has been open for {humanize_duration((now - created).total_seconds())}.",
        })
    return steps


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
    d = _gather(client, incident, {"notes", "log", "oncall", "policy", "service"})
    inc = d["incident"]
    now = now or datetime.now(timezone.utc)
    summary = _incident_summary(inc, now)
    service = d.get("service") or {**(_ref(inc.get("service")) or {})}
    log = d.get("log") or []
    events = _events(log)

    status = inc.get("status")
    created = inc.get("created_at")
    first_ack = next((e for e in events if _short_type(e) == "acknowledge"), None)
    resolve = next((e for e in reversed(events) if _short_type(e) == "resolve"), None)
    escalations = sum(1 for e in events if _short_type(e) == "escalate")
    responders = _responders(summary, log)
    notified = responders["notified"] or []
    paged_people = list(dict.fromkeys(n["who"] for n in notified if n.get("who")))
    acked_by = responders["acknowledged_by"]
    owners = responders["assigned_to"]
    priority = inc.get("priority") or {}
    business = service.get("business_services_impacted") or []
    oncall = d.get("oncall")
    escalation = _escalation(d.get("policy"), inc, log, service.get("acknowledgement_timeout"), now)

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

    next_steps = _next_steps(inc, status, acked_by, notified, oncall, escalation, updates, notes, escalations, now)

    # Headline
    sev = f'{(summary["urgency"] or "").lower()} urgency' + (f', {priority.get("summary")}' if priority.get("summary") else "")
    if status == "resolved":
        state_phrase = f"was RESOLVED after {status_block['duration']}"
    elif status == "acknowledged":
        state_phrase = f"is being worked on by {_join(acked_by) or 'a responder'} (open {status_block['open_for']})"
    else:
        state_phrase = (
            f"is OPEN and NOT acknowledged (open {status_block['open_for']}; "
            f"{_plural(len(paged_people), 'person', 'people')} paged)"
        )
    impact_phrase = (
        f"Impacts {_join(business)}." if business else f"Affects {service.get('name')}."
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
            "escalation_outlook": (escalation or {}).get("summary"),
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


def _next_steps(inc, status, acked_by, notified, oncall, escalation, updates, notes, escalations, now) -> list[str]:
    """Plain, rule-based next steps: predictable and testable, no LLM guesswork."""
    steps: list[str] = []
    high = (inc.get("urgency") == "high") or ((inc.get("priority") or {}).get("summary") in ("P1", "P2"))
    created = _parse_ts(inc.get("created_at"))
    open_seconds = (now - created).total_seconds() if created else 0

    if status == "triggered":
        if notified:
            last = notified[-1]
            who = list(dict.fromkeys(n["who"] for n in notified if n.get("who")))
            steps.append(
                f"Nobody has acknowledged it yet. {_join(who)} {'was' if len(who) == 1 else 'were'} paged "
                f"({humanize_age(last['at'], now)}); confirm someone is responding."
            )
        else:
            steps.append("Nobody has acknowledged it and no one has been paged; find an owner now.")
        if not oncall:
            steps.append("No one is currently on call for this service; escalate manually.")
        elif escalation and escalation.get("summary"):
            if escalation.get("next_escalation"):
                steps.append(escalation["summary"])
            else:
                steps.append(escalation["summary"].replace(": PagerDuty", "; PagerDuty") + " Escalate manually if needed.")
    elif status == "acknowledged":
        steps.append(f"Being worked on by {_join(acked_by) or 'the assignee'}.")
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
