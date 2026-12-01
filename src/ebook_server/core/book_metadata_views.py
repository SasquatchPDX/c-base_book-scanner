"""Member editing and auditable reverts for canonical book metadata."""

from __future__ import annotations

from typing import Any

from django import forms
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Max
from django.http import HttpRequest
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import genres, metadata_contributions, metadata_search, scanner_opf
from .contributions_views import action_estimate
from .languages import normalize_language
from .models import Book, BookGenre, BookMetadataProvenance, ContributionKind, Genre
from .view_helpers import active_member_required

EDITABLE_FIELDS = (*scanner_opf.FIELDS, "genres")
FIELD_LABELS = {
    "isbn": "ISBN",
    **{key: key.capitalize() for key in EDITABLE_FIELDS if key != "isbn"},
}


class BookMetadataForm(forms.Form):
    revision = forms.CharField(max_length=128, widget=forms.HiddenInput)
    title = forms.CharField(max_length=255)
    authors = forms.CharField(
        required=False,
        max_length=4000,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Enter one author per line.",
    )
    isbn = forms.CharField(
        label="ISBN",
        required=False,
        max_length=800,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Enter one ISBN-10 or ISBN-13 per line.",
    )
    language = forms.CharField(required=False, max_length=32)
    publisher = forms.CharField(required=False, max_length=255)
    description = forms.CharField(
        required=False, max_length=24000, widget=forms.Textarea(attrs={"rows": 6})
    )
    genres = forms.ModelMultipleChoiceField(
        queryset=Genre.objects.order_by("name"),
        required=False,
        widget=forms.SelectMultiple(attrs={"size": 8}),
        help_text="Choose the genres to keep. Ctrl or Command lets you toggle a selection.",
    )

    def clean_authors(self) -> list[str]:
        names = list(
            dict.fromkeys(
                line.strip() for line in self.cleaned_data["authors"].splitlines() if line.strip()
            )
        )
        if any(len(name) > 255 for name in names):
            raise forms.ValidationError("Each author name must be at most 255 characters.")
        return names

    def clean_isbn(self) -> list[str]:
        values: set[str] = set()
        for line in self.cleaned_data["isbn"].splitlines():
            if not line.strip():
                continue
            isbn = metadata_search.canonical_isbn13(line)
            if isbn is None:
                raise forms.ValidationError("Enter a valid ISBN-10 or ISBN-13 on each line.")
            values.add(isbn)
        return sorted(values)

    def clean_language(self) -> str:
        value = self.cleaned_data["language"]
        return normalize_language(value) or value


def _revision(book: Book) -> str:
    return f"{scanner_opf.book_revision(book, EDITABLE_FIELDS)}:{book.updated_at.isoformat()}"


def _format_value(field: str, value: Any, genre_names: dict[int, str]) -> str:
    if field == "genres":
        return ", ".join(genre_names.get(pk, f"Genre #{pk}") for pk in value or [])
    if isinstance(value, list):
        return ", ".join(str(entry) for entry in value)
    return str(value) if value is not None else ""


def _isbn_conflicts(book: Book, before: list[str], after: list[str]) -> bool:
    return any(scanner_opf._isbn_owner_elsewhere(book, isbn) for isbn in set(after) - set(before))


def _apply_changes(
    book: Book, values: dict[str, Any], *, user: Any, details: dict[str, Any]
) -> None:
    """Write the changed fields with provenance, then settle contribution points."""
    last_change = book.metadata_provenance.aggregate(last=Max("pk"))["last"] or 0
    _write_changes(book, values, user=user, details=details)
    changes = book.metadata_provenance.filter(
        pk__gt=last_change, action=BookMetadataProvenance.Action.SET
    ).order_by("pk")
    metadata_contributions.claw_back_reverted(book, actor=user)
    metadata_contributions.record_correction(book, changes, user=user)


def _write_changes(
    book: Book, values: dict[str, Any], *, user: Any, details: dict[str, Any]
) -> None:
    before = scanner_opf.snapshot_book(book)
    for field, value in values.items():
        if field == "genres":
            selected = list(value)
            old = scanner_opf.book_value(book, field)
            selected_ids = sorted(genre.pk for genre in selected)
            if old != selected_ids:
                BookGenre.objects.filter(book=book).exclude(genre_id__in=selected_ids).delete()
                genres.assign_reviewer(book, selected, user=user)
                scanner_opf.record_reviewer_edits(
                    book, {field: old}, user=user, field_names=(field,), details=details
                )
        elif field == "authors" and set(before[field]) == set(value):
            continue
        elif before[field] != value:
            scanner_opf.set_field(
                book,
                field,
                value,
                source=BookMetadataProvenance.Source.REVIEWER,
                user=user,
                details=details,
                replaces=before[field] if field == "isbn" else None,
            )


