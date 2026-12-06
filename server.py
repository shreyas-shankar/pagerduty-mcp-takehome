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

from pagerduty_mcp import tools
from pagerduty_mcp.client import PagerDutyClient, PagerDutyError

# stdout is the MCP stdio channel: all logging must go to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

mcp = MCPServer(
    "pagerduty",
    instructions=(
        "Read-only access to a PagerDuty account: services, who is on call, and incidents. "
        "Always answer from tool results; never guess names, contact details or statuses. "
        "Services can be referred to by name. If a service name is ambiguous or unknown, "
        "the tool returns the candidates: ask the user to pick one."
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
    """Everything needed to start investigating one incident.

    `incident` is the incident number (e.g. "6" or "#6") or its ID. Returns the
    incident's status, urgency, priority, service, assignees and acknowledgements;
    its alerts (with source and trimmed details); responder notes; a timeline of
    what has happened so far; and who is currently on call for it, with contact methods.
    """
    return tools.get_incident_context(get_client(), incident)


if __name__ == "__main__":
    mcp.run()
