"""Upload awards follow verified intake outcomes and file identity."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings

from ebook_server.core import contributions
from ebook_server.core.models import (
    ContributionEvent,
    ContributionKind,
    ImportJob,
    get_or_create_profile,
)
from ebook_server.core.upload_contributions import points_for_import
from tests.test_intake import _build_epub, _configure_storage, _force_stub_provider

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("auto_match", [True, False])
@override_settings(BOOK_SCANNER_CONTRIBUTIONS_ENABLED=True)
def test_verified_upload_is_awarded_once_across_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auto_match: bool
) -> None:
    monkeypatch.setattr("django.conf.settings.APP_DATA_DIR", tmp_path / "storage")
    _configure_storage(tmp_path)
    _force_stub_provider(
        monkeypatch,
        candidate_title="A New Book",
        authors=["Jane Doe"],
        auto_accept_threshold=0.5 if auto_match else 1.0,
        strong_match_enabled=auto_match,
    )
    ebook = tmp_path / "original.epub"
    _build_epub(ebook, "A New Book")
    client = Client()

    def upload(username: str) -> ImportJob:
        client.force_login(get_or_create_profile(username).user)
        response = client.post(
            "/imports/upload/",
            {"file": SimpleUploadedFile(ebook.name, ebook.read_bytes(), "application/epub+zip")},
        )
        assert response.status_code == 201
        return ImportJob.objects.get(pk=response.json()["job_id"])

    first = upload("original-contributor")
    second = upload("copy-contributor")
    assert first.state == (
        ImportJob.State.COMPLETE if auto_match else ImportJob.State.LOW_CONFIDENCE
    )
    expected = {ContributionKind.UPLOAD_ACCEPTED: Decimal("2.00")}
    if auto_match:
        expected[ContributionKind.UPLOAD_IDENTIFIED] = Decimal("3.00")
    assert dict(ContributionEvent.objects.values_list("kind", "points")) == expected
    assert points_for_import(first) == sum(expected.values())
    assert points_for_import(second) == 0
    assert not ContributionEvent.objects.exclude(state=ContributionEvent.State.SETTLED).exists()

    if auto_match:
        with ZipFile(ebook, "a") as archive:
            archive.comment = b"Another copy in the same format"
        same_format = upload("variant-contributor")
        assert same_format.sha256 != first.sha256
        assert same_format.book_id == first.book_id and same_format.file_variant_id
        assert same_format.file_variant_id != first.file_variant_id
        assert points_for_import(same_format) == 0
        assert ContributionEvent.objects.count() == len(expected)
        assert first.file_variant is not None
        first.file_variant.delete()
    else:
        first.delete()
    contributions.settle()
    reversed_kinds = ContributionEvent.objects.filter(kind=ContributionKind.CLAWBACK).values_list(
        "reverses__kind",
        flat=True,
    )
    assert set(reversed_kinds) == set(expected)
    assert points_for_import(first) == 0


@override_settings(BOOK_SCANNER_CONTRIBUTIONS_ENABLED=True)
def test_invalid_upload_does_not_create_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("django.conf.settings.APP_DATA_DIR", tmp_path / "storage")
    client = Client()
    client.force_login(get_or_create_profile("invalid-contributor").user)
    client.post(
        "/imports/upload/",
        {"file": SimpleUploadedFile("broken.epub", b"invalid archive", "application/epub+zip")},
    )
    assert not ContributionEvent.objects.exists()
