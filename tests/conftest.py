"""Shared fixtures: a PagerDutyClient whose HTTP calls are intercepted by respx,
plus small builders for PagerDuty-shaped JSON (only the fields our code reads)."""

import pytest
import respx

from pagerduty_mcp.client import PagerDutyClient

BASE = "https://api.pagerduty.com"


@pytest.fixture
def api():
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        yield router


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def client(api, sleeps):
    c = PagerDutyClient("test-token", sleep=sleeps.append)
    yield c
    c.close()


def service(id="PSVC001", name="Checkout", ep_id="PEP0001", ep_name="Checkout EP"):
    return {
        "id": id,
        "name": name,
        "status": "active",
        "escalation_policy": {"id": ep_id, "type": "escalation_policy_reference", "summary": ep_name},
    }


def contact(kind, address, country_code=None):
    cm = {"type": f"{kind}_contact_method", "address": address}
    if country_code:
        cm["country_code"] = country_code
    return cm


def user(id, name, contact_methods=None, email=None):
    return {
        "id": id,
        "name": name,
        "email": email or f"{name.lower().replace(' ', '.')}@example.com",
        "time_zone": "America/Los_Angeles",
        "contact_methods": contact_methods or [],
    }


def oncall(u, level, schedule=None, end=None):
    return {
        "user": u,
        "escalation_level": level,
        "escalation_policy": {"id": "PEP0001", "summary": "Checkout EP"},
        "schedule": {"id": "PSCHED1", "summary": schedule} if schedule else None,
        "start": None,
        "end": end,
    }


def incident(id="PINC001", number=1, title="Checkout is down", status="triggered", urgency="high", **extra):
    inc = {
        "id": id,
        "incident_number": number,
        "title": title,
        "description": title,
        "status": status,
        "urgency": urgency,
        "priority": None,
        "service": {"id": "PSVC001", "summary": "Checkout"},
        "escalation_policy": {"id": "PEP0001", "summary": "Checkout EP"},
        "teams": [],
        "created_at": "2026-01-01T00:00:00Z",
        "assignments": [],
        "acknowledgements": [],
        "html_url": f"https://example.pagerduty.com/incidents/{id}",
    }
    inc.update(extra)
    return inc


def page(key, items, more=False):
    return {key: items, "more": more, "limit": 100, "offset": 0}


def not_a_service_id(api, *names):
    """A single-word service name is tried as an ID first: PagerDuty answers 404."""
    for name in names:
        api.get(f"/services/{name}").respond(404, json={"error": {"message": "Not Found"}})
