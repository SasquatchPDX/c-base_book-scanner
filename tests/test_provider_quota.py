from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import format_datetime
from io import BytesIO
from typing import Any
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest
from django.test import override_settings
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from ebook_server.core import identification, metadata_providers, provider_runtime
from ebook_server.core.identification import IdentificationInput
from ebook_server.core.provider_runtime import (
    ProviderBudget,
    ProviderQuotaExhausted,
    ProviderQuotaStateUnavailable,
    RedisProviderStateStore,
    block_on_quota_response,
    check_request_budget,
    provider_budget_status,
    provider_quota_context,
)
from ebook_server.core.rate_limit import (
    LocalRateLimiter,
    get_rate_limiter,
    set_rate_limiter,
    throttle_provider,
)

TEST_API_KEY = "secret-test-google-key"
GOOGLE_BUDGET = {
    "per_day": 3,
    "reset": "00:00 America/Los_Angeles",
    "interactive_reserve": 1,
}


class _Response(BytesIO):
    status = 200


def _signals(*, isbns: list[str] | None = None) -> IdentificationInput:
    return IdentificationInput(
        title_hints=["Momo"],
        author_hints=["Michael Ende"],
        isbns=isbns or [],
        folder_hints=[],
        language=None,
        publisher=None,
        description=None,
    )


@override_settings(BOOK_SCANNER_METADATA_PROVIDER_BUDGETS={"googlebooks": GOOGLE_BUDGET})
def test_daily_limit_reserve_and_pacific_day_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 3, 8, 7, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(provider_runtime, "_now", lambda: now)
    assert provider_budget_status()["googlebooks"]["remaining"] == 3
    for _ in range(2):
        throttle_provider("googlebooks")
    with pytest.raises(ProviderQuotaExhausted) as exc:
        throttle_provider("googlebooks")
    assert exc.value.reset_at == datetime(2026, 3, 8, 8, tzinfo=UTC)
    assert provider_budget_status()["googlebooks"] == {
        "remaining": 1,
        "reset_at": exc.value.reset_at,
        "exhausted": False,
        "bulk_exhausted": True,
        "blocked_until": None,
    }
    with provider_quota_context(interactive=True, wait=False):
        throttle_provider("googlebooks")
        with pytest.raises(ProviderQuotaExhausted):
            throttle_provider("googlebooks")
    assert provider_budget_status()["googlebooks"]["exhausted"]

    now = exc.value.reset_at
    throttle_provider("googlebooks")
    snapshot = provider_budget_status()["googlebooks"]
    assert snapshot["remaining"] == 2
    # DST starts on this local day, so midnight advances by only 23 elapsed hours.
    assert snapshot["reset_at"] == now + timedelta(hours=23)


@pytest.mark.parametrize(
    "config",
    [
        {"per_day": 0},
        {"per_day": 1, "interactive_reserve": 1},
        {"per_day": 1, "reset": "99:00 UTC"},
        {"per_day": 1, "reset": "00:00 Not/AZone"},
        {"per_day": 1, "on_exhaustion": "guess"},
    ],
)
def test_invalid_budget_configuration_is_rejected(config: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ProviderBudget.model_validate(config)


def test_long_retry_after_uses_its_deadline_and_short_429_remains_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 29, 13, tzinfo=UTC)
    monkeypatch.setattr(provider_runtime, "_now", lambda: now)
    block_on_quota_response("dnb", 429, "20")
    check_request_budget("dnb")

    remote_reset = now + timedelta(hours=1)
    with pytest.raises(ProviderQuotaExhausted) as exc:
        block_on_quota_response("dnb", 429, format_datetime(remote_reset, usegmt=True))
    assert exc.value.reset_at == remote_reset
    assert provider_budget_status(["dnb"])["dnb"]["blocked_until"] == remote_reset
    now += timedelta(minutes=30)
    with pytest.raises(ProviderQuotaExhausted):
        check_request_budget("dnb")
    now = remote_reset
    check_request_budget("dnb")


