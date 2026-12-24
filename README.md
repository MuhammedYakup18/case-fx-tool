# fx-conversion-api

A small FastAPI service that converts a positive monetary amount using daily
ECB reference rates provided by Frankfurter v1. It fails closed: an unavailable
or malformed upstream response never becomes a made-up conversion.

## Setup and run

Python 3.11+ is required.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./run.sh
```

The service listens on `PORT` (default `8080`). `FX_UPSTREAM_BASE` selects the
upstream host (default `https://api.frankfurter.dev`); `/v1/<date>` is appended
by the service.

```bash
PORT=9000 FX_UPSTREAM_BASE=http://localhost:9999 ./run.sh
```

Example:

```bash
curl 'http://localhost:8080/tools/convert?amount=250&from=EUR&to=TRY&date=2026-08-28'
```

List the currencies that the provider currently supports:

```bash
curl 'http://localhost:8080/tools/currencies'
```

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8080` | Port to listen on. |
| `FX_UPSTREAM_BASE` | `https://api.frankfurter.dev` | Upstream host. |
| `FX_CACHE_PATH` | not set | SQLite file for a rate cache shared by all workers. |
| `WEB_CONCURRENCY` | `1` | Number of worker processes (read by Uvicorn). |

Run several workers that share one cache:

```bash
WEB_CONCURRENCY=4 FX_CACHE_PATH=./rates.db ./run.sh
```

Interactive OpenAPI documentation is available at `http://localhost:8080/docs`.
Its success and error schemas match the actual JSON responses.

## Tests

```bash
./test.sh
```

The tests fake every upstream response and make no network calls. They cover a
successful conversion, weekend rate attribution, cache expiry, concurrent
request sharing and recovery, invalid inputs, out-of-range dates, upstream
failures, deeply nested/malformed JSON, exact cent rounding with high-precision
rates, and total fetch timeouts even when the upstream keeps sending data. They
also cover cache eviction, the shared cache and its failures, the currency list,
the reused HTTP client, and the log format.

## Behaviour

| Case | Behaviour |
|---|---|
| Working day | Return the upstream rate and its date. |
| Weekend or holiday | Accept Frankfurter's previous published rate, while keeping the requested date in `asked_date` and the actual publication date in `rate_date`. |
| Future date | Return `422 future_date`. |
| Before 1999-01-04 | Return `422 date_before_series`. |
| Invalid currency format | Return `422 invalid_currency`; a code that is not in the provider's list returns `422 unknown_currency`; a known pair without a rate on that date returns `422 rate_unavailable`. |
| Same source and target | Return `422 same_currency` rather than attributing a synthetic `1.0` rate to the ECB. |
| Missing, non-numeric, zero, or negative amount | Return a `422` error. |
| More than two amount decimal places | Return `422 invalid_amount_precision`; the tool treats the input as a monetary amount. |
| Amount above 1,000,000,000, or a converted result too large to represent safely as a JSON number | Return `422 amount_too_large` instead of rounding or crashing. |
| Upstream date before the ECB series, after the requested date, or rate too small/large to preserve as a JSON number | Return `502 invalid_upstream_response`. |
| Slow, unreachable, 5xx, or malformed upstream | Return a `502`/`504` error and no conversion. |

Currency codes are trimmed and normalised to uppercase. Fractional JSON numbers
are parsed directly as `Decimal`, and multiplication preserves their precision.
Only the final converted amount is rounded to two decimals with `ROUND_HALF_UP`.

Each upstream fetch has a five-second total deadline as well as HTTPX's network
timeouts. The deadline also stops responses that keep sending small chunks.
On timeout the shared fetch is cancelled, callers receive `504 upstream_timeout`,
and a later request can retry.

The currency list is only checked after the provider refuses a rate. Successful
conversions do not depend on it, and a currency that has since left the list still
works for the dates on which it had a rate. The list is cached for 24 hours. If it
cannot be fetched, the error stays `rate_unavailable`.

One HTTP client is opened at startup and reused, so requests share connections.

### Caching

Rates are cached in process by `(from, to, asked_date)`, so requests for
different dates cannot share a rate. Historical entries do not expire because
published ECB rates are immutable. An entry for the current UTC date expires
after five minutes, allowing a value fetched before the daily publication to be
refreshed. Concurrent cache misses for the same key share one upstream request;
an upstream failure is not cached and a later request can retry. Each process keeps
at most 10,000 rates and drops the least recently used one first.

With `FX_CACHE_PATH` set, workers on the same machine also share rates through a
SQLite file, which survives restarts. It holds up to 100,000 rates. Entries are
separated by upstream address, so rates from a test server are never served as real
ones. If the file cannot be used, the service logs the problem and continues with
its in-process cache. Concurrent misses are only merged within one worker.

### Logging

Every request writes one JSON line to stdout. The amount is never logged.

```json
{"time": "2026-12-24T16:00:00+00:00", "level": "info", "event": "request", "request_id": "6f1c…", "method": "GET", "path": "/tools/convert", "status": 200, "duration_ms": 84.2, "from": "EUR", "to": "TRY", "date": "2026-08-28", "cache": "miss"}
```

`cache` is `memory`, `shared`, `joined` (waited for another request's fetch) or
`miss`. Failed requests include the `error` code. The same `request_id` is returned
in the `X-Request-ID` header.

## Error codes

Every failure has a non-2xx status and the same body shape:

```json
{"error": "short_machine_code", "message": "A readable sentence."}
```

| Status | Code | Meaning |
|---|---|---|
| 422 | `invalid_request` | A required query value is missing or malformed. |
| 422 | `invalid_amount` | Amount is not finite and greater than zero. |
| 422 | `invalid_amount_precision` | Amount has more than two decimal places. |
| 422 | `amount_too_large` | The amount or converted result exceeds the supported numeric range. |
| 422 | `invalid_currency` | A currency code is not exactly three letters. |
| 422 | `same_currency` | Source and target are the same. |
| 422 | `future_date` | The requested date is in the future. |
| 422 | `date_before_series` | The requested date predates the ECB series. |
| 422 | `unknown_currency` | A well-formed code is not in the provider's currency list. |
| 422 | `rate_unavailable` | Frankfurter has no rate for the pair and date. |
| 502 | `upstream_unavailable` | The upstream could not be reached. |
| 502 | `upstream_error` | The upstream returned an error status. |
| 502 | `invalid_upstream_response` | JSON, base currency, date, or rate data was inconsistent or unsafe to represent. |
| 504 | `upstream_timeout` | The upstream exceeded a network timeout or the five-second total fetch deadline. |
