"""A genre list change on a work prepared by the real pipeline (#1347).

At a wider Book matching level a work is also offered what a refused record
sends, so a change to a name only that record sends reaches it too. A set
published again after changes that move nothing keeps its case.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.application.genre_lists import GenreListChangeRequest
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import ProposalSet
from tests.support.book_matching_rechecks import _save, _work
from tests.support.genre_reports import genre_report
from tests.support.level_answers import _claim, _refused, _report
from tests.support.prepared_library import (
    Library,
    applier,
    planned,
    prepared,
    regenerate,
)

FANTASY = genre_id_for_starter("Fantasy")
HORROR = genre_id_for_starter("Horror")
ROMANCE = genre_id_for_starter("Romance")


def _refused_report() -> MetadataReport:
    """A report whose only source record is refused at the exact match and
    sends Horror, Fantasy and a name the shipped list does not know."""
    names = ("Horror", "Fantasy", "Dragonlore")
    return _report(
        _refused(
            *(
                _claim("refused-1", ClaimKind.GENRE, name, raw_order=order)
                for order, name in enumerate(names, start=2)
            )
        )
    )


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    with prepared(
        tmp_path, automatic=False, amend=lambda _prepared: _refused_report()
    ) as value:
        yield value


def _tick(library: Library) -> int:
    library.now[0] += 1
    return library.now[0]


def _change(library: Library, change: str, **fields: object) -> int:
    """Record one change under the current revision; return the restarts."""
    revision, _ = library.root.read_genre_list("ebooks")
    return library.root.record_genre_list_change(
        GenreListChangeRequest("ebooks", revision, change, **fields),  # type: ignore[arg-type]
        hashlib.sha256(f"change-{revision}".encode()).hexdigest(),
        _tick(library),
    ).restarted


def _level(library: Library, level: str) -> None:
    _save(library, level, at=_tick(library))
    _tick(library)
    library.drain()


def _offered(library: Library, level: str) -> list[list[str]]:
    """The genres the current case offers at `level`."""
    rows = library.root._connection.execute(
        "SELECT stored.document FROM current_review_case_lineages lineage "
        "JOIN review_case_level_offers offer "
        "ON offer.review_case_id=lineage.review_case_id "
        "JOIN level_proposal_sets stored "
        "ON stored.level_proposal_set_id=offer.level_proposal_set_id "
        "WHERE offer.work_identity_level=?",
        (level,),
    ).fetchall()
    return [
        alternative["value"]["value"]
        for (document,) in rows
        for result in json.loads(document)["level_set"]["results"]
        if result["destination"] == "genres"
        for alternative in result["alternatives"]
    ]


@pytest.mark.parametrize("level", ("title_and_creator_exact", "title_and_creator"))
def test_a_change_reaches_the_genres_only_a_wider_level_reads(
    library: Library, level: str
) -> None:
    """The refused record's names are the library's names: the unknown one is
    listed, and a change to any of them prepares the work again, so the wider
    offer always follows the list."""
    _level(library, level)
    assert _offered(library, level) == [["Fantasy", "Horror"]]
    assert "Dragonlore" in {
        use.name for use in library.root.read_genre_name_uses("ebooks")
    }

    assert _change(library, "rename_genre", genre_id=HORROR, name="Scary") == 1
    library.drain()
    assert _offered(library, level) == [["Fantasy", "Scary"]]
    assert _change(library, "map_name", name="Dragonlore", genres=(ROMANCE,)) == 1
    library.drain()
    assert _offered(library, level) == [["Fantasy", "Scary", "Romance"]]
    assert _change(library, "undo_genre", genre_id=HORROR) == 1
    library.drain()
    assert _offered(library, level) == [["Fantasy", "Horror", "Romance"]]
    assert _work(library) == ("complete", "complete")


def test_a_work_finishes_when_its_level_moves_after_a_change(
    library: Library,
) -> None:
    """The live set does not hold what only a wider level reads, so it names
    how the list read the report: a level saved after a change makes its offer
    beside a set of the same reading, and never against the stored one."""
    _level(library, "title_and_creator")
    before = library.case().proposal_set_id
    assert _change(library, "rename_genre", genre_id=HORROR, name="Scary") == 1
    library.drain()
    assert library.case().proposal_set_id != before
    for level in ("title_and_creator_exact", "title_and_creator"):
        _level(library, level)
        assert _work(library) == ("complete", "complete")
        assert _offered(library, level) == [["Fantasy", "Scary"]]
    # Taken back, the list reads the report as shipped again.
    assert _change(library, "undo_genre", genre_id=HORROR) == 1
    library.drain()
    assert library.case().proposal_set_id == before
    assert _offered(library, "title_and_creator") == [["Fantasy", "Horror"]]


@pytest.mark.parametrize("level", ("title_and_creator_exact", "title_and_creator"))
@pytest.mark.parametrize("mapped", (False, True), ids=("shipped-names", "mapped-name"))
def test_a_genre_removed_and_added_again_keeps_the_list_order(
    library: Library, level: str, mapped: bool
) -> None:
    """A genre added again goes to the end of the list, so each name reads as
    before and an offer that joins two of them turns: that is another reading,
    of the shipped list and of one already changed."""
    _level(library, level)
    if mapped:
        assert _change(library, "map_name", name="Dragonlore", genres=(HORROR,)) == 1
        library.drain()
    earlier = library.case().proposal_set_id
    assert _offered(library, level) == [["Fantasy", "Horror"]]
    assert _change(library, "remove_genre", genre_id=FANTASY) == 1
    library.drain()
    assert _offered(library, level) == [["Horror"]]
    assert _change(library, "add_genre", name="Fantasy") == 1
    library.drain()
    assert _work(library) == ("complete", "complete")
    assert _offered(library, level) == [["Horror", "Fantasy"]]
    assert library.case().proposal_set_id != earlier


def test_the_library_page_lists_a_work_whose_set_names_its_reading(
    library: Library,
) -> None:
    _level(library, "title_and_creator")
    (before,) = library.library("all")
    assert _change(library, "rename_genre", genre_id=HORROR, name="Scary") == 1
    library.drain()
    stored = library.root.get_proposal(library.case().proposal_set_id)
    assert ProposalSet.from_json(stored).genre_reading is not None
    (row,) = library.library("all")
    assert row["item"] == before["item"]
    assert library.case_id() in {case_id for case_id, _ in library.attention()}


def _save_policy(library: Library, subtitle: str) -> None:
    """Save a policy that differs only in what it does with subtitles, and
    prepare the work again under it."""
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations["subtitle"] = subtitle
    profile = MetadataPolicyProfile.create(
        f"Subtitle {subtitle}", dict(DEFAULT_OPTIONS), destinations
    )
    resolved = resolve_policy(profile, "ebooks")
    active, generation = library.root._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    library.root.create_metadata_policy_draft(profile.canonical_json)
    library.root.activate_metadata_policy(
        profile.policy_id,
        active,
        (("ebooks", resolved.resolved_id, resolved.canonical_json),),
        _tick(library),
        expected_active_generation=generation,
    )
    _tick(library)
    library.drain()


def test_a_policy_saved_after_a_change_that_moves_nothing_finishes_the_work(
    library: Library,
) -> None:
    """A set published again keeps the revision it was first read under, so a
    later save compares it with the current list, under the library's own
    policy: with a field the policy ignores, any other reading differs."""
    for number in range(3):
        assert _change(library, "add_genre", name=f"Zorkish {number}") == 0
        _save_policy(library, "ignore")
        assert _work(library) == ("complete", "complete")
        ignored = library.case().proposal_set_id
        _save_policy(library, "ask")
        assert _work(library) == ("complete", "complete")
        assert library.case().proposal_set_id != ignored


def test_a_set_filled_from_a_wider_level_names_its_reading(tmp_path: Path) -> None:
    """Automatic genres taken from the refused record are read through the
    changed list, and the set names that reading beside the fill."""
    with prepared(
        tmp_path,
        automatic=True,
        also_automatic=("genres",),
        amend=lambda _prepared: _refused_report(),
    ) as library:
        _level(library, "title_and_creator")
        assert _change(library, "rename_genre", genre_id=HORROR, name="Scary") == 1
        library.drain()
        assert _work(library) == ("complete", "complete")
        stored = ProposalSet.from_json(
            library.root.get_proposal(library.case().proposal_set_id)
        )
        assert stored.level_fills is not None
        assert stored.level_fills.to_data()["destinations"] == ["genres"]
        assert stored.genre_reading is not None


def _holding(report: MetadataReport, names: tuple[str, ...]) -> MetadataReport:
    """`report` with the work holding `names` as its genres."""
    return MetadataReport.create(
        target=TargetFacts(
            report.target.connection,
            report.target.library,
            report.target.item,
            tuple(
                TargetField(TargetDestination.GENRES, TargetFieldState.VALUE, names)
                if field.destination is TargetDestination.GENRES
                else field
                for field in report.target.fields
            ),
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
    )


def _genres_decision(library: Library) -> AutomaticDecision:
    """The current case's Automatic genres decision."""
    (document,) = library.root._connection.execute(
        "SELECT document FROM automatic_decisions WHERE destination='genres' "
        "AND review_case_id=? ORDER BY policy_generation DESC LIMIT 1",
        (library.case_id(),),
    ).fetchone()
    return AutomaticDecision.from_json(document)


