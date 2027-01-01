import logging

import httpx2 as httpx
import pytest

from entities.exceptions import (
    PAPIAuthenticationError,
    PAPIClientError,
    PAPIClientRequestError,
    PAPIConnectionError,
    PAPIResponseError,
    PAPIServerError,
)
from pkg.client import PAPIClient

# Settings.max_retries defaults to 3 extra attempts (4 calls) for 429, 503, and connection errors.
# A ReadTimeout on a search path is not retried.
_DEFAULT_RETRY_CALLS = 4

_STATUS_ERRORS = [
    (401, PAPIAuthenticationError, 1),
    (403, PAPIAuthenticationError, 1),
    (400, PAPIClientRequestError, 1),
    (404, PAPIClientRequestError, 1),
    (429, PAPIClientRequestError, _DEFAULT_RETRY_CALLS),
    (500, PAPIServerError, 1),
    (503, PAPIServerError, _DEFAULT_RETRY_CALLS),
    (302, PAPIResponseError, 1),
]


def _client(handler) -> PAPIClient:
    return PAPIClient(
        "https://api.example.invalid",
        "tenant-secret",
        "42",
        transport=httpx.MockTransport(handler),
    )


def _counting(response):
    state = {"calls": 0}

    def handler(request: httpx.Request):
        state["calls"] += 1
        if isinstance(response, Exception):
            raise response
        return response

    return handler, state


@pytest.fixture(autouse=True)
def _stub_retry_pause(monkeypatch):
    async def _no_wait(self, attempt: int) -> None:
        return None

    monkeypatch.setattr(PAPIClient, "_pause_before_retry", _no_wait)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected", "calls"), _STATUS_ERRORS)
async def test_request_maps_http_status(status, expected, calls):
    handler, state = _counting(httpx.Response(status, text=f"status-{status}"))
    client = _client(handler)
    with pytest.raises(expected, match=str(status) if status not in (401, 403) else "failed"):
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    assert state["calls"] == calls


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected", "calls"), _STATUS_ERRORS)
async def test_stream_maps_http_status(status, expected, calls):
    handler, state = _counting(httpx.Response(status, text=f"status-{status}"))
    client = _client(handler)
    with pytest.raises(expected):
        await client.stream("POST", "/public_api/v1/mcp/download/")
    await client.aclose()
    assert state["calls"] == calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected", "calls"),
    [
        (httpx.ConnectError("down"), PAPIConnectionError, _DEFAULT_RETRY_CALLS),
        (httpx.ReadTimeout("slow"), PAPIConnectionError, 1),
        (httpx.RemoteProtocolError("bad protocol"), PAPIConnectionError, _DEFAULT_RETRY_CALLS),
        (RuntimeError("boom"), PAPIClientError, 1),
    ],
)
async def test_request_maps_transport_failures(error, expected, calls):
    handler, state = _counting(error)
    client = _client(handler)
    with pytest.raises(expected):
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    assert state["calls"] == calls


@pytest.mark.asyncio
async def test_stream_connection_failure_retries_then_raises():
    handler, state = _counting(httpx.ConnectError("down"))
    client = _client(handler)
    with pytest.raises(PAPIConnectionError, match="Failed to connect"):
        await client.stream("POST", "/public_api/v1/mcp/download/")
    await client.aclose()
    assert state["calls"] == _DEFAULT_RETRY_CALLS


@pytest.mark.asyncio
async def test_stream_timeout_retries_then_raises():
    handler, state = _counting(httpx.ReadTimeout("slow"))
    client = _client(handler)
    with pytest.raises(PAPIConnectionError, match="Request timeout"):
        await client.stream("POST", "/public_api/v1/mcp/download/")
    await client.aclose()
    assert state["calls"] == _DEFAULT_RETRY_CALLS


@pytest.mark.asyncio
async def test_raw_and_stream_success_return_bytes():
    payload = b"\x1f\x8braw"
    client = _client(lambda request: httpx.Response(200, content=payload))
    assert await client.request("POST", "/public_api/v1/xql/get_query_results_stream", raw=True) == payload
    body = await client.stream("POST", "/public_api/v1/mcp/download/")
    assert body is not None
    assert body.read() == payload
    await client.aclose()


@pytest.mark.asyncio
async def test_none_response_raises_response_error(monkeypatch):
    client = _client(lambda request: httpx.Response(200, json={"ok": True}))

    async def return_none(self, method, url, **kwargs):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "request", return_none)
    with pytest.raises(PAPIResponseError, match="None response"):
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()


class _ErrorCapConfig:
    def __init__(self, limit: int) -> None:
        self.http_response_error_message_max_size = limit
        self.max_retries = 0
        self.cortex_timeout_s = 20.0
        self.cortex_call_deadline_s = 1200.0


