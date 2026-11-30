from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from ebook_server.core import review_identification
from ebook_server.core.models import (
    Book,
    ImportJob,
    MetadataCandidate,
    ProcessingJob,
    ReviewTask,
    SourceLocation,
    get_or_create_profile,
)
from ebook_server.jobs import RQ_ENQUEUE_OPTIONS
from ebook_server.storage import LocalFilesystemStorage


def _configure_storage(tmp_path: Path) -> None:
    from ebook_server.core.models import StorageLocation

    StorageLocation.objects.get_or_create(
        identifier="default",
        defaults={
            "backend": StorageLocation.BackendType.LOCAL,
            "base_path": "default",
        },
    )


def _force_stub_provider(
    monkeypatch: pytest.MonkeyPatch,
    candidate_title: str,
    *,
    authors: list[str] | None = None,
    isbn_13: str | None = None,
    review_score: float = 0.99,
    auto_accept_score: float = 0.9,
) -> None:
    class StubProvider:
        provider_id = "stub"

        def search(
            self,
            title: str | None = None,
            *,
            author: str | None = None,
            isbn: str | None = None,
            folder_hint: str | None = None,
        ) -> list[dict[str, Any]]:
            del title, author, folder_hint, isbn
            payload: dict[str, Any] = {
                "title": candidate_title,
                "author_name": authors or [],
            }
            if isbn_13 is not None:
                payload["isbn_13"] = [isbn_13]
            return [payload]

    monkeypatch.setattr(
        "ebook_server.core.identification._provider_instances",
        lambda: [StubProvider()],
    )
    monkeypatch.setattr("ebook_server.core.intake.REVIEW_SCORE", review_score)
    monkeypatch.setattr("ebook_server.core.intake.AUTO_ACCEPT_SCORE", auto_accept_score)


def _start_low_confidence_import(
    monkeypatch: pytest.MonkeyPatch,
    client: Client,
    tmp_path: Path,
    *,
    username: str,
    candidate_title: str,
    isbn_13: str | None = None,
) -> tuple[ReviewTask, ImportJob]:
    profile = get_or_create_profile(username)
    client.force_login(profile.user)

    _configure_storage(tmp_path)
    storage_root = tmp_path / "storage"
    monkeypatch.setattr(
        "ebook_server.core.intake._default_storage",
        lambda: LocalFilesystemStorage(str(storage_root / "library-artifacts")),
    )
    _force_stub_provider(monkeypatch, candidate_title=candidate_title, isbn_13=isbn_13)

    response = client.post(
        "/imports/upload/",
        {
            "file": SimpleUploadedFile(
                "mismatch.pdf",
                b"%PDF-1.4\n%abc\n",
                content_type="application/pdf",
            ),
        },
    )
    assert response.status_code == 201

    job = ImportJob.objects.get(pk=response.json()["job_id"])
    task = ReviewTask.objects.get(import_job=job)
    return task, job


def _manual_entry_payload() -> dict[str, Any]:
    return {
        "title": "Manual Title",
        "authors": ["Jane Manual"],
        "publisher": "Manual Press",
        "language": "en",
        "description": "Manual metadata entry",
    }


@pytest.mark.django_db(transaction=True)
def test_review_shows_source_relative_paths_and_escapes_them() -> None:
    profile = get_or_create_profile("source-reviewer")
    client = Client()
    client.force_login(profile.user)
    root = "/srv/private/books"
    source = SourceLocation.objects.create(name="Incoming collection", root_path=root)
    paths = [
        ("Crab and Heron.txt", "Grimm, Gebruder/Crab and Heron.txt"),
        ("A & B.txt", "Unknown/A < B (12)/A & B.txt"),
    ]
    for filename, path in paths:
        job = ImportJob.objects.create(
            uploader=profile.user,
            source_location=source,
            source_type=ImportJob.SourceType.NETWORK_SOURCE,
            source_path=f"{root}/{path}",
            original_filename=filename,
        )
        task = ReviewTask.objects.create(
            import_job=job, source_filename=filename, source_path_hint=f"{root}/{path}"
        )
        detail = client.get(f"/reviews/{task.pk}/?view=html")
        assert detail.status_code == 200
        assert b"Incoming collection" in detail.content and root.encode() not in detail.content
        detail_json = client.get(f"/reviews/{task.pk}/").json()
        assert detail_json["source_path_display"]["path"] == path

    queue = client.get("/reviews/?view=html")
    assert queue.status_code == 200
    assert root.encode() not in queue.content
    assert b"Grimm, Gebruder" in queue.content
    assert b"Unknown/A &lt; B (12)" in queue.content
    assert b"Unknown/A < B (12)" not in queue.content
    source.root_path = "/new/root"
    source.save(update_fields=["root_path"])
    queue = client.get("/reviews/?view=html")
    assert b"A &lt; B (12)" in queue.content and root.encode() not in queue.content


