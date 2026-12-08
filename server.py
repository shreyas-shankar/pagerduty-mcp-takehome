"""
PagerDuty MCP Server: on-call coverage and incident context.

Setup (Python 3.10+):
    pip install -r requirements.txt

Test with the MCP Inspector (requires Node.js):
    npx @modelcontextprotocol/inspector -e PAGERDUTY_API_TOKEN=<your_token> python server.py

Use with an MCP client (e.g. Claude Code, Claude Desktop, Cursor):
    Configure the client to run `python server.py` with PAGERDUTY_API_TOKEN
    set in the server's environment. The client launches the server for you.

This file only adapts the tool functions in `pagerduty_mcp/tools.py` to MCP:
argument types and docstrings become the tool schema and description the LLM
reads, and PagerDuty errors become `ToolError`s so their message reaches the
model (any other exception reaches it only as "Error executing tool").
"""

import functools
import logging
import os
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pagerduty_mcp import incidents, tools
from pagerduty_mcp.client import PagerDutyClient, PagerDutyError

# stdout is the MCP stdio channel: all logging must go to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

mcp = MCPServer(
    "pagerduty",
    instructions=(
        "Read-only access to a PagerDuty account: services, who is on call, and incidents. "
        "Always answer from tool results; never guess names, contact details or statuses. "
        "Services can be referred to by name. If a service name is ambiguous or unknown, "
        "the tool returns the candidates: ask the user to pick one. "
        "To investigate an incident, start with get_incident_context and follow its `follow_ups`. "
        "After presenting an incident's context, ask the user whether they want to see similar past "
        "incidents; only call find_similar_incidents if they say yes."
    ),
)

_client: PagerDutyClient | None = None


def get_client() -> PagerDutyClient:
    """Create the API client on first use, so a missing token is a clear tool error, not a crash at startup."""
    global _client
    if _client is None:
        token = os.environ.get("PAGERDUTY_API_TOKEN")
        if not token:
            raise ToolError("PAGERDUTY_API_TOKEN is not set in the MCP server's environment.")
        _client = PagerDutyClient(token)
    return _client


def pd_errors_to_tool_errors(fn):
    """Surface expected PagerDuty failures to the model with their message."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except PagerDutyError as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


@mcp.tool()
@pd_errors_to_tool_errors
def list_services(query: str = "") -> dict[str, Any]:
    """List PagerDuty services, optionally filtered by a case-insensitive name substring.

    Use this to discover service names, or to find the right service when the user's
    wording doesn't exactly match one. Returns each service's id, name, status and
    escalation policy.
    """
    return tools.list_services(get_client(), query)


@mcp.tool()
@pd_errors_to_tool_errors
def get_oncall(service: str) -> dict[str, Any]:
    """Who is on call RIGHT NOW for a service, with their contact methods.

    `service` may be a service name (e.g. "Widget Pro Beta") or ID. Returns the
    service's escalation policy and the on-call people grouped by escalation level
    (level 1 is paged first). Each person has first_name, last_name and
    contact_methods (email / phone / sms), plus when their on-call shift ends.
    If nobody is on call, a `note` says so.
    """
    return tools.get_oncall(get_client(), service)


@mcp.tool()
@pd_errors_to_tool_errors
def list_incidents(
    service: str | None = None,
    status: tools.IncidentStatus = "open",
    urgency: tools.Urgency | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """List incidents, newest first. By default only OPEN ones (triggered or acknowledged).

    Filters:
    - service: a service name or ID (optional)
    - status: "open" (default), "triggered" (not yet acknowledged), "acknowledged",
      "resolved", or "any"
    - urgency: "high" or "low" (optional)
    - limit: max incidents to return (1-100, default 25); `truncated` is true if there were more

    Each incident includes its number, title, service, urgency, priority, age, who it
    is assigned to, and `acknowledged_by` (empty list = nobody has acknowledged it).
    """
    return tools.list_incidents(get_client(), service, status, urgency, limit)


@mcp.tool()
@pd_errors_to_tool_errors
def get_incident_context(incident: str) -> dict[str, Any]:
    """Everything needed to START investigating one incident. Use this first.

    `incident` is the incident number (e.g. "6" or "#6") or its ID. Returns:
    - incident: status, urgency, priority, type, age, link, conference bridge
    - trigger: the original event that created it, including its full details
      (for manually created incidents this is the only description there is)
    - service: description and the business services it impacts
    - responders: assigned_to, acknowledged_by, and `notified` (who PagerDuty paged, how and when)
    - alerts (trimmed), notes, a condensed timeline, recent_changes (deploys linked to it, if any)
    - on_call_now: who to contact, by escalation level, with email/phone/SMS
    - follow_ups: what to do next. Always ask the user the similar-incidents question listed there.
    """
    return incidents.get_incident_context(get_client(), incident)


@mcp.tool()
@pd_errors_to_tool_errors
def get_incident_timeline(incident: str, limit: int = 200) -> dict[str, Any]:
    """Every event on an incident, oldest first: triggers, notifications (who was paged, how),
    assignments, escalations, acknowledgements, priority changes, notes, status updates, resolution.

    Use when the condensed timeline from get_incident_context isn't enough, e.g. to explain
    why an acknowledgement took long or who was escalated to. `limit` caps the number of
    (most recent) events, 1-1000.
    """
    return incidents.get_incident_timeline(get_client(), incident, limit)


@mcp.tool()
@pd_errors_to_tool_errors
def get_alert_details(incident: str, alert_id: str | None = None, limit: int = 10) -> dict[str, Any]:
    """Full payloads of an incident's alerts: custom details, CEF fields, links (runbooks, dashboards).

    get_incident_context trims alert details; use this when you need the complete data.
    Pass `alert_id` (from get_incident_context) for one alert, or omit it to get up to
    `limit` alerts (1-50).
    """
    return incidents.get_alert_details(get_client(), incident, alert_id, limit)


@mcp.tool()
@pd_errors_to_tool_errors
def find_similar_incidents(incident: str, limit: int = 5) -> dict[str, Any]:
    """Past incidents that resemble this one, to answer "has this happened before?".

    Only call this after the user has said they want to see similar past incidents.
    Returns PagerDuty's own similarity matches and how often this kind of incident occurs
    (when the account has PagerDuty AIOps), plus the most recent incidents on the same
    service. `limit` is per list (1-20).
    """
    return incidents.find_similar_incidents(get_client(), incident, limit)


if __name__ == "__main__":
    mcp.run()
