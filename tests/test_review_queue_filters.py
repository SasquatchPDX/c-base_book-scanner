"""Review queue filters over stored evidence and per-tab navigation."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ebook_server.core import identification, intake
from ebook_server.core.models import (
    Book,
    MetadataCandidate,
    MetadataSearch,
    ProcessingJob,
    ReviewTask,
    ScanJob,
    SourceLocation,
    get_or_create_profile,
)
from tests.test_review_queue_batch import _client, _make_task

pytestmark = pytest.mark.django_db(transaction=True)


def _ids(client: Client, **params: str) -> set[str]:
    return {item["id"] for item in client.get("/reviews/", params).json()["items"]}


@pytest.mark.parametrize(
    "route",
    [
        "review-accept-candidate",
        "review-manual-entry",
        "review-merge-existing",
        "review-mark-unidentified",
    ],
)
def test_review_decisions_return_to_the_same_filtered_page(route: str) -> None:
    owner = get_or_create_profile("filtered-review")
    _make_task(owner.user, "astronomy & first", [0.97])
    task = _make_task(owner.user, "astronomy & second", [0.95])
    _make_task(owner.user, "unrelated", [0.99])
    client = _client(owner, html=True)
    filters = {
        "view": "html",
        "q": "astronomy &",
        "source": "upload",
        "sort": "-confidence",
        "page_size": "1",
        "page": "2",
        "has_candidates": "yes",
        "confidence": "high",
    }
    queue = BeautifulSoup(client.get("/reviews/", filters).content, "html.parser")
    link = queue.select_one(".review-row h2 a")
    assert link is not None
    detail = BeautifulSoup(client.get(str(link["href"])).content, "html.parser")
    action = reverse(route, args=[task.pk])
    form = detail.find("form", action=action)
    assert form is not None
    return_context = form.find("input", attrs={"name": "return_to"})
    assert return_context is not None
    payload = {"return_to": str(return_context["value"])}
    if route == "review-accept-candidate":
        payload["candidate_id"] = str(MetadataCandidate.objects.get(import_job=task.import_job).pk)
    elif route == "review-manual-entry":
        payload["title"] = "Manually identified astronomy book"
    elif route == "review-merge-existing":
        payload["book_id"] = str(Book.objects.create(title="Astronomy anthology").pk)
    response = client.post(action, payload)
    assert response.status_code == 302
    destination = urlsplit(response["Location"])
    assert destination.path == "/reviews/"
    assert parse_qs(destination.query) == {key: [value] for key, value in filters.items()}
    returned = client.get(response["Location"])
    assert b"astronomy &amp; first" in returned.content
    task.refresh_from_db()
    assert task.state == ReviewTask.State.RESOLVED
    assert "return_to" not in task.decision_payload


def test_untrusted_return_reference_cannot_redirect_away_from_review_queue() -> None:
    owner = get_or_create_profile("untrusted-return-reference")
    client = _client(owner, html=True)
    task = _make_task(owner.user, "unidentified", [])
    response = client.post(
        reverse("review-mark-unidentified", args=[task.pk]),
        {"return_to": "https://example.invalid/path?view=html"},
    )
    assert response["Location"] == "/reviews/"


def test_facet_counts_and_evidence_filters_only_use_visible_tasks() -> None:
    owner = get_or_create_profile("evidence-owner")
    other_owner = get_or_create_profile("evidence-other")
    source = SourceLocation.objects.create(name="Shared books", root_path="D:/private-books")
    private = SourceLocation.objects.create(name="Private collection", root_path="/private")
    match = _make_task(owner.user, "historical", [0.92, 0.86], source_location=source)
    tie = _make_task(owner.user, "tied", [0.90, 0.85], source_location=source)
    empty = _make_task(owner.user, "unknown", [])
    hidden = _make_task(other_owner.user, "hidden", [0.95], source_location=private)
    hidden.state = ReviewTask.State.CLAIMED
    hidden.task_type = ReviewTask.TaskType.QUALITY_REVIEW
    hidden.save(update_fields=["state", "task_type"])
    match.inferred_authors = ["Edna Historical"]
    match.embedded_metadata = {intake.AUTO_ACCEPT_BLOCKED_KEY: "author_conflict", "language": "en"}
    match.source_path_hint = r"D:\private-books\History\historical.epub"
    match.save(update_fields=["inferred_authors", "embedded_metadata", "source_path_hint"])
    client = _client(owner)

    page = client.get("/reviews/", {"view": "html"})
    html = page.content.decode()
    assert "Shared books (2)" in html
    assert "Web uploads (1)" in html
    assert "Author conflict (1)" in html
    assert "Open (3)" in html
    assert "0.90 or higher (2)" in html
    assert "Batch-eligible score (1)" in html
    assert "Private collection" not in html
    assert "Quality review" not in html
    assert "Claimed (" not in html
    assert _ids(
        client,
        q="edna historical",
        reason="author_conflict",
        language="EN",
        format="EPUB",
        path="History",
    ) == {str(match.pk)}
    assert _ids(client, path="private-books") == set()
    assert _ids(client, confidence="high") == {str(match.pk), str(tie.pk)}
    assert _ids(client, confidence="batch") == {str(match.pk)}
    assert _ids(client, confidence="none") == {str(empty.pk)}


def test_provider_filters_use_latest_applied_search_and_current_worker_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        identification,
        "_provider_instances",
        lambda: [SimpleNamespace(provider_id=key) for key in ("open", "books")],
    )
    owner = get_or_create_profile("provider-coverage-review")
    complete = _make_task(owner.user, "complete", [0.80])
    failed = _make_task(owner.user, "failed", [0.80])
    older = _make_task(owner.user, "old", [0.80])
    scan = ScanJob.objects.create(operator=owner.user, scanner_id="coverage-test")
    never = ReviewTask.objects.create(scan_job=scan, source_filename="never searched")
    now = timezone.now()
    answered = [
        {"provider_id": "open", "status": "results"},
        {"provider_id": "books", "status": "no_results"},
    ]

    def search(task: ReviewTask, rows: list[dict[str, str]], **fields: object) -> None:
        MetadataSearch.objects.create(
            import_job=task.import_job,
            trigger=MetadataSearch.Trigger.INTAKE,
            providers=rows,
            **{"state": MetadataSearch.State.COMPLETE, **fields},
        )

    search(complete, answered, finished_at=now)
    search(failed, [answered[0], {"provider_id": "books", "status": "quota_exhausted"}])
    search(failed, answered, state=MetadataSearch.State.DISCARDED)
    search(older, [answered[0]], finished_at=now - timedelta(days=2))
    for task, state, details in (
        (complete, ProcessingJob.JobState.SUCCESS, {}),
        (failed, ProcessingJob.JobState.QUEUED, {"quota_resume_at": now.isoformat()}),
        (older, ProcessingJob.JobState.QUEUED, {}),
    ):
        job = ProcessingJob.objects.create(
            job_type=ProcessingJob.JobType.REVIEW_IDENTIFICATION, state=state, details=details
        )
        source = task.import_job
        assert source is not None
        source.current_search_job_id = job.job_id
        source.save(update_fields=["current_search_job_id"])
    client = _client(owner)
    assert _ids(client, coverage="complete") == {str(complete.pk)}
    assert _ids(client, coverage="failed") == {str(failed.pk)}
    assert _ids(client, coverage="incomplete") == {str(failed.pk), str(older.pk), str(never.pk)}
    assert _ids(client, searched_since=now.date().isoformat()) == {str(complete.pk), str(failed.pk)}
    assert _ids(client, reidentification="waiting_for_quota") == {str(failed.pk)}
    assert _ids(client, reidentification="queued") == {str(older.pk)}
    assert _ids(client, reidentification="done") == {str(complete.pk)}


def test_batch_result_links_back_to_filtered_queue() -> None:
    owner = get_or_create_profile("batch-filter-return")
    task = _make_task(owner.user, "batch-title", [0.45])
    client = _client(owner, html=True)
    params = {"view": "html", "q": "batch-title", "page_size": "2"}
    queue = BeautifulSoup(client.get("/reviews/", params).content, "html.parser")
    action = reverse("review-batch-accept")
    form = queue.find("form", action=action)
    assert form is not None
    hidden = form.find("input", attrs={"name": "return_to"})
    assert hidden is not None
    response = client.post(action, {"task_ids": [str(task.pk)], "return_to": hidden["value"]})
    result = BeautifulSoup(response.content, "html.parser")
    back = result.find("a", string="Back to the review queue")
    assert back is not None
    assert urlsplit(str(back["href"])).path == "/reviews/"
    query = parse_qs(urlsplit(str(back["href"])).query)
    assert query["q"] == ["batch-title"]
    assert query["page_size"] == ["2"]
