"""Review queue speed (#259): confidence facets, page candidates, PostgreSQL JIT."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ebook_server.core import metadata_search, review_batch
from ebook_server.core import review_queue as queue_filters
from ebook_server.core.models import (
    MetadataCandidate,
    ProcessingJob,
    ReviewTask,
    ScanJob,
    get_or_create_profile,
)
from ebook_server.settings import disable_postgres_jit
from tests.test_review_queue_batch import _client, _make_task

pytestmark = pytest.mark.django_db


def _scan_task(owner: Any, name: str, scores: list[float]) -> ReviewTask:
    scan = ScanJob.objects.create(operator=owner, scanner_id=f"speed-{name}")
    for index, score in enumerate(scores):
        MetadataCandidate.objects.create(
            scan_job=scan,
            provider_id="stub",
            provider_ref=f"{name}-{index}",
            title=f"{name} {index}",
            score=Decimal(str(score)),
        )
    return ReviewTask.objects.create(scan_job=scan, source_filename=f"{name}.pdf")


def _supersede(task: ReviewTask, score: float) -> None:
    """A candidate from an earlier search run: history, not part of the queue's scores."""
    MetadataCandidate.objects.create(
        import_job=task.import_job,
        scan_job=task.scan_job,
        provider_id="old",
        provider_ref=f"old-{task.pk}-{score}",
        title="Superseded",
        score=Decimal(str(score)),
        superseded_at=timezone.now(),
    )


def _expected(tasks: list[ReviewTask]) -> dict[str, int]:
    """The counts from first principles: each task's current candidates, the bands of
    `CONFIDENCE`, and `evaluate_top_candidates` for the batch count."""
    counts = dict.fromkeys(("high", "middle", "low", "none", "batch"), 0)
    for task in tasks:
        scores = [c.score for c in metadata_search.current_candidates(task)]
        if not scores:
            counts["none"] += 1
            continue
        top = scores[0]
        counts[
            "high" if top >= Decimal("0.90") else "middle" if top >= Decimal("0.75") else "low"
        ] += 1
        if (
            review_batch.evaluate_top_candidates(
                scores,
                min_score=review_batch.batch_min_score(),
                ambiguity_margin=review_batch.batch_ambiguity_margin(),
            ).eligible
            and task.task_type != ReviewTask.TaskType.MULTIPART_WORK
            and task.processing_job_id is None
        ):
            counts["batch"] += 1
    return counts


def _facet_counts() -> dict[str, int]:
    facets = queue_filters.facets(queue_filters.visible_tasks())
    return {key: count for key, _label, count in facets["confidence"]}


def _mixed_queue() -> list[ReviewTask]:
    owner = get_or_create_profile("speed-reviewer").user
    tasks = [
        _make_task(owner, "clear", [0.97, 0.60]),
        _make_task(owner, "tie", [0.92, 0.92]),  # ambiguous: not batch-eligible
        _make_task(owner, "near", [0.91, 0.88]),  # within the margin
        _make_task(owner, "single", [0.95]),  # no runner-up
        _make_task(owner, "middle", [0.80, 0.10]),
        _make_task(owner, "low", [0.40]),
        _make_task(owner, "boundary", [0.90, 0.75]),
        _make_task(owner, "empty", []),
        _scan_task(owner, "scan-high", [0.99, 0.20]),
        _scan_task(owner, "scan-low", [0.50, 0.49]),
        _scan_task(owner, "scan-empty", []),
    ]
    # Superseded candidates must not count, also when they would be the best one.
    _supersede(tasks[5], 0.99)
    _supersede(tasks[7], 0.95)
    _supersede(tasks[9], 0.99)
    multipart = _make_task(owner, "multipart", [0.99])
    multipart.task_type = ReviewTask.TaskType.MULTIPART_WORK
    multipart.save(update_fields=["task_type"])
    # A worker-failure review has no import or scan job (one source per task), so
    # no candidates either.
    failure = ReviewTask.objects.create(
        processing_job=ProcessingJob.objects.create(job_type=ProcessingJob.JobType.CONVERSION),
        task_type=ReviewTask.TaskType.WORKER_FAILURE,
        source_filename="worker-failure.epub",
    )
    _make_task(owner, "closed", [0.99], state=ReviewTask.State.RESOLVED)
    return [*tasks, multipart, failure]


