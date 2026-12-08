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

from pagerduty_mcp import incidents, reports, tools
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
        "To investigate an incident, start with get_engineering_report and follow its `follow_ups`. "
        "After presenting it, ask the user whether they would like an executive overview, and whether "
        "they want to see similar past incidents. Only call get_executive_overview or "
        "find_similar_incidents if they say yes. If the user is a manager or executive, or asks about "
        "impact or status rather than technical cause, use get_executive_overview instead. "
        "When the user asks what to do next about an incident, answer from the `next_steps` of the "
        "report that fits them: get_engineering_report for someone responding to or debugging it, "
        "get_executive_overview for someone managing it or reporting on it. If you can't tell which, "
        "ask whether they are responding to the incident or managing it. Present the steps in order "
        "with their `why`; don't invent steps the data doesn't support. These tools are read-only: "
        "you can recommend acknowledging or resolving, but the user must do it in PagerDuty."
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
def get_engineering_report(incident: str) -> dict[str, Any]:
    """Technical report for an engineer finding the ROOT CAUSE of an incident. Use this first.

    `incident` is the incident number (e.g. "6" or "#6") or its ID. Returns:
    - headline: one-sentence technical summary (start your answer from it)
    - next_steps: ordered actions for a responder, each with `why` (the evidence) and
      sometimes a `link`. Use these to answer "what should I do next?"
    - responders: who it's assigned to, who acknowledged, who was paged (how and when)
    - escalation: the policy's levels, the current level, and whether/when PagerDuty
      will escalate on its own (`summary` says it in one sentence)
    - failure: the failing service and components/hosts, the original trigger details,
      error messages and STACK TRACES extracted from alert payloads, and other key details
    - alerts: each alert's summary, severity, source and dedup key
    - changes: deploys/config changes linked to the incident, and those on the service
      in the 24h before it started (with how long before)
    - dependencies: what the service depends on, what depends on it, alert sources
    - correlation: incidents PagerDuty considers related, and other open incidents right now
    - investigation_so_far: responder notes and a technical timeline
    - links (runbooks, dashboards, incident page) and escalate_to (on-call with contacts)
    - follow_ups: questions to ask the user next (executive overview, similar incidents)
    """
    return reports.get_engineering_report(get_client(), incident)


@mcp.tool()
@pd_errors_to_tool_errors
def get_executive_overview(incident: str) -> dict[str, Any]:
    """Non-technical overview of an incident for an executive or manager: impact, status, next steps.

    `incident` is the incident number (e.g. "6" or "#6") or its ID. Returns:
    - headline: one sentence covering severity, state and business impact
    - status: open/acknowledged/resolved, how long, time to acknowledge, who resolved it
    - impact: urgency, priority, affected service and business services, customer-facing or not
    - response: owners, who acknowledged, who was paged, escalations, teams, and
      escalation_outlook (whether PagerDuty will page anyone else on its own)
    - latest_update: the most recent stakeholder status update (or responder note)
    - key_events: milestones only
    - next_steps: concrete, rule-based actions (e.g. nobody has acknowledged; schedule a postmortem)
    Contains no stack traces or alert payloads; use get_engineering_report for those.
    """
    return reports.get_executive_overview(get_client(), incident)


@mcp.tool()
@pd_errors_to_tool_errors
def get_incident_timeline(incident: str, limit: int = 200) -> dict[str, Any]:
    """Every event on an incident, oldest first: triggers, notifications (who was paged, how),
    assignments, escalations, acknowledgements, priority changes, notes, status updates, resolution.

    Use when the timeline in get_engineering_report isn't enough, e.g. to explain
    why an acknowledgement took long or who was escalated to. `limit` caps the number of
    (most recent) events, 1-1000.
    """
    return incidents.get_incident_timeline(get_client(), incident, limit)


@mcp.tool()
@pd_errors_to_tool_errors
def get_alert_details(incident: str, alert_id: str | None = None, limit: int = 10) -> dict[str, Any]:
    """Full payloads of an incident's alerts: custom details, CEF fields, links (runbooks, dashboards).

    get_engineering_report summarises alerts; use this when you need the complete data.
    Pass `alert_id` (from get_alert_details without one) for one alert, or omit it to get up to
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
    service. `limit` is per list (1-20). The top few resolved matches include
    `how_it_was_resolved` (resolver, resolution notes, last status update): use it to
    suggest what fixed it last time.
    """
    return incidents.find_similar_incidents(get_client(), incident, limit)


if __name__ == "__main__":
    mcp.run()
