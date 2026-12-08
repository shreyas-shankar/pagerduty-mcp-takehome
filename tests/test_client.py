import httpx
import pytest

from pagerduty_mcp.client import NotFoundError, PagerDutyClient, PagerDutyError

from .conftest import page


def test_sends_auth_and_version_headers(api, client):
    route = api.get("/services").respond(json=page("services", []))
    client.get("/services")
    headers = route.calls.last.request.headers
    assert headers["Authorization"] == "Token token=test-token"
    assert headers["Accept"] == "application/vnd.pagerduty+json;version=2"


def test_paginate_follows_more_using_offset(api, client):
    route = api.get("/users").mock(
        side_effect=[
            httpx.Response(200, json=page("users", [{"id": "A"}, {"id": "B"}], more=True)),
            httpx.Response(200, json=page("users", [{"id": "C"}], more=False)),
        ]
    )
    users = client.paginate("/users", "users")
    assert [u["id"] for u in users] == ["A", "B", "C"]
    offsets = [call.request.url.params["offset"] for call in route.calls]
    assert offsets == ["0", "2"]


def test_paginate_stops_at_max_items(api, client):
    route = api.get("/incidents").respond(json=page("incidents", [{"id": "1"}, {"id": "2"}, {"id": "3"}], more=True))
    items = client.paginate("/incidents", "incidents", max_items=3)
    assert len(items) == 3
    assert route.call_count == 1
    assert route.calls.last.request.url.params["limit"] == "3"


def test_paginate_stops_on_an_empty_page_even_if_more_is_true(api, client):
    # Guards against looping forever on a misbehaving API.
    route = api.get("/users").respond(json=page("users", [], more=True))
    assert client.paginate("/users", "users") == []
    assert route.call_count == 1


def test_list_params_are_sent_as_repeated_keys(api, client):
    route = api.get("/incidents").respond(json=page("incidents", []))
    client.get("/incidents", {"statuses[]": ["triggered", "acknowledged"]})
    assert route.calls.last.request.url.params.get_list("statuses[]") == ["triggered", "acknowledged"]


# ------------------------------------------------------------ HTTP outcomes


def r(status, **kwargs):
    return httpx.Response(status, **kwargs)


OK = r(200, json={"ok": True})
RATE_LIMITED = {"error": {"message": "Rate Limit Exceeded"}}

# How each call is made: get, get_object (one object under a key) or paginate (a list under a key).
CALLS = {
    "get": lambda c: c.get("/x"),
    "get_object": lambda c: c.get_object("/x", "incident"),
    "paginate": lambda c: c.paginate("/x", "services"),
}


@pytest.mark.parametrize(
    "responses, call, error, status, waits",
    [
        pytest.param([r(429, headers={"ratelimit-reset": "7"}, json=RATE_LIMITED), OK], "get", None, None, [7.0], id="429 then ok"),
        pytest.param([r(429, headers={"ratelimit-reset": "600"}), OK], "get", None, None, [30.0], id="reset capped"),
        pytest.param([r(429, headers={"retry-after": "5"}), OK], "get", None, None, [5.0], id="Retry-After honoured"),
        pytest.param([r(429, json=RATE_LIMITED)] * 4, "get", (PagerDutyError, "rate limit"), 429, [1.0, 2.0, 4.0], id="429 exhausted"),
        pytest.param([r(503), OK], "get", None, None, [1.0], id="5xx retried"),
        pytest.param([httpx.ConnectError("boom")] * 4, "get", (PagerDutyError, "Could not reach PagerDuty"), None, [1.0, 2.0, 4.0], id="network error"),
        pytest.param([r(404, json={"error": {"message": "Not Found"}})], "get", (NotFoundError, "Not found"), 404, [], id="404 not retried"),
        pytest.param([r(401, json={"error": {"message": "Unauthorized"}})], "get", (PagerDutyError, "PAGERDUTY_API_TOKEN"), 401, [], id="401"),
        pytest.param(
            [r(400, json={"error": {"message": "Invalid Input Provided", "errors": ["Urgencies is invalid."]}})],
            "get", (PagerDutyError, "Urgencies is invalid"), 400, [], id="400 detail",
        ),
        pytest.param([r(400, json=["weird"])], "get", (PagerDutyError, r"failed \(400\)"), 400, [], id="odd error body"),
        pytest.param([r(200, text="<html>maintenance</html>")], "get", (PagerDutyError, "not JSON"), 200, [], id="non-JSON"),
        pytest.param([r(200, json=["not", "an", "object"])], "get", (PagerDutyError, "unexpected response"), 200, [], id="non-object"),
        pytest.param([r(200, json={"something_else": {}})], "get_object", (PagerDutyError, "has no 'incident'"), None, [], id="missing key"),
        pytest.param([r(200, json={"services": "oops", "more": False})], "paginate", (PagerDutyError, "has no 'services' list"), None, [], id="missing list"),
    ],
)
def test_http_outcomes(api, client, sleeps, responses, call, error, status, waits):
    """Each row: what PagerDuty answers, in order; the result or error; the retry waits taken."""
    api.get("/x").mock(side_effect=responses)
    if error is None:
        assert CALLS[call](client) == {"ok": True}
    else:
        cls, match = error
        with pytest.raises(cls, match=match) as exc:
            CALLS[call](client)
        if status is not None:
            assert exc.value.status_code == status
    assert sleeps == waits


# --------------------------------------------------------------- time limit


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def timed_client(api, clock):
    c = PagerDutyClient("test-token", sleep=clock.sleep, clock=clock)
    yield c
    c.close()


@pytest.mark.parametrize(
    "responses, limit, already_spent, match, waits, requests",
    [
        # A 30s rate-limit reset with 10s left: give up now with the real error, don't sleep.
        pytest.param([r(429, headers={"ratelimit-reset": "30"}, json=RATE_LIMITED)] * 4, 10, 0, "rate limit", [], 1, id="wait longer than time left"),
        # 1s wait taken; the next 2s wait would pass the 2.5s limit.
        pytest.param([r(503)] * 4, 2.5, 0, "server error", [1.0], 2, id="retries stop at the limit"),
        pytest.param([OK], 5, 6, "5s time limit", [], 0, id="no request after the limit"),
    ],
)
def test_time_limit(api, timed_client, clock, responses, limit, already_spent, match, waits, requests):
    route = api.get("/x").mock(side_effect=responses)
    bounded = timed_client.with_deadline(limit)
    clock.now += already_spent
    with pytest.raises(PagerDutyError, match=match):
        bounded.get("/x")
    assert clock.sleeps == waits
    assert route.call_count == requests


def test_the_request_timeout_is_cut_to_the_time_left(api, timed_client, clock):
    route = api.get("/services").respond(json=page("services", []))
    timed_client.with_deadline(4).get("/services")
    assert route.calls.last.request.extensions["timeout"]["read"] == 4
