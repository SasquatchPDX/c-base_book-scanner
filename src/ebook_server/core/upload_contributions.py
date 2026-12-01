"""Contribution outcomes from verified original uploads."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Q, Sum

from . import contributions
from .models import ContributionEvent, ContributionKind, FileVariant, ImportJob

logger = structlog.get_logger(__name__)

UPLOAD_KINDS = (ContributionKind.UPLOAD_ACCEPTED, ContributionKind.UPLOAD_IDENTIFIED)


def _format_existed(variant: FileVariant) -> bool:
    return FileVariant.objects.filter(
        book_id=variant.book_id,
        format=variant.format,
        processing_state=FileVariant.ProcessingState.COMPLETE,
        pk__lt=variant.pk,
    ).exists()


def record_upload(job: ImportJob, *, identified: bool = False) -> None:
    """Reward an archived original once per hash across all uploaders."""
    if job.source_type != ImportJob.SourceType.UPLOAD or not contributions.enabled():
        return
    if not job.sha256 or not job.storage_identifier or job.storage_location_id is None:
        return
    try:
        with transaction.atomic():
            duplicates = FileVariant.objects.filter(sha256=job.sha256)
            if identified:
                variant = job.file_variant
                if variant is None or _format_existed(variant):
                    return
                # The verified variant already exists in this transaction. A
                # lower ID of the same hash represents a prior library copy.
                duplicates = duplicates.filter(pk__lt=variant.pk)
            if duplicates.exists():
                return
            earlier_archive = ImportJob.objects.filter(
                sha256=job.sha256,
                state=ImportJob.State.LOW_CONFIDENCE,
                storage_location__isnull=False,
            ).exclude(storage_identifier="")
            if earlier_archive.filter(
                Q(updated_at__lt=job.updated_at) | Q(updated_at=job.updated_at, pk__lt=job.pk)
            ).exists():
                return
            fields: dict[str, Any] = {
                "user_id": job.uploader_id,
                "outcome_key": f"upload:{job.sha256}",
                "outcome": {"import_job_id": str(job.pk), "sha256": job.sha256},
                "occurred_at": job.updated_at,
                "book_id": job.book_id,
            }
            award = contributions.award_event(kind=ContributionKind.UPLOAD_ACCEPTED, **fields)
            if (
                identified
                and award is not None
                and award.outcome.get("import_job_id") == str(job.pk)
                and award.state == ContributionEvent.State.SETTLED
            ):
                contributions.award_event(
                    kind=ContributionKind.UPLOAD_IDENTIFIED,
                    weight_version=award.weight_version,
                    **fields,
                )
    except Exception:
        logger.exception("upload_contribution_failed", import_job_id=str(job.pk))


def outcome_holds(event: ContributionEvent) -> tuple[bool, str]:
    snapshot = event.outcome if isinstance(event.outcome, dict) else {}
    try:
        job_id = UUID(str(snapshot.get("import_job_id", "")))
    except ValueError:
        return False, "upload source missing"
    job = ImportJob.objects.select_related("file_variant").filter(pk=job_id).first()
    if job is None or job.sha256 != snapshot.get("sha256"):
        return False, "upload deleted or changed"
    if job.state == ImportJob.State.COMPLETE:
        variant = job.file_variant
        if (
            variant is not None
            and variant.sha256 == job.sha256
            and variant.processing_state == FileVariant.ProcessingState.COMPLETE
        ):
            if _format_existed(variant):
                return False, "book already had the uploaded format"
            return True, ""
        return False, "uploaded file removed from the library"
    if (
        job.state == ImportJob.State.LOW_CONFIDENCE
        and job.storage_identifier
        and job.storage_location_id
    ):
        return True, ""
    return False, "upload no longer accepted"


def points_for_import(job: ImportJob) -> Decimal:
    if not contributions.enabled() or job.source_type != ImportJob.SourceType.UPLOAD:
        return Decimal(0)
    points = ContributionEvent.objects.filter(
        user_id=job.uploader_id,
        kind__in=UPLOAD_KINDS,
        state=ContributionEvent.State.SETTLED,
        outcome_key=f"upload:{job.sha256}",
        outcome__import_job_id=str(job.pk),
        reversals__isnull=True,
    ).aggregate(total=Sum("points"))["total"]
    return Decimal(points or 0)
