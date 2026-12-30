import asyncio
import contextvars
import io
import json
import logging
import random
import zlib
from json import JSONDecodeError
from typing import Literal, NoReturn, assert_never

import httpx2 as httpx
from httpx2 import ConnectError, RequestError, TimeoutException

from config.config import get_config
from entities.exceptions import (
    PAPIAuthenticationError,
    PAPIClientError,
    PAPIClientRequestError,
    PAPIConnectionError,
    PAPIDeadlineError,
    PAPIResponseError,
    PAPIServerError,
)
from pkg.call_deadline import (
    arm_call_deadline,
    armed_budget_seconds,
    call_deadline_is_set,
    deadline_exhausted,
    endpoint_label,
    remaining_seconds,
    reset_call_deadline,
    upstream_timeout_message,
)
from pkg.decompression import (
    DEFAULT_MAX_DECOMPRESSED_BYTES,
    DecompressionLimitError,
    bounded_gunzip,
)
from pkg.retry_policy import (
    SIDE_EFFECT_TIMEOUT_NOTE,
    may_have_side_effects,
    transport_error_is_retryable,
)
from pkg.util import get_papi_auth_headers

logger = logging.getLogger(__name__)

# Headers the MCP client may copy onto an outbound Cortex request. Everything
# else (cookies, custom client headers, the inbound bearer) is dropped in send().
_PASSTHROUGH_HEADERS = {
    "content-type",
    "content-length",
    "accept",
    "accept-encoding",
    "host",
    "user-agent",
    "x-is-mcp",
}

# Confirmed full jitter: sleep a uniform value in [0, min(cap, base * 2**attempt)].
# The failed attempt starts at 0, so the first retry sleeps in [0, base].
# Read timeouts are not retried on report/search reads, and only
# pre-transmission transport errors retry on routes that may mutate tenant
# state (pkg.retry_policy). Backoff and later attempts stop when the tool-call
# deadline is exhausted.
_RETRY_STATUS_CODES = {429, 503}
_RETRY_BASE_SECONDS = 0.5
_RETRY_CAP_SECONDS = 8.0
_JSON_BODY_METHODS = {"POST", "PUT", "PATCH"}


def _backoff_seconds(attempt: int) -> float:
    ceiling = min(_RETRY_CAP_SECONDS, _RETRY_BASE_SECONDS * (2**attempt))
    return random.uniform(0, ceiling)


def _cortex_error_code(body: str) -> int | str | None:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    reply = payload.get("reply")
    # A JSON null reply code is absent. Fall through to a sibling top-level code.
    if isinstance(reply, dict) and "err_code" in reply and reply["err_code"] is not None:
        code = reply["err_code"]
    elif "err_code" in payload:
        code = payload["err_code"]
    else:
        return None
    if isinstance(code, bool) or not isinstance(code, int | str):
        return None
    return code


def _bounded_error_body(body: str) -> str:
    """Cap an upstream error body at the configured error-detail size."""
    limit = max(0, get_config().http_response_error_message_max_size)
    if len(body) <= limit:
        return body
    return f"{body[:limit]}... [truncated]"


def _status_exception(url: str, status_code: int, body: str) -> PAPIClientError:
    code = _cortex_error_code(body)
    bounded_body = _bounded_error_body(body)
    code_for_message = _bounded_error_body(code) if isinstance(code, str) else code
    code_text = f", Cortex error code {code_for_message}" if code_for_message is not None else ""
    detail = f"(HTTP {status_code}{code_text})"
    if status_code == 401:
        message = f"Authentication failed for request to {url} {detail}: {bounded_body}"
        error: PAPIClientError = PAPIAuthenticationError(message, status_code=status_code, cortex_error_code=code)
    elif status_code == 403:
        message = f"Authorization failed for request to {url} {detail}: {bounded_body}"
        error = PAPIAuthenticationError(message, status_code=status_code, cortex_error_code=code)
    elif 400 <= status_code < 500:
        message = f"Client error for request to {url}: {bounded_body} {detail}"
        error = PAPIClientRequestError(message, status_code=status_code, cortex_error_code=code)
    elif 500 <= status_code < 600:
        message = f"Server error for request to {url}: {bounded_body} {detail}"
        error = PAPIServerError(message, status_code=status_code, cortex_error_code=code)
    else:
        message = f"Unexpected response code for request to {url}: {bounded_body} {detail}"
        error = PAPIResponseError(message, status_code=status_code, cortex_error_code=code)
    return error