def _value(library: Library, decision: AutomaticDecision) -> object:
    return library.root.field_effect_authority_source(decision)["decision_value"]


def _tidy_library(tmp_path: Path) -> Any:
    """A work holding a name the list does not know, whose source sends
    Fantasy Fiction, prepared by the runner with genres on Tidy and add and
    Automatic deciding them."""
    return prepared(
        tmp_path,
        automatic=True,
        also_automatic=("genres",),
        also_options={"genres": "add"},
        library_model="advance",
        amend=lambda _prepared: genre_report(
            current=("Zzqx Shelf",),
            state=TargetFieldState.VALUE,
            genres=("Fantasy Fiction",),
        ),
    )


def _save_genres(library: Library, option: str) -> None:
    """Save a policy with genres on `option` and Automatic deciding them, and
    let the runner prepare the work again under it."""
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations["genres"] = "automatic"
    profile = MetadataPolicyProfile.create(
        f"Genres {option}", dict(DEFAULT_OPTIONS) | {"genres": option}, destinations
    )
    resolved = resolve_policy(profile, "ebooks")
    active, generation = library.root._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    if active != profile.policy_id:
        library.root.create_metadata_policy_draft(profile.canonical_json)
    library.root.activate_metadata_policy(
        profile.policy_id,
        active,
        (("ebooks", resolved.resolved_id, resolved.canonical_json),),
        _tick(library),
        expected_active_generation=generation,
    )
    _tick(library)
    library.drain()


