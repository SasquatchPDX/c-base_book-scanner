"""Duplicate authors page, merging and merge history with undo (#263).

Merging authors corrects library metadata and never deletes anything, so every
active member may merge (#245) and undo their own merges; admins undo any merge.
"""

from __future__ import annotations

from typing import Any, Final
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponseForbidden, JsonResponse
from django.http.response import HttpResponseBase
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import author_merge, author_sort
from .author_merge import AuthorMergeError
from .models import AppUserProfile, AuthorMerge
from .view_helpers import (
    _active_library_profile,
    _as_positive_int,
    _json_body,
    _wants_html,
    active_member_required,
)

SEARCH_MAX_LENGTH: Final = 200
HISTORY_PAGE_SIZE: Final = 50


def _render_duplicates(
    request: HttpRequest, *, error: str = "", status: int = 200
) -> HttpResponseBase:
    query = " ".join(request.GET.get("q", "").split())[:SEARCH_MAX_LENGTH]
    after = request.GET.get("after", "")[: author_sort.SORT_NAME_MAX_LENGTH]
    page_size = min(
        _as_positive_int(request.GET.get("page_size"), author_merge.GROUPS_PAGE_SIZE), 100
    )
    page = author_merge.duplicate_groups_page(after=after, query=query, page_size=page_size)
    next_url = None
    if page.next_after:
        params = {"view": "html", "after": page.next_after}
        if query:
            params["q"] = query
        next_url = f"?{urlencode(params)}"
    if not _wants_html(request) and not error:
        return JsonResponse(
            {
                "groups": [
                    {
                        "key": group.key,
                        "suggested_survivor_id": group.suggested_survivor.id,
                        "authors": [
                            {"id": m.id, "name": m.name, "book_count": m.book_count}
                            for m in group.members
                        ],
                    }
                    for group in page.groups
                ],
                "next_after": page.next_after,
            }
        )
    merged = request.GET.get("merged", "")
    notice = None
    if merged.isdigit():
        notice = AuthorMerge.objects.filter(pk=int(merged)).select_related("survivor").first()
    return render(
        request,
        "core/library_author_duplicates.html",
        {
            "groups": page.groups,
            "query": query,
            "after": after,
            "next_url": next_url,
            "error": error,
            "notice": notice,
        },
        status=status,
    )


@require_GET
@active_member_required
def author_duplicates(request: HttpRequest) -> HttpResponseBase:
    """Candidate duplicate groups, keyset-paginated (`after`), searchable (`q`)."""
    if _active_library_profile(request) is None:
        return HttpResponseForbidden()
    return _render_duplicates(request)


def _merge_request(request: HttpRequest) -> tuple[int | None, list[int]]:
    payload = _json_body(request)
    if payload:
        survivor, authors = payload.get("survivor_id"), payload.get("author_ids")
    else:
        survivor, authors = request.POST.get("survivor"), request.POST.getlist("author")
    try:
        survivor_id = int(survivor) if survivor is not None else None
        author_ids = [int(pk) for pk in authors or []]
    except (TypeError, ValueError):
        return None, []
    return survivor_id, author_ids


@require_POST
@active_member_required
def author_merge_create(request: HttpRequest) -> HttpResponseBase:
    """Merge the chosen authors into the chosen survivor."""
    if _active_library_profile(request) is None:
        return HttpResponseForbidden()
    html = _answers_html(request)
    survivor_id, author_ids = _merge_request(request)
    try:
        if survivor_id is None:
            raise AuthorMergeError("Choose the author to keep.", status=400)
        merge = author_merge.merge_authors(
            survivor_id=survivor_id, author_ids=author_ids, actor=request.user
        )
    except AuthorMergeError as error:
        if html:
            return _render_duplicates(request, error=error.message, status=error.status)
        return JsonResponse({"detail": error.message}, status=error.status)
    if html:
        query = urlencode({"view": "html", "merged": merge.pk})
        return redirect(f"{reverse('library-author-duplicates')}?{query}")
    return JsonResponse(_merge_payload(merge), status=201)


def _answers_html(request: HttpRequest) -> bool:
    """Form posts from the pages get pages back; JSON bodies or Accept get JSON."""
    return not _json_body(request) and "application/json" not in request.headers.get("Accept", "")


def _merge_payload(merge: AuthorMerge) -> dict[str, Any]:
    return {
        "id": merge.pk,
        "survivor_id": merge.survivor_id,
        "merged_author_ids": merge.merged_author_ids,
        "merged_names": merge.merged_names,
        "book_count": merge.book_count,
        "created_at": merge.created_at.isoformat(),
        "undone_at": merge.undone_at.isoformat() if merge.undone_at else None,
    }


def _render_history(
    request: HttpRequest, profile: AppUserProfile, *, error: str = "", status: int = 200
) -> HttpResponseBase:
    merges = AuthorMerge.objects.select_related("survivor", "actor", "undone_by")
    page = Paginator(merges, HISTORY_PAGE_SIZE).get_page(request.GET.get("page"))
    rows: list[dict[str, Any]] = [
        {
            "merge": merge,
            "can_undo": author_merge.can_undo(
                merge, user=request.user, is_admin=profile.is_admin()
            ),
        }
        for merge in page
    ]
    if not _wants_html(request) and not error:
        return JsonResponse(
            {
                "items": [
                    {**_merge_payload(row["merge"]), "can_undo": row["can_undo"]} for row in rows
                ],
                "page": page.number,
                "pages": page.paginator.num_pages,
            }
        )
    return render(
        request,
        "core/library_author_merges.html",
        {"rows": rows, "page": page, "error": error},
        status=status,
    )


@require_GET
@active_member_required
def author_merge_history(request: HttpRequest) -> HttpResponseBase:
    """Every author merge, newest first, with undo where the member may undo."""
    profile = _active_library_profile(request)
    if profile is None:
        return HttpResponseForbidden()
    return _render_history(request, profile)


@require_POST
@active_member_required
def author_merge_undo(request: HttpRequest, merge_id: int) -> HttpResponseBase:
    profile = _active_library_profile(request)
    if profile is None:
        return HttpResponseForbidden()
    html = _answers_html(request)
    try:
        merge = author_merge.undo_merge(
            merge_id=merge_id, user=request.user, is_admin=profile.is_admin()
        )
    except AuthorMergeError as error:
        if html:
            return _render_history(request, profile, error=error.message, status=error.status)
        return JsonResponse({"detail": error.message}, status=error.status)
    if html:
        return redirect(f"{reverse('library-author-merges')}?view=html")
    return JsonResponse(_merge_payload(merge))