# Set while request(..., raw=True) is in flight. Catalog tools call send()
# directly and leave this false, so a zip body can be turned into a clean error
# instead of a UTF-8 traceback. Raw callers still receive the original bytes.
_preserve_binary_body: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "papi_preserve_binary_body",
    default=False,
)
_suppress_auth_headers: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "papi_suppress_auth_headers",
    default=False,
)
_GZIP_MAGIC = b"\x1f\x8b"
MAX_STREAM_DOWNLOAD_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_STREAM_REDIRECTS = 5
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
_SENSITIVE_AUTH_HEADERS = {
    "authorization",
    "x-xdr-auth-id",
    "x-xdr-nonce",
    "x-xdr-timestamp",
}


class ResponseBytes(bytes):
    """Raw response body tagged with the media type and content encoding.

    ``request(..., raw=True)`` returns this. It compares equal to the payload
    bytes, and callers can read ``content_type`` and ``content_encoding``.
    """

    content_type: str
    content_encoding: str

    def __new__(
        cls,
        data: bytes,
        *,
        content_type: str,
        content_encoding: str,
    ) -> "ResponseBytes":
        body = bytes.__new__(cls, data)
        body.content_type = content_type
        body.content_encoding = content_encoding
        return body


def response_media_type(content_type: str) -> str:
    """Return the media type without parameters, or ``application/octet-stream``."""
    media = content_type.split(";", 1)[0].strip().lower()
    return media or "application/octet-stream"


def binary_response_error(mime: str, size: int) -> str:
    """Error text for a body that is not UTF-8 and is not handled as an export."""
    return f"binary response ({mime}, {size} bytes) not supported by this tool"


def _response_text(response: httpx.Response) -> str:
    try:
        return response.text
    except UnicodeError:
        mime = response_media_type(response.headers.get("content-type", ""))
        return binary_response_error(mime, len(response.content))


def _response_with_body(response: httpx.Response, body: bytes) -> httpx.Response:
    headers = httpx.Headers(response.headers)
    for name in ("content-encoding", "content-length", "transfer-encoding"):
        if name in headers:
            del headers[name]
    return httpx.Response(
        status_code=response.status_code,
        headers=headers,
        content=body,
        request=getattr(response, "_request", None),
    )


def _coerce_textual_response(response: httpx.Response) -> httpx.Response:
    """Gunzip a raw gzip body, and refuse bytes that are not UTF-8.

    httpx leaves the gzip magic in place when ``Content-Encoding`` is missing.
    FastMCP then calls ``response.json()`` / ``response.text`` and a zip or
    other binary payload becomes ``'utf-8' codec``. A decoded gzip body is
    returned in its place. Callers that asked for the original bytes skip this.
    """
    content = response.content
    if content[:2] == _GZIP_MAGIC:
        limit = max(get_config().mcp_max_response_bytes, DEFAULT_MAX_DECOMPRESSED_BYTES)
        try:
            decoded = bounded_gunzip(content, max_bytes=limit)
        except DecompressionLimitError as exc:
            raise PAPIResponseError(str(exc)) from None
        except (OSError, EOFError, zlib.error):
            pass
        else:
            content = decoded
            response = _response_with_body(response, content)
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        mime = response_media_type(response.headers.get("content-type", ""))
        raise PAPIResponseError(binary_response_error(mime, len(content))) from None
    return response