def test_confidence_facets_match_current_candidates_and_the_batch_rule() -> None:
    tasks = _mixed_queue()

    counts = _facet_counts()

    assert counts == _expected(tasks)
    assert counts == {"high": 7, "middle": 1, "low": 2, "none": 3, "batch": 5}


def test_confidence_facets_follow_the_batch_settings(settings: Any) -> None:
    tasks = _mixed_queue()
    settings.BOOK_SCANNER_REVIEW_BATCH_MIN_SCORE = 0.96
    settings.BOOK_SCANNER_REVIEW_BATCH_AMBIGUITY_MARGIN = 0.5

    counts = _facet_counts()

    assert counts == _expected(tasks)
    assert counts["batch"] == 1  # only "scan-high": 0.99 with a 0.79 lead


@pytest.mark.parametrize(
    ("confidence", "names"),
    [
        (
            "high",
            {
                "clear",
                "tie",
                "near",
                "single",
                "boundary",
                "scan-high",
                "multipart",
            },
        ),
        ("middle", {"middle"}),
        ("low", {"low", "scan-low"}),
        ("none", {"empty", "scan-empty", "worker-failure"}),
        # The multi-part work (0.99) is never batch-accepted.
        ("batch", {"clear", "single", "middle", "boundary", "scan-high"}),
    ],
)
def test_confidence_filters_agree_with_the_facets(confidence: str, names: set[str]) -> None:
    _mixed_queue()
    filters = queue_filters.filters_from({"confidence": confidence})  # type: ignore[arg-type]

    tasks = queue_filters.apply_filters(queue_filters.visible_tasks(), filters)

    found = {task.source_filename.rsplit(".", 1)[0] for task in tasks}
    assert found == names
    assert len(found) == _facet_counts()[confidence]


def test_confidence_sort_uses_the_current_top_score() -> None:
    _mixed_queue()
    filters = queue_filters.filters_from({"sort": "-confidence", "has_candidates": "yes"})  # type: ignore[arg-type]

    order = [
        task.source_filename.rsplit(".", 1)[0]
        for task in queue_filters.apply_filters(queue_filters.visible_tasks(), filters)
    ]

    # 0.99 twice (newest first), then 0.97, 0.95, ...; "low" has a superseded 0.99,
    # so it sorts by its current 0.40.
    assert order == [
        "multipart",
        "scan-high",
        "clear",
        "single",
        "tie",
        "near",
        "boundary",
        "middle",
        "scan-low",
        "low",
    ]


def test_page_candidates_load_in_one_query_like_current_candidates() -> None:
    tasks = _mixed_queue()

    with CaptureQueriesContext(connection) as captured:
        by_task = metadata_search.current_candidates_by_task(tasks)

    assert len(captured) == 1
    for task in tasks:
        assert [c.pk for c in by_task[task.pk]] == [
            c.pk for c in metadata_search.current_candidates(task)
        ]
    assert metadata_search.current_candidates_by_task([]) == {}


def test_queue_query_count_does_not_grow_with_page_size() -> None:
    owner = get_or_create_profile("speed-page-reviewer")
    for index in range(12):
        _make_task(owner.user, f"page-{index:02d}", [0.95, 0.5])
    client = _client(owner, html=True)
    client.get("/reviews/", {"page_size": "2"})

    with CaptureQueriesContext(connection) as small:
        assert client.get("/reviews/", {"page_size": "2"}).status_code == 200
    with CaptureQueriesContext(connection) as large:
        assert client.get("/reviews/", {"page_size": "12"}).status_code == 200

    assert len(small) == len(large)


@pytest.mark.parametrize(
    ("database", "jit", "expected"),
    [
        ({"ENGINE": "django.db.backends.postgresql"}, False, {"options": "-c jit=off"}),
        (
            {"ENGINE": "django.db.backends.postgresql", "OPTIONS": {"options": "-c search_path=x"}},
            False,
            {"options": "-c search_path=x -c jit=off"},
        ),
        (
            {"ENGINE": "django.db.backends.postgresql", "OPTIONS": {"options": "-c jit=on"}},
            False,
            {"options": "-c jit=on"},  # an explicit choice in the URL wins
        ),
        ({"ENGINE": "django.db.backends.postgresql"}, True, None),
        ({"ENGINE": "django.db.backends.sqlite3"}, False, None),
    ],
)
def test_postgres_jit_is_off_by_default(
    database: dict[str, Any], jit: bool, expected: dict[str, str] | None
) -> None:
    disable_postgres_jit(database, jit=jit)
    assert database.get("OPTIONS") == expected
