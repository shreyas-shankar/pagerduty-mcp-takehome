"""Incident investigation tools.

- get_incident_context: the "first look" an engineer or agent needs to start
  investigating one incident, gathered from ~8 PagerDuty endpoints in parallel.
- get_incident_timeline, get_alert_details, find_similar_incidents: follow-ups
  for when the first look isn't enough. They are separate tools so the first
  look stays small; get_incident_context tells the agent when to use them.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

from .client import NotFoundError, PagerDutyClient, PagerDutyError
from .tools import ToolInputError, _incident_summary, _oncall_for_policy, _ref, humanize_age, to_utc

MAX_ALERTS = 20
MAX_LOG_ENTRIES = 100  # log entries fetched for the first look
MAX_TIMELINE = 40  # events shown in the condensed timeline
MAX_DETAIL_CHARS = 1500  # per alert / trigger payload in the first look
MAX_FULL_DETAIL_CHARS = 20000  # per alert in get_alert_details
MAX_CHANGES = 10
MAX_BUSINESS_SERVICES = 5
PARALLELISM = 6

# Add-on features (AIOps, change events) answer 402 "not entitled" or 404 on
# accounts without them. That is "not available", not a failure worth flagging.
_NOT_AVAILABLE = {402, 404}

SIMILAR_INCIDENTS_FOLLOW_UP = (
    "Ask the user: 'Do you want to see similar past incidents?' "
    "If they say yes, call find_similar_incidents with this incident."
)


# ---------------------------------------------------------------- helpers


def fetch_incident(client: PagerDutyClient, incident: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Get an incident by number ("6", "#6") or ID."""
    ref = str(incident or "").strip().lstrip("#")
    if not ref:
        raise ToolInputError("An incident number (e.g. 6) or ID is required.")
    try:
        return client.get(f"/incidents/{ref}", params)["incident"]
    except NotFoundError:
        raise ToolInputError(
            f"No incident '{incident}' found. Use list_incidents to find the incident number or ID."
        ) from None


def _trim(value: Any, limit: int) -> Any:
    """Return `value` unchanged if small, else a truncated JSON/text rendering."""
    if value in (None, "", {}, []):
        return None
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    if len(text) <= limit:
        return value
    return text[:limit] + f"... [truncated, {len(text)} chars total]"


