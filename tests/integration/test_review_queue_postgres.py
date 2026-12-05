"""Review queue on PostgreSQL (#259): JIT off for the app, fast confidence facets."""

from __future__ import annotations

import os
import time
import uuid
from decimal import Decimal

import pytest
from django.db import connection
from django.test import Client

from ebook_server.core import review_queue as queue_filters
from ebook_server.core.models import (
    MetadataCandidate,
    ReviewTask,
    ScanJob,
    get_or_create_profile,
)

pytestmark = [
    pytest.mark.infrastructure,
    pytest.mark.skipif(
        os.environ.get("BOOK_SCANNER_RUN_INFRASTRUCTURE_TESTS") != "true",
        reason="requires the pinned Docker Compose integration environment",
    ),
]

TASKS = 4000
CANDIDATES_PER_TASK = 5


def _seed() -> None:
    operator = get_or_create_profile("pg-queue-operator").user
    jobs = ScanJob.objects.bulk_create(
        ScanJob(id=str(uuid.uuid4()), operator=operator, scanner_id="pg-queue")
        for _ in range(TASKS)
    )
    MetadataCandidate.objects.bulk_create(
        (
            MetadataCandidate(
                scan_job=job,
                provider_id="stub",
                provider_ref=f"{index}-{rank}",
                title=f"Candidate {index}-{rank}",
                # The best candidate scores (index % 100) / 100; the others 0.00.
                score=Decimal(index % 100) / 100 if rank == 0 else Decimal("0.00"),
            )
            for index, job in enumerate(jobs)
            for rank in range(CANDIDATES_PER_TASK)
        ),
        batch_size=5000,
    )
    ReviewTask.objects.bulk_create(
        (ReviewTask(scan_job=job, source_filename=f"{job.pk}.pdf") for job in jobs),
        batch_size=5000,
    )


@pytest.mark.django_db
def test_app_connections_run_without_jit() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SHOW jit")
        assert cursor.fetchone()[0] == "off"


@pytest.mark.django_db
def test_confidence_facets_stay_fast_with_jit_on() -> None:
    _seed()
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE")
        cursor.execute("SET jit = on")
    visible = queue_filters.visible_tasks()
    queue_filters.facets(visible)  # warm caches

    started = time.perf_counter()
    facets = queue_filters.facets(visible)
    elapsed = time.perf_counter() - started

    counts = {key: count for key, _label, count in facets["confidence"]}
    assert sum(counts[key] for key in ("high", "middle", "low", "none")) == TASKS
    # Scores 0.00-0.99 in steps of 0.01, evenly: 10 of every 100 are >= 0.90.
    assert counts["high"] == TASKS // 10
    assert counts["middle"] == TASKS * 15 // 100
    assert elapsed < 1.0, f"confidence facets took {elapsed:.2f} s"

    reviewer = get_or_create_profile("pg-queue-reviewer")
    client = Client()
    client.force_login(reviewer.user)
    started = time.perf_counter()
    response = client.get("/reviews/", {"view": "html", "page_size": "50"})
    assert response.status_code == 200
    assert time.perf_counter() - started < 2.0
