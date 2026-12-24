"""HTTP currency-conversion tool backed by Frankfurter's ECB rates."""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import (
    Decimal,
    DecimalException,
    InvalidOperation,
    ROUND_HALF_UP,
    localcontext,
)
from time import monotonic, perf_counter
from typing import Any

import httpx
from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from rate_cache import RateRecord, SharedRateCache
from request_logging import configure_logging


DEFAULT_UPSTREAM_BASE = "https://api.frankfurter.dev"
FIRST_ECB_RATE_DATE = date(1999, 1, 4)
UPSTREAM_TIMEOUT_SECONDS = 5.0
TODAY_CACHE_TTL_SECONDS = 300.0
CURRENCIES_TTL_SECONDS = 86400.0
MAX_CACHE_ENTRIES = 10_000
MAX_AMOUNT = Decimal("1000000000")
# Non-integral Decimal values are emitted as JSON numbers (Python floats).
# Staying below this magnitude keeps cent-level values distinguishable in an
# IEEE-754 double. Larger conversions fail instead of silently changing value.
MAX_SAFE_JSON_NUMBER = Decimal("70000000000000")
_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")

logger = configure_logging()

# Both are created by the lifespan, once per worker process.
_http_client: httpx.AsyncClient | None = None
_shared_cache: SharedRateCache | None = None

# Details that inner functions add to the log line of the current request.
_log_details: ContextVar[dict[str, Any] | None] = ContextVar(
    "log_details", default=None
)


def _open_shared_cache() -> SharedRateCache | None:
    path = os.getenv("FX_CACHE_PATH", "").strip()
    if not path:
        return None
    try:
        return SharedRateCache(path)
    except sqlite3.Error as error:
        # The service still works with its in-memory cache.
        logger.error(
            "shared_cache_disabled", extra={"reason": type(error).__name__}
        )
        return None


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    global _http_client, _shared_cache
    _shared_cache = await asyncio.to_thread(_open_shared_cache)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(UPSTREAM_TIMEOUT_SECONDS)
    ) as client:
        _http_client = client
        try:
            yield
        finally:
            _http_client = None
            _shared_cache = None


app = FastAPI(title="fx-conversion-api", version="1.1.0", lifespan=_lifespan)


class ConversionError(Exception):
    """An expected error that is safe to return to a tool caller."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CacheEntry:
    record: RateRecord
    expires_at: float | None


class ConversionResponse(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        json_schema_extra={
            "example": {
                "amount": 250,
                "from": "EUR",
                "to": "TRY",
                "rate": 47.1234,
                "result": 11780.85,
                "rate_date": "2026-08-28",
                "asked_date": "2026-08-28",
                "source": "ECB via frankfurter.dev",
            }
        },
    )

    amount: int | float
    from_: str = Field(alias="from")
    to: str
    rate: int | float
    result: int | float
    rate_date: str
    asked_date: str
    source: str


class CurrenciesResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "currencies": {"EUR": "Euro", "TRY": "Turkish Lira"},
                "source": "ECB via frankfurter.dev",
            }
        }
    )

    currencies: dict[str, str]
    source: str


class ErrorResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "error": "invalid_amount",
                "message": "Amount must be greater than zero.",
            }
        }
    )

    error: str
    message: str


CacheKey = tuple[str, str, date]

# Historical rates do not change. Today's entry expires so a value fetched
# before the daily ECB publication cannot stay stale for the process lifetime.
# Ordered from least to most recently used, so the oldest entry is evicted first.
_rate_cache: OrderedDict[CacheKey, CacheEntry] = OrderedDict()
# Concurrent misses for one key share the same task. A failed task is removed,
# allowing the next request to retry instead of caching or retaining the error.
_inflight_requests: dict[CacheKey, asyncio.Task[RateRecord]] = {}
# The provider's currency names and the monotonic time at which they expire.
_currencies_cache: tuple[dict[str, str], float] | None = None


@app.middleware("http")
async def log_request(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Write one structured line per request. Amounts are never logged."""

    details: dict[str, Any] = {}
    token = _log_details.set(details)
    request_id = uuid.uuid4().hex
    started = perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        _log_details.reset(token)
        logger.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": status_code,
                "duration_ms": round((perf_counter() - started) * 1000, 1),
                **details,
            },
        )


