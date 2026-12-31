import logging

import httpx2 as httpx
import pytest

from entities.exceptions import (
    PAPIAuthenticationError,
    PAPIClientRequestError,
    PAPIConnectionError,
    PAPIDeadlineError,
    PAPIServerError,
)
from pkg.client import PAPIClient, _backoff_seconds


class _RetryConfig:
    def __init__(self, max_retries: int, *, timeout_s: float = 20.0, deadline_s: float = 1200.0) -> None:
        self.max_retries = max_retries
        self.http_response_error_message_max_size = 1000
        self.cortex_timeout_s = timeout_s
        self.cortex_call_deadline_s = deadline_s


def _client(handler, monkeypatch, max_retries: int = 3) -> PAPIClient:
    monkeypatch.setattr("pkg.client.get_config", lambda: _RetryConfig(max_retries))

    async def _no_wait(self, attempt: int) -> None:
        return None

    monkeypatch.setattr(PAPIClient, "_pause_before_retry", _no_wait)
    return PAPIClient(
        "https://api.example.invalid",
        "tenant-secret",
        "42",
        transport=httpx.MockTransport(handler),
    )


def test_backoff_is_capped_full_jitter(monkeypatch):
    monkeypatch.setattr("pkg.client.random.uniform", lambda start, end: end)
    assert _backoff_seconds(0) == 0.5
    assert _backoff_seconds(1) == 1.0
    assert _backoff_seconds(10) == 8.0


@pytest.mark.asyncio
async def test_connection_errors_retry_then_succeed(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("temporary failure")
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch)
    result = await client.request("POST", "/public_api/v1/case/search", json={"request_data": {}})
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_retry_limit_zero_fails_on_the_first_connection_error(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("down")

    client = _client(handler, monkeypatch, max_retries=0)
    with pytest.raises(PAPIConnectionError):
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()

    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_429_retries_then_succeeds(monkeypatch, caplog):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(429, json={"reply": {"err_code": 429, "err_msg": "slow down"}})
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="pkg.client"):
        result = await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 3
    assert "HTTP 429" in caplog.text
    assert "retry 1 of 3" in caplog.text


@pytest.mark.asyncio
async def test_503_gives_up_and_reports_status_and_cortex_code(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"err_code": "unavailable"})

    client = _client(handler, monkeypatch, max_retries=2)
    with pytest.raises(PAPIServerError) as exc:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()

    assert calls["n"] == 3
    assert exc.value.status_code == 503
    assert exc.value.cortex_error_code == "unavailable"
    assert "HTTP 503" in str(exc.value)
    assert "Cortex error code unavailable" in str(exc.value)


@pytest.mark.asyncio
async def test_401_is_not_retried_and_reports_the_cortex_code(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"reply": {"err_code": 401, "err_msg": "unauthorized"}})

    client = _client(handler, monkeypatch)
    with pytest.raises(PAPIAuthenticationError) as exc:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()

    assert calls["n"] == 1
    assert exc.value.status_code == 401
    assert exc.value.cortex_error_code == 401
    assert "HTTP 401" in str(exc.value)
    assert "Cortex error code 401" in str(exc.value)


@pytest.mark.asyncio
async def test_500_is_not_retried(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, text="boom")

    client = _client(handler, monkeypatch)
    with pytest.raises(PAPIServerError) as exc:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()

    assert calls["n"] == 1
    assert exc.value.status_code == 500
    assert exc.value.cortex_error_code is None
    assert "HTTP 500" in str(exc.value)
    assert "Cortex error code" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"reply": {"err_code": None}, "err_code": 100}, 100),
        ({"reply": {"err_code": 0}, "err_code": 999}, 0),
        ({"reply": {"err_code": True}, "err_code": 100}, None),
    ],
)
async def test_error_code_prefers_reply_unless_it_is_null(monkeypatch, body, expected):
    client = _client(lambda request: httpx.Response(400, json=body), monkeypatch)
    with pytest.raises(PAPIClientRequestError) as exc:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()

    assert exc.value.status_code == 400
    assert exc.value.cortex_error_code == expected


@pytest.mark.asyncio
async def test_retry_keeps_per_request_timeout(monkeypatch):
    timeouts = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions.get("timeout"))
        if len(timeouts) == 1:
            return httpx.Response(429, json={"err_code": 1})
        return httpx.Response(200, json={"ok": True})

    client = PAPIClient(
        "https://api.example.invalid",
        "tenant-secret",
        "42",
        timeout=30,
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr("pkg.client.get_config", lambda: _RetryConfig(3))

    async def _no_wait(self, attempt: int) -> None:
        return None

    monkeypatch.setattr(PAPIClient, "_pause_before_retry", _no_wait)
    result = await client.request("POST", "/public_api/v1/case/search", timeout=120)
    await client.aclose()

    assert result == {"ok": True}
    assert len(timeouts) == 2
    assert timeouts[0]["read"] == 120
    assert timeouts[1]["read"] == 120


# Issue #46: a ReadTimeout means the request was sent and may already have been
# applied. Mutating routes (write/action/secret, incl. handwritten tools) must
# not be retried; the caller must be told the operation may already have run.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/public_api/v1/endpoints/isolate/"),  # handwritten action
        ("POST", "/public_api/v1/endpoints/unisolate/"),  # handwritten action
        ("POST", "/public_api/v1/scripts/run_script"),  # catalog write
        ("POST", "/public_api/v1/api_keys/generate"),  # catalog write
        ("POST", "/public_api/v1/case/update/4"),  # handwritten write, per-case path parameter
        ("PUT", "/public_api/appsec/v1/policies/p-123"),  # catalog write, path parameter
        ("POST", "/public_api/v1/brokers/dev-1/applets/wec/wef_cert/"),  # catalog secret
        ("POST", "/public_api/v1/unknown/mutating_path"),  # unclassified POST: fail-safe
    ],
)
async def test_read_timeout_on_mutating_route_is_not_retried(monkeypatch, method, path):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("slow")

    client = _client(handler, monkeypatch, max_retries=2)
    with pytest.raises(PAPIDeadlineError) as exc:
        await client.request(method, path, json={"request_data": {}})
    await client.aclose()

    assert calls["n"] == 1
    assert "may already have been applied" in str(exc.value)
    assert "not retried" in str(exc.value)


