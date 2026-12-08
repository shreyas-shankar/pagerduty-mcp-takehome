"""Tool logic: turns PagerDuty API data into compact answers an agent can use.

These are plain functions that take a `PagerDutyClient`, so they can be tested
without MCP. `server.py` wraps them as MCP tools.

Design choices:
- Inputs are what a person or LLM naturally has: a service *name* (or ID), an
  incident *number* (or ID). Resolution happens here.
- Outputs are trimmed to the fields needed to answer questions, not raw API
  payloads, to keep the model's context small and its answers grounded.
- Expected failures (unknown service, ambiguous name, unknown incident) raise
  `ToolInputError` with a message that tells the model what to do next.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from .client import NotFoundError, PagerDutyClient, PagerDutyError

IncidentStatus = Literal["open", "triggered", "acknowledged", "resolved", "any"]
Urgency = Literal["high", "low"]

_STATUS_FILTERS: dict[str, list[str]] = {
    "open": ["triggered", "acknowledged"],
    "triggered": ["triggered"],
    "acknowledged": ["acknowledged"],
    "resolved": ["resolved"],
    "any": ["triggered", "acknowledged", "resolved"],
}
_SERVICE_ID_RE = re.compile(r"^P[A-Z0-9]{6}$")


class ToolInputError(PagerDutyError):
    """The caller asked for something that doesn't exist or is ambiguous."""


# ---------------------------------------------------------------- helpers


def split_name(full_name: str) -> tuple[str, str]:
    """Split a PagerDuty display name into (first, last).

    PagerDuty users have a single `name` field. We split on the first space:
    "Mary Ann Smith" -> ("Mary", "Ann Smith"). A single word goes entirely
    into the first name.
    """
    parts = (full_name or "").strip().split(None, 1)
    if not parts:
        return "", ""
    return parts[0], parts[1] if len(parts) > 1 else ""


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def to_utc(ts: str | None) -> str | None:
    """Normalise a PagerDuty timestamp to UTC ('...Z').

    Most endpoints return UTC, but some (e.g. incident notes) return the
    account's local offset. Mixed offsets confuse both sorting and the model.
    """
    parsed = _parse_ts(ts)
    if parsed is None:
        return None
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def humanize_duration(seconds: float) -> str:
    """3725 -> '1h 2m'; 90000 -> '1d 1h'; 45 -> '<1m'."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "<1m"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def seconds_between(start: str | None, end: str | None) -> float | None:
    a, b = _parse_ts(start), _parse_ts(end)
    if a is None or b is None:
        return None
    return (b - a).total_seconds()


def humanize_age(ts: str | None, now: datetime | None = None) -> str | None:
    """'2024-01-01T00:00:00Z' -> '3h 12m ago' style relative age."""
    start = _parse_ts(ts)
    if start is None:
        return None
    now = now or datetime.now(timezone.utc)
    return humanize_duration((now - start).total_seconds()) + " ago"


def _ref(obj: dict[str, Any] | None) -> dict[str, str] | None:
    """Collapse a PagerDuty reference object to {id, name}."""
    if not obj:
        return None
    return {"id": obj.get("id"), "name": obj.get("summary") or obj.get("name")}


def _contact_methods(user: dict[str, Any]) -> dict[str, list[str]]:
    """Group a user's (expanded) contact methods into email / phone / sms."""
    out: dict[str, list[str]] = {"email": [], "phone": [], "sms": []}
    for cm in user.get("contact_methods") or []:
        kind = (cm.get("type") or "").removesuffix("_reference").removesuffix("_contact_method")
        address = cm.get("address")
        if kind not in out or not address:
            continue  # push notifications etc., or an unexpanded reference
        if kind in ("phone", "sms") and cm.get("country_code"):
            address = f"+{cm['country_code']} {address}"
        if address not in out[kind]:
            out[kind].append(address)
    if not out["email"] and user.get("email"):
        out["email"].append(user["email"])  # fall back to the login email
    return out


def _person(user: dict[str, Any]) -> dict[str, Any]:
    first, last = split_name(user.get("name") or user.get("summary") or "")
    return {
        "id": user.get("id"),
        "first_name": first,
        "last_name": last,
        "contact_methods": _contact_methods(user),
        "time_zone": user.get("time_zone"),
    }


# ------------------------------------------------------- service resolution