class PAPIClient(httpx.AsyncClient):
    def __init__(
        self,
        base_url: str,
        api_key: str,
        api_key_id: str,
        key_type: Literal["standard", "advanced"] = "standard",
        timeout: float | None = None,
        **kwargs,
    ):
        """
        Initialize PAPIClient as an AsyncClient.

        Auth headers are computed in send(). Advanced keys need a fresh nonce and
        timestamp on every request, including each retry, and FastMCP calls send() directly.
        """
        self._api_key = api_key
        self._api_key_id = str(api_key_id)
        self._key_type = key_type

        if timeout is None:
            timeout = float(get_config().cortex_timeout_s)
        if "timeout" not in kwargs:
            kwargs["timeout"] = timeout

        super().__init__(base_url=base_url, headers={"X-IS-MCP": "true"}, **kwargs)

    def _auth_header_names(self) -> set[str]:
        match self._key_type:
            case "advanced":
                return {"authorization", "x-xdr-auth-id", "x-xdr-nonce", "x-xdr-timestamp"}
            case "standard":
                return {"authorization", "x-xdr-auth-id"}
            case _:
                assert_never(self._key_type)

    def _strip_untrusted_headers(self, request: httpx.Request) -> None:
        # FastMCP copies the inbound MCP client's headers onto the outbound request.
        # Drop those, including a spoofed bearer, and keep content headers. Auth
        # names stay so send() can overwrite them with a fresh signature.
        kept = self._auth_header_names()
        for key in list(request.headers.keys()):
            lowered = key.lower()
            if lowered not in _PASSTHROUGH_HEADERS and lowered not in kept:
                del request.headers[key]

    def _apply_auth_headers(self, request: httpx.Request) -> None:
        auth_headers = get_papi_auth_headers(self._api_key, self._api_key_id, self._key_type)
        for key, value in auth_headers.items():
            request.headers[key] = value

    def _clone_request(self, request: httpx.Request) -> httpx.Request:
        # httpx keeps the per-request timeout in extensions. A retry that drops
        # it falls back to the client timeout.
        return httpx.Request(
            method=request.method,
            url=request.url,
            headers=httpx.Headers(request.headers),
            content=bytes(request.content),
            extensions=dict(request.extensions),
        )

    async def _pause_before_retry(self, attempt: int) -> None:
        delay = _backoff_seconds(attempt)
        remaining = remaining_seconds()
        if remaining is not None:
            delay = min(delay, max(0.0, remaining))
        if delay > 0:
            await asyncio.sleep(delay)

    def _configured_read_timeout(self, request: httpx.Request) -> float:
        extension = request.extensions.get("timeout")
        if isinstance(extension, dict):
            read = extension.get("read")
            if isinstance(read, int | float) and not isinstance(read, bool):
                return float(read)
        client_read = self.timeout.read if isinstance(self.timeout, httpx.Timeout) else None
        if isinstance(client_read, int | float) and not isinstance(client_read, bool):
            return float(client_read)
        remaining = remaining_seconds()
        if remaining is not None and remaining > 0:
            return remaining
        return float(get_config().cortex_timeout_s)

    def _apply_attempt_timeout(self, request: httpx.Request) -> float:
        """Cap this attempt so it cannot outlive the tool-call deadline."""
        limit = self._configured_read_timeout(request)
        remaining = remaining_seconds()
        if remaining is not None:
            limit = min(limit, max(remaining, 0.0))
        extensions = dict(request.extensions)
        extensions["timeout"] = httpx.Timeout(limit).as_dict()
        request.extensions = extensions
        return limit

    def _retry_transport(self, exc: RequestError, method: str, url: str, attempt: int, max_retries: int) -> bool:
        if not transport_error_is_retryable(exc, method, url):
            return False
        if attempt >= max_retries:
            return False
        if deadline_exhausted():
            return False
        return True

    def _give_up_transport(self, exc: RequestError, method: str, url: str, attempt_timeout: float) -> NoReturn:
        non_retryable = not transport_error_is_retryable(exc, method, url)
        unsafe_timeout = non_retryable and isinstance(exc, TimeoutException)
        if unsafe_timeout or deadline_exhausted():
            seconds = attempt_timeout if unsafe_timeout else armed_budget_seconds()
            message = upstream_timeout_message(url, seconds)
            if non_retryable and may_have_side_effects(method, url):
                message += SIDE_EFFECT_TIMEOUT_NOTE
            logger.warning(
                "Cortex API timed out for %s after %s",
                endpoint_label(url),
                type(exc).__name__,
            )
            raise PAPIDeadlineError(message) from exc
        if non_retryable and may_have_side_effects(method, url):
            message = (
                f"Request failed for {endpoint_label(url)} ({type(exc).__name__}: {exc}).{SIDE_EFFECT_TIMEOUT_NOTE}"
            )
            logger.warning(
                "Cortex API transport error for %s after %s; not retrying mutating route",
                endpoint_label(url),
                type(exc).__name__,
            )
            raise PAPIConnectionError(message) from exc
        raise exc

    def _ensure_json_body(self, request: httpx.Request) -> httpx.Request:
        """Give an empty write a JSON object body before auth headers are applied.

        OpenAPI tools call ``send()`` directly. ``_get_default_headers()`` only
        covers ``request()``, so a POST with no arguments leaves the tenant
        with no ``Content-Type`` and a 415. Multipart uploads keep their own
        body and boundary.
        """
        if request.method.upper() not in _JSON_BODY_METHODS:
            return request
        content_type = request.headers.get("content-type", "")
        if content_type.lower().startswith("multipart/"):
            return request
        if request.content:
            return request
        headers = httpx.Headers(request.headers)
        if "content-length" in headers:
            del headers["content-length"]
        headers["Content-Type"] = "application/json"
        return httpx.Request(
            method=request.method,
            url=request.url,
            headers=headers,
            content=b"{}",
            extensions=dict(request.extensions),
        )

    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        # A tool call arms one deadline for every request it makes. A direct
        # client call arms its own so retries still cannot outlive the budget.
        deadline_tokens = None
        if not call_deadline_is_set():
            deadline_tokens = arm_call_deadline(float(get_config().cortex_call_deadline_s))
        try:
            return await self._send_with_retries(request, **kwargs)
        finally:
            if deadline_tokens is not None:
                reset_call_deadline(deadline_tokens)

    async def _send_with_retries(self, request: httpx.Request, **kwargs) -> httpx.Response:
        await request.aread()
        # Sign after cloning the unsigned template. A 429/503 that reached the
        # tenant consumes the nonce, so each attempt needs its own advanced hash.
        self._strip_untrusted_headers(request)
        request = self._ensure_json_body(request)
        template = self._clone_request(request)
        max_retries = get_config().max_retries
        attempt = 0
        while True:
            if deadline_exhausted():
                logger.warning("Cortex call deadline reached for %s", endpoint_label(str(request.url)))
                raise PAPIDeadlineError(upstream_timeout_message(str(request.url), armed_budget_seconds()))
            outgoing = request if attempt == 0 else self._clone_request(template)
            attempt_timeout = self._apply_attempt_timeout(outgoing)
            if not _suppress_auth_headers.get():
                self._apply_auth_headers(outgoing)
            try:
                response = await super().send(outgoing, **kwargs)
            except (ConnectError, TimeoutException, RequestError) as exc:
                if self._retry_transport(exc, outgoing.method, str(outgoing.url), attempt, max_retries):
                    logger.warning(
                        "Retrying %s %s after %s (retry %s of %s)",
                        outgoing.method,
                        outgoing.url,
                        type(exc).__name__,
                        attempt + 1,
                        max_retries,
                    )
                    await self._pause_before_retry(attempt)
                    attempt += 1
                    continue
                self._give_up_transport(exc, outgoing.method, str(outgoing.url), attempt_timeout)
            if response.status_code in _RETRY_STATUS_CODES and attempt < max_retries and not deadline_exhausted():
                logger.warning(
                    "Retrying %s %s after HTTP %s (retry %s of %s)",
                    outgoing.method,
                    outgoing.url,
                    response.status_code,
                    attempt + 1,
                    max_retries,
                )
                await response.aclose()
                await self._pause_before_retry(attempt)
                attempt += 1
                continue
            if kwargs.get("stream") or _preserve_binary_body.get():
                return response
            return _coerce_textual_response(response)

    # Both return a copy. Updating self.headers would leave the last call's
    # Content-Type on the client for every later request.
    def _get_default_headers(self) -> httpx.Headers:
        """Get default headers with authentication."""
        headers = httpx.Headers(self.headers)
        headers.update({"Content-Type": "application/json", "X-IS-MCP": "true"})
        return headers

    def _get_download_default_headers(self) -> httpx.Headers:
        """Get default headers with authentication."""
        headers = httpx.Headers(self.headers)
        headers.update(
            {
                "Content-Type": "application/zip",
            }
        )
        return headers

    async def request(  # type: ignore[override]
        self,
        method: str,
        url: str,
        *,
        content=None,
        data=None,
        files=None,
        json=None,
        params=None,
        headers=None,
        cookies=None,
        timeout=None,
        raw: bool = False,
    ) -> dict | bytes:
        """
        Send an HTTP request to the PAPI server asynchronously.

        Args:
            method (str): HTTP method (GET, POST, PUT, DELETE, etc.)
            url (str): API endpoint path to append to the base URL
            data (dict, optional): Request payload data. Will be JSON serialized.
            headers (dict, optional): Custom HTTP headers. If not provided, default
                                    headers with authentication will be used.

        Returns:
            dict: Parsed JSON response from the server

        Raises:
            PAPIConnectionError: Raised when there are network connectivity issues:
                - Connection cannot be established to the server
                - Request timeout occurs
                - General network/transport errors
                - DNS resolution failures

            PAPIAuthenticationError: Raised for authentication/authorization failures:
                - 401 Unauthorized: Invalid API key or credentials
                - 403 Forbidden: Valid credentials but insufficient permissions

            PAPIClientRequestError: Raised for client-side request errors (4xx):
                - 400 Bad Request: Invalid request format or parameters
                - 404 Not Found: Requested resource doesn't exist
                - 405 Method Not Allowed: HTTP method not supported for endpoint
                - 409 Conflict: Request conflicts with current server state
                - 422 Unprocessable Entity: Request validation failed
                - Other 4xx status codes

            PAPIServerError: Raised for server-side errors (5xx):
                - 500 Internal Server Error: Unexpected server error
                - 502 Bad Gateway: Invalid response from upstream server
                - 503 Service Unavailable: Server temporarily unavailable
                - 504 Gateway Timeout: Upstream server timeout
                - Other 5xx status codes

            PAPIResponseError: Raised for invalid or malformed responses:
                - Server returns None response
                - Invalid JSON in response body
                - Unexpected HTTP status codes outside standard ranges

            PAPIClientError: Raised for unexpected errors that don't fit other categories:
                - Unexpected exceptions during request processing
                - Programming errors or edge cases

        Example:
            >>> async with PAPIClient("https://api.example.com", "api-key", "api-key-id") as client:
            ...     try:
            ...         result = await client.request("GET", "/endpoints")
            ...     except PAPIAuthenticationError:
            ...         print("Check your API credentials")
            ...     except PAPIConnectionError:
            ...         print("Network connection issue")
            ...     except PAPIServerError:
            ...         print("Server is experiencing issues")
        """
        if headers is None:
            headers = self._get_default_headers()
        else:
            # Merge with default headers, allowing custom headers to override
            default_headers = self._get_default_headers()
            default_headers.update(headers)
            headers = default_headers

        # Multipart uploads must set their own Content-Type boundary. Forcing
        # application/json here makes the tenant reject the body.
        if files is not None:
            headers.pop("Content-Type", None)
            headers.pop("content-type", None)

        full_url = f"{self.base_url}{url}"
        logger.info(f"Sending async request to {full_url}")

        # raw=True must observe the original body. send() otherwise gunzips a
        # gzip payload and refuses non-UTF-8 bytes before this method sees them.
        token = _preserve_binary_body.set(raw)
        try:
            try:
                response = await super().request(
                    method=method,
                    url=url,
                    data=data,
                    params=params,
                    headers=headers,
                    cookies=cookies,
                    timeout=timeout if timeout else self.timeout,
                    json=None if files is not None else json,
                    files=files,
                    content=content,
                )
            except ConnectError as e:
                logger.exception(f"Connection failed for request to {url}: {e}")
                raise PAPIConnectionError(f"Failed to connect to PAPI server at {url}: {e}") from e
            except TimeoutException as e:
                logger.exception(f"Request timeout for request to {url}: {e}")
                raise PAPIConnectionError(f"Request timeout for {url}: {e}") from e
            except RequestError as e:
                logger.exception(f"Request failed for request to {url}: {e}")
                raise PAPIConnectionError(f"Request failed for {url}: {e}") from e
            except PAPIClientError:
                raise
            except Exception as e:
                logger.exception(f"Unexpected error sending request to {url}: {e}")
                raise PAPIClientError(f"Unexpected error for request to {url}: {e}") from e

            if response is None:
                err_msg = f"Received None response from server for request to {url}"
                logger.error(err_msg)
                raise PAPIResponseError(err_msg)

            if response.status_code < 200 or response.status_code >= 300:
                err = _status_exception(url, response.status_code, _response_text(response))
                logger.error(str(err))
                raise err

            if raw:
                return ResponseBytes(
                    response.content,
                    content_type=response.headers.get("content-type", ""),
                    content_encoding=response.headers.get("content-encoding", ""),
                )

            try:
                return response.json()
            except JSONDecodeError as e:
                err_msg = f"Invalid JSON response from server for request to {url}: {e}"
                logger.error(err_msg)
                raise PAPIResponseError(err_msg) from e
        finally:
            _preserve_binary_body.reset(token)

    async def stream(  # type: ignore[override]
        self,
        method: str,
        url: str,
        *,
        content=None,
        data=None,
        files=None,
        json=None,
        params=None,
        headers=None,
        cookies=None,
        timeout=None,
        max_bytes: int = MAX_STREAM_DOWNLOAD_BYTES,
    ) -> io.BytesIO:
        """
        Asynchronously downloads a file from a URL using httpx streaming
        and returns it as an in-memory bytes buffer.

        This method is memory-efficient as it doesn't load the entire file
        into memory at once.

        Args:
            url: The URL of the zip file to download.
            data (dict, optional): Request payload data. Will be JSON serialized.
            headers (dict, optional): Custom HTTP headers. If not provided, default
                                    headers with authentication will be used.
            max_bytes (int, optional): Maximum allowed download size in bytes.

        Returns:
            An io.BytesIO object containing the downloaded zip file data,
            or None if the download failed.

        Raises:
            Same exceptions as request() method for consistency.
        """
        logger.info(f"Attempting to download MCP server content from: {url}")

        if headers is None:
            headers = self._get_download_default_headers()
        else:
            # Merge with default headers, allowing custom headers to override
            default_headers = self._get_download_default_headers()
            default_headers.update(headers)
            headers = default_headers

        try:
            # Use io.BytesIO to create an in-memory binary buffer.
            zip_buffer = io.BytesIO()

            current_method = method
            current_url: str | httpx.URL = url
            current_content = content if content else data
            current_json = json
            current_params = params
            current_headers = httpx.Headers(headers)
            cross_origin = False

            for hop in range(MAX_STREAM_REDIRECTS + 1):
                auth_token = _suppress_auth_headers.set(cross_origin)
                try:
                    async with super().stream(
                        method=current_method,
                        url=current_url,
                        content=current_content,
                        params=current_params,
                        headers=current_headers,
                        cookies=cookies,
                        timeout=timeout if timeout else self.timeout,
                        json=current_json,
                        follow_redirects=False,
                    ) as response:
                        if response.status_code in _REDIRECT_STATUS_CODES and "location" in response.headers:
                            next_url = response.url.join(response.headers["location"])
                            if response.url.scheme == "https" and next_url.scheme != "https":
                                raise PAPIResponseError(
                                    f"Refusing insecure HTTP redirect downgrade from {response.url} to {next_url}"
                                )
                            if hop == MAX_STREAM_REDIRECTS:
                                raise PAPIResponseError(
                                    f"Exceeded maximum redirects ({MAX_STREAM_REDIRECTS}) while streaming {url}"
                                )
                            if next_url.origin != response.url.origin:
                                cross_origin = True
                                for hdr in list(current_headers.keys()):
                                    if hdr.lower() in _SENSITIVE_AUTH_HEADERS:
                                        del current_headers[hdr]
                            if response.status_code == 303 or (
                                response.status_code in {301, 302} and current_method.upper() == "POST"
                            ):
                                current_method = "GET"
                                current_content = None
                                current_json = None
                            current_url = next_url
                            current_params = None
                            continue

                        # Helper function to safely get response content for error messages
                        async def get_response_content() -> str:
                            try:
                                # Stop reading once enough UTF-8 bytes exist to exceed the
                                # configured character cap; _status_exception() truncates it.
                                limit = max(0, get_config().http_response_error_message_max_size)
                                max_read_bytes = (limit + 1) * 4
                                content_bytes = bytearray()
                                async for res_chunk in response.aiter_bytes():
                                    remaining = max_read_bytes - len(content_bytes)
                                    if remaining <= 0:
                                        break
                                    content_bytes.extend(res_chunk[:remaining])
                                    if len(content_bytes) >= max_read_bytes:
                                        break
                                return content_bytes.decode("utf-8", errors="ignore")
                            except Exception:
                                return f"Unable to read response content (status: {response.status_code})"

                        if response.status_code < 200 or response.status_code >= 300:
                            response_text = await get_response_content()
                            err = _status_exception(url, response.status_code, response_text)
                            logger.error(str(err))
                            raise err

                        # If we get here, the response was successful (2xx)
                        # Get the total file size from headers if available.
                        raw_content_length = response.headers.get("Content-Length")
                        total_size = 0
                        if raw_content_length is not None:
                            try:
                                total_size = int(raw_content_length)
                            except ValueError:
                                total_size = 0
                        if total_size > max_bytes:
                            raise PAPIResponseError(
                                f"Stream download ({total_size} bytes) exceeds the {max_bytes} byte cap."
                            )

                        downloaded_size = 0

                        # Iterate over the response content in chunks asynchronously.
                        async for chunk in response.aiter_bytes():
                            downloaded_size += len(chunk)
                            if downloaded_size > max_bytes:
                                raise PAPIResponseError(f"Stream download exceeded the {max_bytes} byte cap.")
                            zip_buffer.write(chunk)
                            if total_size > 0:
                                # Display download progress.
                                progress = (downloaded_size / total_size) * 100
                                logger.info(f"\rDownloading... {progress:.2f}% complete")

                        logger.info("\nDownload finished successfully.")
                        break
                finally:
                    _suppress_auth_headers.reset(auth_token)

        except ConnectError as e:
            logger.exception(f"Connection failed for request to {url}: {e}")
            raise PAPIConnectionError(f"Failed to connect to PAPI server at {url}: {e}") from e
        except TimeoutException as e:
            logger.exception(f"Request timeout for request to {url}: {e}")
            raise PAPIConnectionError(f"Request timeout for {url}: {e}") from e
        except RequestError as e:
            logger.exception(f"Request failed for request to {url}: {e}")
            raise PAPIConnectionError(f"Request failed for {url}: {e}") from e
        except (
            PAPIAuthenticationError,
            PAPIClientRequestError,
            PAPIServerError,
            PAPIResponseError,
            PAPIConnectionError,
        ):
            # Re-raise our custom exceptions without wrapping
            raise
        except Exception as e:
            logger.exception(f"Unexpected error sending request to {url}: {e}")
            raise PAPIClientError(f"Unexpected error for request to {url}: {e}") from e

        # Reset the buffer's position to the beginning (0).
        # This is crucial so that other libraries (like zipfile) can read it from the start.
        zip_buffer.seek(0)
        return zip_buffer
