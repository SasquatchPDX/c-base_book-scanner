"""Durable intake and review behavior when a provider runs out of requests."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from ebook_server.core import (
    identification,
    intake,
    intake_progress,
    metadata_search,
    review_identification,
)
from ebook_server.core.models import (
    ImportJob,
    MetadataSearch,
    ProcessingJob,
    ReviewTask,
    ScanJob,
    get_or_create_profile,
)
from ebook_server.core.provider_runtime import ProviderQuotaExhausted, check_request_budget
from ebook_server.jobs import ConfiguredQueue, metadata_queue_name
from tests.test_issue220_intake import _source_location
from tests.test_review_search import _import_review, _RecordingProvider, _use_providers

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("source_exists", [True, False])
def test_import_waits_without_archiving_and_resumes_at_quota_reset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, settings: Any, source_exists: bool
) -> None:
    settings.APP_DATA_DIR = tmp_path / "app-data"
    root = tmp_path / "incoming"
    root.mkdir()
    original = root / "Example Book.txt"
    original.write_text("Synthetic book", encoding="utf-8")
    source = _source_location(root)
    (job,) = intake.discover_source_jobs_for_location(source)
    now = timezone.now()
    reset = now + timedelta(hours=6)
    lookup = Mock(side_effect=ProviderQuotaExhausted("books", reset))
    monkeypatch.setattr(identification, "resolve_candidates_with_report", lookup)
    schedule = Mock()
    monkeypatch.setattr(intake, "schedule_quota_waiting_import", schedule)

    intake.process_import_job(str(job.pk))
    job.refresh_from_db()
    assert job.state == ImportJob.State.WAITING_FOR_QUOTA
    assert job.next_retry_at == reset
    assert "books" in job.last_error
    assert not job.lease_owner and not job.storage_identifier and job.attempt_count == 0
    assert not job.review_tasks.exists()
    schedule.assert_called_once()
    assert intake_progress.source_status(source)["waiting_for_quota"] == 1

    intake.process_import_job(str(job.pk))
    assert lookup.call_count == 1
    monkeypatch.setattr(timezone, "now", lambda: reset + timedelta(seconds=1))
    source.is_paused = True
    source.save(update_fields=["is_paused"])
    intake.process_import_job(str(job.pk))
    lookup.assert_called_once()
    source.is_paused = False
    source.save(update_fields=["is_paused"])
    lookup.side_effect = None
    lookup.return_value = ([], [identification.ProviderOutcome("books", "no_results", 0, 0)])
    if not source_exists:
        original.unlink()
    call_command("ingest_sources", "--source-id", str(source.pk))
    job.refresh_from_db()
    if source_exists:
        assert job.state == ImportJob.State.LOW_CONFIDENCE
        assert job.storage_identifier and job.review_tasks.exists()
        assert job.last_error == ""
    else:
        assert job.state == ImportJob.State.FAILED
        assert job.last_error == "source file missing"
    assert job.next_retry_at is None


def test_bulk_review_waits_and_interactive_search_supersedes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, task, source = _import_review(monkeypatch, tmp_path, "quota-review")
    rq = Mock()
    choose_queue = Mock(return_value=ConfiguredQueue(rq))
    monkeypatch.setattr(review_identification, "get_queue", choose_queue)
    monkeypatch.setattr(metadata_search, "get_queue", choose_queue)
    old_search_count = source.metadata_searches.count()
    retry_at = timezone.now() + timedelta(hours=4)
    lookup = Mock(side_effect=ProviderQuotaExhausted("books", retry_at))
    monkeypatch.setattr(identification, "resolve_candidates_with_report", lookup)

    job = review_identification.request_review_identification(
        review_task=task, requested_by_user_id=None, bulk=True
    )
    choose_queue.assert_called_once_with(None)
    review_identification.process_review_identification_job(str(job.job_id))
    job.refresh_from_db()
    assert job.state == ProcessingJob.JobState.QUEUED
    assert metadata_search.quota_resume_at(job) == retry_at
    assert rq.enqueue_at.call_args.args[0] > retry_at
    assert source.metadata_searches.count() == old_search_count

    review_identification.process_review_identification_job(str(job.job_id))
    assert lookup.call_count == 1
    priority = review_identification.request_review_identification(
        review_task=task, requested_by_user_id=source.uploader_id
    )
    assert choose_queue.call_args_list[-1].args == (metadata_queue_name(),)
    assert priority.job_id != job.job_id
    job.refresh_from_db()
    source.refresh_from_db()
    assert source.current_search_job_id == priority.job_id
    assert job.state == ProcessingJob.JobState.FAILED


def test_bulk_command_filters_reuses_intake_decision_and_skips_completed_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, task, source = _import_review(monkeypatch, tmp_path, "quota-auto-accept")
    source.evidence = {"title": "Recovered Title", "authors": ["Mary Writer"]}
    source.save(update_fields=["evidence"])
    task.inferred_title = "Edited search term"
    task.save(update_fields=["inferred_title"])
    last = source.metadata_searches.latest("finished_at")
    last.providers = [{"provider_id": "books", "status": "error"}]
    last.save(update_fields=["providers"])
    _use_providers(monkeypatch, _RecordingProvider("books", []), _RecordingProvider("new", []))
    candidate = identification.IdentificationCandidate(
        provider_id="books",
        provider_ref="verified",
        title="Recovered Title",
        authors=["Mary Writer"],
        isbn10=None,
        isbn13=None,
        language=None,
        description=None,
        publisher=None,
        edition=None,
        publication_year=None,
        score=1,
        raw={},
    )
    lookup = Mock(
        return_value=(
            [candidate],
            [
                identification.ProviderOutcome("books", "results", 1, 0),
                identification.ProviderOutcome("new", "no_results", 0, 0),
            ],
        )
    )
    monkeypatch.setattr(identification, "resolve_candidates_with_report", lookup)
    command = (
        "--source",
        "upload",
        "--failed-provider",
        "books",
        "--missing-provider",
        "new",
        "--limit",
        "1",
    )
    output = StringIO()
    call_command("reidentify_reviews", *command, "--dry-run", stdout=output)
    assert "eligible: 1" in output.getvalue()
    lookup.assert_not_called()

    call_command("reidentify_reviews", *command)
    lookup.assert_called_once()
    assert lookup.call_args.args[0].best_title() == "Recovered Title"
    assert lookup.call_args.kwargs == {"allow_early_exit": False}
    source.refresh_from_db()
    task.refresh_from_db()
    assert source.state == ImportJob.State.COMPLETE and source.file_variant_id
    assert task.decision_payload["resolution_source"] == "bulk_reidentification"
    call_command("reidentify_reviews")
    lookup.assert_called_once()
    output = StringIO()
    call_command("reidentify_reviews", "--status", stdout=output)
    assert "auto-accepted: 1" in output.getvalue()


def test_bulk_retry_can_finish_after_publication_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, task, source = _import_review(monkeypatch, tmp_path, "quota-retry-publication")
    _use_providers(monkeypatch, _RecordingProvider("books", []))
    publish = review_identification._auto_accept_bulk_match
    with monkeypatch.context() as temporary_failure:
        temporary_failure.setattr(
            review_identification,
            "_auto_accept_bulk_match",
            Mock(side_effect=RuntimeError("could not persist the acceptance")),
        )
        call_command("reidentify_reviews")
    task.refresh_from_db()
    latest = source.metadata_searches.latest("finished_at")
    assert task.state == ReviewTask.State.OPEN
    assert latest.state == MetadataSearch.State.FAILED
    assert latest.providers[0]["status"] == "no_results"

    retry = Mock(wraps=publish)
    monkeypatch.setattr(review_identification, "_auto_accept_bulk_match", retry)
    call_command("reidentify_reviews")
    retry.assert_called_once()
    assert source.metadata_searches.latest("finished_at").state == MetadataSearch.State.COMPLETE


def test_dispatch_error_cannot_overwrite_completed_search(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, task, _ = _import_review(monkeypatch, tmp_path, "quota-queue-ack")
    rq = Mock()

    def finish_then_timeout(worker: Any, processing_id: str, **kwargs: Any) -> None:
        worker(processing_id)
        raise TimeoutError("enqueue acknowledgement lost")

    rq.enqueue.side_effect = finish_then_timeout
    monkeypatch.setattr(review_identification, "get_queue", lambda name: rq)
    job = review_identification.request_review_identification(
        review_task=task, requested_by_user_id=None, bulk=True
    )
    assert job.state == ProcessingJob.JobState.SUCCESS
    assert job.details["published"]


def test_bulk_command_refreshes_scan_and_skips_answered_open_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = get_or_create_profile("quota-scan").user
    scan = ScanJob.objects.create(operator=operator, provisional_title="Uncertain Scan")
    task = ReviewTask.objects.create(scan_job=scan, source_filename="scan")
    empty = _RecordingProvider("books", [])
    _use_providers(monkeypatch, empty)
    call_command(
        "reidentify_reviews", "--source", "scan", "--missing-provider", "books", "--no-candidates"
    )
    assert scan.metadata_searches.count() == 1
    assert scan.metadata_searches.get().state == MetadataSearch.State.COMPLETE
    assert empty.calls
    task.refresh_from_db()
    assert task.state == ReviewTask.State.OPEN
    call_command("reidentify_reviews", "--source", "scan")
    assert scan.metadata_searches.count() == 1


def test_provider_budget_appears_in_dependency_health_and_metrics(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    _use_providers(monkeypatch, _RecordingProvider("books", []))
    settings.BOOK_SCANNER_METRICS_ENABLED = True
    settings.BOOK_SCANNER_METRICS_BEARER_TOKEN = ""
    settings.BOOK_SCANNER_METADATA_PROVIDER_BUDGETS = {
        "books": {"per_day": 2, "interactive_reserve": 1, "reset": "00:00 UTC"}
    }
    check_request_budget("books", consume=True)
    client = Client()
    health = client.get("/healthz/dependencies/").json()
    budget = health["metadata_provider_budgets"]["books"]
    assert budget["remaining"] == 1
    assert budget["bulk_exhausted"] and not budget["exhausted"]
    assert budget["reset_at"]
    metrics = client.get("/metrics/").content.decode()
    assert 'ebook_server_metadata_provider_budget_remaining{provider="books"} 1.0' in metrics