@active_member_required
@require_http_methods(["GET", "POST"])
def book_metadata_edit(request: HttpRequest, book_id: int) -> HttpResponseBase:
    status = 200
    with transaction.atomic():
        queryset = (
            Book.objects.select_for_update() if request.method == "POST" else Book.objects.all()
        )
        book = get_object_or_404(queryset, pk=book_id)
        current = scanner_opf.snapshot_book(book)
        revision = _revision(book)
        if request.method == "GET":
            form = BookMetadataForm(
                initial={
                    **current,
                    "authors": "\n".join(current["authors"]),
                    "isbn": "\n".join(current["isbn"]),
                    "genres": scanner_opf.book_value(book, "genres"),
                    "revision": revision,
                }
            )
        else:
            form = BookMetadataForm(request.POST)
            if not form.is_valid():
                status = 400
            elif form.cleaned_data["revision"] != revision:
                form.add_error(
                    None, "This book changed. Reload the current metadata before saving."
                )
                status = 409
            elif _isbn_conflicts(book, current["isbn"], form.cleaned_data["isbn"]):
                form.add_error("isbn", "That ISBN is already assigned to another book.")
                status = 400
            else:
                _apply_changes(
                    book,
                    {field: form.cleaned_data[field] for field in EDITABLE_FIELDS},
                    user=request.user,
                    details={"via": "library"},
                )
                return redirect("library-book-detail", book_id=book.pk)
    user_id = request.user.pk  # set: active_member_required
    context = {
        "book": book,
        "form": form,
        "correction_points": (
            action_estimate(ContributionKind.METADATA_CORRECTION, user_id) if user_id else None
        ),
    }
    return render(request, "core/book_metadata_edit.html", context, status=status)


def _render_history(
    request: HttpRequest, book: Book, *, error: str = "", status: int = 200
) -> HttpResponseBase:
    events = (
        book.metadata_provenance.filter(
            action=BookMetadataProvenance.Action.SET, field__in=EDITABLE_FIELDS
        )
        .select_related("user")
        .order_by("-created_at", "-pk")
    )
    page = Paginator(events, 50).get_page(request.GET.get("page"))
    genre_names = dict(Genre.objects.values_list("pk", "name"))
    rows = [
        {
            "change": event,
            "field_label": FIELD_LABELS[event.field],
            "previous": _format_value(event.field, event.previous_value, genre_names),
            "current": _format_value(event.field, event.value, genre_names),
            "can_revert": event.previous_value is not None
            and (event.field != "title" or bool(event.previous_value))
            and event.value != event.previous_value,
        }
        for event in page
    ]
    return render(
        request,
        "core/book_metadata_history.html",
        {"book": book, "rows": rows, "page": page, "revision": _revision(book), "error": error},
        status=status,
    )


@active_member_required
@require_GET
def book_metadata_history(request: HttpRequest, book_id: int) -> HttpResponseBase:
    return _render_history(request, get_object_or_404(Book, pk=book_id))


@active_member_required
@require_POST
def book_metadata_revert(request: HttpRequest, book_id: int, change_id: int) -> HttpResponseBase:
    with transaction.atomic():
        book = get_object_or_404(Book.objects.select_for_update(), pk=book_id)
        change = get_object_or_404(
            book.metadata_provenance,
            pk=change_id,
            field__in=EDITABLE_FIELDS,
            action=BookMetadataProvenance.Action.SET,
        )
        if request.POST.get("revision") != _revision(book):
            return _render_history(
                request,
                book,
                error="This book changed. Review the current history before reverting.",
                status=409,
            )
        field, value = change.field, change.previous_value
        if value is None or (field == "title" and not value) or value == change.value:
            return _render_history(
                request, book, error="This change has no previous value to restore.", status=400
            )
        if field == "isbn" and _isbn_conflicts(book, scanner_opf.book_value(book, field), value):
            return _render_history(
                request, book, error="That ISBN is already assigned to another book.", status=409
            )
        if field == "genres":
            selected = Genre.objects.in_bulk(value)
            if len(selected) != len(value):
                return _render_history(
                    request, book, error="A genre in this change no longer exists.", status=409
                )
            value = list(selected.values())
        _apply_changes(
            book,
            {field: value},
            user=request.user,
            details={"via": "library", "reverts": change.pk},
        )
    return redirect("library-book-metadata-history", book_id=book.pk)