def _add_log_details(**values: Any) -> None:
    details = _log_details.get()
    if details is not None:
        details.update(values)


@app.exception_handler(ConversionError)
async def conversion_error_handler(
    _request: Request, exc: ConversionError
) -> JSONResponse:
    _add_log_details(error=exc.code)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "message": exc.message},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    _request: Request, _exc: RequestValidationError
) -> JSONResponse:
    _add_log_details(error="invalid_request")
    return JSONResponse(
        status_code=422,
        content={
            "error": "invalid_request",
            "message": (
                "Provide amount, from, to, and date using the documented formats."
            ),
        },
    )


def _upstream_base() -> str:
    return os.getenv("FX_UPSTREAM_BASE", DEFAULT_UPSTREAM_BASE).rstrip("/")


def _upstream_url(rate_date: date) -> str:
    return f"{_upstream_base()}/v1/{rate_date.isoformat()}"


def _normalise_currency(raw_code: str) -> str:
    code = raw_code.strip().upper()
    if not _CURRENCY_CODE.fullmatch(code):
        raise ConversionError(
            422,
            "invalid_currency",
            "Currency codes must contain exactly three letters.",
        )
    return code


def _parse_amount(raw_amount: str) -> Decimal:
    try:
        amount = Decimal(raw_amount.strip())
    except (InvalidOperation, AttributeError):
        raise ConversionError(
            422, "invalid_amount", "Amount must be a valid decimal number."
        ) from None

    if not amount.is_finite() or amount <= 0:
        raise ConversionError(
            422, "invalid_amount", "Amount must be greater than zero."
        )

    decimal_places = max(-amount.as_tuple().exponent, 0)
    if decimal_places > 2:
        raise ConversionError(
            422,
            "invalid_amount_precision",
            "Amount may have at most two decimal places.",
        )
    if amount > MAX_AMOUNT:
        raise ConversionError(
            422,
            "amount_too_large",
            f"Amount must not exceed {MAX_AMOUNT}.",
        )
    return amount


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _validate_date(asked_date: date) -> None:
    today_utc = _today_utc()
    if asked_date > today_utc:
        raise ConversionError(
            422, "future_date", "A rate cannot be requested for a future date."
        )
    if asked_date < FIRST_ECB_RATE_DATE:
        raise ConversionError(
            422,
            "date_before_series",
            f"ECB rates are available from {FIRST_ECB_RATE_DATE.isoformat()} onward.",
        )


def _client() -> httpx.AsyncClient:
    if _http_client is None:
        raise RuntimeError("The HTTP client is only available while the app runs.")
    return _http_client


async def _request_rate(
    source: str, target: str, asked_date: date
) -> httpx.Response:
    return await _client().get(
        _upstream_url(asked_date),
        params={"base": source, "symbols": target},
    )


async def _request_currencies() -> httpx.Response:
    return await _client().get(f"{_upstream_base()}/v1/currencies")


async def _within_deadline(request: Awaitable[httpx.Response]) -> httpx.Response:
    """Await an upstream request and turn network failures into stable errors."""

    try:
        # Bound the whole fetch, including a response that keeps sending small
        # chunks before HTTPX's per-read timeout can expire.
        async with asyncio.timeout(UPSTREAM_TIMEOUT_SECONDS):
            return await request
    except (TimeoutError, httpx.TimeoutException):
        raise ConversionError(
            504,
            "upstream_timeout",
            "The exchange-rate provider did not respond in time.",
        ) from None
    except httpx.RequestError:
        raise ConversionError(
            502,
            "upstream_unavailable",
            "The exchange-rate provider could not be reached.",
        ) from None


def _read_currencies_payload(response: httpx.Response) -> dict[str, str]:
    if response.status_code != 200:
        raise ConversionError(
            502,
            "upstream_error",
            "The exchange-rate provider returned an error.",
        )
    try:
        payload: Any = response.json()
    except (ValueError, RecursionError):
        payload = None
    if (
        not isinstance(payload, dict)
        or not payload
        or not all(
            _CURRENCY_CODE.fullmatch(code) and isinstance(name, str)
            for code, name in payload.items()
        )
    ):
        raise ConversionError(
            502,
            "invalid_upstream_response",
            "The exchange-rate provider returned an invalid currency list.",
        )
    return payload


