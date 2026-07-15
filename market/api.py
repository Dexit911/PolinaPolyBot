"""Shared API plumbing for Polymarket data calls.

Easy idea:
    This file is for boring reusable pieces that many market modules need:
    URLs, request timeouts, JSON requests, timestamps, and Decimal conversion.

Why separate it:
    If every file builds its own HTTP request code, the bot becomes hard to
    change. Keeping this shared code here means the rest of the market package
    can focus on one job at a time.

Current contents:
    These helpers have already been moved out of market/fetcher.py. Other
    market modules should import shared API pieces from here.
"""

import json
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

_EASTERN = ZoneInfo("America/New_York")


GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
RTDS_WS = "wss://ws-live-data.polymarket.com"
CRYPTO_PRICE_API = "https://polymarket.com/api/crypto/crypto-price"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)


def json_ready(value: Any) -> Any:
    """Convert dataclasses and Decimals into JSON-printable values."""
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return json_ready(asdict(value))
    if isinstance(value, dict):
        return {str(key): json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_ready(item) for item in value]
    return value


def to_decimal(value: object, field_name: str) -> Decimal:
    """Convert API values to Decimal and fail loudly when required data is absent."""
    if value is None:
        raise RuntimeError(f"{field_name} is unavailable")

    return Decimal(str(value))


def utc_iso_from_seconds(timestamp: float) -> str:
    """Turn a Unix timestamp into the UTC string format used in logs/results."""
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def api_iso_from_seconds(timestamp: int) -> str:
    """Turn a Unix timestamp into the UTC string format Polymarket APIs expect."""
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def et_iso_from_seconds(timestamp: float) -> str:
    """Turn a Unix timestamp into a human-readable US Eastern time string,
    for log lines a person reads directly (e.g. bot/session/prepare.py's
    outcome_computed event) -- not used for anything machine-parsed, which
    is why this doesn't bother disambiguating EST/EDT, just a fixed "ET"
    suffix.
    """
    return datetime.fromtimestamp(timestamp, tz=_EASTERN).strftime("%Y-%m-%d %H:%M:%S ET")


def parse_json_array(value: Any, field_name: str, *, required: bool) -> list[Any]:
    """Parse Gamma fields that may be a list or a JSON-encoded string."""
    if isinstance(value, list):
        return value

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            if required:
                raise RuntimeError(f"Gamma field {field_name!r} is empty")
            return []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Gamma field {field_name!r} is not valid JSON: {value[:200]!r}"
            ) from exc
        if isinstance(parsed, list):
            return parsed

    if value is None and not required:
        return []

    raise RuntimeError(f"Gamma field {field_name!r} is not an array: {value!r}")


async def request_json(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    **kwargs: Any,
) -> Any:
    """Make an HTTP request and return parsed JSON with useful error messages."""
    async with session.request(method, url, **kwargs) as response:
        text = await response.text()
        content_type = response.headers.get("Content-Type", "unknown")

        if response.status >= 400:
            raise RuntimeError(
                f"{method} {response.url} failed with HTTP {response.status}; "
                f"Content-Type={content_type}; body={text[:400]!r}"
            )

        stripped = text.strip()
        if not stripped:
            raise RuntimeError(
                f"{method} {response.url} returned an empty response; "
                f"Content-Type={content_type}"
            )

        try:
            return json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"{method} {response.url} returned non-JSON; "
                f"Content-Type={content_type}; body={text[:400]!r}"
            ) from exc