def _reopened_and_regenerated(library: Library) -> None:
    """Stop and start the store, then run an upgrade's regeneration over it
    and read the library again, as the start does: the store opens on the
    same case, and the work finishes again on a case of the new epoch."""
    case_id = library.case_id()
    library.close()
    library.reopen()
    assert library.case_id() == case_id
    regenerate(library, _tick(library) + 100)
    library.now[0] += 200
    assert _work(library) == ("complete", "complete")
    library.case()


def test_a_held_only_change_in_a_tidy_library_prepares_a_new_set_at_a_level(
    tmp_path: Path,
) -> None:
    """Where Automatic tidies genres, a change that reads only a name the work
    holds gives the set another reading, so the preparation runner prepares a
    new set and case, also at a wider Book matching level, and the work
    finishes there (#1347 S8). The level's offer still follows only what the
    refused record sends."""
    with prepared(
        tmp_path,
        automatic=True,
        also_automatic=("genres",),
        also_options={"genres": "add"},
        library_model="advance",
        amend=lambda _prepared: _holding(_refused_report(), ("Zzqx Shelf",)),
    ) as library:
        _level(library, "title_and_creator")
        assert _offered(library, "title_and_creator") == [["Fantasy", "Horror"]]
        before = library.case().proposal_set_id
        assert _change(library, "map_name", name="Zzqx Shelf", genres=(ROMANCE,)) == 1
        library.drain()
        assert _work(library) == ("complete", "complete")
        stored = ProposalSet.from_json(
            library.root.get_proposal(library.case().proposal_set_id)
        )
        assert stored.proposal_set_id != before
        assert stored.genre_reading is not None
        assert _offered(library, "title_and_creator") == [["Fantasy", "Horror"]]
        _reopened_and_regenerated(library)
        assert (
            ProposalSet.from_json(
                library.root.get_proposal(library.case().proposal_set_id)
            ).genre_reading
            == stored.genre_reading
        )
        assert _offered(library, "title_and_creator") == [["Fantasy", "Horror"]]