async def _get_currencies() -> dict[str, str]:
    global _currencies_cache
    if _currencies_cache is not None and monotonic() < _currencies_cache[1]:
        return _currencies_cache[0]
    response = await _within_deadline(_request_currencies())
    currencies = _read_currencies_payload(response)
    _currencies_cache = (currencies, monotonic() + CURRENCIES_TTL_SECONDS)
    return currencies


async def _explain_unavailable_rate(
    error: ConversionError, source: str, target: str
) -> ConversionError:
    """Tell an unknown currency apart from a pair without a rate on that date.

    The list is only consulted after the provider has refused a rate. Successful
    conversions therefore never depend on it, and currencies that the ECB has
    since dropped still work for the dates on which they were published.
    """

    try:
        currencies = await _get_currencies()
    except ConversionError:
        return error
    unknown = [code for code in (source, target) if code not in currencies]
    if not unknown:
        return error
    return ConversionError(
        422,
        "unknown_currency",
        f"Not in the provider's currency list: {', '.join(unknown)}.",
    )


def _read_rate_payload(
    response: httpx.Response, source: str, target: str, asked_date: date
) -> RateRecord:
    if response.status_code in {400, 404, 422}:
        raise ConversionError(
            422,
            "rate_unavailable",
            "No rate is available for the requested currencies and date.",
        )
    if response.status_code >= 500:
        raise ConversionError(
            502,
            "upstream_error",
            "The exchange-rate provider returned an error.",
        )
    if not 200 <= response.status_code < 300:
        raise ConversionError(
            502,
            "upstream_error",
            "The exchange-rate provider returned an unexpected response.",
        )

    try:
        payload: Any = response.json(parse_float=Decimal)
    except (ValueError, RecursionError, InvalidOperation):
        raise ConversionError(
            502,
            "invalid_upstream_response",
            "The exchange-rate provider did not return valid JSON.",
        ) from None

    if not isinstance(payload, dict):
        raise ConversionError(
            502,
            "invalid_upstream_response",
            "The exchange-rate provider returned an invalid payload.",
        )

    payload_base = payload.get("base")
    if not isinstance(payload_base, str) or payload_base.upper() != source:
        raise ConversionError(
            502,
            "invalid_upstream_response",
            "The exchange-rate provider returned a rate for the wrong base currency.",
        )

    try:
        actual_date = date.fromisoformat(payload["date"])
        raw_rate = payload["rates"][target]
        rate = Decimal(str(raw_rate))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise ConversionError(
            502,
            "invalid_upstream_response",
            "The exchange-rate provider response did not contain a usable rate.",
        ) from None

    if (
        actual_date < FIRST_ECB_RATE_DATE
        or actual_date > asked_date
        or not rate.is_finite()
        or rate <= 0
        or rate > MAX_SAFE_JSON_NUMBER
        or float(rate) == 0.0
    ):
        raise ConversionError(
            502,
            "invalid_upstream_response",
            "The exchange-rate provider returned an invalid rate or date.",
        )
    return RateRecord(rate=rate, rate_date=actual_date)


def _calculate_result(amount: Decimal, rate: Decimal) -> Decimal:
    try:
        with localcontext() as context:
            # Preserve the exact product before rounding to cents, even when
            # the upstream rate has more than the default 28 significant digits.
            context.prec = max(
                28, len(amount.as_tuple().digits) + len(rate.as_tuple().digits)
            )
            result = (amount * rate).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
    except DecimalException:
        raise ConversionError(
            502,
            "invalid_upstream_response",
            "The exchange-rate provider returned a rate that cannot be used safely.",
        ) from None

    if result > MAX_SAFE_JSON_NUMBER:
        raise ConversionError(
            422,
            "amount_too_large",
            "The converted result is too large; use a smaller amount.",
        )
    return result


def _remember_rate(
    cache_key: CacheKey, record: RateRecord, ttl_seconds: float | None
) -> None:
    expires_at = None if ttl_seconds is None else monotonic() + ttl_seconds
    _rate_cache[cache_key] = CacheEntry(record=record, expires_at=expires_at)
    _rate_cache.move_to_end(cache_key)
    while len(_rate_cache) > MAX_CACHE_ENTRIES:
        _rate_cache.popitem(last=False)


