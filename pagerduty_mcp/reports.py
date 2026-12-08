"""The incident report: the data an engineer needs to find the root cause.

It returns PagerDuty data only: fields from the API, selected, trimmed,
renamed and with timestamps in UTC. It does not estimate, infer or recommend
anything (no "likely cause", no predicted escalation, no next steps). The
model reasons over the data.

The only calculations are exact subtractions of timestamps, in whole seconds
(e.g. `seconds_to_first_acknowledge`); values measured against "now" are
reported with `as_of`.

So that the model never mistakes "unknown" or "cut short" for "none", the
report follows three rules:

- Empty is empty: a list PagerDuty returned empty stays `[]` (e.g.
  `acknowledged_by: []` means nobody has acknowledged it), and a value that
  doesn't apply is `null` (e.g. `resolved_at` of an open incident).
- Unknown is marked: a value that could not be loaded (request failed, add-on
  not on the account, incident log too long) is `{"unavailable": "<reason>"}`
  in place, and every failed section is listed in the top-level `unavailable`.
- Cut short is flagged: every list that can be capped is
  `{"items": [...], "truncated": bool}`, plus `total` when PagerDuty reports one.

Contents: service and component names, trigger details, error messages and
stack traces found in alert payloads, changes on the service before the
incident, dependencies, related and other open incidents, notes, status
updates, the timeline, links, the escalation policy and who is on call.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from .client import PagerDutyClient, PagerDutyError
from .incidents import (
    MAX_LOG_ENTRIES,
    PARALLELISM,
    _NOT_AVAILABLE,
    _alert,
    _change_event,
    _log_event,
    _notified,
    _oldest_first,
    _Sections,
    _trigger,
    fetch_incident,
    not_available_reason,
)
from .tools import _incident_summary, _oncall_for_policy, _parse_ts, _ref, iso, now_utc, seconds_between, to_utc

MAX_ALERTS = 20
MAX_STACK_TRACES = 5
MAX_STACK_TRACE_CHARS = 6000
MAX_ERRORS = 10
MAX_KEY_DETAILS = 25
MAX_DETAIL_VALUE_CHARS = 300
CHANGE_LOOKBACK = timedelta(hours=24)  # how far back to query service change events
MAX_CHANGES = 25
MAX_OTHER_OPEN = 10
# Human-written text can be long and numerous: keep the newest few, each cut to a length.
MAX_NOTES = 20
MAX_STATUS_UPDATES = 10
MAX_NOTIFIED = 20
MAX_TEXT_CHARS = 1000
MAX_DEPENDENCIES = 20  # each needs a request to look up its name

PARTIAL_LOG = (
    f"The incident has more than {MAX_LOG_ENTRIES} log entries and only the newest {MAX_LOG_ENTRIES} were fetched: "
    "get_incident_timeline returns every event."
)

# Log entry types shown in the engineering timeline (notifications and
# assignments are in `responders` instead).
_TECHNICAL_EVENTS = {
    "trigger", "acknowledge", "unacknowledge", "escalate", "annotate", "priority_change",
    "urgency_change", "resolve", "reopen", "merge", "link", "unlink",
}


# ------------------------------------------------------------ data gathering


def _gather(client: PagerDutyClient, incident: str) -> dict[str, Any]:
    """Fetch the incident, then every section of the report in parallel.

    Sections: alerts, notes, log, oncall, policy, service, related_changes,
    service_changes, related_incidents, open_incidents. A section that failed,
    or could not be requested, is None in the result and has its reason in
    `unavailable`.
    """
    inc = fetch_incident(client, incident, {"include[]": ["first_trigger_log_entries"]})
    inc_id = inc["id"]
    service_id = (inc.get("service") or {}).get("id")
    policy_id = (inc.get("escalation_policy") or {}).get("id")
    created = _parse_ts(inc.get("created_at"))
    unavailable: dict[str, str] = {}

    # Each list is fetched one past its cap, so `truncated` is exact.
    jobs: dict[str, tuple[Callable[[], Any], bool]] = {
        "alerts": (lambda: client.paginate(f"/incidents/{inc_id}/alerts", "alerts", max_items=MAX_ALERTS + 1), False),
        "notes": (lambda: client.get(f"/incidents/{inc_id}/notes").get("notes", []), False),
        "log": (
            lambda: client.paginate(
                f"/incidents/{inc_id}/log_entries", "log_entries", {"include[]": ["channels"]}, max_items=MAX_LOG_ENTRIES + 1
            ),
            False,
        ),
        # Unpaginated endpoints: keep the body, so its `more` flag can be reported.
        "related_changes": (lambda: client.get(f"/incidents/{inc_id}/related_change_events"), True),
        "related_incidents": (lambda: client.get(f"/incidents/{inc_id}/related_incidents"), True),
        "open_incidents": (
            lambda: client.paginate(
                "/incidents",
                "incidents",
                {"statuses[]": ["triggered", "acknowledged"], "date_range": "all", "sort_by": "created_at:desc"},
                max_items=MAX_OTHER_OPEN + 2,  # +1 for the cap, +1 because this incident may be in the list
            ),
            False,
        ),
    }
    if policy_id:
        jobs["oncall"] = (lambda: _oncall_for_policy(client, policy_id), False)
        jobs["policy"] = (lambda: client.get_object(f"/escalation_policies/{policy_id}", "escalation_policy"), False)
    else:
        unavailable["oncall"] = unavailable["policy"] = "The incident has no escalation policy."
    if service_id:
        jobs["service"] = (lambda: _service_details(client, service_id), False)
    else:
        unavailable["service"] = "The incident has no service."
    if service_id and created:
        jobs["service_changes"] = (
            lambda: client.paginate(
                f"/services/{service_id}/change_events",
                "change_events",
                {
                    "since": (created - CHANGE_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "until": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                max_items=MAX_CHANGES + 1,
            ),
            True,
        )
    else:
        unavailable["service_changes"] = "The incident has no service or no creation time."

    sections = _Sections()
    try:
        for name, (fn, optional) in jobs.items():
            sections.submit(name, fn, optional=optional)
        data = {name: sections.result(name) for name in jobs}
    finally:
        sections.close()
    data["incident"] = inc
    data["unavailable"] = unavailable | sections.unavailable
    return data


def _service_details(client: PagerDutyClient, service_id: str) -> dict[str, Any]:
    """Service, its alert sources, and both directions of its dependencies (with names)."""
    svc = client.get_object(f"/services/{service_id}", "service", {"include[]": ["integrations"]})
    out: dict[str, Any] = {
        "id": svc.get("id"),
        "name": svc.get("name"),
        "description": svc.get("description"),
        "alert_sources": [i.get("summary") or i.get("name") for i in svc.get("integrations") or []],
        # Seconds after which an acknowledged incident re-triggers (None = never).
        "acknowledgement_timeout": svc.get("acknowledgement_timeout"),
    }
    try:
        rels = client.get(f"/service_dependencies/technical_services/{service_id}").get("relationships", [])
    except PagerDutyError as exc:
        if exc.status_code not in _NOT_AVAILABLE:
            raise
        marker = {"unavailable": not_available_reason("service dependencies", exc)}
        return out | {"depends_on": marker, "depended_on_by": marker, "business_services_impacted": marker, "dependencies_truncated": False}

    truncated = len(rels) > MAX_DEPENDENCIES
    rels = rels[:MAX_DEPENDENCIES]
    refs: dict[str, dict[str, Any]] = {}
    for rel in rels:
        for side in ("supporting_service", "dependent_service"):
            ref = rel.get(side) or {}
            if ref.get("id") and ref["id"] != service_id:
                refs[ref["id"]] = ref

    def name_of(ref: dict[str, Any]) -> str:
        rid, business_ref = ref["id"], "business" in (ref.get("type") or "")
        path = f"/business_services/{rid}" if business_ref else f"/services/{rid}"
        try:
            return client.get_object(path, "business_service" if business_ref else "service").get("name") or rid
        except PagerDutyError:
            return rid  # the ID is still PagerDuty data

    # One request per name: in parallel, not one after another.
    with ThreadPoolExecutor(max_workers=PARALLELISM) as pool:
        names = dict(zip(refs, pool.map(name_of, refs.values())))

    depends_on, depended_on_by, business = [], [], []
    for rel in rels:
        supporting, dependent = rel.get("supporting_service") or {}, rel.get("dependent_service") or {}
        if dependent.get("id") == service_id:
            depends_on.append(names.get(supporting.get("id"), supporting.get("id")))
        elif "business" in (dependent.get("type") or ""):
            business.append(names.get(dependent.get("id"), dependent.get("id")))
        else:
            depended_on_by.append(names.get(dependent.get("id"), dependent.get("id")))

    return out | {
        "depends_on": depends_on,
        "depended_on_by": depended_on_by,
        "business_services_impacted": business,
        "dependencies_truncated": truncated,
    }


# ------------------------------------------------------------ shared pieces


def _capped(items: list[Any], limit: int) -> dict[str, Any]:
    """A list that may have been cut short, and whether it was."""
    return {"items": items[:limit], "truncated": len(items) > limit}


def _newest(items: list[Any], limit: int) -> dict[str, Any]:
    """The last `limit` of an oldest-first list, and whether older ones were dropped."""
    return {"items": items[-limit:], "truncated": len(items) > limit}


def _text(value: Any) -> Any:
    """Long human-written text, cut with a visible marker."""
    if isinstance(value, str) and len(value) > MAX_TEXT_CHARS:
        return value[:MAX_TEXT_CHARS] + f"… [truncated, {len(value)} chars total]"
    return value


def _events(log: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Log entries oldest first, with same-timestamp entries in their real order."""
    return sorted(_oldest_first(log), key=lambda e: to_utc(e.get("created_at")) or "")


