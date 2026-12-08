# PagerDuty MCP server

A small, read-only MCP server that answers two questions about a PagerDuty account:
**who is on call** for a service, and **what is going on** with an incident.

## Tools

| Tool | Answers |
| --- | --- |
| `list_services` | Which services exist (optionally filtered by name)? |
| `get_oncall` | Who is on call right now for a service, by escalation level, with contact methods? |
| `list_incidents` | Which incidents are open (or resolved), filtered by service, status, urgency? |
| `get_engineering_report` | Everything needed to start on one incident: status and timings, responders, escalation policy, who is on call, errors and stack traces from alert payloads, recent changes on the service, dependencies, related incidents, notes and links. |
| `get_incident_timeline` | Drill-down: every log entry on the incident, oldest first. |
| `get_alert_details` | Drill-down: full, untrimmed alert payloads. |

`get_engineering_report` is the one incident-context tool. It trims what it returns, and its
`follow_ups` field names the drill-down tool to call when something was cut short (a partial
log, a truncated stack trace).

Services can be named rather than referred to by ID, and incidents by number. Any single word
is tried as a service ID first and then searched for as a name. An unknown or ambiguous name
returns the candidates, so the agent can ask the user which one they meant. An incident must be a
number (`6`, `#6`) or an alphanumeric ID: anything else, such as `../users`, is refused before
any request is made.

The tools return PagerDuty data only: they do not rank causes, predict escalations or suggest
next steps. The only calculations are exact differences between timestamps, in whole seconds.

### Empty, unknown and cut short are never confused

An agent answering "has anyone acknowledged it?" must not mistake a failed request for "no".
The incident report follows three rules:

- **Empty is empty.** A list PagerDuty returned empty stays `[]` (`acknowledged_by: []` means
  nobody has acknowledged it). A value that doesn't apply is `null`.
- **Unknown is marked.** A value that could not be loaded (a request failed, an add-on is not
  on the account, the incident log is longer than was fetched) is `{"unavailable": "<reason>"}`
  where the value would be. The top-level `unavailable` lists every such section.
- **Cut short is flagged.** Every list that can be capped (alerts, errors, stack traces, payload
  fields, change events, dependencies, other open incidents, log-based lists) is
  `{"items": [...], "truncated": bool}`. `truncated` is exact: lists are fetched one past
  their cap (as `list_incidents` does) or read PagerDuty's own `more` flag.

### Failing safely

- **Clear errors.** HTTP errors, non-JSON responses and responses missing the expected object
  become a `PagerDutyError` with a message the agent can relay, never a bare `KeyError`.
- **A time limit per tool call.** Every call has 25 seconds overall, retries included. A request
  or a retry wait that would run past it gives up instead. In the incident report, a section
  that runs out of time is `unavailable` and the rest still returns.
- **Bounded size.** The report keeps the newest 20 notes, 10 status updates and 20 notifications,
  and cuts long text with a visible `[truncated, N chars total]` marker. Each list says when
  older entries were dropped.

## Left out

Two tools were set aside to keep the set focused:

- **Executive overview** (the same incident, reshaped for a manager). The engineering report
  already contains status, impact and responders, and the agent can summarise it for a
  different audience without a second tool.
- **Similar past incidents.** Its best data source (PagerDuty's past-incidents API) needs
  the AIOps add-on, and "recent incidents on the same service" is already available from
  `list_incidents`.

## Running

Python 3.10+:

```bash
pip install -r requirements.txt
```

```bash
npx @modelcontextprotocol/inspector -e PAGERDUTY_API_TOKEN=<your_token> python server.py
```

To use it from an MCP client (Claude Code, Claude Desktop, Cursor), configure the client to
run `python server.py` with `PAGERDUTY_API_TOKEN` set in its environment.

## Tests

```bash
pip install -r requirements-dev.txt
```

```bash
python -m pytest
```

The tests mock the PagerDuty API, so they need no token.

`tests/test_live.py` checks our reading of the API against a real account. It only reads data,
and it is skipped unless `PAGERDUTY_API_TOKEN` is set:

```bash
PAGERDUTY_API_TOKEN=<your_token> python -m pytest tests/test_live.py
```
