"""Exercise scheduled quota retries against the real RQ queue and scheduler."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone
from redis import Redis
from rq import SimpleWorker, scheduler
from rq.job import Job, JobStatus
from rq.scheduler import RQScheduler
from rq.timeouts import TimerDeathPenalty

from ebook_server.core import identification, intake, provider_runtime
from ebook_server.core.models import ImportJob
from ebook_server.core.provider_runtime import RedisProviderStateStore, check_request_budget
from ebook_server.jobs import ConfiguredQueue, get_queue
from tests.test_issue220_intake import _source_location

pytestmark = [
    pytest.mark.infrastructure,
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        os.environ.get("BOOK_SCANNER_RUN_INFRASTRUCTURE_TESTS") != "true",
        reason="requires the pinned Docker Compose Redis service",
    ),
]


class _QuotaProvider:
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.sent = 0

    def search(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        check_request_budget(self.provider_id, consume=True)
        self.sent += 1
        return []


class _PortableWorker(SimpleWorker):
    def _install_signal_handlers(self) -> None:
        # Preserve pytest's Ctrl-C handler. Job execution is still the real RQ path.
        pass


def test_rq_delivers_waiting_import_after_provider_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    redis_url = os.environ["BOOK_SCANNER_REDIS_URL"]
    suffix = uuid4().hex
    provider = _QuotaProvider(f"quota-provider-{suffix}")
    queue_name = f"quota-delivery-{suffix}"
    initial = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    now = initial
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(provider_runtime, "_now", lambda: now)
    monkeypatch.setattr(scheduler, "current_timestamp", lambda: int(now.timestamp()))
    monkeypatch.setattr(identification, "_provider_instances", lambda: [provider])
    root = tmp_path / "incoming"
    root.mkdir()
    (root / "Example Book.txt").write_text("Synthetic book", encoding="utf-8")

    with (
        override_settings(
            APP_DATA_DIR=tmp_path / "app-data",
            BOOK_SCANNER_QUEUE_URL=redis_url,
            BOOK_SCANNER_QUEUE_NAME=queue_name,
            BOOK_SCANNER_METADATA_PROVIDER_BUDGETS={provider.provider_id: {"per_day": 1}},
            BOOK_SCANNER_METADATA_PROVIDER_CACHE_SECONDS=0,
        ),
        Redis.from_url(redis_url) as connection,
    ):
        state = RedisProviderStateStore(connection)
        provider_runtime.set_store(state)
        queue = get_queue()
        assert isinstance(queue, ConfiguredQueue)
        registry = queue.queue.scheduled_job_registry
        pump: Any = RQScheduler([queue_name], connection=connection)
        assert pump.acquire_locks() == {queue_name}
        delivery: Job | None = None
        try:
            reset = initial + timedelta(days=1)
            check_request_budget(provider.provider_id, consume=True)
            (job,) = intake.discover_source_jobs_for_location(_source_location(root))
            intake.process_import_job(str(job.pk))
            job.refresh_from_db()
            assert job.state == ImportJob.State.WAITING_FOR_QUOTA
            assert job.next_retry_at == reset
            assert provider.sent == 0
            assert not job.review_tasks.exists()

            (job_id,) = registry.get_job_ids()
            scheduled_time = registry.get_scheduled_time(job_id)
            assert scheduled_time >= reset
            delivery = Job.fetch(job_id, connection=connection)
            assert delivery.get_status() == JobStatus.SCHEDULED
            assert delivery.args == (str(job.pk),)
            pump.enqueue_scheduled_jobs()
            assert registry.get_job_ids() == [job_id]
            assert queue.queue.count == 0

            now = scheduled_time
            pump.enqueue_scheduled_jobs()
            assert registry.get_job_ids() == []
            assert queue.queue.get_job_ids() == [job_id]
            worker = _PortableWorker([queue.queue], connection=connection)
            monkeypatch.setattr(worker, "death_penalty_class", TimerDeathPenalty)
            assert worker.work(burst=True, max_jobs=1)
            assert delivery.get_status() == JobStatus.FINISHED

            job.refresh_from_db()
            assert job.state == ImportJob.State.LOW_CONFIDENCE
            assert job.storage_identifier and job.review_tasks.exists()
            assert job.next_retry_at is None
            assert job.attempt_count == 0
            assert provider.sent == 1
        finally:
            pump.release_locks()
            if delivery is not None:
                delivery.delete()
            queue.queue.delete()
            for deadline in (initial + timedelta(days=1), initial + timedelta(days=2)):
                state.delete(f"budget-count:{provider.provider_id}:{int(deadline.timestamp())}")
