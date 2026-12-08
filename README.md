# PagerDuty MCP server

A small, read-only [MCP](https://modelcontextprotocol.io) server that lets an LLM answer
questions about a PagerDuty account's on-call coverage and incidents, such as:

- "Who's on call for the Payments service right now?"
- "Are there any open high-urgency incidents, and has anyone acknowledged them?"
- "What do I need to know to start investigating incident #6?"

It gives the model six tools. Three answer the questions above: who is on call for a service
(names and email, phone and SMS contacts), which incidents are open, and a single report on
one incident with what an engineer needs to start investigating it. Three more help the model
find a service and drill into an incident's full log or alert payloads. The tools only read
from PagerDuty and return its data as it is. Interpreting that data is left to the model.

## Installation and use

### Requirements

- Python 3.10 or later
- A PagerDuty REST API key. A read-only key is enough.

### Install and connect with the setup script

On macOS or Linux, `setup.sh` does everything below in one step:

```bash
git clone <this repository>
```

```bash
cd pagerduty-mcp-takehome
```

```bash
./setup.sh
```

It checks for Python 3.10+, creates `.venv`, and installs the dependencies. Then it asks
whether to connect Claude Code or Claude Desktop, asks for your API token (input is hidden),
checks the token against PagerDuty, and registers the server:

- **Claude Code**: added with `claude mcp add` at user scope, so it is available in every project.
- **Claude Desktop**: added to `claude_desktop_config.json`. Other servers in the file are kept,
  the old file is backed up to `.bak`, and the new file is readable only by you, because it holds
  the token. Restart Claude Desktop afterwards.

It can also run without questions:

```bash
PAGERDUTY_API_TOKEN=<your_token> ./setup.sh --client claude-code
```

`--client` takes `claude-code`, `claude-desktop` or `none` (install only). `--dev` also
installs the test dependencies. `./setup.sh --help` lists every option. Running it again is
safe: it reuses `.venv` and replaces the existing `pagerduty` entry.

### Install and connect by hand

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

An MCP client starts the server for you as a local process and talks to it over stdio. Give
the client the **absolute** paths to the virtual environment's Python and to `server.py`, and
set `PAGERDUTY_API_TOKEN` in the server's environment. Replace `/path/to/pagerduty-mcp-takehome`
below with where you cloned the repository.

**Claude Code**

```bash
claude mcp add pagerduty --scope user -e PAGERDUTY_API_TOKEN=<your_token> -- /path/to/pagerduty-mcp-takehome/.venv/bin/python /path/to/pagerduty-mcp-takehome/server.py
```

**Claude Desktop**: add this to `claude_desktop_config.json` (on macOS, in
`~/Library/Application Support/Claude/`; on Windows, in `%APPDATA%\Claude\`), then restart
Claude Desktop:

```json
{
  "mcpServers": {
    "pagerduty": {
      "command": "/path/to/pagerduty-mcp-takehome/.venv/bin/python",
      "args": ["/path/to/pagerduty-mcp-takehome/server.py"],
      "env": { "PAGERDUTY_API_TOKEN": "<your_token>" }
    }
  }
}
```

Other MCP clients, such as Cursor, take the same command, arguments and environment variable.

### Connect to Gemini and ChatGPT

This server runs on your machine and talks over stdio. Google's and OpenAI's **command-line
tools** can start it the same way Claude Code does. Their **web and mobile apps** cannot: they
only connect to MCP servers hosted on the internet (see below). The commands here follow
each tool's MCP documentation; `setup.sh` does not cover them.

> **Note:** these Gemini and ChatGPT instructions have not been tested. They are taken from
> Google's and OpenAI's documentation. Of the clients in this README, Claude Code and Claude
> Desktop have been connected to this server and tested.

**Gemini CLI** ([MCP docs](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md)):

```bash
gemini mcp add --scope user -e PAGERDUTY_API_TOKEN=<your_token> pagerduty /path/to/pagerduty-mcp-takehome/.venv/bin/python /path/to/pagerduty-mcp-takehome/server.py
```

Or add it to `~/.gemini/settings.json` yourself:

```json
{
  "mcpServers": {
    "pagerduty": {
      "command": "/path/to/pagerduty-mcp-takehome/.venv/bin/python",
      "args": ["/path/to/pagerduty-mcp-takehome/server.py"],
      "env": { "PAGERDUTY_API_TOKEN": "$PAGERDUTY_API_TOKEN" }
    }
  }
}
```

`$PAGERDUTY_API_TOKEN` is read from your shell when Gemini CLI starts, so the token stays out of
the file. Gemini CLI doesn't pass variables named like `*TOKEN*` to servers unless they are
listed in `env`, as here. Run `/mcp` in a Gemini CLI session to check the server is connected.

**OpenAI Codex CLI** ([MCP docs](https://developers.openai.com/codex/mcp)):

```bash
codex mcp add pagerduty --env PAGERDUTY_API_TOKEN=<your_token> -- /path/to/pagerduty-mcp-takehome/.venv/bin/python /path/to/pagerduty-mcp-takehome/server.py
```

Or add it to `~/.codex/config.toml` yourself:

```toml
[mcp_servers.pagerduty]
command = "/path/to/pagerduty-mcp-takehome/.venv/bin/python"
args = ["/path/to/pagerduty-mcp-takehome/server.py"]

[mcp_servers.pagerduty.env]
PAGERDUTY_API_TOKEN = "<your_token>"
```

OpenAI's documentation says the ChatGPT desktop app and the Codex IDE extension share this
configuration with Codex CLI.

**The ChatGPT and Gemini web and mobile apps** add custom MCP servers by URL, and need a
server reachable over HTTPS using MCP's Streamable HTTP transport. This server doesn't offer
that yet. The MCP library it uses supports it (`mcp.run(transport="streamable-http")`), but
hosting it is more than a transport switch. The server holds a token that can read the whole
PagerDuty account, including people's phone numbers. Put on the internet without
authentication, it would give anyone with the URL that access. Supporting these apps safely
needs OAuth in front of the server, or a token per user, plus somewhere to host it.

**Without an LLM**: the [MCP Inspector](https://github.com/modelcontextprotocol/inspector)
(needs Node.js) lists the tools and lets you call them by hand:

```bash
npx @modelcontextprotocol/inspector -e PAGERDUTY_API_TOKEN=<your_token> .venv/bin/python server.py
```

### Use

Ask the model questions in plain language, like the ones at the top of this page. Services can
be named rather than given by ID, and incidents can be given by number (`6` or `#6`). If a
service name matches several services, or none, the model gets the candidates and asks you
which one you meant. The tools never change anything in PagerDuty: acknowledging, escalating
and resolving stay with you.

## How it works

```mermaid
flowchart LR
    user([You])

    subgraph machine["Your machine"]
        subgraph client["MCP client: Claude Code, Claude Desktop, Cursor"]
            llm["LLM"]
        end

        subgraph server["This MCP server: python server.py"]
            entry["server.py<br/>tool schemas, errors for the model,<br/>25 s limit per call"]

            subgraph tools["Tools"]
                direction LR
                t1["list_services"]
                t2["get_oncall"]
                t3["list_incidents"]
                t4["get_engineering_report"]
                t5["get_incident_timeline"]
                t6["get_alert_details"]
            end

            http["client.py: PagerDutyClient<br/>auth, pagination, retries"]
        end
    end

    subgraph pd["PagerDuty REST API"]
        services["/services<br/>/service_dependencies<br/>/business_services"]
        oncalls["/oncalls<br/>/escalation_policies"]
        incidents["/incidents<br/>alerts, notes, log_entries,<br/>related incidents and changes"]
    end

    user -- "asks a question" --> llm
    llm -- "MCP tool calls over stdio" --> entry
    entry --> tools
    tools --> http
    http -- "HTTPS, read-only" --> services
    http --> oncalls
    http --> incidents
```

Where each tool's code lives, and the PagerDuty endpoints it reads:

| Tool | Code | Reads |
| --- | --- | --- |
| `list_services` | `pagerduty_mcp/tools.py` | `/services` |
| `get_oncall` | `pagerduty_mcp/tools.py` | `/services`, `/oncalls` (users and contact methods included) |
| `list_incidents` | `pagerduty_mcp/tools.py` | `/incidents`, `/services` when filtering by service |
| `get_engineering_report` | `pagerduty_mcp/reports.py` | The incident and its alerts, notes, log entries, related incidents and change events; `/oncalls`; the escalation policy; the service, its dependencies and its recent change events; other open incidents. These run in parallel. |
| `get_incident_timeline` | `pagerduty_mcp/incidents.py` | `/incidents/:id/log_entries` |
| `get_alert_details` | `pagerduty_mcp/incidents.py` | `/incidents/:id/alerts` |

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
