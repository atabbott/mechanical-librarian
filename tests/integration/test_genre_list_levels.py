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

import pytest

from mechanical_librarian.application.genre_lists import GenreListChangeRequest
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import ClaimKind, MetadataReport
from mechanical_librarian.domain.proposal_set import ProposalSet
from tests.support.book_matching_rechecks import _save, _work
from tests.support.level_answers import _claim, _refused, _report
from tests.support.prepared_library import Library, prepared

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