@pytest.mark.django_db(transaction=True)
def test_review_path_row_only_for_source_location_tasks() -> None:
    """#229: uploads, scan jobs and worker failures show no path row."""
    from ebook_server.core.review_views import _source_path_display

    profile = get_or_create_profile("source-reviewer-upload")
    client = Client()
    client.force_login(profile.user)
    staging = "/srv/private/staging/uploads/abc123/Upload Title.epub"
    upload = ImportJob.objects.create(
        uploader=profile.user,
        source_path=staging,
        original_filename="Upload Title.epub",
    )
    task = ReviewTask.objects.create(
        import_job=upload, source_filename="Upload Title.epub", source_path_hint=staging
    )
    detail = client.get(f"/reviews/{task.pk}/?view=html")
    assert detail.status_code == 200
    assert b"<dt>Path</dt>" not in detail.content
    assert b"/srv/private" not in detail.content
    assert client.get(f"/reviews/{task.pk}/").json()["source_path_display"] == {}
    queue = client.get("/reviews/?view=html")
    assert queue.status_code == 200 and b"/srv/private" not in queue.content

    source = SourceLocation.objects.create(name="Share", root_path="/srv/share")
    sourced = ImportJob.objects.create(
        uploader=profile.user,
        source_location=source,
        source_type=ImportJob.SourceType.NETWORK_SOURCE,
        source_path="/srv/share/Author/Book.txt",
        original_filename="Book.txt",
    )
    scan_task = ReviewTask(source_filename="scan", source_path_hint="scan-job:20261117T143201Z")
    assert _source_path_display(scan_task) == {}
    worker_failure = ReviewTask(
        import_job=sourced,
        processing_job_id=1,
        task_type=ReviewTask.TaskType.WORKER_FAILURE,
        source_path_hint="processing-job:1",
    )
    assert _source_path_display(worker_failure) == {}
    windows = SourceLocation.objects.create(name="Windows share", root_path="D:\\Books\\")
    windows_job = ImportJob.objects.create(
        uploader=profile.user,
        source_location=windows,
        source_type=ImportJob.SourceType.NETWORK_SOURCE,
        source_path="D:\\Books\\Grimm, Gebruder\\Crab and Heron.txt",
        original_filename="Crab and Heron.txt",
    )
    windows_task = ReviewTask(import_job=windows_job, source_path_hint=windows_job.source_path)
    assert _source_path_display(windows_task) == {
        "source": "Windows share",
        "path": "Grimm, Gebruder/Crab and Heron.txt",
        "folder": "Grimm, Gebruder",
    }


@pytest.mark.django_db(transaction=True)
def test_low_confidence_import_creates_open_review_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Client()
    task, job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="alice-review-queue",
        candidate_title="Not A Match",
    )

    job.refresh_from_db()
    task.refresh_from_db()

    assert job.state == ImportJob.State.LOW_CONFIDENCE
    assert task.state == ReviewTask.State.OPEN
    assert task.import_job_id == job.id
    assert job.metadata_candidates.count() == 1

    response = client.get("/reviews/")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["items"][0]["id"] == str(task.id)