class _CountingByteStream(httpx.AsyncByteStream):
    def __init__(self, chunk: bytes, count: int) -> None:
        self._chunk = chunk
        self._count = count
        self.chunks_read = 0

    async def __aiter__(self):
        for _ in range(self._count):
            self.chunks_read += 1
            yield self._chunk


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1000, 64])
async def test_request_error_body_respects_configured_cap(monkeypatch, caplog, limit):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(limit))
    tail = "UPSTREAM-BODY-TAIL"
    big_body = "A" * limit + tail + "B" * (1024 * 1024)
    client = _client(lambda request: httpx.Response(400, text=big_body))
    with caplog.at_level(logging.ERROR, logger="pkg.client"):
        with pytest.raises(PAPIClientRequestError) as exc_info:
            await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    message = str(exc_info.value)
    assert tail not in message
    assert f"{'A' * limit}... [truncated]" in message
    assert len(message) <= limit + 200
    assert caplog.records
    logged = caplog.records[-1].getMessage()
    assert tail not in logged
    assert len(logged) <= limit + 200


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["short upstream error", "A" * 64])
async def test_request_error_body_at_or_under_cap_is_unchanged(monkeypatch, body):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(64))
    client = _client(lambda request: httpx.Response(400, text=body))
    with pytest.raises(PAPIClientRequestError) as exc_info:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    message = str(exc_info.value)
    assert body in message
    assert "truncated" not in message


@pytest.mark.asyncio
async def test_request_large_json_error_preserves_cortex_error_code(monkeypatch):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(64))
    payload = {"reply": {"err_code": 1001, "err_msg": "X" * 2048}}
    client = _client(lambda request: httpx.Response(400, json=payload))
    with pytest.raises(PAPIClientRequestError) as exc_info:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    message = str(exc_info.value)
    assert exc_info.value.cortex_error_code == 1001
    assert "Cortex error code 1001" in message
    assert "... [truncated]" in message
    assert len(message) <= 64 + 200


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -5])
async def test_request_error_body_with_non_positive_cap_omits_body(monkeypatch, limit):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(limit))
    client = _client(lambda request: httpx.Response(400, text="SECRET-UPSTREAM-DETAIL"))
    with pytest.raises(PAPIClientRequestError) as exc_info:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    message = str(exc_info.value)
    assert "SECRET-UPSTREAM-DETAIL" not in message
    assert "... [truncated]" in message


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1000, 64])
async def test_stream_error_body_respects_configured_cap(monkeypatch, caplog, limit):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(limit))
    tail = "UPSTREAM-BODY-TAIL"
    big_body = "A" * limit + tail + "B" * (1024 * 1024)
    client = _client(lambda request: httpx.Response(400, text=big_body))
    with caplog.at_level(logging.ERROR, logger="pkg.client"):
        with pytest.raises(PAPIClientRequestError) as exc_info:
            await client.stream("POST", "/public_api/v1/mcp/download/")
    await client.aclose()
    message = str(exc_info.value)
    assert tail not in message
    assert f"{'A' * limit}... [truncated]" in message
    assert len(message) <= limit + 200
    assert caplog.records
    logged = caplog.records[-1].getMessage()
    assert tail not in logged
    assert len(logged) <= limit + 200


@pytest.mark.asyncio
async def test_stream_error_body_stops_reading_early_across_chunks(monkeypatch):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(64))
    stream = _CountingByteStream(b"A" * 1024, count=1000)
    client = _client(lambda request: httpx.Response(500, stream=stream))
    with pytest.raises(PAPIServerError) as exc_info:
        await client.stream("POST", "/public_api/v1/mcp/download/")
    await client.aclose()
    message = str(exc_info.value)
    assert stream.chunks_read == 1
    assert f"{'A' * 64}... [truncated]" in message
    assert len(message) <= 64 + 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, PAPIAuthenticationError),
        (403, PAPIAuthenticationError),
        (400, PAPIClientRequestError),
        (500, PAPIServerError),
        (302, PAPIResponseError),
    ],
)
async def test_request_error_body_bounded_across_status_classes(monkeypatch, status, expected):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(64))
    tail = "UPSTREAM-BODY-TAIL"
    big_body = "A" * 64 + tail + "B" * 4096
    client = _client(lambda request: httpx.Response(status, text=big_body))
    with pytest.raises(expected) as exc_info:
        await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    message = str(exc_info.value)
    assert tail not in message
    assert f"{'A' * 64}... [truncated]" in message
    assert len(message) <= 64 + 200


@pytest.mark.asyncio
async def test_request_error_bounds_oversized_string_cortex_error_code(monkeypatch, caplog):
    monkeypatch.setattr("pkg.client.get_config", lambda: _ErrorCapConfig(64))
    tail = "CODE-TAIL-SECRET"
    payload = {"reply": {"err_code": "E" * 64 + tail + "Z" * 2048}}
    client = _client(lambda request: httpx.Response(400, json=payload))
    with caplog.at_level(logging.ERROR, logger="pkg.client"):
        with pytest.raises(PAPIClientRequestError) as exc_info:
            await client.request("POST", "/public_api/v1/case/search")
    await client.aclose()
    message = str(exc_info.value)
    assert tail not in message
    assert f"Cortex error code {'E' * 64}... [truncated]" in message
    assert len(message) <= (64 * 2) + 250
    assert caplog.records
    assert tail not in caplog.records[-1].getMessage()
