"""Incident follow-up tools and the helpers the reports (reports.py) share.

- get_incident_timeline: every log entry, oldest first
- get_alert_details: untrimmed alert payloads
- find_similar_incidents: "has this happened before?"

They are separate tools so the reports stay small; the reports' `follow_ups`
tell the agent when to use them.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

from .client import NotFoundError, PagerDutyClient, PagerDutyError
from .tools import ToolInputError, _incident_summary, _ref, humanize_age, to_utc

MAX_LOG_ENTRIES = 100  # log entries fetched for a report
MAX_DETAIL_CHARS = 1500  # trigger details in a report
MAX_FULL_DETAIL_CHARS = 20000  # per alert in get_alert_details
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
            "Its original details are in failure.trigger_details of get_engineering_report."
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
    _attach_past_fixes(client, result, sections.warnings)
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


MAX_PAST_FIXES = 3


def _attach_past_fixes(client: PagerDutyClient, result: dict[str, Any], warnings: list[str]) -> None:
    """Add `how_it_was_resolved` to the top few past incidents: "what fixed it last time?".

    PagerDuty's own matches come first, then resolved incidents on the same service.
    Each costs two requests (notes, log), run in parallel.
    """
    candidates = [i for i in result.get("similar_by_pagerduty") or [] if i.get("id")]
    candidates += [i for i in result.get("recent_on_same_service") or [] if i.get("status") == "resolved"]
    seen, picked = set(), []
    for item in candidates:
        if item["id"] not in seen:
            seen.add(item["id"])
            picked.append(item)
    picked = picked[:MAX_PAST_FIXES]
    if not picked:
        return

    sections = _Sections()
    try:
        for item in picked:
            iid = item["id"]
            sections.submit(f"notes for {iid}", lambda iid=iid: client.get(f"/incidents/{iid}/notes").get("notes", []))
            sections.submit(
                f"log for {iid}",
                lambda iid=iid: client.paginate(f"/incidents/{iid}/log_entries", "log_entries", max_items=100),
            )
        fetched = {item["id"]: (sections.result(f"notes for {item['id']}"), sections.result(f"log for {item['id']}")) for item in picked}
    finally:
        sections.close()
    warnings.extend(sections.warnings)

    for item in picked:
        notes, log = fetched[item["id"]]
        events = sorted(_oldest_first(log or []), key=lambda e: to_utc(e.get("created_at")) or "")
        resolve = next((e for e in reversed(events) if (e.get("type") or "").startswith("resolve")), None)
        ordered_notes = sorted(notes or [], key=lambda n: to_utc(n.get("created_at")) or "")
        # Prefer explicit resolution notes; otherwise the last few notes tell the story.
        resolution_notes = [n for n in ordered_notes if (n.get("content") or "").lower().startswith("resolution")]
        chosen = resolution_notes or ordered_notes[-3:]
        updates = [e.get("message") for e in events if e.get("type") == "status_update_log_entry" and e.get("message")]
        fix = {
            "resolved_by": ((resolve or {}).get("agent") or {}).get("summary"),
            "resolved_at": to_utc((resolve or {}).get("created_at")),
            "notes": [
                {"by": (n.get("user") or {}).get("summary"), "content": _trim(n.get("content"), 500)} for n in chosen
            ],
            "last_status_update": updates[-1] if updates else None,
        }
        fix = {k: v for k, v in fix.items() if v not in (None, [])}
        if fix:
            item["how_it_was_resolved"] = fix
