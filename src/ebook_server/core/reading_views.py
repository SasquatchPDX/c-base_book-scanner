"""Reading-position endpoints of the book reader (#260). Private to the member."""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest, HttpResponse, HttpResponseForbidden, JsonResponse
from django.http.response import HttpResponseBase
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from . import reading
from .models import ReadingPosition
from .review_reader_views import _source
from .view_helpers import _active_library_profile, _json_body, active_member_required


def _payload(record: ReadingPosition | None) -> dict[str, Any]:
    if record is None:
        return {"position": None, "total": None, "seconds_read": 0}
    return {
        "position": record.position,
        "total": record.total,
        "seconds_read": record.seconds_read,
    }


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


@require_http_methods(["GET", "POST", "DELETE"])
@active_member_required
def reading_position(request: HttpRequest, book_id: int, source_key: str) -> HttpResponseBase:
    """GET: the member's position in this variant. POST: store a position and add
    reading time (`{"position", "total", "seconds"}`). DELETE: forget it."""
    if _active_library_profile(request) is None:
        return HttpResponseForbidden()
    source = _source(request, source_key, book_id=book_id)
    if isinstance(source, HttpResponse):
        return source
    variant_id = source.variant_id
    if variant_id is None:  # book sources are always variants
        return HttpResponse(status=404)
    if request.method == "DELETE":
        reading.forget(request.user, variant_id=variant_id)
        return JsonResponse(_payload(None))
    if request.method == "GET":
        record = reading.positions_for(request.user, [variant_id]).get(variant_id)
        return JsonResponse(_payload(record))
    body = _json_body(request)
    position, total, seconds = (_as_int(body.get(key)) for key in ("position", "total", "seconds"))
    if position is None or total is None or seconds is None:
        return JsonResponse({"detail": "position, total and seconds must be integers"}, status=400)
    record = reading.save_position(
        user=request.user,
        variant_id=variant_id,
        position=position,
        total=total,
        seconds=seconds,
    )
    return JsonResponse(_payload(record))


@require_POST
@active_member_required
def forget_reading(request: HttpRequest, book_id: int) -> HttpResponseBase:
    """Remove a book from the member's "Continue reading" shelf."""
    if _active_library_profile(request) is None:
        return HttpResponseForbidden()
    reading.forget(request.user, book_id=book_id)
    return redirect(f"{reverse('library-home')}?view=html")