@override_settings(BOOK_SCANNER_GOOGLE_BOOKS_API_KEY=TEST_API_KEY)
def test_remote_daily_exhaustion_is_shared_without_counting_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 29, 13, tzinfo=UTC)
    monkeypatch.setattr(provider_runtime, "_now", lambda: now)
    provider = metadata_providers.GoogleBooksMetadataProvider()
    monkeypatch.setattr(identification, "_provider_instances", lambda: [provider])
    calls = 0

    def reject(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise HTTPError(
            f"https://www.googleapis.com/books/v1/volumes?key={TEST_API_KEY}",
            429,
            "daily quota",
            Message(),
            BytesIO(b'{"status":"RESOURCE_EXHAUSTED","message":"Queries per day"}'),
        )

    monkeypatch.setattr(metadata_providers, "urlopen", reject)
    _, outcomes = identification.resolve_candidates_with_report(_signals())
    assert outcomes[0].status == "quota_exhausted"
    assert outcomes[0].as_dict()["reset_at"] == "2026-11-30T08:00:00+00:00"
    assert TEST_API_KEY not in outcomes[0].error
    assert provider_runtime.get_store().get("failures:googlebooks") is None
    with provider_quota_context(wait=True), pytest.raises(ProviderQuotaExhausted):
        identification.resolve_candidates_with_report(_signals())
    assert calls == 1


@override_settings(
    BOOK_SCANNER_GOOGLE_BOOKS_API_KEY=TEST_API_KEY,
    BOOK_SCANNER_METADATA_PROVIDER_CACHE_SECONDS=0,
    BOOK_SCANNER_METADATA_PROVIDER_BUDGETS={"googlebooks": {"per_day": 1}},
)
def test_quota_resume_does_not_repeat_successful_providers_or_subrequests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 29, 13, tzinfo=UTC)
    monkeypatch.setattr(provider_runtime, "_now", lambda: now)
    provider = metadata_providers.GoogleBooksMetadataProvider()
    google_calls: list[str] = []

    def google_answer(request: Any, **_kwargs: Any) -> _Response:
        google_calls.append(request.full_url)
        return _Response(b'{"totalItems": 0}')

    monkeypatch.setattr(metadata_providers, "urlopen", google_answer)

    class AlreadyAnsweredProvider:
        provider_id = "already_answered"
        calls = 0

        def search(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            self.calls += 1
            return [{"key": "hit", "title": "Momo", "author_name": ["Michael Ende"]}]

    answered = AlreadyAnsweredProvider()
    monkeypatch.setattr(identification, "_provider_instances", lambda: [provider, answered])
    signals = _signals(isbns=["9783522128001"])
    with (
        provider_quota_context(wait=True, resume_key="import:test"),
        pytest.raises(ProviderQuotaExhausted) as exc,
    ):
        identification.resolve_candidates_with_report(signals, allow_early_exit=False)
    assert "isbn" in google_calls[0]
    assert len(google_calls) == 1 and answered.calls == 1

    now = exc.value.reset_at
    with provider_quota_context(wait=True, resume_key="import:test"):
        _, outcomes = identification.resolve_candidates_with_report(signals, allow_early_exit=False)
    assert [outcome.status for outcome in outcomes] == ["no_results", "results"]
    assert [outcome.cached for outcome in outcomes] == [False, True]
    assert len(google_calls) == 2 and answered.calls == 1
    assert "isbn" not in google_calls[1]


@override_settings(BOOK_SCANNER_METADATA_PROVIDER_BUDGETS={"openlibrary": {"per_day": 2}})
def test_openlibrary_counts_each_attempt_when_it_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def request(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            headers = Message()
            headers["Retry-After"] = "0"
            raise HTTPError("https://openlibrary.org", 429, "transient", headers, None)
        return _Response(b'{"docs":[]}')

    monkeypatch.setattr(identification, "urlopen", request)
    assert identification.OpenLibraryMetadataProvider().search("Book") == []
    assert calls == 2
    assert provider_budget_status()["openlibrary"]["remaining"] == 0


@override_settings(
    BOOK_SCANNER_GOOGLE_BOOKS_API_KEY=TEST_API_KEY,
    BOOK_SCANNER_METADATA_PROVIDER_BUDGETS={"googlebooks": {"per_day": 1, "on_exhaustion": "skip"}},
)
def test_provider_skip_policy_is_respected_but_bulk_can_force_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = metadata_providers.GoogleBooksMetadataProvider()
    monkeypatch.setattr(identification, "_provider_instances", lambda: [provider])
    throttle_provider("googlebooks")
    with provider_quota_context(wait=None):
        _, outcomes = identification.resolve_candidates_with_report(_signals())
    assert outcomes[0].status == "quota_exhausted"
    assert provider_runtime.get_store().get("failures:googlebooks") is None
    with provider_quota_context(wait=True), pytest.raises(ProviderQuotaExhausted):
        identification.resolve_candidates_with_report(_signals())


@override_settings(
    BOOK_SCANNER_GOOGLE_BOOKS_API_KEY=TEST_API_KEY,
    BOOK_SCANNER_METADATA_PROVIDER_BUDGETS={"googlebooks": {"per_day": 10}},
)
def test_configured_quota_stops_transport_when_redis_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 29, 13, tzinfo=UTC)
    monkeypatch.setattr(provider_runtime, "_now", lambda: now)
    provider = metadata_providers.GoogleBooksMetadataProvider()
    monkeypatch.setattr(identification, "_provider_instances", lambda: [provider])
    transport = Mock()
    monkeypatch.setattr(metadata_providers, "urlopen", transport)
    redis_client = Mock()
    redis_client.eval.side_effect = RedisConnectionError("Redis is unreachable")
    redis_client.get.side_effect = RedisConnectionError("Redis is unreachable")
    redis_client.set.side_effect = RedisConnectionError("Redis is unreachable")
    provider_runtime.set_store(RedisProviderStateStore(redis_client))

    _, outcomes = identification.resolve_candidates_with_report(_signals())
    assert outcomes[0].status == "quota_unavailable"
    assert outcomes[0].reset_at == now + timedelta(minutes=1)
    assert "accounting unavailable" in outcomes[0].error
    assert "Redis is unreachable" not in outcomes[0].error
    with provider_quota_context(wait=True), pytest.raises(ProviderQuotaStateUnavailable):
        identification.resolve_candidates_with_report(_signals())
    transport.assert_not_called()
    assert provider_runtime.get_store().get("failures:googlebooks") is None

    snapshot = provider_budget_status()["googlebooks"]
    assert snapshot["remaining"] is None
    assert snapshot["accounting_available"] is False

    # Redis remains optional for cache and unconfigured providers.
    provider_runtime.store_result("unrelated", [{"title": "Cached book"}])
    assert provider_runtime.cached_result("unrelated") == [{"title": "Cached book"}]
    check_request_budget("unconfigured", consume=True)


@override_settings(
    BOOK_SCANNER_QUEUE_URL="inline://",
    BOOK_SCANNER_METADATA_PROVIDER_BUDGETS={"openlibrary": {"per_day": 1}},
)
def test_inline_queue_uses_local_quota_and_pacing() -> None:
    provider_runtime.set_store(None)
    set_rate_limiter(None)
    assert isinstance(provider_runtime.get_store(), provider_runtime.LocalProviderStateStore)
    assert isinstance(get_rate_limiter(), LocalRateLimiter)
    throttle_provider("openlibrary")
    with pytest.raises(ProviderQuotaExhausted):
        throttle_provider("openlibrary")
