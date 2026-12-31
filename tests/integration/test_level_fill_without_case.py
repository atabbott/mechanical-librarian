"""A finished book with no case, when Book matching is saved wider (#2927).

Nothing on the book was left to decide, so it has no case for the level check
to find. Its stored report holds a refused answer that the wide level admits.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import review_preparation
from mechanical_librarian.adapters.persistence.genre_lists import (
    current_library_resolution,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import ProposalSet
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.book_matching_rechecks import _save, _work
from tests.support.level_answers import SYNOPSIS, _refused, _report, _synopsis
from tests.support.prepared_library import Library, applier, planned, prepared

_IDENTIFIER = WorkIdentityLevel.IDENTIFIER.value
_EXACT = WorkIdentityLevel.TITLE_AND_CREATOR_EXACT.value
_WIDE = WorkIdentityLevel.TITLE_AND_CREATOR.value

Prepared = Callable[..., AbstractContextManager[Library]]


@pytest.fixture
def finished(tmp_path: Path) -> Prepared:
    """A book that finished with no case under the `identifier` level."""

    def build(
        *, amend: Callable[[MetadataReport], MetadataReport] | None = None, **more: Any
    ) -> AbstractContextManager[Library]:
        more.setdefault("also_automatic", ("description_fill",))
        return prepared(
            tmp_path,
            automatic=True,
            amend=amend
            or (lambda _report_: _report(_refused(_synopsis()), actionable=False)),
            **more,
        )

    return build


def _state(library: Library) -> tuple[str, str, str | None, str | None]:
    return library.root._connection.execute(
        "SELECT stage,state,outcome,no_case_level FROM review_preparation_work"
    ).fetchone()


def _settle(library: Library, at: int) -> None:
    library.now[0] = at
    library.drain()


def test_a_wider_level_fills_a_finished_book_with_no_case(
    finished: Prepared, tmp_path: Path
) -> None:
    with finished() as library:
        assert _state(library) == ("complete", "complete", "no_case", _IDENTIFIER)
        evaluated = len(library.evaluations)

        _save(library, _WIDE, at=40)

        # The save only queues the book; the proposal stage evaluates it.
        assert _work(library) == ("proposal", "queued")
        assert len(library.evaluations) == evaluated

        _settle(library, 41)
        assert library.external == []
        assert _state(library)[:3] == ("complete", "complete", "case")
        fills = ProposalSet.from_json(
            library.root.get_proposal(library.case().proposal_set_id)
        ).level_fills
        assert fills is not None
        assert fills.to_data() == {
            "destinations": ["description"],
            "work_identity_level": _WIDE,
        }

        scheduler, service, target = applier(library, tmp_path)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 50
        )
        library.now[0] = 51
        scheduler.schedule()
        (operation,) = planned(library).values()
        target.seed(operation.plan)
        assert service.apply(operation.plan.plan_id).state == "verified"
        assert target.read(operation.plan).value == SYNOPSIS


def test_a_book_the_level_cannot_fill_ends_again_with_no_case(
    finished: Prepared,
) -> None:
    """Its record proves too little at either level: each new level proposes
    it once, and saving the same level again leaves it alone."""
    with finished(
        amend=lambda _report_: _report(
            _refused(_synopsis(identity="elsewhere"), identity="elsewhere"),
            actionable=False,
            authors=("Someone Else",),
        )
    ) as library:
        _save(library, _EXACT, at=40)
        assert _work(library) == ("proposal", "queued")
        _settle(library, 41)
        assert _state(library) == ("complete", "complete", "no_case", _EXACT)

        _save(library, _EXACT, at=50)
        assert _work(library) == ("complete", "complete")

        _save(library, _WIDE, at=60)
        assert _work(library) == ("proposal", "queued")
        _settle(library, 61)
        assert _state(library) == ("complete", "complete", "no_case", _WIDE)

        # Nothing is filled from a level at `identifier`.
        _save(library, _IDENTIFIER, at=70)
        assert _work(library) == ("complete", "complete")


def test_a_book_read_before_its_last_write_waits_for_its_next_read(
    finished: Prepared, tmp_path: Path
) -> None:
    """Its stored report still shows the field empty that Automatic has since
    filled, so no level proposes anything from it."""
    with finished() as library:
        _save(library, _WIDE, at=40)
        _settle(library, 41)
        scheduler, service, target = applier(library, tmp_path)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 50
        )
        library.now[0] = 51
        scheduler.schedule()
        (operation,) = planned(library).values()
        target.seed(operation.plan)
        assert service.apply(operation.plan.plan_id).state == "verified"

        _save(library, _IDENTIFIER, at=60)
        _settle(library, 61)
        assert _state(library) == ("complete", "complete", "no_case", _IDENTIFIER)
        evaluated = len(library.evaluations)

        _save(library, _WIDE, at=70)
        assert _state(library) == ("complete", "complete", "no_case", _IDENTIFIER)
        _settle(library, 71)
        assert len(library.evaluations) == evaluated


def test_a_field_automatic_may_not_write_leaves_the_book_finished(
    finished: Prepared,
) -> None:
    with finished(also_automatic=()) as library:
        evaluated = len(library.evaluations)
        _save(library, _WIDE, at=40)
        # Marked as checked, so the next save does not read its report.
        assert _state(library) == ("complete", "complete", "no_case", _WIDE)
        _settle(library, 41)
        assert len(library.evaluations) == evaluated


def test_a_changed_policy_has_the_finished_book_checked_again(
    finished: Prepared,
) -> None:
    """Checked at the wide level while descriptions asked, the book had nothing
    Automatic could fill. Turned to Automatic, it has at the same level."""
    with finished(also_automatic=()) as library:
        _save(library, _WIDE, at=40)
        assert _state(library) == ("complete", "complete", "no_case", _WIDE)

        root = library.root
        active, generation = root._connection.execute(
            "SELECT active_policy_id,generation FROM metadata_policy_state"
        ).fetchone()
        (document,) = root._connection.execute(
            "SELECT document FROM metadata_policy_drafts WHERE policy_id=?", (active,)
        ).fetchone()
        before = MetadataPolicyProfile.from_data(json.loads(document))
        profile = MetadataPolicyProfile.create(
            "Fill descriptions",
            dict(before.options),
            {**dict(before.destinations), "description_fill": "automatic"},
        )
        resolved = resolve_policy(profile, "ebooks")
        root.create_metadata_policy_draft(profile.canonical_json)
        root.activate_metadata_policy(
            profile.policy_id,
            active,
            (("ebooks", resolved.resolved_id, resolved.canonical_json),),
            50,
            expected_active_generation=generation,
        )
        _settle(library, 51)
        assert _work(library) == ("complete", "complete")

        _save(library, _WIDE, at=60)
        assert _work(library) == ("proposal", "queued")
        _settle(library, 61)
        assert _state(library)[:3] == ("complete", "complete", "case")


@pytest.mark.parametrize(
    ("changed", "checked"),
    [
        pytest.param({}, _WIDE, id="another-library"),
        pytest.param({"description_fill": "google_visible_text"}, None, id="option"),
        pytest.param({"date_precision": "full_date"}, _WIDE, id="not-filled"),
    ],
)
def test_a_checked_book_is_checked_again_where_its_own_fills_change(
    finished: Prepared, changed: dict[str, str], checked: str | None
) -> None:
    """Another library's policy changes beside this one's in every case."""
    with finished(
        amend=lambda _report_: _report(
            _refused(_synopsis(identity="elsewhere"), identity="elsewhere"),
            actionable=False,
            authors=("Someone Else",),
        )
    ) as library:
        _save(library, _WIDE, at=40)
        _settle(library, 41)
        assert _state(library) == ("complete", "complete", "no_case", _WIDE)
        connection = library.root._connection
        active = current_library_resolution(connection, "ebooks")
        assert active is not None

        def policy(name: str, options: dict[str, str]) -> ResolvedMetadataPolicy:
            return resolve_policy(
                MetadataPolicyProfile.create(
                    "Changed",
                    {**dict(active.options), **options},
                    dict(active.destinations),
                ),
                name,
            )

        review_preparation.forget_checked_levels(
            connection,
            [
                policy("ebooks", changed),
                policy("more", {"description_fill": "google_visible_text"}),
            ],
        )

        assert _state(library)[3] == checked


def test_a_library_not_listed_waits_for_its_next_scan(finished: Prepared) -> None:
    """Removed when the level was saved and added back since: its next scan
    proposes the book again (#2657, #2942)."""
    with finished(library_model="publication") as library:
        connection = library.root._connection
        connection.execute("BEGIN IMMEDIATE")
        review_preparation.request_matching_check(
            connection, _WIDE, updated_at=40, libraries=()
        )
        connection.execute("COMMIT")
        assert _state(library) == ("complete", "complete", "no_case", _IDENTIFIER)

        library.root.request_review_scan(
            "primary", "ebooks", "lib-1", _producer(library), 50
        )
        _settle(library, 51)

        assert _state(library)[:3] == ("complete", "complete", "case")
        # The scan listed the library; the book's file was not read again.
        assert library.external == ["discovery"]


def test_startup_proposes_the_book_under_a_level_changed_while_stopped(
    finished: Prepared,
) -> None:
    with finished() as library:
        library.root.align_book_matching(_WIDE, 40, libraries=(("primary", "ebooks"),))
        assert _work(library) == ("proposal", "queued")
        _settle(library, 41)
        assert _state(library)[:3] == ("complete", "complete", "case")


def _producer(library: Library) -> str:
    (value,) = library.root._connection.execute(
        "SELECT producer_fingerprint FROM review_preparation_work"
    ).fetchone()
    return str(value)
