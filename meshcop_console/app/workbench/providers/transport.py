"""Small HTTP transport helpers shared by the live providers.

Every failure is classified into the workbench status vocabulary so a dead
or refusing source degrades to a source card, never an app error. Error
details never include request bodies, so credentials cannot leak into logs
or snapshots through this layer.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any


class TransportFailure(Exception):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status  # timeout | offline | access_denied | malformed
        self.detail = detail


def _classify(error: BaseException) -> TransportFailure:
    if isinstance(error, TransportFailure):
        return error
    if isinstance(error, urllib.error.HTTPError):
        if error.code in (401, 403):
            return TransportFailure("access_denied", f"http_{error.code}")
        return TransportFailure("offline", f"http_{error.code}")
    if isinstance(error, (TimeoutError, socket.timeout)):
        return TransportFailure("timeout", "timeout")
    if isinstance(error, urllib.error.URLError):
        reason = error.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return TransportFailure("timeout", "timeout")
        return TransportFailure("offline", f"unreachable:{type(reason).__name__}")
    if isinstance(error, OSError):
        return TransportFailure("offline", f"unreachable:{type(error).__name__}")
    return TransportFailure("malformed", f"unexpected:{type(error).__name__}")


def http_json(
    method: str,
    url: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> Any:
    """Perform one HTTP request and return the parsed JSON body."""
    data = None
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    if body is not None:
        data = json.dumps(body).encode()
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except BaseException as error:  # noqa: BLE001 - classified for the caller
        raise _classify(error) from error
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError) as error:
        raise TransportFailure("malformed", "response_not_json") from error


def failure_fragment(
    source_id: str,
    provider: str,
    failure: TransportFailure,
    *,
    source_method: str,
    observer_id: str,
) -> dict[str, Any]:
    """An empty provider fragment carrying only the failure status."""
    from ..models import observation_source

    return {
        "source": observation_source(
            source_id=source_id,
            provider=provider,
            status=failure.status,
            observer_id=observer_id,
            source_method=source_method,
            detail=failure.detail,
        ),
        "network": {},
        "routers": [],
        "children": [],
        "routes": [],
        "links": [],
        "border_routers": [],
    }
