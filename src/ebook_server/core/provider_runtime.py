"""Shared runtime state for metadata-provider lookups (#220, option G2).

Three pieces of state outlive one lookup:

* a **circuit breaker** per provider: after ``failure_threshold`` consecutive failed
  lookups the provider is skipped (reported as an error, "circuit open") until
  ``cooldown_seconds`` have passed, so a dead provider no longer costs its full
  timeout on every book of an import run;
* a **result cache** for identical queries (the same provider, title hints, author,
  ISBN and folder hint), so the books of a series or the other formats of one book
  reuse a lookup instead of repeating it. Failures are never cached;
* a **request budget** per provider, counted at the transport boundary with a
  daily reset and optional reserve for interactive lookups (#235).

RQ runs every job in a fresh work horse, so the state lives in Redis when
``BOOK_SCANNER_QUEUE_URL`` is configured, like the provider rate limiter. Without
Redis (development, tests, inline queue) an in-process store is used, and an
unreachable Redis falls back to it for caches, breakers and unconfigured budgets.
Configured budgets pause outbound requests until shared accounting is available.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import time as daily_time
from email.utils import parsedate_to_datetime
from typing import Any, Literal, NotRequired, Protocol, TypedDict
from urllib.error import HTTPError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from django.conf import settings as django_settings
from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = structlog.get_logger(__name__)

REDIS_KEY_PREFIX = "ebook-server:metadata-provider:"
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 120.0
DEFAULT_CACHE_SECONDS = 900.0
# Cached payloads are bounded: a provider answer larger than this is not stored.
MAX_CACHED_BYTES = 512 * 1024
QUOTA_RETRY_AFTER_MIN_SECONDS = 300
QUOTA_STATE_RETRY_SECONDS = 60
_MAX_REMOTE_BLOCK_SECONDS = 7 * 24 * 60 * 60
_QUOTA_RESUME_GRACE_SECONDS = 2 * 24 * 60 * 60

# All Redis workers observe the same check-and-charge result. The count key is
# scoped to the reset boundary and expires at it. A provider-wide block also
# handles a remote Retry-After that extends beyond that boundary.
_REQUEST_BUDGET_LUA = """
local blocked_until = tonumber(redis.call('GET', KEYS[2]) or '0')
local count = tonumber(redis.call('GET', KEYS[1]) or '0')
local now = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
if ARGV[4] == '1' and limit > 0 and count < limit and blocked_until <= now then
    redis.call('SET', KEYS[1], count + 1, 'EXAT', ARGV[3])
end
return { count, blocked_until }
"""
_BLOCK_BUDGET_LUA = """
local prior = tonumber(redis.call('GET', KEYS[1]) or '0')
local latest = math.max(prior, tonumber(ARGV[1]))
if latest > prior then
    redis.call('SET', KEYS[1], latest, 'EXAT', latest)
end
return latest
"""


def _parse_reset(value: str) -> tuple[daily_time, ZoneInfo]:
    match = re.fullmatch(r"([0-2][0-9]):([0-5][0-9])\s+([^\s]+)", value)
    if match is None or int(match[1]) >= 24:
        raise ValueError("reset must use HH:MM IANA_TIME_ZONE")
    try:
        return daily_time(int(match[1]), int(match[2])), ZoneInfo(match[3])
    except ZoneInfoNotFoundError:
        raise ValueError("reset must name a known IANA time zone") from None


class ProviderBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    per_day: int = Field(strict=True, gt=0)
    reset: str = "00:00 UTC"
    interactive_reserve: int = Field(default=0, strict=True, ge=0)
    on_exhaustion: Literal["wait", "skip"] = "wait"

    @model_validator(mode="after")
    def validate_budget(self) -> ProviderBudget:
        _parse_reset(self.reset)
        if self.interactive_reserve >= self.per_day:
            raise ValueError("interactive_reserve must be less than per_day")
        return self


class ProviderQuotaExhausted(Exception):
    """This provider can take requests again at `reset_at` (UTC)."""

    def __init__(self, provider_id: str, reset_at: datetime) -> None:
        super().__init__(provider_id, reset_at)
        self.provider_id = provider_id
        self.reset_at = reset_at

    def __str__(self) -> str:
        return f"quota exhausted until {self.reset_at:%Y-%m-%d %H:%M:%S UTC}"


class ProviderQuotaStateUnavailable(ProviderQuotaExhausted):
    """Shared quota accounting is unavailable, so no request was sent."""

    def __str__(self) -> str:
        return f"quota accounting unavailable; retry at {self.reset_at:%Y-%m-%d %H:%M:%S UTC}"


@dataclass(frozen=True)
class QuotaContext:
    interactive: bool = False
    wait: bool | None = False
    resume_key: str | None = None


_DEFAULT_QUOTA_CONTEXT = QuotaContext()
_quota_context: ContextVar[QuotaContext] = ContextVar(
    "metadata_provider_quota", default=_DEFAULT_QUOTA_CONTEXT
)


@contextmanager
def provider_quota_context(
    *, interactive: bool = False, wait: bool | None = None, resume_key: str | None = None
) -> Iterator[None]:
    """Select reserve eligibility and whether a lookup should defer on exhausted quota."""
    token = _quota_context.set(
        QuotaContext(interactive=interactive, wait=wait, resume_key=resume_key)
    )
    try:
        yield
    finally:
        _quota_context.reset(token)


def _budgets() -> Mapping[str, ProviderBudget | dict[str, Any]]:
    return getattr(django_settings, "BOOK_SCANNER_METADATA_PROVIDER_BUDGETS", {})


def _budget(provider_id: str) -> ProviderBudget | None:
    raw = _budgets().get(provider_id)
    if raw is None or isinstance(raw, ProviderBudget):
        return raw
    return ProviderBudget.model_validate(raw)


def wait_for_provider_quota(provider_id: str) -> bool:
    context_wait = _quota_context.get().wait
    if context_wait is not None:
        return context_wait
    budget = _budget(provider_id)
    return budget is None or budget.on_exhaustion == "wait"


def requires_budgeted_provider(provider_id: str) -> bool:
    """Whether an early match must still wait for this budgeted provider's answer."""
    return _budget(provider_id) is not None and wait_for_provider_quota(provider_id)


