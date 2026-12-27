"""Read a case page and Activity together, as the review API does."""

from __future__ import annotations

from typing import Any, cast

from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from tests.support.prepared_library import Library as _Library


def _read(library: _Library, scheduler: ContinuousGuardedApplication) -> dict[str, Any]:
    """Read the case page and Activity as the review API does."""
    detail = InspectCurrentReviewCase(library.root).run(library.case_id())
    activity = scheduler.activity(
        search=None, event_type="all", range_days=30, page=1, page_size=25
    )
    fields = {
        str(field["destination"]): field
        for field in cast(list[dict[str, Any]], detail["fields"])
    }
    return {"fields": fields, "activity": activity}