@pytest.mark.django_db(transaction=True)
def test_member_can_mark_another_members_review_unidentified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_client = Client()
    other_client = Client()
    admin_client = Client()

    task, job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=owner_client,
        tmp_path=tmp_path,
        username="uploader-owner",
        candidate_title="Not A Match",
    )

    owner_profile = job.uploader.library_profile
    other_profile = get_or_create_profile("other-member")
    admin_profile = get_or_create_profile("admin-member", role="admin")

    other_client.force_login(other_profile.user)
    admin_client.force_login(admin_profile.user)

    assert owner_profile.user != other_profile.user
    assert owner_profile.user != admin_profile.user

    response_other = other_client.post(
        f"/reviews/{task.id}/unidentified/",
        data=b'{"notes":"member decision"}',
        content_type="application/json",
    )
    assert response_other.status_code == 200
    task.refresh_from_db()
    assert task.reviewer == other_profile.user

    response_admin = admin_client.post(
        f"/reviews/{task.id}/unidentified/",
        data=b'{"notes":"ok"}',
        content_type="application/json",
    )
    assert response_admin.status_code == 200


@pytest.mark.django_db(transaction=True)
def test_accept_candidate_resolves_import_to_existing_book(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ebook_server.core.models import Identifier

    existing_book = Book.objects.create(title="Known Book")
    Identifier.objects.create(
        book=existing_book,
        kind=Identifier.IdentifierType.ISBN13,
        value="9780306406157",
        normalized_value="9780306406157",
    )

    client = Client()
    task, import_job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="uploader-accept",
        candidate_title="Known Book",
        isbn_13="9780306406157",
    )

    candidate_id = import_job.metadata_candidates.first()
    assert candidate_id is not None
    selected_candidate_id = candidate_id.id

    response = client.post(
        f"/reviews/{task.id}/accept-candidate/",
        data=f'{{"candidate_id": {selected_candidate_id}}}'.encode(),
        content_type="application/json",
    )
    assert response.status_code == 200

    task.refresh_from_db()
    import_job.refresh_from_db()
    assert import_job.state == ImportJob.State.COMPLETE
    assert import_job.book_id == existing_book.id
    assert task.decision == ReviewTask.Decision.ACCEPT_CANDIDATE


@pytest.mark.django_db(transaction=True)
def test_manual_entry_accept_without_isbn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = Client()
    task, import_job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="uploader-manual",
        candidate_title="Not A Match",
    )

    response = client.post(
        f"/reviews/{task.id}/manual-entry/",
        data=json.dumps(_manual_entry_payload()),
        content_type="application/json",
    )
    assert response.status_code == 200

    import_job.refresh_from_db()
    assert import_job.state == ImportJob.State.COMPLETE
    assert import_job.book is not None
    assert import_job.book.title == "Manual Title"


@pytest.mark.django_db(transaction=True)
def test_merge_resolves_task_into_existing_book(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_book = Book.objects.create(title="Library Canonical")

    client = Client()
    task, import_job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="uploader-merge",
        candidate_title="Yet Another Title",
    )

    response = client.post(
        f"/reviews/{task.id}/merge/",
        data=json.dumps({"book_id": existing_book.id}),
        content_type="application/json",
    )
    assert response.status_code == 200

    import_job.refresh_from_db()
    assert import_job.state == ImportJob.State.COMPLETE
    assert import_job.book_id == existing_book.id


@pytest.mark.django_db(transaction=True)
def test_mark_unidentified_records_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Client()
    task, _job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="uploader-unid",
        candidate_title="Not A Match",
    )

    response = client.post(
        f"/reviews/{task.id}/unidentified/",
        data=b'{"notes":"no metadata found"}',
        content_type="application/json",
    )
    assert response.status_code == 200

    task.refresh_from_db()
    assert task.state == ReviewTask.State.RESOLVED
    assert task.decision == ReviewTask.Decision.MARK_UNIDENTIFIED


@pytest.mark.django_db(transaction=True)
def test_search_again_requeries_archived_import_and_replaces_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Client()
    task, import_job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="uploader-search-again",
        candidate_title="Old Candidate",
    )
    old_candidate_id = import_job.metadata_candidates.get().id
    assert not Path(import_job.source_path).exists()

    edit = client.post(
        f"/reviews/{task.id}/edit-search-terms/",
        {"inferred_title": "Better Search", "inferred_authors": "New Author"},
    )
    assert edit.status_code == 200
    _force_stub_provider(
        monkeypatch,
        candidate_title="Better Candidate",
        authors=["New Author"],
    )

    response = client.post(f"/reviews/{task.id}/search-again/")

    assert response.status_code == 202
    payload = response.json()
    assert payload["identification_job"]["state"] == ProcessingJob.JobState.SUCCESS
    assert payload["identification_job"]["candidate_count"] == 1
    task.refresh_from_db()
    import_job.refresh_from_db()
    candidate = MetadataCandidate.objects.get(import_job=import_job, superseded_at__isnull=True)
    assert candidate.id != old_candidate_id
    assert candidate.title == "Better Candidate"
    assert task.state == ReviewTask.State.OPEN
    assert task.decision == ReviewTask.Decision.SEARCH_AGAIN
    assert task.inferred_title == "Better Search"
    assert import_job.state == ImportJob.State.LOW_CONFIDENCE

    status = client.get(f"/review-identifications/{payload['identification_job']['job_id']}/")
    assert status.status_code == 200
    assert status.json()["review_task_id"] == task.id