@pytest.mark.asyncio
async def test_connect_error_on_mutating_route_still_retries(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("temporary failure")
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch, max_retries=2)
    result = await client.request("POST", "/public_api/v1/endpoints/isolate/", json={"request_data": {}})
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_connect_timeout_on_mutating_route_still_retries(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 2:
            raise httpx.ConnectTimeout("slow connect")
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch, max_retries=2)
    result = await client.request("POST", "/public_api/v1/endpoints/isolate/", json={"request_data": {}})
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_explicit_rejection_on_mutating_route_still_retries(monkeypatch, status):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 2:
            return httpx.Response(status, json={"err_code": status})
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch, max_retries=2)
    result = await client.request("POST", "/public_api/v1/endpoints/isolate/", json={"request_data": {}})
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_read_timeout_on_read_route_still_retries(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch, max_retries=2)
    result = await client.request("POST", "/public_api/v1/playbooks/get", json={"request_data": {}})
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_read_timeout_on_slow_search_stays_not_retried(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("slow")

    client = _client(handler, monkeypatch, max_retries=2)
    with pytest.raises(PAPIConnectionError):
        await client.request("POST", "/public_api/v1/incidents/search", json={"request_data": {}})
    await client.aclose()

    assert calls["n"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_exc"),
    [
        (lambda: httpx.RemoteProtocolError("server disconnected"), PAPIConnectionError),
        (lambda: httpx.ReadError("connection reset"), PAPIConnectionError),
        (lambda: httpx.WriteError("broken pipe"), PAPIConnectionError),
        (lambda: httpx.WriteTimeout("write timed out"), PAPIDeadlineError),
        (lambda: httpx.CloseError("close failed"), PAPIConnectionError),
        (lambda: httpx.LocalProtocolError("protocol state error"), PAPIConnectionError),
        (lambda: httpx.DecodingError("bad encoding"), PAPIConnectionError),
        (lambda: httpx.TooManyRedirects("redirect loop"), PAPIConnectionError),
    ],
)
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/public_api/v1/api_keys/generate"),  # catalog write
        ("POST", "/public_api/v1/endpoints/isolate/"),  # handwritten action
        ("POST", "/xsoar/public/v1/entry/upload/42"),  # handwritten upload
        ("POST", "/public_api/v1/case/update/4"),  # handwritten update
        ("POST", "/public_api/v1/unknown/mutating_path"),  # unclassified POST
    ],
)
async def test_ambiguous_transport_error_on_mutating_route_is_not_retried(
    monkeypatch, exc_factory, expected_exc, method, path
):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise exc_factory()

    client = _client(handler, monkeypatch, max_retries=2)
    with pytest.raises(expected_exc) as exc:
        await client.request(method, path, json={"request_data": {}})
    await client.aclose()

    assert calls["n"] == 1
    assert "may already have been applied" in str(exc.value)
    assert "not retried" in str(exc.value)


@pytest.mark.asyncio
async def test_remote_protocol_error_on_mutating_direct_send_is_not_retried(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.RemoteProtocolError("server disconnected after processing")

    client = _client(handler, monkeypatch, max_retries=3)
    req = client.build_request("POST", "/public_api/v1/api_keys/generate", json={"request_data": {}})
    with pytest.raises(PAPIConnectionError) as exc:
        await client.send(req)
    await client.aclose()

    assert calls["n"] == 1
    assert "may already have been applied" in str(exc.value)
    assert "not retried" in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: httpx.ConnectError("temporary failure"),
        lambda: httpx.ConnectTimeout("slow connect"),
        lambda: httpx.PoolTimeout("pool exhausted"),
        lambda: httpx.ProxyError("proxy tunnel failed"),
    ],
)
async def test_pre_transmission_errors_on_mutating_route_still_retry(monkeypatch, exc_factory):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 2:
            raise exc_factory()
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch, max_retries=2)
    result = await client.request("POST", "/public_api/v1/endpoints/isolate/", json={"request_data": {}})
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: httpx.RemoteProtocolError("server disconnected"),
        lambda: httpx.ReadError("connection reset"),
        lambda: httpx.WriteError("broken pipe"),
        lambda: httpx.WriteTimeout("write timed out"),
    ],
)
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/public_api/v1/playbooks/get"),
        ("GET", "/public_api/v1/assets/asset-42/"),
    ],
)
async def test_ambiguous_transport_errors_on_read_route_still_retry(monkeypatch, exc_factory, method, path):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise exc_factory()
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch, max_retries=2)
    result = await client.request(method, path)
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_read_timeout_on_unknown_get_still_retries(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 2:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"ok": True})

    client = _client(handler, monkeypatch, max_retries=2)
    result = await client.request("GET", "/public_api/v1/unknown/read_path")
    await client.aclose()

    assert result == {"ok": True}
    assert calls["n"] == 2
