"""A finished work returns when a policy turns back on a field it ignored (#2735).

A work whose every proposal is on an ignored field keeps no review case. An
activation that stops ignoring one of those fields prepares the work again from
the evidence already kept, and Preview counts it before that. A finished work
the change can give nothing is left as it is.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mechanical_librarian.application.metadata_policy import (
    PolicyPreview,
    preview_policy,
)
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    resolve_policy,
)
from tests.support.prepared_library import Library as _Library
from tests.support.prepared_library import prepared as _prepared


@pytest.fixture
def library(tmp_path: Path) -> Iterator[_Library]:
    """One work decided under Automatic, whose authors its sources correct."""
    with _prepared(tmp_path, automatic=True, library_model="publication") as value:
        yield value


def _policy(name: str, ignored: frozenset[str]) -> MetadataPolicyProfile:
    """The fixture's policy, with the fields in ``ignored`` set to Ignore."""
    return MetadataPolicyProfile.create(
        name,
        dict(DEFAULT_OPTIONS) | {"contributor_names": "canonical"},
        {
            field: "unsupported"
            if field == "explicit"
            else "ignore"
            if field in ignored
            else "automatic"
            if field == "contributor_names"
            else "ask"
            for field in OPTION_CATALOGUE
        },
    )


_EVERY = frozenset(OPTION_CATALOGUE) - {"explicit"}
_NOTHING_ON = _policy("Everything ignored", _EVERY)
_NAMES_ON = _policy("Only names", _EVERY - {"contributor_names"})


def _activate(library: _Library, profile: MetadataPolicyProfile, at: int) -> None:
    root = library.root
    resolved = resolve_policy(profile, "ebooks")
    active, generation = root._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    root.create_metadata_policy_draft(profile.canonical_json)
    root.activate_metadata_policy(
        profile.policy_id,
        active,
        (("ebooks", resolved.resolved_id, resolved.canonical_json),),
        at,
        expected_active_generation=generation,
    )


def _settle(library: _Library, at: int) -> None:
    library.now[0] = at
    library.drain()


def _has_case(library: _Library) -> bool:
    (case_id,) = library.root._connection.execute(
        "SELECT review_case_id FROM current_review_packages"
    ).fetchone()
    return case_id is not None


def _transition(library: _Library) -> tuple[str, int, int]:
    transition = library.root.metadata_policy_transition()
    assert transition is not None
    return transition.state, transition.completed, transition.total


def _preview(library: _Library, profile: MetadataPolicyProfile) -> PolicyPreview:
    return preview_policy(profile, ("ebooks",), {}, library.root)


def _finished(library: _Library) -> None:
    """Ignore every field, so the work leaves review with nothing to decide."""
    assert _has_case(library)
    _activate(library, _NOTHING_ON, 20)
    _settle(library, 21)
    assert not _has_case(library)
    assert _transition(library) == ("completed", 1, 1)


def test_a_finished_work_returns_when_an_ignored_field_is_turned_back_on(
    library: _Library,
) -> None:
    _finished(library)
    extracted = list(library.external)

    (impact,) = _preview(library, _NAMES_ON).libraries
    assert (impact.current_unapplied_count, impact.cases_total) == (1, 1)
    (comparison,) = impact.comparisons
    assert [field.draft.field for field in comparison.fields if field.changed] == [
        "contributor_names"
    ]

    _activate(library, _NAMES_ON, 30)
    assert _transition(library) == ("processing", 0, 1)
    _settle(library, 31)

    assert _transition(library) == ("completed", 1, 1)
    assert _has_case(library)
    assert library.automatic(library.generation()).destination == "authors"
    # It was prepared from the report already kept: nothing was read again.
    assert library.external == extracted


def test_a_finished_work_a_policy_change_can_give_nothing_is_left_alone(
    library: _Library,
) -> None:
    _finished(library)
    before = library.root._connection.execute(
        "SELECT * FROM review_preparation_work"
    ).fetchall()
    renamed = MetadataPolicyProfile.create(
        "Another option",
        dict(_NOTHING_ON.options) | {"date_precision": "full_date"},
        dict(_NOTHING_ON.destinations),
    )

    (impact,) = _preview(library, renamed).libraries
    assert (impact.current_unapplied_count, impact.comparisons) == (0, ())
    _activate(library, renamed, 30)

    assert _transition(library) == ("completed", 0, 0)
    assert (
        library.root._connection.execute(
            "SELECT * FROM review_preparation_work"
        ).fetchall()
        == before
    )


def test_leaving_automatic_does_not_return_a_finished_work(library: _Library) -> None:
    """The unchanged policy ignores what it ignored, so nothing is due back."""
    _finished(library)
    library.now[0] = 30
    library.leave_automatic()
    library.drain()
    assert not _has_case(library)