@pytest.mark.django_db(transaction=True)
def test_review_identification_status_is_shared_with_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_client = Client()
    task, _import_job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=owner_client,
        tmp_path=tmp_path,
        username="review-search-status-owner",
        candidate_title="Initial Candidate",
    )
    _force_stub_provider(monkeypatch, candidate_title="Replacement Candidate")
    response = owner_client.post(f"/reviews/{task.id}/search-again/")
    job_id = response.json()["identification_job"]["job_id"]

    other = get_or_create_profile("review-search-status-other")
    other_client = Client()
    other_client.force_login(other.user)
    assert other_client.get(f"/review-identifications/{job_id}/").status_code == 200

    admin = get_or_create_profile("review-search-status-admin", role="admin")
    admin_client = Client()
    admin_client.force_login(admin.user)
    assert admin_client.get(f"/review-identifications/{job_id}/").status_code == 200


@pytest.mark.django_db(transaction=True)
def test_search_again_dispatch_failure_is_durable_and_reopens_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingQueue:
        def enqueue(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            raise RuntimeError("queue unavailable")

    client = Client()
    task, _import_job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="review-search-dispatch-failure",
        candidate_title="Initial Candidate",
    )
    monkeypatch.setattr(review_identification, "get_queue", lambda *_: FailingQueue())

    response = client.post(f"/reviews/{task.id}/search-again/")

    assert response.status_code == 400
    task.refresh_from_db()
    processing_job = ProcessingJob.objects.get(job_type=ProcessingJob.JobType.REVIEW_IDENTIFICATION)
    assert processing_job.state == ProcessingJob.JobState.FAILED
    assert "queue dispatch failed" in processing_job.details["error"]
    assert task.state == ReviewTask.State.OPEN


@pytest.mark.django_db(transaction=True)
def test_completed_repeat_search_never_reopens_task_resolved_while_queued(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DeferredQueue:
        call: tuple[Any, tuple[Any, ...], dict[str, Any]] | None = None

        def enqueue(self, function: Any, *args: Any, **kwargs: Any) -> None:
            # Like RQ, keep its own options (e.g. job_id) away from the function.
            job_kwargs = {k: v for k, v in kwargs.items() if k not in RQ_ENQUEUE_OPTIONS}
            self.call = (function, args, job_kwargs)

    queue = DeferredQueue()
    client = Client()
    task, _import_job = _start_low_confidence_import(
        monkeypatch=monkeypatch,
        client=client,
        tmp_path=tmp_path,
        username="review-search-resolution-race",
        candidate_title="Initial Candidate",
    )
    monkeypatch.setattr(review_identification, "get_queue", lambda *_: queue)
    response = client.post(f"/reviews/{task.id}/search-again/")
    assert response.status_code == 202
    assert queue.call is not None

    task.refresh_from_db()
    task.state = ReviewTask.State.RESOLVED
    task.decision = ReviewTask.Decision.MARK_UNIDENTIFIED
    task.save(update_fields=["state", "decision", "updated_at"])

    function, args, kwargs = queue.call
    with pytest.raises(review_identification.ReviewIdentificationError):
        function(*args, **kwargs)

    task.refresh_from_db()
    processing_job = ProcessingJob.objects.get(job_type=ProcessingJob.JobType.REVIEW_IDENTIFICATION)
    assert task.state == ReviewTask.State.RESOLVED
    assert task.decision == ReviewTask.Decision.MARK_UNIDENTIFIED
    assert processing_job.state == ProcessingJob.JobState.FAILED
