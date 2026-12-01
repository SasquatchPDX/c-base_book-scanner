"""Durable bibliographic identification for physical scan jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import structlog
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rq import get_current_job

from ebook_server.jobs import get_queue, metadata_queue_name, queue_is_async

from . import (
    contributions,
    identification,
    intake,
    metadata_search,
    provider_runtime,
    review_accept,
)
from .models import MetadataSearch, ProcessingJob, ReviewTask, ScanJob, ScanJobOpf

logger = structlog.get_logger(__name__)

# Finish handed the scan to identification because its OPF ISBN is not a safe key: an
# ISBN lookup would pick one of several Books (or a likely duplicate) silently.
_TEXT_ONLY_REASONS = frozenset({"ambiguous_isbn", "possible_duplicate"})


class ScanIdentificationError(RuntimeError):
    """Raised when scan identification cannot be requested or completed."""


def _details(job: ProcessingJob) -> dict[str, Any]:
    return dict(job.details) if isinstance(job.details, dict) else {}


def job_payload(job: ProcessingJob) -> dict[str, Any]:
    """Serialize durable scan-identification state."""
    details = _details(job)
    return {
        "job_id": str(job.job_id),
        "state": job.state,
        "scan_job_id": details.get("scan_job_id"),
        "review_task_id": details.get("review_task_id"),
        "candidate_count": details.get("candidate_count", 0),
        "terms": details.get("terms"),
        "search_id": details.get("search_id"),
        "attempt_count": details.get("attempt_count", 0),
        "error": details.get("error", ""),
        "quota_provider": details.get("quota_provider"),
        "quota_resume_at": details.get("quota_resume_at"),
        "automatic": bool(details.get("automatic")),
        "completion": details.get("completion"),
        "scheduled_at": job.scheduled_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


def _opf_fields(scan_job: ScanJob) -> dict[str, Any]:
    """Fields of the scanner OPF behind the lookup: the version finish handed over,
    else the newest scanner OPF (one query)."""
    handed = _scanner_opf_evidence(scan_job).get("scanner_opf")
    if isinstance(handed, dict):
        return handed
    fields = (
        ScanJobOpf.objects.filter(scan_job=scan_job, app_generated=False)
        .order_by("-version")
        .values_list("fields", flat=True)
        .first()
    )
    return fields if isinstance(fields, dict) else {}


def _provisional_terms(scan_job: ScanJob) -> dict[str, Any]:
    """Lookup terms from the scan's own evidence (#227).

    The scanner OPF's ISBN makes it an ISBN lookup (also for an OPF with nothing but
    an ISBN), unless finish found that ISBN ambiguous. Otherwise the provisional title
    and authors, with the OPF's language.
    """
    opf = _opf_fields(scan_job)
    isbn = metadata_search.canonical_isbn13(opf.get("isbn"))
    if isbn is not None and opf.get("reason") not in _TEXT_ONLY_REASONS:
        return {"isbn": isbn}
    terms: dict[str, Any] = {
        "title": scan_job.provisional_title.strip(),
        "authors": [
            str(author).strip()
            for author in scan_job.provisional_authors
            if isinstance(author, str) and author.strip()
        ],
    }
    language = opf.get("language")
    if isinstance(language, str) and language.strip():
        terms["language"] = language.strip()
    return terms


def _signals(terms: dict[str, Any]) -> identification.IdentificationInput:
    raw_title = terms.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    raw_authors = terms.get("authors")
    authors = [
        str(author).strip()
        for author in (raw_authors if isinstance(raw_authors, list) else [])
        if isinstance(author, str) and author.strip()
    ]
    raw_language = terms.get("language")
    language = raw_language.strip() if isinstance(raw_language, str) else ""
    return identification.IdentificationInput(
        title_hints=[title] if title else [],
        author_hints=authors,
        isbns=[],
        folder_hints=[],
        language=language or None,
        publisher=None,
        description=None,
    )


def _scanner_opf_evidence(scan_job: ScanJob) -> dict[str, Any]:
    notes = scan_job.notes if isinstance(scan_job.notes, dict) else {}
    handed = notes.get("scanner_opf")
    return {"scanner_opf": handed} if isinstance(handed, dict) else {}


def _create_or_refresh_review(
    scan_job: ScanJob,
    candidates: list[identification.IdentificationCandidate],
) -> ReviewTask:
    """Create the scan's review task, or refresh an open one after a new search.

    An existing task keeps the reviewer's saved search terms: the scan job's
    provisional hints only seed a new task. An empty run keeps the earlier
    candidates' snapshot, because those candidates stay current.
    """
    task = ReviewTask.objects.filter(
        scan_job=scan_job,
        state__in=[ReviewTask.State.OPEN, ReviewTask.State.CLAIMED],
    ).first()
    is_repeat_search = task is not None and task.decision == ReviewTask.Decision.SEARCH_AGAIN
    prior_payload = (
        task.decision_payload
        if task is not None and isinstance(task.decision_payload, dict)
        else {}
    )
    prior_reviewer = task.reviewer if task is not None else None
    prior_notes = task.decision_notes if task is not None else ""
    prior_decided_at = task.decided_at if task is not None else None
    values: dict[str, Any] = {
        "created_by": scan_job.operator,
        "uploader": scan_job.operator,
        "source_filename": f"physical scan {scan_job.id}",
        "source_path_hint": f"scan-job:{scan_job.id}",
        "embedded_metadata": {
            "scanner_id": scan_job.scanner_id,
            "expected_page_count": scan_job.expected_page_count,
            # Why finish handed a job with a scanner OPF to identification (#130).
            **_scanner_opf_evidence(scan_job),
        },
        "state": ReviewTask.State.OPEN,
        "decision": (
            ReviewTask.Decision.SEARCH_AGAIN if is_repeat_search else ReviewTask.Decision.UNRESOLVED
        ),
        "decision_payload": {
            **(prior_payload if is_repeat_search else {}),
            "candidate_count": len(candidates),
        },
        "claimed_by": None,
        "reviewer": prior_reviewer if is_repeat_search else None,
        "selected_candidate": None,
        "decision_notes": prior_notes if is_repeat_search else "",
        "decided_at": prior_decided_at if is_repeat_search else None,
    }
    if candidates or task is None:
        values["provider_snapshot"] = metadata_search.snapshot(candidates)
    if task is None:
        return ReviewTask.objects.create(
            scan_job=scan_job,
            inferred_title=scan_job.provisional_title,
            inferred_authors=scan_job.provisional_authors,
            **values,
        )
    for field, value in values.items():
        setattr(task, field, value)
    task.save()
    return task


def request_scan_identification(
    *,
    scan_job: ScanJob,
    requested_by_user_id: int | None,
    terms: dict[str, Any] | None = None,
    automatic: dict[str, Any] | None = None,
    bulk_review_task_id: int | None = None,
) -> ProcessingJob:
    """Persist and dispatch metadata lookup outside the request process.

    ``terms`` defaults to the scan job's provisional hints. An already queued
    search takes new terms; a running one with different terms raises
    :class:`metadata_search.SearchInProgressError`; a stale one is replaced.

    ``automatic`` (``{"opf_id", "opf_version"}``) marks the background completion of a
    scanner OPF (:mod:`.scan_metadata_completion`): its result completes the OPF on a
    strong match instead of opening a review. A person's request that reuses such a
    queued job turns it into an ordinary one.
    """
    if scan_job.book_id is not None:
        raise ScanIdentificationError("scan job is already linked to a book")
    if scan_job.state in {ScanJob.State.COMPLETE, ScanJob.State.CANCELLED}:
        raise ScanIdentificationError("scan job is not open for identification")

    with transaction.atomic():
        locked = ScanJob.objects.select_for_update().get(pk=scan_job.pk)
        bulk = bulk_review_task_id is not None
        if bulk and (
            locked.book_id is not None
            or locked.state in {ScanJob.State.COMPLETE, ScanJob.State.CANCELLED}
            or not ReviewTask.objects.filter(
                pk=bulk_review_task_id,
                scan_job=locked,
                state__in=[ReviewTask.State.OPEN, ReviewTask.State.CLAIMED],
            ).exists()
        ):
            raise ScanIdentificationError("review task is already closed or unavailable")
        search_terms = terms if terms is not None and not bulk else _provisional_terms(locked)
        if (
            not search_terms.get("title")
            and not search_terms.get("authors")
            and not metadata_search.is_isbn_terms(search_terms)
        ):
            raise ScanIdentificationError("a provisional title, author or ISBN is required")
        active = (
            ProcessingJob.objects.select_for_update()
            .filter(
                job_type=ProcessingJob.JobType.SCAN_IDENTIFICATION,
                state__in=[ProcessingJob.JobState.QUEUED, ProcessingJob.JobState.RUNNING],
                details__scan_job_id=str(locked.id),
            )
            .order_by("-scheduled_at")
            .first()
        )
        reused = metadata_search.reuse_or_replace_active_job(active, search_terms, bulk=bulk)
        if reused is not None:
            reused_details = _details(reused)
            if not bulk and automatic is None and reused_details.get("automatic"):
                reused.details = {**reused_details, "automatic": None}
                reused.save(update_fields=["details"])
            metadata_search.make_current(locked, reused)
            return reused
        open_task_id = (
            ReviewTask.objects.filter(
                scan_job=locked,
                state__in=[ReviewTask.State.OPEN, ReviewTask.State.CLAIMED],
            )
            .values_list("id", flat=True)
            .first()
        )
        processing_job = ProcessingJob.objects.create(
            job_type=ProcessingJob.JobType.SCAN_IDENTIFICATION,
            details={
                "scan_job_id": str(locked.id),
                # The review this search refreshes: resolving it while the search
                # runs must keep its decision rather than open a new review.
                "open_review_task_id": bulk_review_task_id if bulk else open_task_id,
                "requested_by_user_id": requested_by_user_id,
                "terms": search_terms,
                "automatic": automatic,
                "attempt_count": 0,
                "candidate_count": 0,
                "error": "",
                "bulk": bulk,
            },
        )
        metadata_search.make_current(locked, processing_job)

    try:
        queue = get_queue(None if bulk else metadata_queue_name())
        if queue is None:
            process_scan_identification_job(str(processing_job.job_id))
        else:
            queue.enqueue(
                process_scan_identification_job,
                str(processing_job.job_id),
                raise_on_error=True,
                job_id=metadata_search.rq_job_id(processing_job),
            )
    except Exception as exc:
        metadata_search.record_dispatch_failure(processing_job, exc)
        if processing_job.state != ProcessingJob.JobState.FAILED:
            return processing_job
        raise ScanIdentificationError(str(processing_job.details.get("error") or exc)) from exc

    processing_job.refresh_from_db()
    return processing_job


def process_scan_identification_job(job_id: str, *, raise_on_error: bool = False) -> None:
    """Resolve public metadata candidates and create or refresh the scan's review.

    Fenced like review searches (#104): only the scan's current search job starts,
    and its results only become current if, under the scan-job lock, it is still
    current and this attempt, the scan has no book yet and the review it refreshes
    was not resolved meanwhile. Otherwise the run is kept as history only.
    """
    with transaction.atomic():
        try:
            processing_job = ProcessingJob.objects.select_for_update().get(job_id=job_id)
        except ProcessingJob.DoesNotExist:
            return
        if processing_job.job_type != ProcessingJob.JobType.SCAN_IDENTIFICATION:
            return
        details = _details(processing_job)
        current_search_job_id = (
            ScanJob.objects.filter(pk=details.get("scan_job_id"))
            .values_list("current_search_job_id", flat=True)
            .first()
        )
        refusal = metadata_search.start_refusal(processing_job, current_search_job_id)
        if refusal is not None:
            if refusal == metadata_search.SUPERSEDED_REASON:
                metadata_search.refuse_superseded_job(processing_job)
            logger.info(
                "scan_identification_not_started",
                processing_job_id=str(processing_job.job_id),
                reason=refusal,
            )
            return
        if processing_job.state == ProcessingJob.JobState.RUNNING:
            logger.warning(
                "stale_running_job_reentered",
                processing_job_id=str(processing_job.job_id),
            )
        attempt_count = metadata_search.attempt_of(processing_job) + 1
        details = {
            **metadata_search.clear_quota_wait(details),
            "attempt_count": attempt_count,
            "error": "",
        }
        processing_job.state = ProcessingJob.JobState.RUNNING
        processing_job.started_at = timezone.now()
        processing_job.finished_at = None
        processing_job.details = details
        processing_job.save(update_fields=["state", "started_at", "finished_at", "details"])

    scan_job: ScanJob | None = None
    mode = "text"
    signals: identification.IdentificationInput | None = None
    outcomes: list[identification.ProviderOutcome] | None = None
    search_started_at = timezone.now()
    try:
        scan_job = ScanJob.objects.select_related("operator").get(pk=details["scan_job_id"])
        if scan_job.book_id is not None:
            raise ScanIdentificationError("scan job is already linked to a book")
        terms = details.get("terms")
        if metadata_search.is_isbn_terms(terms):
            mode = "isbn"
            signals = metadata_search.isbn_signals(str(terms["isbn"]))
        else:
            signals = _signals(terms if isinstance(terms, dict) else _provisional_terms(scan_job))
        bulk = bool(details.get("bulk"))
        interactive = (
            not bulk
            and not details.get("automatic")
            and details.get("requested_by_user_id") is not None
        )
        try:
            with provider_runtime.provider_quota_context(
                interactive=interactive,
                wait=bulk and queue_is_async(),
                resume_key=f"scan-review:{processing_job.pk}" if bulk else None,
            ):
                if bulk:
                    candidates, outcomes = identification.resolve_candidates_with_report(
                        signals, allow_early_exit=False
                    )
                else:
                    candidates, outcomes = identification.resolve_candidates_with_report(
                        signals, reuse_results=not interactive
                    )
        except provider_runtime.ProviderQuotaExhausted as exc:
            metadata_search.defer_for_quota(
                scan_job, processing_job, attempt_count, process_scan_identification_job, exc
            )
            return
        auto_accepted = None
        with transaction.atomic():
            # Same lock order as request_scan_identification and review resolution.
            locked_scan = ScanJob.objects.select_for_update().get(pk=scan_job.pk)
            bulk_task = None
            review_closed = _review_closed(locked_scan, details)
            if bulk and not review_closed:
                # Manual batch review can lock the task first. Let RQ retry a
                # busy task instead of blocking while holding the scan lock.
                bulk_task = (
                    ReviewTask.objects.select_for_update(nowait=True)
                    .filter(
                        pk=details["open_review_task_id"],
                        scan_job=locked_scan,
                        state__in=[ReviewTask.State.OPEN, ReviewTask.State.CLAIMED],
                    )
                    .first()
                )
                review_closed = bulk_task is None or locked_scan.state in {
                    ScanJob.State.COMPLETE,
                    ScanJob.State.CANCELLED,
                }
            locked_job = ProcessingJob.objects.select_for_update().get(pk=processing_job.pk)
            reason = metadata_search.publication_refusal(
                source=locked_scan,
                job=locked_job,
                attempt=attempt_count,
                review_closed=review_closed,
            )
            search = metadata_search.record_search(
                trigger=MetadataSearch.Trigger.SCAN,
                signals=signals,
                outcomes=outcomes,
                candidate_count=len(candidates),
                scan_job=locked_scan,
                processing_job_id=locked_job.job_id,
                requested_by_id=details.get("requested_by_user_id"),
                started_at=search_started_at,
                discarded=reason,
                mode=mode,
            )
            metadata_search.save_candidates(
                search=search,
                candidates=candidates,
                match_threshold=identification.AUTO_ACCEPT_SCORE,
                current=not reason,
            )
            task_id: int | None = None
            # Re-read under the lock: a person's request may have taken over an
            # automatic job meanwhile (``request_scan_identification``).
            automatic = _details(locked_job).get("automatic")
            completion: dict[str, Any] | None = None
            if reason:
                metadata_search.finish_discarded_job(
                    locked_job, attempt=attempt_count, reason=reason, search_id=search.id
                )
            else:
                if isinstance(automatic, dict):
                    from . import scan_metadata_completion

                    completion = scan_metadata_completion.publish(
                        locked_scan,
                        automatic,
                        mode=mode,
                        signals=signals,
                        candidates=candidates,
                        processing_job_id=str(locked_job.job_id),
                        search_id=str(search.id),
                    )
                if bulk_task is not None:
                    task_id = bulk_task.pk
                    if candidates:
                        bulk_task.provider_snapshot = metadata_search.snapshot(candidates)
                        bulk_task.save(update_fields=["provider_snapshot", "updated_at"])
                    auto_accepted = _auto_accept_bulk_scan(
                        locked_scan, bulk_task, search, signals, candidates, outcomes
                    )
                elif completion is None or completion.get("needs_review"):
                    task = _create_or_refresh_review(locked_scan, candidates)
                    task_id = task.id
                locked_job.state = ProcessingJob.JobState.SUCCESS
                locked_job.finished_at = timezone.now()
                locked_job.details = {
                    **details,
                    "automatic": automatic,
                    "candidate_count": len(candidates),
                    "review_task_id": task_id,
                    "search_id": str(search.id),
                    "published": True,
                    "completion": (
                        {key: value for key, value in completion.items() if key != "needs_review"}
                        if completion is not None
                        else None
                    ),
                    "error": "",
                }
                locked_job.save(update_fields=["state", "finished_at", "details"])
        if not reason and not bulk and mode == "isbn" and task_id is not None and not automatic:
            auto_accepted = _auto_accept_isbn_match(
                processing_job=processing_job,
                scan_job=scan_job,
                task_id=task_id,
                isbn=str(details["terms"]["isbn"]),
                requested_by_id=details.get("requested_by_user_id"),
            )
        logger.info(
            "scan_identification_succeeded",
            processing_job_id=str(processing_job.job_id),
            scan_job_id=str(scan_job.id),
            candidate_count=len(candidates),
            review_task_id=task_id,
            published=not reason,
            discarded=reason,
            auto_accepted_candidate_id=auto_accepted,
        )
    except Exception as exc:
        rq_job = get_current_job() if raise_on_error else None
        retry_pending = bool(
            rq_job is not None and rq_job.retries_left is not None and rq_job.retries_left > 0
        )
        discarded = _record_job_failure(
            processing_job=processing_job,
            attempt_count=attempt_count,
            details=details,
            exc=exc,
            retry_pending=retry_pending,
        )
        if signals is not None and scan_job is not None:
            _record_failed_search(
                scan_job=scan_job,
                signals=signals,
                outcomes=outcomes,
                processing_job=processing_job,
                requested_by_id=details.get("requested_by_user_id"),
                started_at=search_started_at,
                exc=exc,
                discarded=discarded,
                mode=mode,
            )
        logger.exception(
            "scan_identification_failed",
            processing_job_id=str(processing_job.job_id),
            scan_job_id=details.get("scan_job_id"),
            attempt_count=details.get("attempt_count"),
            retry_pending=retry_pending,
        )
        if raise_on_error:
            raise


def _auto_accept_bulk_scan(
    scan: ScanJob,
    task: ReviewTask,
    search: MetadataSearch,
    signals: identification.IdentificationInput,
    candidates: list[identification.IdentificationCandidate],
    outcomes: list[identification.ProviderOutcome],
) -> int | None:
    if (
        task.state != ReviewTask.State.OPEN
        or not outcomes
        or any(row.status not in {"results", "no_results"} for row in outcomes)
        or _opf_fields(scan).get("reason") in _TEXT_ONLY_REASONS
    ):
        return None
    authors = [name for name in scan.provisional_authors if isinstance(name, str)]
    choice = intake.decide_auto_accept(candidates, authors, file_evidence=signals).candidate
    if choice is None:
        return None
    candidate = search.candidates.filter(
        provider_id=choice.provider_id, provider_ref=choice.provider_ref
    ).first()
    if candidate is None:
        return None
    book = intake._provision_book_from_metadata(
        candidate=choice, fallback_title=choice.title, extra_metadata={}
    )
    review_accept.apply_review_genres(
        book=book, task=task, reviewer_genres=None, provider_subjects=choice.subjects
    )
    review_accept.resolve_review_source(
        task=task,
        book=book,
        reviewer=None,
        selected_candidate=candidate,
        decision=ReviewTask.Decision.ACCEPT_CANDIDATE,
        decision_notes="Accepted by intake rules after bulk re-identification",
        decision_payload={
            **task.decision_payload,
            "resolution_source": "bulk_reidentification",
        },
    )
    return candidate.pk


def _auto_accept_isbn_match(
    *,
    processing_job: ProcessingJob,
    scan_job: ScanJob,
    task_id: int,
    isbn: str,
    requested_by_id: int | None,
) -> int | None:
    """Accept the one book whose provider record carries the reviewer's ISBN (#59).

    Same rule and fencing as for import reviews: only while this job is still the
    scan's current search, the scan has no book and its review is unresolved.
    """
    try:
        with transaction.atomic():
            locked_scan = ScanJob.objects.select_for_update().get(pk=scan_job.pk)
            task = ReviewTask.objects.select_for_update().get(pk=task_id)
            if (
                locked_scan.current_search_job_id != processing_job.job_id
                or locked_scan.book_id is not None
                or task.state not in {ReviewTask.State.OPEN, ReviewTask.State.CLAIMED}
            ):
                return None
            candidate = review_accept.auto_acceptable_isbn_candidate(
                metadata_search.current_candidates(task), isbn
            )
            if candidate is None:
                return None
            reviewer = (
                get_user_model().objects.filter(pk=requested_by_id).first()
                if requested_by_id is not None
                else None
            )
            review_accept.accept_candidate(
                task=task,
                candidate=candidate,
                reviewer=reviewer,
                isbn=isbn,
                decision_notes=f"Accepted candidate {candidate.id}: ISBN {isbn} verified",
                extra_payload={"resolution_source": "reviewer_isbn", "isbn": isbn},
            )
            contributions.record_review_resolution(task)
            return candidate.id
    except Exception:  # the review stays open with the verified candidate shown
        logger.exception(
            "scan_isbn_auto_accept_failed",
            processing_job_id=str(processing_job.job_id),
            review_task_id=task_id,
        )
        return None


def _review_closed(scan_job: ScanJob, details: dict[str, Any]) -> bool:
    """True when the scan was identified, or the review this search refreshes was
    resolved, while the providers were running (``scan_job`` row locked)."""
    if scan_job.book_id is not None:
        return True
    task_id = details.get("open_review_task_id")
    if task_id is None:
        return False
    state = ReviewTask.objects.filter(pk=task_id).values_list("state", flat=True).first()
    return state in {ReviewTask.State.RESOLVED, ReviewTask.State.CANCELLED}


def _record_job_failure(
    *,
    processing_job: ProcessingJob,
    attempt_count: int,
    details: dict[str, Any],
    exc: Exception,
    retry_pending: bool,
) -> str:
    """Fail (or requeue) this attempt if it still owns the job. Returns a discard reason."""
    with transaction.atomic():
        locked_scan = (
            ScanJob.objects.select_for_update().filter(pk=details.get("scan_job_id")).first()
        )
        locked_job = ProcessingJob.objects.select_for_update().get(pk=processing_job.pk)
        if not metadata_search.owns_job(locked_job, attempt_count):
            return metadata_search.TAKEN_OVER_REASON
        locked_job.state = (
            ProcessingJob.JobState.QUEUED if retry_pending else ProcessingJob.JobState.FAILED
        )
        locked_job.finished_at = None if retry_pending else timezone.now()
        locked_job.details = {**details, "error": str(exc)}
        locked_job.save(update_fields=["state", "finished_at", "details"])
        if locked_scan is None or locked_scan.current_search_job_id != locked_job.job_id:
            return metadata_search.SUPERSEDED_REASON
    return ""


def _record_failed_search(
    *,
    scan_job: ScanJob,
    signals: identification.IdentificationInput,
    outcomes: list[identification.ProviderOutcome] | None,
    processing_job: ProcessingJob,
    requested_by_id: int | None,
    started_at: datetime,
    exc: Exception,
    discarded: str = "",
    mode: str = "text",
) -> None:
    stage = "saving the results failed" if outcomes is not None else "the search failed"
    try:
        metadata_search.record_search(
            trigger=MetadataSearch.Trigger.SCAN,
            signals=signals,
            outcomes=outcomes,
            scan_job=scan_job,
            processing_job_id=processing_job.job_id,
            requested_by_id=requested_by_id,
            started_at=started_at,
            error=f"{stage}: {type(exc).__name__}",
            discarded=discarded,
            mode=mode,
        )
    except Exception:  # never mask the original failure
        logger.exception(
            "scan_identification_failure_not_recorded",
            processing_job_id=str(processing_job.job_id),
        )