def _short_type(entry: dict[str, Any]) -> str:
    return (entry.get("type") or "").removesuffix("_log_entry")


def _policy(policy: dict[str, Any], ack_timeout: Any) -> dict[str, Any]:
    """The escalation policy as PagerDuty defines it: levels, delays, targets, repeats."""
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


def _status_updates(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"at": to_utc(e.get("created_at")), "by": (e.get("agent") or {}).get("summary"), "message": _text(e.get("message"))}
        for e in events
        if _short_type(e) == "status_update" and e.get("message")
    ]


def _notes(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (
            {"at": to_utc(n.get("created_at")), "by": (n.get("user") or {}).get("summary"), "content": _text(n.get("content"))}
            for n in notes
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
        elif path and path not in details:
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
    d = _gather(client, incident)
    missing: dict[str, str] = d["unavailable"]
    inc = d["incident"]
    summary = _incident_summary(inc, now)
    follow_ups: list[str] = []

    def unavailable(section: str) -> dict[str, str] | None:
        return {"unavailable": missing[section]} if section in missing else None

    service = d.get("service")
    service_missing = unavailable("service")

    # ---- log: fetched one past the cap, so "exactly MAX_LOG_ENTRIES" counts as complete.
    raw_log = d.get("log")
    log_complete = raw_log is not None and len(raw_log) <= MAX_LOG_ENTRIES
    log = (raw_log or [])[:MAX_LOG_ENTRIES]
    events = _events(log)
    if raw_log is not None and not log_complete:
        follow_ups.append(PARTIAL_LOG)

    def from_log(build: Callable[[list[dict[str, Any]]], list[Any]], newest: int | None = None) -> Any:
        """A list read from the log: unavailable if it failed, truncated if the log was partial
        or (with `newest`) only the newest entries are kept."""
        if unavailable("log"):
            return unavailable("log")
        items = build(events)
        if newest is None:
            return {"items": items, "truncated": not log_complete}
        kept = _newest(items, newest)
        return kept | {"truncated": kept["truncated"] or not log_complete}

    def from_full_log(build: Callable[[list[dict[str, Any]]], Any]) -> Any:
        """A value that is only right if every log entry was read."""
        if raw_log is None:
            return unavailable("log")
        return build(events) if log_complete else {"unavailable": PARTIAL_LOG}

    def first_ack_seconds(evts: list[dict[str, Any]]) -> int | None:
        first = next((e for e in evts if _short_type(e) == "acknowledge"), None)
        return seconds_between(inc.get("created_at"), (first or {}).get("created_at"))  # None = never acknowledged

    # ---- alerts: errors and stack traces found in the trigger and alert payloads.
    raw_alerts = d.get("alerts")
    alerts = (raw_alerts or [])[:MAX_ALERTS]
    alert_total = (inc.get("alert_counts") or {}).get("all")
    alerts_truncated = raw_alerts is not None and len(raw_alerts) > MAX_ALERTS
    if alerts_truncated:
        follow_ups.append(
            f"Only the first {MAX_ALERTS} alerts were read and searched for errors and stack traces: "
            "get_alert_details returns more."
        )

    traces: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    details: dict[str, Any] = {}
    trigger = _trigger(inc)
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
    errors = _dedupe(errors, "message")
    stack_traces = _capped(traces, MAX_STACK_TRACES)
    error_list = _capped(errors, MAX_ERRORS)
    key_details = {"items": dict(list(details.items())[:MAX_KEY_DETAILS]), "truncated": len(details) > MAX_KEY_DETAILS}
    if stack_traces["truncated"] or error_list["truncated"] or key_details["truncated"]:
        follow_ups.append("More errors, stack traces or payload fields were found than shown: get_alert_details returns full payloads.")

    links = list((trigger or {}).get("links") or [])
    for a in alerts:
        links += _alert(a, 0).get("links", [])
    links = _dedupe([{"text": "PagerDuty incident", "href": summary["url"]}] + links, "href")
    if inc.get("conference_bridge"):
        links.append({"text": "Conference bridge", "href": str(inc["conference_bridge"])})

    # ---- changes
    def with_offset(change: dict[str, Any]) -> dict[str, Any]:
        gap = seconds_between(change.get("at"), inc.get("created_at"))
        return change | ({"seconds_before_incident_created": gap} if gap is not None else {})

    related_changes = d.get("related_changes") or {}
    service_changes = d.get("service_changes") or []

    related_incidents = d.get("related_incidents") or {}
    others = [i for i in d.get("open_incidents") or [] if i["id"] != inc["id"]]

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
            "seconds_since_created": summary["seconds_since_created"],
            "seconds_to_resolve": summary["seconds_to_resolve"],
            "seconds_to_first_acknowledge": from_full_log(first_ack_seconds),
            "escalation_count": from_full_log(lambda evts: sum(1 for e in evts if _short_type(e) == "escalate")),
            "alert_counts": inc.get("alert_counts"),
            "url": summary["url"],
        },
        "responders": {
            "assigned_to": summary["assigned_to"],
            "acknowledged_by": summary["acknowledged_by"],
            # PagerDuty clears assignments and acknowledgements when an incident is
            # resolved; the log's assign and acknowledge entries still have them.
            "notified": from_log(lambda _: _notified(log), newest=MAX_NOTIFIED),
            "assignment_events": from_log(
                lambda evts: [
                    {"at": to_utc(e.get("created_at")), "assignees": [a.get("summary") for a in e.get("assignees") or []]}
                    for e in evts
                    if _short_type(e) == "assign"
                ]
            ),
            "acknowledge_events": from_log(
                lambda evts: [
                    {"at": to_utc(e.get("created_at")), "by": (e.get("agent") or {}).get("summary")}
                    for e in evts
                    if _short_type(e) == "acknowledge"
                ]
            ),
        },
        "escalation_policy": unavailable("policy")
        or _policy(d["policy"], service_missing or service["acknowledgement_timeout"]),
        "on_call_now": unavailable("oncall") or d["oncall"],
        "failure": {
            "service": (_ref(inc.get("service")) or {}) | {"description": service_missing or service["description"]},
            "sources": sources,
            "trigger": trigger,
            "alerts_searched": unavailable("alerts") or len(alerts),
            "errors": error_list,
            "stack_traces": stack_traces,
            "key_details": key_details,
        },
        "alerts": unavailable("alerts")
        or {
            "items": [
                {k: v for k, v in _alert(a, 0).items() if k not in ("details", "links")}
                | ({"dedup_key": a["alert_key"]} if a.get("alert_key") else {})
                for a in alerts
            ],
            "truncated": alerts_truncated,
            **({"total": alert_total} if alert_total is not None else {}),
        },
        "changes": {
            "linked_to_incident": unavailable("related_changes")
            or {
                "items": [with_offset(_change_event(c)) for c in related_changes.get("change_events") or []],
                "truncated": bool(related_changes.get("more")),
            },
            "on_service_in_24h_before_incident": unavailable("service_changes")
            or {
                "items": sorted(
                    (with_offset(_change_event(c)) for c in service_changes[:MAX_CHANGES]),
                    key=lambda c: c.get("at") or "",
                    reverse=True,
                ),
                "truncated": len(service_changes) > MAX_CHANGES,
            },
        },
        "dependencies": service_missing
        or {
            "alert_sources": service["alert_sources"],
            "depends_on": service["depends_on"],
            "depended_on_by": service["depended_on_by"],
            "business_services_impacted": service["business_services_impacted"],
            "truncated": service["dependencies_truncated"],
        },
        "correlation": {
            "related_by_pagerduty": unavailable("related_incidents")
            or {
                "items": [
                    {"id": (r.get("incident") or {}).get("id"), "title": (r.get("incident") or {}).get("title")}
                    for r in related_incidents.get("related_incidents") or []
                ],
                "truncated": bool(related_incidents.get("more")),
            },
            "other_open_incidents": unavailable("open_incidents")
            or _capped(
                [
                    {k: v for k, v in _incident_summary(i, now).items() if k in ("number", "title", "service", "status", "urgency", "created_at", "seconds_since_created")}
                    for i in others
                ],
                MAX_OTHER_OPEN,
            ),
        },
        "investigation_so_far": {
            "notes": unavailable("notes") or _newest(_notes(d["notes"]), MAX_NOTES) | {"total": len(d["notes"])},
            "status_updates": from_log(_status_updates, newest=MAX_STATUS_UPDATES),
            "timeline": from_log(
                lambda evts: [{k: v for k, v in _log_event(e).items() if k != "via"} for e in evts if _short_type(e) in _TECHNICAL_EVENTS]
            ),
        },
        "links": links,
        "unavailable": missing,
        "follow_ups": list(dict.fromkeys(follow_ups)),
    }
    return report