def resolve_service(client: PagerDutyClient, service: str) -> dict[str, Any]:
    """Find exactly one service by ID, exact name, or unique partial name."""
    needle = (service or "").strip()
    if not needle:
        raise ToolInputError("A service name or ID is required. Use list_services to see available services.")

    if _SERVICE_ID_RE.match(needle):
        try:
            return client.get(f"/services/{needle}")["service"]
        except NotFoundError:
            pass  # might be a name that happens to look like an ID

    matches = client.paginate("/services", "services", {"query": needle})
    exact = [s for s in matches if s["name"].lower() == needle.lower()]
    if len(exact) == 1:
        return exact[0]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        names = [s["name"] for s in client.paginate("/services", "services", max_items=51)]
        listed = ", ".join(names[:50]) + (" (and more; use list_services to search)" if len(names) > 50 else "")
        raise ToolInputError(
            f"No service matches '{needle}'. Available services: {listed}. "
            "Ask the user which one they mean."
        )
    names = [s["name"] for s in matches]
    raise ToolInputError(
        f"'{needle}' matches {len(matches)} services: {', '.join(names)}. "
        "Call again with the exact name, or ask the user which one they mean."
    )


# -------------------------------------------------------------------- tools


def list_services(client: PagerDutyClient, query: str = "") -> dict[str, Any]:
    params = {"query": query} if query else {}
    services = client.paginate("/services", "services", params)
    return {
        "count": len(services),
        "services": [
            {
                "id": s["id"],
                "name": s["name"],
                "status": s.get("status"),
                "escalation_policy": (s.get("escalation_policy") or {}).get("summary"),
            }
            for s in services
        ],
    }


def _oncall_for_policy(client: PagerDutyClient, policy_id: str) -> list[dict[str, Any]]:
    """Who is on call right now for an escalation policy, grouped by level."""
    oncalls = client.paginate(
        "/oncalls",
        "oncalls",
        {
            "escalation_policy_ids[]": [policy_id],
            # One request returns full user objects *with* email/phone/SMS details.
            "include[]": ["users", "contact_methods"],
        },
    )
    levels: dict[int, dict[str, dict[str, Any]]] = {}
    for oc in oncalls:
        user = oc.get("user") or {}
        level = levels.setdefault(oc.get("escalation_level", 0), {})
        if user.get("id") in level:
            continue  # same person reachable via several rules/schedules at this level
        person = _person(user)
        person["on_call_until"] = oc.get("end")  # None = permanently on this policy
        if oc.get("schedule"):
            person["via_schedule"] = oc["schedule"].get("summary")
        level[user.get("id")] = person
    return [{"level": lvl, "users": list(users.values())} for lvl, users in sorted(levels.items())]


def get_oncall(client: PagerDutyClient, service: str) -> dict[str, Any]:
    svc = resolve_service(client, service)
    policy = svc.get("escalation_policy") or {}
    result: dict[str, Any] = {
        "service": {"id": svc["id"], "name": svc["name"]},
        "escalation_policy": _ref(policy),
        "on_call": _oncall_for_policy(client, policy["id"]) if policy.get("id") else [],
    }
    if not result["on_call"]:
        result["note"] = (
            "Nobody is currently on call for this service's escalation policy "
            "(e.g. its schedule has no one assigned right now). Incidents would not page anyone."
        )
    return result


def _incident_summary(inc: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    return {
        "id": inc["id"],
        "number": inc.get("incident_number"),
        "title": inc.get("title"),
        "status": inc.get("status"),
        "urgency": inc.get("urgency"),
        "priority": (inc.get("priority") or {}).get("summary"),
        "service": _ref(inc.get("service")),
        "created_at": inc.get("created_at"),
        "age": humanize_age(inc.get("created_at"), now),
        "assigned_to": [a["assignee"]["summary"] for a in inc.get("assignments") or [] if a.get("assignee")],
        "acknowledged_by": [
            {"name": a["acknowledger"].get("summary"), "at": a.get("at")}
            for a in inc.get("acknowledgements") or []
            if a.get("acknowledger")
        ],
        "url": inc.get("html_url"),
    }


def list_incidents(
    client: PagerDutyClient,
    service: str | None = None,
    status: IncidentStatus = "open",
    urgency: Urgency | None = None,
    limit: int = 25,
    now: datetime | None = None,
) -> dict[str, Any]:
    if status not in _STATUS_FILTERS:
        raise ToolInputError(f"status must be one of {', '.join(_STATUS_FILTERS)}")
    limit = max(1, min(limit, 100))
    params: dict[str, Any] = {
        "statuses[]": _STATUS_FILTERS[status],
        # Without this, /incidents silently returns only the last ~30 days,
        # so an older but still-open incident would be missed.
        "date_range": "all",
        "sort_by": "created_at:desc",
    }
    filters: dict[str, Any] = {"status": status}
    if urgency:
        params["urgencies[]"] = [urgency]
        filters["urgency"] = urgency
    if service:
        svc = resolve_service(client, service)
        params["service_ids[]"] = [svc["id"]]
        filters["service"] = svc["name"]

    # Fetch one extra so we can tell the model whether the list was cut short.
    incidents = client.paginate("/incidents", "incidents", params, max_items=limit + 1)
    truncated = len(incidents) > limit
    incidents = incidents[:limit]
    return {
        "filters": filters,
        "count": len(incidents),
        "truncated": truncated,
        "incidents": [_incident_summary(i, now) for i in incidents],
    }
