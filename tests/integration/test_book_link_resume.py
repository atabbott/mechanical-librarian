"""Resuming preparation reads a book link changed while it was paused (#2259).

A link write asks for its library's `book_linked` scan and lets a refusal go,
because the work's fresh mark makes the next scan prepare it. While
preparation is paused that request is refused, so before this fix the change
waited for the next library scan. Each case prepares one work with the real
pipeline over the library model, pauses, changes the work's link as the
owner's request commits it (by search, a withdrawal, or an identifiers
file), resumes, and drains: the work is read again with no other scan
request.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mechanical_librarian.application.review_pipeline import (
    ReviewPipelineError,
)
from mechanical_librarian.domain.owner_link import OwnerLinkScope, OwnerLinkTarget
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from tests.support.owner_links import WORK_LINK, set_link
from tests.support.prepared_library import PRODUCER, Library, prepared

FILE_LINK = OwnerLinkTarget(OwnerLinkScope.RECORDING, None, "B000000001", None)
SCOPE = (("primary", "ebooks", "lib-1", PRODUCER),)


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    with prepared(tmp_path, automatic=True, library_model="publication") as value:
        value.drain()
        assert value.held is not None
        value.held.extractions.clear()
        yield value


def _pause(library: Library, at: int) -> None:
    library.root.set_review_pipeline_paused(True, at)
    library.now[0] = at


def _resume_and_drain(library: Library, at: int) -> None:
    library.root.resume_review_pipeline(SCOPE, at)
    library.now[0] = at
    library.drain()


def _refused_while_paused(library: Library, at: int) -> None:
    """The scan the link write asks for, which the write lets go."""
    with pytest.raises(ReviewPipelineError, match="paused"):
        library.root.request_review_scan(
            "primary",
            "ebooks",
            "lib-1",
            PRODUCER,
            at,
            trigger=PreparationTrigger.BOOK_LINKED,
        )


def _trigger_accepted_at(library: Library) -> int | None:
    row = library.root._connection.execute(
        "SELECT last_accepted_at FROM review_preparation_presentation "
        "WHERE row_id='trigger:book_linked'"
    ).fetchone()
    return None if row is None else int(row[0])


@pytest.mark.parametrize(
    ("before", "change"),
    [
        pytest.param(None, WORK_LINK, id="linked"),
        pytest.param(WORK_LINK, None, id="withdrawn"),
        pytest.param(None, FILE_LINK, id="identifiers-file"),
    ],
)
def test_a_link_changed_while_paused_is_read_on_resume(
    library: Library,
    before: OwnerLinkTarget | None,
    change: OwnerLinkTarget | None,
) -> None:
    assert library.held is not None
    if before is not None:
        set_link(library.root._connection, library.report, before)
        library.root.request_review_scan(
            "primary",
            "ebooks",
            "lib-1",
            PRODUCER,
            20,
            trigger=PreparationTrigger.BOOK_LINKED,
        )
        library.now[0] = 20
        library.drain()
        assert len(library.held.extractions) == 1
        library.held.extractions.clear()
    _pause(library, 30)
    set_link(library.root._connection, library.report, change)
    _refused_while_paused(library, 31)
    library.drain()
    assert library.held.extractions == []

    _resume_and_drain(library, 40)

    assert len(library.held.extractions) == 1
    assert _trigger_accepted_at(library) == 40
    assert library.root._connection.execute(
        "SELECT refresh_requested FROM review_preparation_work"
    ).fetchall() == [(0,)]


def test_resume_with_no_link_changed_reads_nothing(library: Library) -> None:
    assert library.held is not None
    _pause(library, 30)
    _resume_and_drain(library, 40)
    assert library.held.extractions == []
    assert _trigger_accepted_at(library) is None


def test_a_work_marked_fresh_without_a_link_is_left_to_the_next_scan(
    library: Library,
) -> None:
    """A verified cover write marks its work too; only a linked work is the
    resume's to read."""
    assert library.held is not None
    _pause(library, 30)
    library.root._connection.execute(
        "UPDATE review_preparation_work SET refresh_requested=1"
    )
    library.root._connection.commit()
    _resume_and_drain(library, 40)
    assert library.held.extractions == []
