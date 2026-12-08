"""Optional checks against a real PagerDuty account: skipped unless PAGERDUTY_API_TOKEN is set.

Every other test runs against mocks built from our own reading of the API.
These catch the API answering differently from that reading, for example
`/oncalls` no longer expanding contact methods with `include[]=contact_methods`.
They only read data.

    PAGERDUTY_API_TOKEN=<token> python -m pytest tests/test_live.py
"""

import os

import pytest

from pagerduty_mcp import reports, tools
from pagerduty_mcp.client import PagerDutyClient

pytestmark = pytest.mark.skipif(not os.environ.get("PAGERDUTY_API_TOKEN"), reason="PAGERDUTY_API_TOKEN is not set")


@pytest.fixture(scope="module")
def live():
    client = PagerDutyClient(os.environ["PAGERDUTY_API_TOKEN"])
    yield client.with_deadline(120)
    client.close()


@pytest.fixture(scope="module")
def services(live):
    found = tools.list_services(live)["services"]
    if not found:
        pytest.skip("The account has no services.")
    return found


def test_services_have_the_fields_we_read(services):
    for s in services:
        assert s["id"] and s["name"]


def test_oncalls_expand_users_and_contact_methods(live, services):
    # Our on-call answer relies on one request returning full users with their contact methods.
    policy = live.get_object(f"/services/{services[0]['id']}", "service").get("escalation_policy") or {}
    if not policy.get("id"):
        pytest.skip("The first service has no escalation policy.")
    oncalls = live.paginate(
        "/oncalls", "oncalls", {"escalation_policy_ids[]": [policy["id"]], "include[]": ["users", "contact_methods"]}, max_items=20
    )
    if not oncalls:
        pytest.skip("Nobody is on call for the first service's escalation policy.")
    for oc in oncalls:
        assert isinstance(oc.get("escalation_level"), int)
        user = oc["user"]
        assert user.get("name"), "users are not expanded"
        for cm in user.get("contact_methods") or []:
            assert "address" in cm, "contact methods are references, not expanded"


def test_get_oncall_answers_for_a_real_service(live, services):
    answer = tools.get_oncall(live, services[0]["id"])
    assert answer["service"]["id"] == services[0]["id"]
    for level in answer["on_call"]:
        for person in level["users"]:
            assert set(person["contact_methods"]) == {"email", "phone", "sms"}


def test_engineering_report_for_a_real_incident(live):
    found = tools.list_incidents(live, status="any", limit=1)["incidents"]
    if not found:
        pytest.skip("The account has no incidents.")
    report = reports.get_engineering_report(live, str(found[0]["number"]))
    assert report["incident"]["number"] == found[0]["number"]
    assert isinstance(report["unavailable"], dict)
    # A section that failed to load (not one the account simply lacks) points at a shape we didn't expect.
    failed = {k: v for k, v in report["unavailable"].items() if v.startswith("Could not load")}
    assert not failed
