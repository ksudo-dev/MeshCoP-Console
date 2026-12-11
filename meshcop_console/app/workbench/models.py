from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any


STATUS_VALUES = {
    "ok",
    "unknown",
    "unsupported",
    "not_verified",
    "not_enabled",
    "access_denied",
    "timeout",
    "partial",
    "stale",
    "offline",
    "last_known",
    "malformed",
}


class ProviderError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def observation_source(
    *,
    source_id: str,
    provider: str,
    status: str,
    observer_id: str,
    source_method: str,
    provider_version: str = "not_verified",
    observed_at: str | None = None,
    received_at: str | None = None,
    ttl_seconds: int = 300,
    active_query: bool = False,
    effect_class: str = "cached_observation",
    source_epoch: str = "unknown",
    confidence: str = "reported",
    raw_field_version: str = "unknown",
    detail: str | None = None,
    capabilities: dict[str, bool] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build the common provenance envelope used by every provider."""
    normalized_status = status if status in STATUS_VALUES else "unknown"
    received = received_at or utc_now()
    observed = observed_at or received
    try:
        received_dt = datetime.fromisoformat(received.replace("Z", "+00:00"))
        expires = (received_dt + timedelta(seconds=max(1, ttl_seconds))).isoformat().replace(
            "+00:00", "Z"
        )
    except (TypeError, ValueError, AttributeError):
        expires = None
    return {
        "id": source_id,
        "provider": provider,
        "provider_version": provider_version,
        "status": normalized_status,
        "observer_id": observer_id,
        "source_method": source_method,
        "observed_at": observed,
        "received_at": received,
        "expires_at": expires,
        "active_query": active_query,
        "effect_class": effect_class,
        "source_epoch": source_epoch,
        "confidence": confidence,
        "raw_field_version": raw_field_version,
        "detail": detail,
        "capabilities": capabilities or {},
        **extra,
    }


def require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProviderError(f"{label} must be an object")
    return value


def optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def clone(value: Any) -> Any:
    return deepcopy(value)