def test_tidy_follows_a_held_only_change_through_the_runner_and_writes(
    tmp_path: Path,
) -> None:
    """A change that reads only a held name refuses the decision from before
    it; the runner prepares a new set, case and decision under the changed
    list, which a real apply writes and reads back (#1347 S8)."""
    with _tidy_library(tmp_path) as library:
        older = _genres_decision(library)
        assert _value(library, older) == {
            "kind": "list",
            "value": ["Zzqx Shelf", "Fantasy"],
        }
        assert _change(library, "map_name", name="Zzqx Shelf", genres=(HORROR,)) == 1
        with pytest.raises(FieldEffectError, match="authority_binding"):
            library.root.field_effect_authority_source(older)
        library.drain()
        assert _work(library) == ("complete", "complete")
        newer = _genres_decision(library)
        assert newer.review_case_id != older.review_case_id
        assert _value(library, newer) == {
            "kind": "list",
            "value": ["Horror", "Fantasy"],
        }
        with pytest.raises(FieldEffectError, match="authority_binding"):
            library.root.field_effect_authority_source(older)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("genres",), _tick(library)
        )
        scheduler, service, target = applier(library, tmp_path / "apply")
        scheduler.schedule()
        plan = planned(library)[newer.decision_id].plan
        target.seed(plan)
        assert service.apply(plan.plan_id).state == "verified"
        assert target.read(plan).value == ["Horror", "Fantasy"]
        _reopened_and_regenerated(library)
        assert planned(library)[newer.decision_id].state == "verified"


def test_tidy_to_fill_only_and_back_around_held_only_changes(tmp_path: Path) -> None:
    """Tidy, then Fill only, then Tidy again, with a held-only change under
    each: Fill only prepares nothing again for it and its decision stands;
    back on Tidy the work is read through the current list. Each step
    survives a reopen and a regeneration (#1347 S8)."""
    with _tidy_library(tmp_path) as library:
        assert _change(library, "map_name", name="Zzqx Shelf", genres=(HORROR,)) == 1
        library.drain()
        assert _value(library, _genres_decision(library)) == {
            "kind": "list",
            "value": ["Horror", "Fantasy"],
        }
        _reopened_and_regenerated(library)
        _save_genres(library, "fill_empty")
        kept = _genres_decision(library)
        assert kept.policy_option.startswith("fill_empty")
        library.root.field_effect_authority_source(kept)
        _reopened_and_regenerated(library)
        assert (
            _change(
                library, "map_name", name="Zzqx Shelf", genres=(ROMANCE,), replace=True
            )
            == 0
        )
        library.drain()
        library.root.field_effect_authority_source(_genres_decision(library))
        _reopened_and_regenerated(library)
        _save_genres(library, "add")
        assert _work(library) == ("complete", "complete")
        assert _value(library, _genres_decision(library)) == {
            "kind": "list",
            "value": ["Romance", "Fantasy"],
        }
        _reopened_and_regenerated(library)
        assert _value(library, _genres_decision(library)) == {
            "kind": "list",
            "value": ["Romance", "Fantasy"],
        }
