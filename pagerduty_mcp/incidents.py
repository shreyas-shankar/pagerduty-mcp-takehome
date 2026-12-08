"""Incident follow-up tools and the helpers the reports (reports.py) share.

- get_incident_timeline: every log entry, oldest first
- get_alert_details: untrimmed alert payloads

They are separate tools so the incident report stays small; the report's
`follow_ups` tell the agent when to use them.
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .client import NotFoundError, PagerDutyClient, PagerDutyError
from .tools import ToolInputError, to_utc

log = logging.getLogger(__name__)

MAX_LOG_ENTRIES = 100  # log entries fetched for a report
MAX_DETAIL_CHARS = 1500  # trigger details in a report
MAX_FULL_DETAIL_CHARS = 20000  # per alert in get_alert_details
PARALLELISM = 6

# An incident number ("6", "#6") or a PagerDuty ID: anything else is refused
# before it reaches a URL path (e.g. "../users").
_INCIDENT_REF = re.compile(r"^(#?\d+|[A-Za-z0-9]+)$")
_ID = re.compile(r"^[A-Za-z0-9]+$")

# Add-on features (change events, related incidents) answer 402 "not entitled" or 404 on
# accounts without them. That is "not available", not a failure worth flagging.
_NOT_AVAILABLE = {402, 404}

# ---------------------------------------------------------------- helpers


def fetch_incident(client: PagerDutyClient, incident: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Get an incident by number ("6", "#6") or ID."""
    raw = str(incident or "").strip()
    if not raw:
        raise ToolInputError("An incident number (e.g. 6) or ID is required.")
    if not _INCIDENT_REF.match(raw):
        raise ToolInputError(
            f"'{incident}' is not an incident number (e.g. 6 or #6) or a PagerDuty incident ID. "
            "Use list_incidents to find it."
        )
    ref = raw.lstrip("#")
    try:
        inc = client.get_object(f"/incidents/{ref}", "incident", params)
    except NotFoundError:
        raise ToolInputError(
            f"No incident '{incident}' found. Use list_incidents to find the incident number or ID."
        ) from None
    if not inc.get("id"):
        raise PagerDutyError(f"PagerDuty's response for incident '{incident}' has no ID.")
    return inc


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
        out.append(
            {
                "at": to_utc(e.get("created_at")),
                "who": (e.get("user") or {}).get("summary"),
                "summary": e.get("summary"),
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


def not_available_reason(what: str, exc: PagerDutyError) -> str:
    return f"{what} is not available on this PagerDuty account ({exc.status_code})."


class _Sections:
    """Run independent requests in parallel; record failures instead of raising.

    A section that fails is recorded in `unavailable` (name -> reason), so the
    report can say "unknown" rather than show an empty value. That includes an
    unexpected exception (a bug, or a response shape we didn't foresee): one
    section's failure must not cost the user the whole report. Its traceback is
    logged so the bug is still visible.
    """

    def __init__(self, workers: int = PARALLELISM):
        self._pool = ThreadPoolExecutor(max_workers=workers)
        self._futures: dict[str, Any] = {}
        self._optional: set[str] = set()
        self.unavailable: dict[str, str] = {}

    def submit(self, name: str, fn: Callable[[], Any], optional: bool = False) -> None:
        self._futures[name] = self._pool.submit(fn)
        if optional:
            self._optional.add(name)

    def result(self, name: str) -> Any:
        try:
            return self._futures[name].result()
        except PagerDutyError as exc:
            if name in self._optional and exc.status_code in _NOT_AVAILABLE:
                self.unavailable[name] = not_available_reason(name, exc)  # add-on not enabled
            else:
                self.unavailable[name] = f"Could not load {name}: {exc}"
            return None
        except Exception as exc:  # noqa: BLE001 - deliberately contained, see the class docstring
            log.exception("Unexpected error loading the %s section", name)
            self.unavailable[name] = f"Could not load {name}: unexpected {type(exc).__name__} ({exc})."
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
        if not _ID.match(alert_id.strip()):
            raise ToolInputError(f"'{alert_id}' is not a PagerDuty alert ID. Call get_alert_details without alert_id to list them.")
        try:
            alerts = [client.get_object(f"/incidents/{inc_id}/alerts/{alert_id.strip()}", "alert")]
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
            "PagerDuty returned no alerts for this incident. "
            "Its trigger details are in failure.trigger of get_engineering_report."
        )
    return result
