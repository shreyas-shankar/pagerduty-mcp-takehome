import httpx
import pytest

from pagerduty_mcp.client import NotFoundError, PagerDutyError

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


def test_list_params_are_sent_as_repeated_keys(api, client):
    route = api.get("/incidents").respond(json=page("incidents", []))
    client.get("/incidents", {"statuses[]": ["triggered", "acknowledged"]})
    assert route.calls.last.request.url.params.get_list("statuses[]") == ["triggered", "acknowledged"]


def test_429_waits_for_ratelimit_reset_then_retries(api, client, sleeps):
    api.get("/oncalls").mock(
        side_effect=[
            httpx.Response(429, headers={"ratelimit-reset": "7"}, json={"error": {"message": "Rate Limit Exceeded"}}),
            httpx.Response(200, json=page("oncalls", [])),
        ]
    )
    assert client.get("/oncalls")["oncalls"] == []
    assert sleeps == [7.0]


def test_backoff_is_capped(api, client, sleeps):
    api.get("/oncalls").mock(
        side_effect=[httpx.Response(429, headers={"ratelimit-reset": "600"}), httpx.Response(200, json={})]
    )
    client.get("/oncalls")
    assert sleeps == [30.0]


def test_429_gives_up_after_max_retries(api, client, sleeps):
    api.get("/oncalls").respond(429, json={"error": {"message": "Rate Limit Exceeded"}})
    with pytest.raises(PagerDutyError, match="rate limit") as exc:
        client.get("/oncalls")
    assert exc.value.status_code == 429
    assert len(sleeps) == 3


def test_5xx_is_retried(api, client, sleeps):
    api.get("/services").mock(side_effect=[httpx.Response(503), httpx.Response(200, json={"ok": True})])
    assert client.get("/services") == {"ok": True}
    assert sleeps == [1.0]


def test_network_error_is_retried_then_reported(api, client, sleeps):
    api.get("/services").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(PagerDutyError, match="Could not reach PagerDuty"):
        client.get("/services")
    assert len(sleeps) == 3


def test_404_raises_not_found_without_retry(api, client, sleeps):
    api.get("/incidents/NOPE").respond(404, json={"error": {"message": "Not Found"}})
    with pytest.raises(NotFoundError):
        client.get("/incidents/NOPE")
    assert sleeps == []


def test_401_explains_the_token_problem(api, client):
    api.get("/services").respond(401, json={"error": {"message": "Unauthorized"}})
    with pytest.raises(PagerDutyError, match="PAGERDUTY_API_TOKEN"):
        client.get("/services")


def test_400_includes_api_error_detail(api, client):
    api.get("/incidents").respond(
        400, json={"error": {"message": "Invalid Input Provided", "errors": ["Urgencies is invalid."]}}
    )
    with pytest.raises(PagerDutyError, match="Urgencies is invalid"):
        client.get("/incidents")
