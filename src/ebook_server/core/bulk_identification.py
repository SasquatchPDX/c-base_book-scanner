"""Select and requeue reviews whose earlier metadata searches were incomplete."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import structlog
from django.db.models import OuterRef, Q, QuerySet, Subquery

from . import identification, metadata_search, review_identification, scan_identification
from .models import ImportJob, MetadataCandidate, MetadataSearch, ProcessingJob, ReviewTask, ScanJob

logger = structlog.get_logger(__name__)

# A decisive ISBN match can leave a provider unqueried. Explicitly asking for a
# skipped provider includes those reviews too, but answered reviews are skipped
# on repeat invocations.
ANSWERED = frozenset({"results", "no_results"})
FAILED = frozenset({"error", "skipped", "quota_exhausted", "quota_unavailable"})


def _review_sources() -> Q:
    return Q(import_job=OuterRef("import_job")) | Q(scan_job=OuterRef("scan_job"))


def eligible_reviews(
    queryset: QuerySet[ReviewTask],
    *,
    source: str | None = None,
    source_location: int | None = None,
    failed_providers: tuple[str, ...] = (),
    missing_providers: tuple[str, ...] = (),
    below_score: Decimal | None = None,
    no_candidates: bool = False,
) -> Iterator[ReviewTask]:
    reviews = queryset.filter(
        Q(
            import_job__state=ImportJob.State.LOW_CONFIDENCE,
            import_job__lease_owner="",
            import_job__storage_location__isnull=False,
        )
        | Q(scan_job__isnull=False, scan_job__book__isnull=True),
        state__in=[ReviewTask.State.OPEN, ReviewTask.State.CLAIMED],
        task_type__in=[ReviewTask.TaskType.NEEDS_ATTENTION, ReviewTask.TaskType.SOURCE_REVIEW],
    ).exclude(scan_job__state__in=[ScanJob.State.COMPLETE, ScanJob.State.CANCELLED])
    if source == "scan":
        reviews = reviews.filter(scan_job__isnull=False)
    elif source:
        reviews = reviews.filter(import_job__source_type=source)
    if source_location is not None:
        reviews = reviews.filter(import_job__source_location_id=source_location)

    latest = (
        MetadataSearch.objects.filter(_review_sources())
        .exclude(state=MetadataSearch.State.DISCARDED)
        .order_by("-finished_at", "-id")
    )
    reviews = reviews.annotate(
        last_provider_outcomes=Subquery(latest.values("providers")[:1]),
        last_search_state=Subquery(latest.values("state")[:1]),
    )
    if below_score is not None or no_candidates:
        top = MetadataCandidate.objects.filter(
            _review_sources(), superseded_at__isnull=True
        ).order_by("-score")
        reviews = reviews.annotate(top_score=Subquery(top.values("score")[:1]))
        if no_candidates:
            reviews = reviews.filter(top_score__isnull=True)
        elif below_score is not None:
            reviews = reviews.filter(Q(top_score__lt=below_score) | Q(top_score__isnull=True))

    configured = {provider.provider_id for provider in identification._provider_instances()}
    if not configured:
        return
    for task in reviews.select_related("scan_job").order_by("pk").iterator(chunk_size=500):
        outcomes = {
            row["provider_id"]: row.get("status")
            for row in (getattr(task, "last_provider_outcomes", None) or [])
            if isinstance(row, dict) and isinstance(row.get("provider_id"), str)
        }
        if getattr(task, "last_search_state", None) == MetadataSearch.State.COMPLETE and all(
            outcomes.get(provider_id) in ANSWERED for provider_id in configured
        ):
            continue
        if failed_providers and not any(outcomes.get(key) in FAILED for key in failed_providers):
            continue
        if missing_providers and not any(
            key not in outcomes for key in missing_providers if key in configured
        ):
            continue
        yield task


def reidentify_reviews(
    queryset: QuerySet[ReviewTask],
    *,
    limit: int | None = None,
    dry_run: bool = False,
    **filters: Any,
) -> Counter[str]:
    counts: Counter[str] = Counter()
    for task in eligible_reviews(queryset, **filters):
        if metadata_search.active_search_job(task) is not None:
            counts["already active"] += 1
            continue
        counts["eligible"] += 1
        if not dry_run:
            try:
                if task.scan_job is not None:
                    scan_identification.request_scan_identification(
                        scan_job=task.scan_job,
                        requested_by_user_id=None,
                        bulk_review_task_id=task.pk,
                    )
                else:
                    review_identification.request_review_identification(
                        review_task=task, requested_by_user_id=None, bulk=True
                    )
            except (
                review_identification.ReviewIdentificationError,
                scan_identification.ScanIdentificationError,
            ) as exc:
                logger.warning("bulk_review_not_queued", review_task_id=task.pk, reason=str(exc))
                counts["unavailable"] += 1
            else:
                counts["scheduled"] += 1
        if limit is not None and counts["eligible"] >= limit:
            break
    return counts


def reidentify_selected_reviews(task_ids: list[int]) -> dict[str, int]:
    counts = reidentify_reviews(ReviewTask.objects.filter(pk__in=task_ids))
    logger.info("bulk_review_dispatch_complete", **dict(counts))
    return dict(counts)


def reidentification_status() -> Counter[str]:
    """Report the latest bulk attempt per review task, including closed reviews."""
    counts: Counter[str] = Counter()
    attempts = (
        ProcessingJob.objects.filter(
            job_type__in=metadata_search.SEARCH_JOB_TYPES,
            details__bulk=True,
        )
        .order_by("-scheduled_at", "-job_id")
        .values_list("state", "details")
    )
    seen: set[int] = set()
    for state, details in attempts.iterator(chunk_size=500):
        task_id = details.get("review_task_id") or details.get("open_review_task_id")
        if task_id is None or task_id in seen:
            continue
        seen.add(task_id)
        if state == ProcessingJob.JobState.QUEUED and details.get("quota_resume_at"):
            counts["waiting for quota"] += 1
        elif state == ProcessingJob.JobState.SUCCESS and not details.get("published"):
            counts["discarded"] += 1
        else:
            counts[str(state)] += 1
    counts["auto-accepted"] = ReviewTask.objects.filter(
        state=ReviewTask.State.RESOLVED,
        decision_payload__resolution_source="bulk_reidentification",
    ).count()
    counts["still in review"] = ReviewTask.objects.filter(
        pk__in=seen,
        state__in=[ReviewTask.State.OPEN, ReviewTask.State.CLAIMED],
    ).count()
    return counts