def _links(contexts: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Alert/trigger `contexts` often hold runbook and dashboard links."""
    return [
        {"text": c.get("text") or c.get("alt") or c.get("href"), "href": c["href"]}
        for c in contexts or []
        if c.get("href")
    ]


def _alert(alert: dict[str, Any], detail_limit: int) -> dict[str, Any]:
    body = alert.get("body") or {}
    cef = body.get("cef_details") or {}
    out = {
        "id": alert.get("id"),
        "summary": alert.get("summary"),
        "status": alert.get("status"),
        "severity": alert.get("severity"),
        "created_at": to_utc(alert.get("created_at")),
        "source": cef.get("source_origin")
        or cef.get("source_component")
        or (alert.get("integration") or {}).get("summary"),
        "details": _trim(body.get("details") or cef.get("details"), detail_limit),
        "links": _links(body.get("contexts") or cef.get("contexts")),
    }
    return {k: v for k, v in out.items() if v not in (None, [])}


def _oldest_first(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Log entries arrive newest first. Reverse them before the (stable) sort by
    time, so events sharing a timestamp keep their real order (trigger before
    the assignment and priority change it caused)."""
    return list(reversed(entries))


_NOTIFIED_BY = re.compile(r"\bby ([\w\s-]+?)\.?$")


def _log_event(entry: dict[str, Any]) -> dict[str, Any]:
    event = {
        "at": to_utc(entry.get("created_at")),
        "event": (entry.get("type") or "").removesuffix("_log_entry"),
        "summary": entry.get("summary"),
        "by": (entry.get("agent") or {}).get("summary"),
        "via": (entry.get("channel") or {}).get("type"),
    }
    if entry.get("user"):  # notify entries: who was notified
        event["to"] = entry["user"].get("summary")
    return {k: v for k, v in event.items() if v is not None}


def _notified(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Who PagerDuty has notified, and how ("Notified Kyle Martinez by phone.")."""
    out = []
    for e in _oldest_first(entries):
        if e.get("type") != "notify_log_entry":
            continue
        match = _NOTIFIED_BY.search(e.get("summary") or "")
        out.append(
            {
                "at": to_utc(e.get("created_at")),
                "who": (e.get("user") or {}).get("summary"),
                "how": match.group(1).strip() if match else None,
            }
        )
    return sorted(out, key=lambda n: n["at"] or "")


def _condensed_timeline(entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Chronological key events; notifications are summarised in `responders.notified` instead."""
    events = sorted(
        (_log_event(e) for e in _oldest_first(entries) if e.get("type") != "notify_log_entry"),
        key=lambda e: e.get("at") or "",
    )
    if len(events) <= MAX_TIMELINE:
        return events, False
    # Keep how it started and the most recent activity.
    return events[:5] + events[-(MAX_TIMELINE - 5):], True


def _trigger(inc: dict[str, Any]) -> dict[str, Any] | None:
    """The original event that created the incident.

    For incidents created on the web or via the API without alerts, this is
    the only place the full description lives (`channel.details`).
    """
    entry = inc.get("first_trigger_log_entry") or {}
    channel = entry.get("channel") or {}
    if not channel:
        return None
    out = {
        "source": channel.get("type"),
        "summary": channel.get("summary") or channel.get("subject"),
        "details": _trim(channel.get("details") or channel.get("body"), MAX_DETAIL_CHARS),
        "client": channel.get("client"),
        "client_url": channel.get("client_url"),
        "links": _links(entry.get("contexts")),
    }
    return {k: v for k, v in out.items() if v not in (None, [])}


def _change_event(ce: dict[str, Any]) -> dict[str, Any]:
    out = {
        "at": to_utc(ce.get("timestamp")),
        "summary": ce.get("summary"),
        "source": (ce.get("integration") or {}).get("summary") or (ce.get("custom_details") or {}).get("source"),
        "links": [{"text": l.get("text") or l.get("href"), "href": l["href"]} for l in ce.get("links") or [] if l.get("href")],
    }
    return {k: v for k, v in out.items() if v not in (None, [])}


class _Sections:
    """Run independent requests in parallel; record failures instead of raising."""

    def __init__(self, workers: int = PARALLELISM):
        self._pool = ThreadPoolExecutor(max_workers=workers)
        self._futures: dict[str, Any] = {}
        self._optional: set[str] = set()
        self.warnings: list[str] = []

    def submit(self, name: str, fn: Callable[[], Any], optional: bool = False) -> None:
        self._futures[name] = self._pool.submit(fn)
        if optional:
            self._optional.add(name)

    def result(self, name: str) -> Any:
        try:
            return self._futures[name].result()
        except PagerDutyError as exc:
            if name in self._optional and exc.status_code in _NOT_AVAILABLE:
                return None  # add-on not enabled on this account
            self.warnings.append(f"Could not load {name}: {exc}")
            return None

    def close(self) -> None:
        self._pool.shutdown(wait=True)


# ------------------------------------------------------------------- tools


def get_incident_context(client: PagerDutyClient, incident: str, now: datetime | None = None) -> dict[str, Any]:
    inc = fetch_incident(client, incident, {"include[]": ["first_trigger_log_entries"]})
    inc_id = inc["id"]
    service_id = (inc.get("service") or {}).get("id")
    policy_id = (inc.get("escalation_policy") or {}).get("id")

    sections = _Sections()
    try:
        sections.submit(
            "alerts", lambda: client.paginate(f"/incidents/{inc_id}/alerts", "alerts", max_items=MAX_ALERTS + 1)
        )
        sections.submit("notes", lambda: client.get(f"/incidents/{inc_id}/notes").get("notes", []))
        sections.submit(
            "log entries",
            lambda: client.paginate(
                f"/incidents/{inc_id}/log_entries",
                "log_entries",
                {"include[]": ["channels"]},
                max_items=MAX_LOG_ENTRIES,
            ),
        )
        if policy_id:
            sections.submit("current on-call", lambda: _oncall_for_policy(client, policy_id))
        if service_id:
            sections.submit("service", lambda: _service_with_impact(client, service_id))
        sections.submit(
            "related changes",
            lambda: client.get(f"/incidents/{inc_id}/related_change_events").get("change_events", []),
            optional=True,
        )

        alerts = sections.result("alerts")
        notes = sections.result("notes")
        log = sections.result("log entries")
        on_call = sections.result("current on-call") if policy_id else None
        service = sections.result("service") if service_id else None
        changes = sections.result("related changes")
    finally:
        sections.close()

    summary = _incident_summary(inc, now)
    context: dict[str, Any] = {
        "incident": {
            "id": inc_id,
            "number": summary["number"],
            "title": summary["title"],
            "status": summary["status"],
            "urgency": summary["urgency"],
            "priority": summary["priority"],
            "type": (inc.get("incident_type") or {}).get("name"),
            "created_at": summary["created_at"],
            "age": summary["age"],
            "last_status_change_at": inc.get("last_status_change_at"),
            "resolved_at": inc.get("resolved_at"),
            "url": summary["url"],
            "conference_bridge": inc.get("conference_bridge"),
            "alert_counts": inc.get("alert_counts"),
        },
        "trigger": _trigger(inc),
        "service": service or _ref(inc.get("service")),
        "escalation_policy": _ref(inc.get("escalation_policy")),
        "teams": [t.get("summary") for t in inc.get("teams") or []],
        "responders": {
            "assigned_to": summary["assigned_to"],
            "acknowledged_by": summary["acknowledged_by"],
            "notified": _notified(log) if log is not None else None,
        },
    }

    follow_ups: list[str] = []
    if alerts is not None:
        context["alerts"] = [_alert(a, MAX_DETAIL_CHARS) for a in alerts[:MAX_ALERTS]]
        trimmed = any("[truncated" in str(a.get("details", "")) for a in context["alerts"])
        if len(alerts) > MAX_ALERTS or trimmed:
            follow_ups.append("Some alert data was cut short: get_alert_details returns full alert payloads.")
    if notes is not None:
        context["notes"] = sorted(
            (
                {"at": to_utc(n.get("created_at")), "by": (n.get("user") or {}).get("summary"), "content": n.get("content")}
                for n in notes
            ),
            key=lambda n: n["at"] or "",
        )
    if log is not None:
        context["timeline"], condensed = _condensed_timeline(log)
        if condensed or len(log) >= MAX_LOG_ENTRIES:
            follow_ups.append("The timeline is condensed: get_incident_timeline returns every event.")
    if changes:
        context["recent_changes"] = [_change_event(c) for c in changes[:MAX_CHANGES]]
    if on_call is not None:
        context["on_call_now"] = on_call
    follow_ups.append(SIMILAR_INCIDENTS_FOLLOW_UP)
    context["follow_ups"] = follow_ups
    if sections.warnings:
        context["warnings"] = sections.warnings

    context["incident"] = {k: v for k, v in context["incident"].items() if v is not None}
    context["responders"] = {k: v for k, v in context["responders"].items() if v is not None}
    return {k: v for k, v in context.items() if v not in (None, [], {})}


def _service_with_impact(client: PagerDutyClient, service_id: str) -> dict[str, Any]:
    svc = client.get(f"/services/{service_id}")["service"]
    out: dict[str, Any] = {"id": svc["id"], "name": svc.get("name"), "description": svc.get("description")}
    try:
        rels = client.get(f"/service_dependencies/technical_services/{service_id}").get("relationships", [])
    except PagerDutyError as exc:
        if exc.status_code in _NOT_AVAILABLE:
            rels = []
        else:
            raise
    # Business services that depend on this one = who/what is affected. The
    # relationship only carries IDs, so look the names up.
    names = []
    for rel in rels[:MAX_BUSINESS_SERVICES]:
        dep = rel.get("dependent_service") or {}
        if dep.get("id") == service_id or "business_service" not in (dep.get("type") or ""):
            continue
        try:
            names.append(client.get(f"/business_services/{dep['id']}")["business_service"]["name"])
        except PagerDutyError:
            names.append(dep["id"])
    if names:
        out["business_services_impacted"] = names
    return {k: v for k, v in out.items() if v is not None}


def get_incident_timeline(client: PagerDutyClient, incident: str, limit: int = 200) -> dict[str, Any]:
    inc = fetch_incident(client, incident)
    limit = max(1, min(limit, 1000))
    entries = client.paginate(
        f"/incidents/{inc['id']}/log_entries", "log_entries", {"include[]": ["channels"]}, max_items=limit + 1
    )
    truncated = len(entries) > limit
    # The API returns newest first; keep the newest `limit`, then show them in order.
    events = sorted((_log_event(e) for e in _oldest_first(entries[:limit])), key=lambda e: e.get("at") or "")
    return {
        "incident": {"id": inc["id"], "number": inc.get("incident_number"), "title": inc.get("title")},
        "count": len(events),
        "truncated": truncated,
        "events": events,
    }


def get_alert_details(client: PagerDutyClient, incident: str, alert_id: str | None = None, limit: int = 10) -> dict[str, Any]:
    inc = fetch_incident(client, incident)
    inc_id = inc["id"]
    if alert_id:
        try:
            alerts = [client.get(f"/incidents/{inc_id}/alerts/{alert_id}")["alert"]]
        except NotFoundError:
            raise ToolInputError(
                f"Incident {inc.get('incident_number')} has no alert '{alert_id}'. "
                "Call get_alert_details without alert_id to list its alerts."
            ) from None
        truncated = False
    else:
        limit = max(1, min(limit, 50))
        alerts = client.paginate(f"/incidents/{inc_id}/alerts", "alerts", max_items=limit + 1)
        truncated = len(alerts) > limit
        alerts = alerts[:limit]

    out = []
    for a in alerts:
        item = _alert(a, MAX_FULL_DETAIL_CHARS)
        item["alert_key"] = a.get("alert_key")
        item["resolved_at"] = to_utc(a.get("resolved_at"))
        item["integration"] = (a.get("integration") or {}).get("summary")
        cef = (a.get("body") or {}).get("cef_details")
        if cef:
            item["cef_details"] = _trim(cef, MAX_FULL_DETAIL_CHARS)
        out.append({k: v for k, v in item.items() if v not in (None, [])})
    result: dict[str, Any] = {
        "incident": {"id": inc_id, "number": inc.get("incident_number"), "title": inc.get("title")},
        "count": len(out),
        "truncated": truncated,
        "alerts": out,
    }
    if not out:
        result["note"] = (
            "This incident has no alerts (e.g. it was created manually). "
            "Its original details are in the `trigger` section of get_incident_context."
        )
    return result


def find_similar_incidents(
    client: PagerDutyClient, incident: str, limit: int = 5, now: datetime | None = None
) -> dict[str, Any]:
    inc = fetch_incident(client, incident)
    inc_id = inc["id"]
    service = inc.get("service") or {}
    limit = max(1, min(limit, 20))

    sections = _Sections(workers=3)
    try:
        sections.submit(
            "similar incidents (PagerDuty AIOps)",
            lambda: client.get(f"/incidents/{inc_id}/past_incidents", {"limit": limit}).get("past_incidents", []),
            optional=True,
        )
        sections.submit(
            "how often this happens (PagerDuty AIOps)",
            lambda: client.get(f"/incidents/{inc_id}/outlier_incident").get("outlier_incident"),
            optional=True,
        )
        sections.submit(
            "recent incidents on the service",
            lambda: client.paginate(
                "/incidents",
                "incidents",
                {
                    "service_ids[]": [service.get("id")],
                    "date_range": "all",
                    "sort_by": "created_at:desc",
                    "statuses[]": ["triggered", "acknowledged", "resolved"],
                },
                max_items=limit + 1,  # +1: the incident itself may be in the list
            ),
        )
        past = sections.result("similar incidents (PagerDuty AIOps)")
        outlier = sections.result("how often this happens (PagerDuty AIOps)")
        recent = sections.result("recent incidents on the service")
    finally:
        sections.close()

    result: dict[str, Any] = {
        "incident": {"id": inc_id, "number": inc.get("incident_number"), "title": inc.get("title"), "service": _ref(service)},
    }
    occurrence = ((outlier or {}).get("incident") or {}).get("occurrence")
    if occurrence:
        result["frequency"] = {
            "category": occurrence.get("category"),  # novel / rare / frequent
            "similar_count": occurrence.get("count"),
            "since": occurrence.get("since"),
            "until": occurrence.get("until"),
        }
    if past is not None:
        result["similar_by_pagerduty"] = [
            {
                "id": (p.get("incident") or {}).get("id"),
                "title": (p.get("incident") or {}).get("title") or (p.get("incident") or {}).get("summary"),
                "created_at": to_utc((p.get("incident") or {}).get("created_at")),
                "age": humanize_age((p.get("incident") or {}).get("created_at"), now),
                "score": p.get("score"),
            }
            for p in past
        ]
    if recent is not None:
        result["recent_on_same_service"] = [
            {k: v for k, v in _incident_summary(i, now).items() if k in ("id", "number", "title", "status", "urgency", "created_at", "age", "url")}
            for i in recent
            if i["id"] != inc_id
        ][:limit]
    if not result.get("similar_by_pagerduty") and not result.get("recent_on_same_service"):
        result["note"] = "No similar or earlier incidents found for this service."
    else:
        result["note"] = (
            "similar_by_pagerduty is PagerDuty's content-based match (needs the AIOps add-on); "
            "recent_on_same_service is simply the latest incidents on the same service."
        )
    if sections.warnings:
        result["warnings"] = sections.warnings
    return result