async def _fetch_and_cache_rate(
    cache_key: CacheKey, source: str, target: str, asked_date: date
) -> RateRecord:
    shared_cache = _shared_cache
    # The upstream address is part of the shared key, so rates from a test
    # server can never be served as real ones.
    shared_key = (_upstream_base(), source, target, asked_date)
    if shared_cache is not None:
        found = await asyncio.to_thread(shared_cache.get, *shared_key)
        if found is not None:
            record, remaining = found
            _add_log_details(cache="shared")
            _remember_rate(cache_key, record, remaining)
            return record

    response = await _within_deadline(_request_rate(source, target, asked_date))
    try:
        record = _read_rate_payload(response, source, target, asked_date)
    except ConversionError as error:
        if error.code == "rate_unavailable":
            raise await _explain_unavailable_rate(error, source, target) from None
        raise

    ttl_seconds = TODAY_CACHE_TTL_SECONDS if asked_date == _today_utc() else None
    _remember_rate(cache_key, record, ttl_seconds)
    if shared_cache is not None:
        await asyncio.to_thread(shared_cache.put, *shared_key, record, ttl_seconds)
    return record


def _remove_inflight_request(
    cache_key: CacheKey, task: asyncio.Task[RateRecord]
) -> None:
    if _inflight_requests.get(cache_key) is task:
        _inflight_requests.pop(cache_key, None)
    if not task.cancelled():
        task.exception()


async def _get_rate(source: str, target: str, asked_date: date) -> RateRecord:
    cache_key = (source, target, asked_date)
    entry = _rate_cache.get(cache_key)
    if entry is not None:
        if entry.expires_at is None or monotonic() < entry.expires_at:
            _rate_cache.move_to_end(cache_key)
            _add_log_details(cache="memory")
            return entry.record
        _rate_cache.pop(cache_key, None)

    task = _inflight_requests.get(cache_key)
    _add_log_details(cache="miss" if task is None else "joined")
    if task is None:
        task = asyncio.create_task(
            _fetch_and_cache_rate(cache_key, source, target, asked_date)
        )
        _inflight_requests[cache_key] = task
        task.add_done_callback(
            lambda done, key=cache_key: _remove_inflight_request(key, done)
        )

    return await asyncio.shield(task)


def _json_number(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


@app.get(
    "/tools/convert",
    response_model=ConversionResponse,
    responses={
        422: {"model": ErrorResponse, "description": "Invalid request"},
        502: {"model": ErrorResponse, "description": "Upstream failure"},
        504: {"model": ErrorResponse, "description": "Upstream timeout"},
    },
)
async def convert(
    amount_raw: str = Query(..., alias="amount"),
    source_raw: str = Query(..., alias="from"),
    target_raw: str = Query(..., alias="to"),
    asked_date: date = Query(..., alias="date"),
) -> dict[str, int | float | str]:
    """Convert a positive monetary amount using an ECB reference rate."""

    amount = _parse_amount(amount_raw)
    source = _normalise_currency(source_raw)
    target = _normalise_currency(target_raw)
    if source == target:
        raise ConversionError(
            422,
            "same_currency",
            "Source and target currencies must be different.",
        )
    _validate_date(asked_date)
    _add_log_details(**{"from": source, "to": target, "date": asked_date.isoformat()})

    record = await _get_rate(source, target, asked_date)
    result = _calculate_result(amount, record.rate)
    return {
        "amount": _json_number(amount),
        "from": source,
        "to": target,
        "rate": _json_number(record.rate),
        "result": _json_number(result),
        "rate_date": record.rate_date.isoformat(),
        "asked_date": asked_date.isoformat(),
        "source": "ECB via frankfurter.dev",
    }


@app.get(
    "/tools/currencies",
    response_model=CurrenciesResponse,
    responses={
        502: {"model": ErrorResponse, "description": "Upstream failure"},
        504: {"model": ErrorResponse, "description": "Upstream timeout"},
    },
)
async def list_currencies() -> dict[str, Any]:
    """List the currencies that the provider currently supports."""

    return {
        "currencies": await _get_currencies(),
        "source": "ECB via frankfurter.dev",
    }