def _now() -> datetime:
    return datetime.now(UTC)


def _reset_at(now: datetime, reset: str) -> datetime:
    local_time, zone = _parse_reset(reset)
    local_day = now.astimezone(zone).date()
    boundary = datetime.combine(local_day, local_time, zone).astimezone(UTC)
    if boundary <= now:
        boundary = datetime.combine(local_day + timedelta(days=1), local_time, zone).astimezone(UTC)
    return boundary


@dataclass(frozen=True)
class RuntimeSettings:
    failure_threshold: int
    cooldown_seconds: float
    cache_seconds: float


def runtime_settings() -> RuntimeSettings:
    def setting(name: str, default: Any) -> Any:
        return getattr(django_settings, f"BOOK_SCANNER_METADATA_PROVIDER_{name}", default)

    return RuntimeSettings(
        failure_threshold=int(setting("BREAKER_FAILURES", DEFAULT_FAILURE_THRESHOLD)),
        cooldown_seconds=float(setting("BREAKER_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS)),
        cache_seconds=float(setting("CACHE_SECONDS", DEFAULT_CACHE_SECONDS)),
    )


class ProviderStateStore(Protocol):
    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str, ttl_seconds: float) -> None: ...

    def increment(self, key: str, ttl_seconds: float) -> int: ...

    def delete(self, key: str) -> None: ...

    def request_budget(
        self, provider_id: str, now: float, reset: int, limit: int, consume: bool
    ) -> tuple[int, int]: ...

    def block_budget(self, provider_id: str, until: int) -> int: ...


class LocalProviderStateStore:
    """Thread-safe in-process store with expiry."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._values: dict[str, tuple[str, float]] = {}
        self._counts: dict[str, tuple[int, int]] = {}
        self._blocked_until: dict[str, int] = {}

    def _live(self, key: str) -> str | None:
        item = self._values.get(key)
        if item is None:
            return None
        if item[1] <= self._clock():
            del self._values[key]
            return None
        return item[0]

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._live(key)

    def set(self, key: str, value: str, ttl_seconds: float) -> None:
        with self._lock:
            self._values[key] = (value, self._clock() + max(ttl_seconds, 0.001))

    def increment(self, key: str, ttl_seconds: float) -> int:
        with self._lock:
            count = int(self._live(key) or 0) + 1
            self._values[key] = (str(count), self._clock() + max(ttl_seconds, 0.001))
            return count

    def delete(self, key: str) -> None:
        with self._lock:
            self._values.pop(key, None)

    def request_budget(
        self, provider_id: str, now: float, reset: int, limit: int, consume: bool
    ) -> tuple[int, int]:
        with self._lock:
            previous_reset, count = self._counts.get(provider_id, (0, 0))
            if previous_reset != reset:
                count = 0
            blocked_until = self._blocked_until.get(provider_id, 0)
            if consume and 0 <= count < limit and blocked_until <= now:
                self._counts[provider_id] = (reset, count + 1)
            return count, blocked_until

    def block_budget(self, provider_id: str, until: int) -> int:
        with self._lock:
            latest = max(self._blocked_until.get(provider_id, 0), until)
            self._blocked_until[provider_id] = latest
            return latest


class RedisProviderStateStore:
    """Store shared by every worker process using the same Redis."""

    def __init__(self, client: Any, fallback: ProviderStateStore | None = None) -> None:
        self._client = client
        self._fallback = fallback or LocalProviderStateStore()

    def request_budget(
        self, provider_id: str, now: float, reset: int, limit: int, consume: bool
    ) -> tuple[int, int]:
        keys = [
            f"{REDIS_KEY_PREFIX}budget-count:{provider_id}:{reset}",
            f"{REDIS_KEY_PREFIX}budget-block:{provider_id}",
        ]
        try:
            count, blocked_until = self._client.eval(
                _REQUEST_BUDGET_LUA, len(keys), *keys, now, limit, reset, int(consume)
            )
            return int(count), int(blocked_until)
        except Exception as exc:
            self._failed(exc)
            if reset:
                retry_at = datetime.fromtimestamp(math.ceil(now) + QUOTA_STATE_RETRY_SECONDS, UTC)
                raise ProviderQuotaStateUnavailable(provider_id, retry_at) from None
            return self._fallback.request_budget(provider_id, now, reset, limit, consume)

    def block_budget(self, provider_id: str, until: int) -> int:
        try:
            return int(
                self._client.eval(
                    _BLOCK_BUDGET_LUA, 1, f"{REDIS_KEY_PREFIX}budget-block:{provider_id}", until
                )
            )
        except Exception as exc:
            self._failed(exc)
            return self._fallback.block_budget(provider_id, until)

    def _failed(self, exc: Exception) -> None:
        logger.warning("provider_state_redis_unavailable", error_type=type(exc).__name__)

    def get(self, key: str) -> str | None:
        try:
            value = self._client.get(REDIS_KEY_PREFIX + key)
        except Exception as exc:  # Redis outage must not block metadata lookups.
            self._failed(exc)
            return self._fallback.get(key)
        if value is None:
            return None
        return value.decode("utf-8") if isinstance(value, bytes) else str(value)

    def set(self, key: str, value: str, ttl_seconds: float) -> None:
        try:
            self._client.set(REDIS_KEY_PREFIX + key, value, px=max(1, round(ttl_seconds * 1000)))
        except Exception as exc:
            self._failed(exc)
            self._fallback.set(key, value, ttl_seconds)

    def increment(self, key: str, ttl_seconds: float) -> int:
        try:
            pipe = self._client.pipeline()
            pipe.incr(REDIS_KEY_PREFIX + key)
            pipe.pexpire(REDIS_KEY_PREFIX + key, max(1, round(ttl_seconds * 1000)))
            count, _ = pipe.execute()
            return int(count)
        except Exception as exc:
            self._failed(exc)
            return self._fallback.increment(key, ttl_seconds)

    def delete(self, key: str) -> None:
        try:
            self._client.delete(REDIS_KEY_PREFIX + key)
        except Exception as exc:
            self._failed(exc)
            self._fallback.delete(key)


_store: ProviderStateStore | None = None
_store_lock = threading.Lock()


def _build_store() -> ProviderStateStore:
    redis_url = getattr(django_settings, "BOOK_SCANNER_QUEUE_URL", None)
    if redis_url and not redis_url.startswith("inline://"):
        from redis import Redis

        return RedisProviderStateStore(
            Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
        )
    return LocalProviderStateStore()


def get_store() -> ProviderStateStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = _build_store()
        return _store


def set_store(store: ProviderStateStore | None) -> None:
    """Replace the process-wide store (tests); ``None`` rebuilds it from settings."""
    global _store
    with _store_lock:
        _store = store


def check_request_budget(provider_id: str, *, consume: bool = False) -> None:
    """Check eligibility. Charge one request only at the outbound send boundary."""
    now = _now()
    budget = _budget(provider_id)
    reset = int(_reset_at(now, budget.reset).timestamp()) if budget is not None else 0
    limit = budget.per_day if budget is not None else 0
    if budget is not None and not _quota_context.get().interactive:
        limit -= budget.interactive_reserve
    count, blocked_until = get_store().request_budget(
        provider_id, now.timestamp(), reset, limit, consume
    )
    deadline = max(blocked_until, reset if limit and count >= limit else 0)
    if deadline > now.timestamp():
        raise ProviderQuotaExhausted(provider_id, datetime.fromtimestamp(deadline, UTC))


class ProviderBudgetStatus(TypedDict):
    remaining: int | None
    reset_at: datetime | None
    exhausted: bool
    bulk_exhausted: bool
    blocked_until: datetime | None
    accounting_available: NotRequired[bool]


def provider_budget_status(provider_ids: Iterable[str] = ()) -> dict[str, ProviderBudgetStatus]:
    """Snapshot fixed daily budgets plus remote exhaustion of the supplied providers."""
    now = _now()
    result: dict[str, ProviderBudgetStatus] = {}
    for provider_id in sorted(set(_budgets()).union(provider_ids)):
        budget = _budget(provider_id)
        reset = _reset_at(now, budget.reset) if budget is not None else None
        try:
            count, blocked = get_store().request_budget(
                provider_id, now.timestamp(), int(reset.timestamp()) if reset else 0, 0, False
            )
        except ProviderQuotaStateUnavailable:
            result[provider_id] = {
                "remaining": None,
                "reset_at": reset,
                "exhausted": False,
                "bulk_exhausted": False,
                "blocked_until": None,
                "accounting_available": False,
            }
            continue
        blocked_until = datetime.fromtimestamp(blocked, UTC) if blocked > now.timestamp() else None
        if budget is None and blocked_until is None:
            continue
        remaining = 0 if blocked_until else max(budget.per_day - count, 0) if budget else None
        result[provider_id] = {
            "remaining": remaining,
            "reset_at": reset,
            "exhausted": remaining == 0,
            "bulk_exhausted": remaining is not None
            and remaining <= (budget.interactive_reserve if budget else 0),
            "blocked_until": blocked_until,
        }
    return result


def _retry_after_deadline(raw_value: str | None, now: datetime) -> datetime | None:
    if not raw_value:
        return None
    try:
        if raw_value.isascii() and raw_value.isdecimal():
            seconds = int(raw_value)
        else:
            deadline = parsedate_to_datetime(raw_value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
            seconds = math.ceil((deadline - now).total_seconds())
    except (ValueError, OverflowError):
        return None
    if seconds < QUOTA_RETRY_AFTER_MIN_SECONDS:
        return None
    return now + timedelta(seconds=min(seconds, _MAX_REMOTE_BLOCK_SECONDS))


def block_on_quota_response(
    provider_id: str, status: int, retry_after: str | None, body: bytes = b""
) -> None:
    """Record an explicit quota 429 separately from ordinary transient failures."""
    if status != 429:
        return
    now = _now()
    deadline = _retry_after_deadline(retry_after, now)
    lower_body = body.lower()
    if b"queries per day" in lower_body or b"resource_exhausted" in lower_body:
        budget = _budget(provider_id)
        default_reset = "00:00 America/Los_Angeles" if provider_id == "googlebooks" else "00:00 UTC"
        reset = _reset_at(now, budget.reset if budget else default_reset)
        deadline = max(deadline, reset) if deadline else reset
    if deadline is None:
        return
    blocked = get_store().block_budget(provider_id, math.ceil(deadline.timestamp()))
    reset_at = datetime.fromtimestamp(blocked, UTC)
    logger.warning(
        "metadata_provider_quota_exhausted", provider_id=provider_id, reset_at=reset_at.isoformat()
    )
    raise ProviderQuotaExhausted(provider_id, reset_at) from None


def inspect_quota_http_error(provider_id: str, error: HTTPError) -> None:
    """Inspect only a bounded prefix of a 429 response and discard its contents."""
    if error.code != 429:
        return
    try:
        body = error.read(8192) if error.fp is not None else b""
    except OSError:
        body = b""
    finally:
        error.close()
    retry_after = error.headers.get("Retry-After") if error.headers is not None else None
    block_on_quota_response(provider_id, error.code, retry_after, body)


def _resume_key(cache_key: str, *, kind: str) -> str | None:
    job_key = _quota_context.get().resume_key
    if job_key is None:
        return None
    digest = hashlib.sha256(f"{job_key}\0{cache_key}".encode()).hexdigest()
    return f"quota-resume:{kind}:{digest}"


def _resume_ttl(reset_at: datetime) -> float:
    return max(0, (reset_at - _now()).total_seconds()) + _QUOTA_RESUME_GRACE_SECONDS


def resumed_result(cache_key: str) -> list[dict[str, Any]] | None:
    key = _resume_key(cache_key, kind="result")
    return _load_result(key) if key else None


def save_resumed_result(cache_key: str, rows: list[dict[str, Any]], reset_at: datetime) -> None:
    key = _resume_key(cache_key, kind="result")
    if key is not None:
        _store_result(key, rows, _resume_ttl(reset_at))


def clear_quota_resume(cache_key: str) -> None:
    for kind in ("result", "requests"):
        key = _resume_key(cache_key, kind=kind)
        if key is not None:
            get_store().delete(key)


@dataclass
class QuotaRequestCheckpoints:
    payloads: dict[str, str]
    size: int


_checkpoints: ContextVar[QuotaRequestCheckpoints | None] = ContextVar(
    "metadata_provider_request_checkpoints", default=None
)


@contextmanager
def quota_request_checkpoints(cache_key: str) -> Iterator[None]:
    """Checkpoint successful subrequests when a multi-request search must pause."""
    key = _resume_key(cache_key, kind="requests")
    if key is None:
        yield
        return
    cache = get_store().get(key) or "{}"
    try:
        payloads = json.loads(cache)
    except ValueError:
        payloads = None
    if not isinstance(payloads, dict) or not all(isinstance(v, str) for v in payloads.values()):
        payloads, cache = {}, "{}"
    checkpoints = QuotaRequestCheckpoints(payloads, len(cache.encode()))
    token = _checkpoints.set(checkpoints)
    try:
        yield
    except ProviderQuotaExhausted as exc:
        if wait_for_provider_quota(exc.provider_id) and checkpoints.payloads:
            serialized = json.dumps(checkpoints.payloads, ensure_ascii=False)
            if len(serialized.encode()) <= MAX_CACHED_BYTES:
                get_store().set(key, serialized, _resume_ttl(exc.reset_at))
        raise
    finally:
        _checkpoints.reset(token)


def quota_checkpointed_request[Result](
    request_key: str | bytes,
    request: Callable[[], Result],
    *,
    encode: Callable[[Result], str],
    decode: Callable[[str], Result],
) -> Result:
    checkpoints = _checkpoints.get()
    if checkpoints is None:
        return request()
    digest = hashlib.sha256(
        request_key.encode() if isinstance(request_key, str) else request_key
    ).hexdigest()
    stored = checkpoints.payloads.get(digest)
    if stored is not None:
        return decode(stored)
    result = request()
    payload = encode(result)
    size = len(json.dumps({digest: payload}, ensure_ascii=False).encode())
    if checkpoints.size + size <= MAX_CACHED_BYTES:
        checkpoints.size += size
        checkpoints.payloads[digest] = payload
    return result


# --- Circuit breaker ---------------------------------------------------------------------


def _failures_key(provider_id: str) -> str:
    return f"failures:{provider_id}"


def _open_key(provider_id: str) -> str:
    return f"open:{provider_id}"


def breaker_open(provider_id: str) -> bool:
    """Whether ``provider_id`` failed repeatedly and is skipped for now."""
    return get_store().get(_open_key(provider_id)) is not None


def record_failure(provider_id: str) -> bool:
    """Count one failed lookup; returns True when this failure opened the breaker."""
    config = runtime_settings()
    if config.failure_threshold <= 0:
        return False
    store = get_store()
    failures = store.increment(_failures_key(provider_id), config.cooldown_seconds)
    if failures < config.failure_threshold:
        return False
    store.set(_open_key(provider_id), str(failures), config.cooldown_seconds)
    store.delete(_failures_key(provider_id))
    logger.warning(
        "metadata_provider_circuit_opened",
        provider_id=provider_id,
        consecutive_failures=failures,
        cooldown_seconds=config.cooldown_seconds,
    )
    return True


def record_success(provider_id: str) -> None:
    get_store().delete(_failures_key(provider_id))


# --- Result cache ------------------------------------------------------------------------


def query_key(provider_id: str, query: dict[str, Any]) -> str:
    """Stable cache key for one provider query (no raw values, only a digest)."""
    payload = json.dumps({"provider": provider_id, **query}, sort_keys=True, default=str)
    return "result:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def cached_result(key: str) -> list[dict[str, Any]] | None:
    if runtime_settings().cache_seconds <= 0:
        return None
    return _load_result(key)


def _load_result(key: str) -> list[dict[str, Any]] | None:
    value = get_store().get(key)
    if value is None:
        return None
    try:
        rows = json.loads(value)
    except ValueError:
        return None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    return rows


def store_result(key: str, rows: list[dict[str, Any]]) -> None:
    ttl = runtime_settings().cache_seconds
    if ttl <= 0:
        return
    _store_result(key, rows, ttl)


def _store_result(key: str, rows: list[dict[str, Any]], ttl: float) -> None:
    try:
        value = json.dumps(rows)
    except (TypeError, ValueError):
        return  # not JSON-safe: simply not reused
    if len(value) > MAX_CACHED_BYTES:
        return
    get_store().set(key, value, ttl)
