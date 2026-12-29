"""The owner-run genre list check: its sheet and its score (#1347, ADR-0118
decision 10).

Stores are product-built (`tests/support/genre_list_store.py`): each work is
published, evaluated and admitted through the repository, and a list change
is recorded through it. Synthetic values only.
"""

from __future__ import annotations

import io
import json
import re
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
import scripts.correctness_sample as correctness
import scripts.genre_list_sample as sample
import scripts.genre_list_score as scorer
import scripts.hardcover_series_sample as series_sample

from mechanical_librarian.adapters.persistence.metadata_policy import (
    SQLiteMetadataPolicyRepository,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.genre_lists import GenreListChangeRequest
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.level_proposal_set import live_proposal_set
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FileFacts,
    MetadataReport,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support import genre_reports
from tests.support.correctness_stores import HOSTILE, _decide
from tests.support.genre_list_store import LIBRARY, genre_store
from tests.support.level_answers import _claim, _refused
from tests.support.level_answers import _report as _level_report

HORROR = genre_id_for_starter("Horror")
TITLE = "Example Book"
AUDIO = "audio"
DOCS = correctness.ROOT / "docs" / "operations" / "owner-labels.md"


def _audiobook(
    item: str,
    genres: tuple[str, ...],
    library: str = LIBRARY,
    *,
    held: tuple[str, ...] | None = None,
    recording_runtime: str = "58200.000",
) -> MetadataReport:
    base = genre_reports.audiobook_genre_report(
        held, genres, recording_runtime=recording_runtime
    )
    return MetadataReport.create(
        target=replace(base.target, item=item, library=library),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
    )


def _two_lists(index: int) -> MetadataReport:
    """An ebook whose two sources share no genre."""
    base = genre_reports.sourced_genre_report(
        ("catalogue", "open_library", ("Fantasy",), ()),
        ("second", "hardcover", ("Horror",), ()),
    )
    return MetadataReport.create(
        target=replace(base.target, item=f"item-{index}"),
        file=FileFacts(0, f"{index + 1:064x}", f"{index + 5001:064x}"),
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
    )


def _store(
    root: Path, audio_library: str = LIBRARY
) -> tuple[SQLiteMetadataReportRepository, list[tuple[MetadataReport, str | None]]]:
    """Ebooks 0 to 4 and two audiobooks, in one library unless
    `audio_library` puts the audiobooks in their own.

    0 is filled with Fantasy, 1 holds a name the list renames, 2 already holds
    what the list writes, 3 offers a name the list does not know and 4 has two
    sources that share no genre; both audiobooks are filled from Audible.
    """
    return genre_store(
        root,
        (
            (("Fantasy",), None),
            (("Sci-Fi",), ("sci-fi",)),
            (("Fantasy",), ("Fantasy",)),
            (("Werewolves",), None),
        ),
        (
            _two_lists(4),
            _audiobook("audio-1", ("Science Fiction",), audio_library),
            _audiobook("audio-2", ("Horror",), audio_library),
        ),
    )


def _database(root: Path) -> Path:
    return root / "application.sqlite3"


def _decide_owner(
    repository: SQLiteMetadataReportRepository,
    published: list[tuple[MetadataReport, str | None]],
) -> None:
    owner_case = next(
        case for report, case in published if report.target.item == "item-1"
    )
    _decide(repository, cast("str", owner_case), "genres", "accept", "genres-1")


def _library(database: Path, name: str = LIBRARY) -> sample.Library:
    return sample.read_copy(database)[name]


def _works(database: Path) -> dict[str, sample.GenreWork]:
    return {work.item_id: work for work in _library(database).works}


def _change(
    repository: SQLiteMetadataReportRepository, kind: str, **given: Any
) -> None:
    repository.record_genre_list_change(
        GenreListChangeRequest(LIBRARY, 0, kind, **given), "a" * 64, 10
    )


def _map_werewolves(repository: SQLiteMetadataReportRepository) -> None:
    _change(repository, "map_name", name="Werewolves", genres=(HORROR,))


def _run(database: Path, output: Path, *extra: str) -> str:
    stdout = io.StringIO()
    assert (
        sample.main(
            ["--database", str(database), "--output", str(output), *extra], stdout
        )
        == 0
    )
    return stdout.getvalue()


def _sheet_works(page: str) -> list[dict[str, Any]]:
    match = re.search(r"const WORKS=(.*?);const NOT_KEEPING=", page)
    assert match is not None
    return cast("list[dict[str, Any]]", json.loads(match.group(1)))


def _label(
    key: str, digest: str, answer: str | None, by: str = "owner", note: str = ""
) -> dict[str, Any]:
    return {"key": key, "digest": digest, "answer": answer, "by": by, "note": note}


def _saved(page: str, answers: list[str | None]) -> dict[str, Any]:
    """What Save labels downloads after `answers`, one per work in the
    sheet's order (None for a work not answered)."""
    code = re.search(r'const CODE="([0-9a-f]{64})"', page)
    library = re.search(r"const LIBRARY=(.*?);const SEED=", page)
    numbers = re.search(r"const SEED=(\d+);const SIZE=(\d+);const RESERVE=(\d+);", page)
    assert code is not None and library is not None and numbers is not None
    seed, size, reserve = (int(value) for value in numbers.groups())
    return {
        "schema_version": sample.LABELS_SCHEMA,
        "sample_code": code.group(1),
        "library": json.loads(library.group(1)),
        "seed": seed,
        "size": size,
        "reserve": reserve,
        "works": [
            _label(work["key"], work["digest"], answer)
            for work, answer in zip(_sheet_works(page), answers, strict=False)
            if answer is not None
        ],
    }


def _write(path: Path, document: dict[str, Any]) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _score(database: Path, labels: Path, *extra: str) -> str:
    stdout = io.StringIO()
    assert (
        scorer.main(
            ["--database", str(database), "--labels", str(labels), *extra], stdout
        )
        == 0
    )
    return stdout.getvalue()


@pytest.fixture
def small_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """A check of 3 works with at most 1 wrong, whatever the owner sets."""
    monkeypatch.setattr(sample, "CHECK_SIZE", 3)
    monkeypatch.setattr(sample, "MOST_WRONG", 1)


def _sheet(tmp_path: Path, *extra: str) -> tuple[Path, str]:
    """The store's database and a sheet drawn from it."""
    repository, _ = _store(tmp_path / "store")
    repository.close()
    database = _database(tmp_path / "store")
    output = tmp_path / "sheet.html"
    _run(database, output, *extra)
    return database, output.read_text(encoding="utf-8")


def test_it_shows_what_the_list_would_write_on_both_media(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path / "store")
    repository.close()

    library = _library(_database(tmp_path / "store"))
    works = {work.item_id: work for work in library.works}

    assert (library.name, library.total) == (LIBRARY, 7)
    assert sorted(works) == ["audio-1", "audio-2", "item-0", "item-1"]
    assert works["item-0"].written == ("Fantasy",)
    assert works["item-0"].sources == ("Fantasy (Open Library)",)
    assert works["item-0"].medium == "ebook"
    # Tidy and add renames a held name the list reads as another genre.
    assert works["item-1"].held == ("sci-fi",)
    assert works["item-1"].written == ("Science Fiction",)
    assert works["item-1"].renamed == (("sci-fi", ("Science Fiction",)),)
    assert works["audio-1"].medium == "audiobook"
    assert works["audio-1"].written == ("Science Fiction",)
    assert works["item-0"].digest == sample.genres_digest(("Fantasy",), ())
    # Two sources that share no genre offer two lists and Automatic abstains.
    assert library.left_out["two_lists"] == 1


def test_genres_a_book_matching_level_fills_are_read(tmp_path: Path) -> None:
    """A set whose empty genres the owner's level filled is read with its
    fills, as the live path replays it (#2899)."""
    report = _level_report(
        _refused(_claim("refused-1", ClaimKind.GENRE, "Fantasy", raw_order=3))
    )
    policy = resolve_policy(MetadataPolicyProfile.builtin(), report.target.library)
    repository, _ = genre_store(
        tmp_path / "store",
        (),
        (report,),
        evaluate=lambda value: live_proposal_set(
            value, policy, WorkIdentityLevel.TITLE_AND_CREATOR, 0
        ),
    )
    repository.close()

    (work,) = _library(_database(tmp_path / "store")).works

    assert work.written == ("Fantasy",)
    # The record matched only by title and creator is named as its source.
    assert [line.split(" (")[0] for line in work.sources] == ["Fantasy"]


def test_a_work_whose_genres_the_owner_decided_is_left_out(tmp_path: Path) -> None:
    repository, published = _store(tmp_path / "store")
    _decide_owner(repository, published)
    repository.close()

    library = _library(_database(tmp_path / "store"))

    assert "item-1" not in {work.item_id for work in library.works}
    assert library.left_out["owner"] == 1


def test_an_audiobook_whose_recording_nobody_accepted_is_left_out(
    tmp_path: Path,
) -> None:
    """Beside a recording nobody accepted, Automatic writes no genres unless
    the #2898 fill allows them, so a held name the list would rename does not
    bring the work in."""
    report = _audiobook(
        "audio-9", ("Science Fiction",), held=("sci-fi",), recording_runtime="1.000"
    )
    assert not admitted_audiobook_identity(report)
    repository, _ = genre_store(tmp_path / "store", ((("Fantasy",), None),), (report,))
    repository.close()

    library = _library(_database(tmp_path / "store"))

    assert [work.item_id for work in library.works] == ["item-0"]
    assert sum(library.left_out.values()) == 0
    assert library.total == 2


def test_the_library_s_own_changes_are_read(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path / "store")
    _map_werewolves(repository)
    repository.close()

    works = _works(_database(tmp_path / "store"))

    assert works["item-3"].written == ("Horror",)
    assert works["item-3"].sources == ("Werewolves (Open Library)",)


def test_both_media_are_drawn_in_proportion_and_counted(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path / "store")
    repository.close()
    output = tmp_path / "sheet.html"

    printed = _run(_database(tmp_path / "store"), output, "--size", "2", "--seed", "9")

    assert printed == (
        "Library ebooks: 7 works. The genre list would write genres on 4 works: "
        "2 ebooks and 2 audiobooks.\n"
        "Left out: 0 whose genres you decided, 1 whose sources share no genre, "
        "0 whose genres could not be read.\n"
        "2 to judge (1 ebook and 1 audiobook) and 2 in reserve "
        "(1 ebook and 1 audiobook).\n"
        "Seed 9, size 2, reserve 30.\nWrote the sheet.\n"
    )
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    shown = _sheet_works(output.read_text(encoding="utf-8"))
    assert sorted(work["medium"] for work in shown[:2]) == ["Audiobook", "Ebook"]
    assert sorted(work["medium"] for work in shown[2:]) == ["Audiobook", "Ebook"]


def test_allocation_follows_each_medium_s_share() -> None:
    assert sample.allocate({"ebook": 300, "audiobook": 100}, 100) == {
        "ebook": 75,
        "audiobook": 25,
    }
    assert sample.allocate({"ebook": 2, "audiobook": 1}, 2) == {
        "ebook": 1,
        "audiobook": 1,
    }
    assert sample.allocate({"ebook": 3, "audiobook": 0}, 10) == {
        "ebook": 3,
        "audiobook": 0,
    }
    assert sample.allocate({"ebook": 0, "audiobook": 0}, 10) == {
        "ebook": 0,
        "audiobook": 0,
    }


def test_the_reserve_follows_the_sample_in_the_seeded_order(tmp_path: Path) -> None:
    """Not sure takes the next work after the sample: the reserve is shown
    after it, and the same seed draws the same order."""
    repository, _ = _store(tmp_path / "store")
    repository.close()

    library = _library(_database(tmp_path / "store"))
    first, to_judge, in_reserve = sample.draw_sample(library, 7, 2, 2)
    again, _, _ = sample.draw_sample(library, 7, 2, 2)

    assert [work.key for work in first] == [work.key for work in again]
    assert (to_judge, in_reserve) == (
        {"ebook": 1, "audiobook": 1},
        {"ebook": 1, "audiobook": 1},
    )
    page = sample.render_sheet(library, first, 7, 2, 2, sample.DEFAULT_ORIGIN)
    assert [work["key"] for work in _sheet_works(page)] == [work.key for work in first]
    assert "const SIZE=2;const RESERVE=2;" in page
    # The sheet's Not sure drops a work from those it asks, so the next one
    # moves up from the reserve.
    assert 'answer(w) !== "not_sure").slice(0, SIZE)' in sample._SHEET_SCRIPT


def test_each_sheet_has_a_new_seed_unless_one_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _store(tmp_path / "store")
    repository.close()
    database = _database(tmp_path / "store")
    drawn: list[int] = []

    def fresh(bound: int) -> int:
        drawn.append(bound)
        return 424242

    monkeypatch.setattr(sample.secrets, "randbelow", fresh)

    printed = _run(database, tmp_path / "fresh.html")
    again = _run(database, tmp_path / "again.html", "--seed", "424242")

    assert drawn == [sample.SEED_RANGE]
    assert "Seed 424242, size " in printed
    assert printed == again
    fresh_page = (tmp_path / "fresh.html").read_text(encoding="utf-8")
    assert fresh_page == (tmp_path / "again.html").read_text(encoding="utf-8")
    assert _saved(fresh_page, [])["seed"] == 424242
    assert "Seed 424242.</p>" in fresh_page
    # Save labels stores the seed, the size, the reserve and the library.
    assert (
        "library: LIBRARY, seed: SEED, size: SIZE, reserve: RESERVE, works"
        in sample._SHEET_SCRIPT
    )


def test_a_seed_the_sheet_s_script_would_round_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A script number holds whole numbers exactly up to 2**53 - 1: a larger
    seed would be saved in the labels file as another."""
    repository, _ = _store(tmp_path / "store")
    repository.close()
    database = _database(tmp_path / "store")
    for index, seed in enumerate((2**53, -(2**53))):
        output = tmp_path / f"refused-{index}.html"
        with pytest.raises(SystemExit) as refused:
            _run(database, output, f"--seed={seed}")
        assert refused.value.code == 2
        assert "give a whole number from -9007199254740991" in capsys.readouterr().err
        assert not output.exists()

    _run(database, tmp_path / "most.html", "--seed", str(2**53 - 1))

    page = (tmp_path / "most.html").read_text(encoding="utf-8")
    assert "const SEED=9007199254740991;" in page


def test_hostile_text_is_set_as_text_under_the_sheet_s_policy() -> None:
    work = replace(
        _synthetic(1)[0],
        title=HOSTILE,
        authors=HOSTILE,
        held=(HOSTILE,),
        renamed=((HOSTILE, ("Fantasy",)),),
        sources=(f"{HOSTILE} (Open Library)",),
    )

    page = sample.render_sheet(
        sample.Library(HOSTILE, [work], 1), [work], 1, 1, 0, sample.DEFAULT_ORIGIN
    )

    assert HOSTILE not in page
    assert "</script" not in page.split("<script>", 1)[1].rsplit("</script>", 1)[0]
    assert "default-src 'none'" in page
    assert "innerHTML" not in sample._SHEET_SCRIPT
    (shown,) = _sheet_works(page)
    assert shown["title"] == HOSTILE
    assert _saved(page, [])["library"] == HOSTILE


def test_it_is_read_only_and_prints_counts_only(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path / "store")
    repository.close()
    database = _database(tmp_path / "store")
    before = database.read_bytes()

    printed = _run(database, tmp_path / "sheet.html")

    assert database.read_bytes() == before
    assert printed.startswith(f"Library {LIBRARY}: ")
    for private in ("Fantasy", "Horror", "Science", "item-", TITLE, str(tmp_path)):
        assert private not in printed


def test_an_output_inside_the_checkout_or_already_present_is_refused(
    tmp_path: Path,
) -> None:
    repository, _ = _store(tmp_path / "store")
    repository.close()
    database = _database(tmp_path / "store")
    present = tmp_path / "present.html"
    present.write_text("kept", encoding="utf-8")

    with pytest.raises(SystemExit) as inside:
        _run(database, correctness.ROOT / "genres.html")
    with pytest.raises(SystemExit) as exists:
        _run(database, present)

    assert "inside the checkout" in str(inside.value.code)
    assert "already exists" in str(exists.value.code)
    assert not (correctness.ROOT / "genres.html").exists()
    assert present.read_text(encoding="utf-8") == "kept"


def test_a_copy_with_more_than_one_library_needs_one_named(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path / "store", audio_library=AUDIO)
    repository.close()
    database = _database(tmp_path / "store")

    with pytest.raises(SystemExit) as refused:
        _run(database, tmp_path / "any.html")
    with pytest.raises(SystemExit) as unknown:
        _run(database, tmp_path / "none.html", "--library", "elsewhere")
    printed = _run(database, tmp_path / "audio.html", "--library", AUDIO)

    assert refused.value.code == (
        "This copy holds more than one library with works to judge. Name one "
        "with --library. Its libraries: audio, ebooks."
    )
    assert unknown.value.code == (
        "This copy holds no library named elsewhere. Its libraries: audio, ebooks."
    )
    assert not (tmp_path / "any.html").exists()
    assert printed.startswith("Library audio: 2 works. ")
    page = (tmp_path / "audio.html").read_text(encoding="utf-8")
    assert {work["medium"] for work in _sheet_works(page)} == {"Audiobook"}
    assert "Library: audio. Seed " in page


def test_fewer_works_than_the_size_cannot_pass(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path / "store")
    repository.close()
    output = tmp_path / "sheet.html"
    sentence = (
        "Only 4 works can be judged, fewer than 10. The check cannot pass at this size."
    )

    printed = _run(_database(tmp_path / "store"), output, "--size", "10")

    assert f"\n{sentence}\n" in printed
    assert f'<p class="shortfall">{sentence}</p>' in output.read_text(encoding="utf-8")


def test_a_policy_that_cannot_be_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _store(tmp_path / "store")
    repository.close()

    def unreadable(*_given: object) -> None:
        raise MetadataReportError("proposal policy resolution is unavailable")

    monkeypatch.setattr(
        SQLiteMetadataPolicyRepository, "_policy_destinations_for", unreadable
    )

    with pytest.raises(SystemExit) as refused:
        sample.read_copy(_database(tmp_path / "store"))

    assert refused.value.code == series_sample._UNREADABLE


@pytest.mark.usefixtures("small_check")
@pytest.mark.parametrize(
    ("answers", "verdict", "counts"),
    [
        (["right", "right", "right"], "PASS", "Judged: 3. Right: 3. Wrong: 0."),
        (["wrong", "right", "right"], "PASS", "Judged: 3. Right: 2. Wrong: 1."),
        (["wrong", "wrong"], "FAIL", "Judged: 2. Right: 0. Wrong: 2."),
        (["right", None, "right"], "NOT FINISHED", "Judged: 2. Right: 2. Wrong: 0."),
        # Not sure brings in the reserve work, which then counts.
        (
            ["not_sure", "right", "right", "right"],
            "PASS",
            "Judged: 3. Right: 3. Wrong: 0. Not sure: 1.",
        ),
    ],
    ids=["all-right", "one-wrong", "too-many-wrong", "one-left", "reserve"],
)
def test_the_verdict_reads_the_sheet_s_own_works(
    tmp_path: Path, answers: list[str | None], verdict: str, counts: str
) -> None:
    database, page = _sheet(tmp_path, "--size", "3", "--reserve", "1", "--seed", "9")
    labels = _write(tmp_path / "labels.json", _saved(page, answers))

    printed = _score(database, labels)

    assert printed.splitlines()[0] == (
        f"Genre list check of library {LIBRARY}. Seed 9, size 3."
    )
    assert counts in printed
    assert scorer._NOT_JUDGED in printed
    assert "Pass mark: 3 works judged with at most 1 wrong." in printed
    assert printed.splitlines()[-1] == verdict


@pytest.mark.usefixtures("small_check")
def test_a_reserve_work_counts_only_in_place_of_a_not_sure(tmp_path: Path) -> None:
    database, page = _sheet(tmp_path, "--size", "3", "--reserve", "1", "--seed", "9")
    labels = _write(
        tmp_path / "labels.json", _saved(page, ["right", "right", "right", "wrong"])
    )

    printed = _score(database, labels)

    assert "Judged: 3. Right: 3. Wrong: 0." in printed
    assert "1 labelled work past the works the check counts, not counted." in printed
    assert printed.splitlines()[-1] == "PASS"


@pytest.mark.usefixtures("small_check")
def test_labels_for_works_outside_the_sample_are_not_counted(tmp_path: Path) -> None:
    """The reviewer's reproduction: a sheet of one work, and labels for the
    others under its code."""
    database, page = _sheet(tmp_path, "--size", "1", "--reserve", "0", "--seed", "5")
    shown = {work["key"] for work in _sheet_works(page)}
    document = _saved(page, [])
    document["works"] = [
        _label(work.key, work.digest, "right")
        for work in _library(database).works
        if work.key not in shown
    ]
    labels = _write(tmp_path / "labels.json", document)

    printed = _score(database, labels)

    assert "Genre list check of library ebooks. Seed 5, size 1." in printed
    assert "Judged: 0. Right: 0. Wrong: 0." in printed
    assert "3 labelled works not in this sample, not counted." in printed
    assert (
        "This sheet asks about 1 work, fewer than 3. The check cannot pass at "
        "this size." in printed
    )
    assert printed.splitlines()[-1] == "CANNOT PASS"


@pytest.mark.usefixtures("small_check")
def test_not_sure_that_used_up_the_reserve_asks_for_a_larger_one(
    tmp_path: Path,
) -> None:
    """The sheet's size is the check's; Not sure took more works than its
    reserve held, so the score names that cause and not the size."""
    database, page = _sheet(tmp_path, "--size", "3", "--reserve", "1", "--seed", "9")
    labels = _write(
        tmp_path / "labels.json",
        _saved(page, ["not_sure", "not_sure", "right", "right"]),
    )

    printed = _score(database, labels)

    assert "Judged: 2. Right: 2. Wrong: 0. Not sure: 2." in printed
    assert (
        "Too many works were marked Not sure, so fewer than 3 are left to "
        "judge. Make a sheet with a larger reserve." in printed
    )
    assert "This sheet asks about" not in printed
    assert printed.splitlines()[-1] == "CANNOT PASS"


def test_labels_whose_draw_is_not_their_sheet_s_are_refused(tmp_path: Path) -> None:
    """Another seed in the file, or a population that moved since: the
    sample cannot be drawn again."""
    # Every work of the population is on this sheet.
    database, page = _sheet(tmp_path, "--size", "5", "--reserve", "0", "--seed", "5")
    document = _saved(page, ["right", "right"])
    labels = _write(tmp_path / "labels.json", document)
    other = _write(tmp_path / "other.json", {**document, "seed": 6})

    with pytest.raises(SystemExit) as reseeded:
        _score(database, other)
    _score(database, labels)
    repository = open_repository(database)
    # Renaming Fantasy makes the list rename it on item-2, which joins the
    # works it would write genres on, so the draw takes one more.
    _change(
        repository,
        "rename_genre",
        name="Fantasy Fiction",
        genre_id=genre_id_for_starter("Fantasy"),
    )
    repository.close()
    with pytest.raises(SystemExit) as moved:
        _score(database, labels)

    assert reseeded.value.code == scorer._MOVED
    assert moved.value.code == scorer._MOVED


@pytest.mark.usefixtures("small_check")
def test_a_list_change_after_judging_never_passes(tmp_path: Path) -> None:
    """The fingerprint is the genres the list would write: a change that
    reads a work otherwise lapses its label, the score says to make a new
    sheet, and the check cannot pass from these labels."""
    database, page = _sheet(tmp_path, "--size", "3", "--reserve", "1", "--seed", "9")
    labels = _write(tmp_path / "labels.json", _saved(page, ["right"] * 3))
    assert _score(database, labels).splitlines()[-1] == "PASS"
    repository = open_repository(database)
    _change(
        repository,
        "rename_genre",
        name="Speculative Fiction",
        genre_id=genre_id_for_starter("Science Fiction"),
    )
    repository.close()

    printed = _score(database, labels)

    assert "Changed since you judged it: 0." not in printed
    assert scorer._CHANGED in printed
    assert printed.splitlines()[-1] == "CANNOT PASS"


def test_labels_of_another_library_are_refused(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path / "store", audio_library=AUDIO)
    repository.close()
    database = _database(tmp_path / "store")
    _run(database, tmp_path / "sheet.html", "--library", AUDIO, "--seed", "3")
    page = (tmp_path / "sheet.html").read_text(encoding="utf-8")
    labels = _write(tmp_path / "labels.json", _saved(page, ["right"]))
    foreign = _write(
        tmp_path / "foreign.json", {**_saved(page, ["right"]), "library": "elsewhere"}
    )

    with pytest.raises(SystemExit) as other:
        _score(database, labels, "--library", LIBRARY)
    with pytest.raises(SystemExit) as missing:
        _score(database, foreign)

    assert other.value.code == (
        "Those labels are for library audio, not ebooks. Give the labels saved "
        "from that library's sheet."
    )
    assert "This copy holds no library named elsewhere." in str(missing.value.code)
    assert _score(database, labels).startswith("Genre list check of library audio.")


def _synthetic(count: int) -> list[sample.GenreWork]:
    return [
        sample.GenreWork(
            f"{index:064x}",
            LIBRARY,
            f"item-{index}",
            None,
            "ebook",
            f"Synthetic {index}",
            "Ada Example",
            (),
            ("Fantasy",),
            (),
            ("Fantasy (Open Library)",),
            "d" * 64,
        )
        for index in range(count)
    ]


def _labels_for(drawn: list[sample.GenreWork], answers: list[str]) -> scorer.Labels:
    return scorer.Labels(
        "c" * 64,
        LIBRARY,
        1,
        len(drawn),
        0,
        tuple(
            scorer.Label(work.key, work.digest, answer, "owner")
            for work, answer in zip(drawn, answers, strict=False)
        ),
    )


@pytest.mark.usefixtures("small_check")
def test_only_the_first_works_of_the_check_s_size_count() -> None:
    drawn = _synthetic(5)

    result = scorer.score(
        drawn, _labels_for(drawn, ["right", "right", "right", "wrong", "wrong"])
    )

    assert (result.judged, result.wrong, result.past, result.verdict) == (
        3,
        0,
        2,
        "PASS",
    )


def test_the_share_right_has_its_wilson_lower_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sample, "CHECK_SIZE", 100)
    drawn = _synthetic(100)
    labels = _labels_for(drawn, ["wrong"] * 4 + ["right"] * 96)

    printed = scorer.render(LIBRARY, labels, scorer.score(drawn, labels))

    assert "Right: 96.0%, Wilson 95% lower limit 90.2%." in printed
    assert "Judged: 100. Right: 96. Wrong: 4. Not sure: 0." in printed


def test_the_check_s_size_and_pass_mark_match_the_documentation() -> None:
    """The one pin: the size and pass mark are the owner's to set (ADR-0118,
    decision 10), and Owner labels states them."""
    text = DOCS.read_text(encoding="utf-8").split("## Genre list check", 1)[1]
    text = text.split("\n## ", 1)[0]
    text = " ".join(text.split())
    stated = re.search(
        r"passes with (\d+) works judged and at most (\d+) wrong, and fails as "
        r"soon as (\d+) are wrong",
        text,
    )
    drawn = re.search(r"The sample is (\d+) works", text)

    assert stated is not None and drawn is not None
    assert (int(stated[1]), int(stated[2]), int(stated[3])) == (
        sample.CHECK_SIZE,
        sample.MOST_WRONG,
        sample.MOST_WRONG + 1,
    )
    assert int(drawn[1]) == sample.CHECK_SIZE
    assert (sample.CHECK_SIZE, sample.MOST_WRONG) == (100, 4)


def test_the_wrong_list_is_private_and_only_on_request(tmp_path: Path) -> None:
    database, page = _sheet(tmp_path, "--size", "2", "--reserve", "0", "--seed", "9")
    labels = _write(tmp_path / "labels.json", _saved(page, ["wrong", "right"]))
    wrong = tmp_path / "wrong.tsv"
    arguments = ["--database", str(database), "--labels", str(labels)]
    plain = io.StringIO()
    scorer.main(arguments, plain)
    stdout = io.StringIO()

    scorer.main([*arguments, "--wrong-list", str(wrong)], stdout)

    for printed in (plain.getvalue(), stdout.getvalue()):
        for private in ("Fantasy", "Open Library", "item-", TITLE, str(tmp_path)):
            assert private not in printed
    assert stdout.getvalue().splitlines()[-1] == "Wrote 1 wrong work to the list."
    assert stat.S_IMODE(wrong.stat().st_mode) == 0o600
    rows = wrong.read_text(encoding="utf-8").splitlines()
    assert rows[0] == "title\tauthors\tgenres\trenamed\tsource names"
    assert len(rows) == 2
    with pytest.raises(SystemExit) as exists:
        scorer.main([*arguments, "--wrong-list", str(wrong)], io.StringIO())
    with pytest.raises(SystemExit) as inside:
        scorer.main(
            [*arguments, "--wrong-list", str(correctness.ROOT / "wrong.tsv")],
            io.StringIO(),
        )
    assert "--wrong-list path" in str(exists.value.code)
    assert "inside the checkout" in str(inside.value.code)
    assert not (correctness.ROOT / "wrong.tsv").exists()


def test_the_wrong_list_never_holds_a_formula() -> None:
    work = replace(
        _synthetic(1)[0],
        title="=HYPERLINK(1)",
        authors="+Ada",
        written=("-Fantasy", "Horror"),
        renamed=(("@sci-fi", ("Science Fiction",)),),
        sources=("Fantasy (Open Library)",),
    )

    (row,) = scorer.wrong_list((work,)).splitlines()[1:]

    assert row.split("\t") == [
        "'=HYPERLINK(1)",
        "'+Ada",
        "'-Fantasy; Horror",
        "'@sci-fi becomes Science Fiction",
        "Fantasy (Open Library)",
    ]


@pytest.mark.parametrize(
    "document",
    [
        "not json",
        json.dumps({"schema_version": "library-correctness-labels-v1"}),
        json.dumps(
            {
                "schema_version": sample.LABELS_SCHEMA,
                "sample_code": "c" * 64,
                "seed": 1,
                "size": 1,
                "reserve": 0,
                "works": [],
            }
        ),
        json.dumps(
            {
                "schema_version": sample.LABELS_SCHEMA,
                "sample_code": "c" * 64,
                "library": LIBRARY,
                "seed": 1,
                "size": 1,
                "reserve": 0,
                "works": [_label("a" * 64, "b" * 64, "maybe")],
            }
        ),
    ],
    ids=["not-json", "another-sheet", "no-library", "unknown-answer"],
)
def test_a_file_that_is_not_its_labels_is_refused(
    tmp_path: Path, document: str
) -> None:
    labels = tmp_path / "labels.json"
    labels.write_text(document, encoding="utf-8")

    with pytest.raises(SystemExit) as refused:
        scorer.read_labels(labels)

    assert refused.value.code == scorer._NOT_LABELS


@pytest.mark.usefixtures("small_check")
def test_a_work_an_ai_left_open_waits_for_the_owner() -> None:
    """An AI judged first: the work it could not settle stays in the sample,
    is not judged until the owner answers, and the score names each judge."""
    drawn = _synthetic(4)
    first = [("right", "ai"), ("right", "ai"), (None, "ai")]
    labels = replace(
        _labels_for(drawn, []),
        size=3,
        works=tuple(
            scorer.Label(work.key, work.digest, answer, by)
            for work, (answer, by) in zip(drawn, first, strict=False)
        ),
    )

    waiting = scorer.score(drawn, labels)
    settled = replace(
        labels,
        works=(
            *labels.works[:2],
            scorer.Label(drawn[2].key, drawn[2].digest, "right", "owner"),
        ),
    )
    result = scorer.score(drawn, settled)

    assert (waiting.asked, waiting.judged, waiting.verdict) == (3, 2, "NOT FINISHED")
    assert (result.judged, result.by_ai, result.verdict) == (3, 2, "PASS")
    assert "Judged by you: 1. Judged by AI: 2." in scorer.render(
        LIBRARY, settled, result
    )


@pytest.mark.parametrize(
    ("answer", "by", "note", "kept"),
    [
        ("wrong", "ai", "Two public records call it history.", True),
        (None, "ai", "The public records disagree.", True),
        ("not_sure", "owner", "", True),
        ("not_sure", "ai", "Two public records disagree.", False),
        ("right", "ai", " ", False),
        (None, "owner", "", False),
        ("right", "someone", "", False),
        ("right", "ai", "x" * (sample.NOTE_LENGTH + 1), False),
    ],
)
def test_an_ai_answers_right_or_wrong_or_leaves_the_work(
    tmp_path: Path, answer: str | None, by: str, note: str, kept: bool
) -> None:
    """An AI's Not sure would swap a hard work for one from the reserve."""
    labels = _write(
        tmp_path / "labels.json",
        {
            "schema_version": sample.LABELS_SCHEMA,
            "sample_code": "c" * 64,
            "library": LIBRARY,
            "seed": 1,
            "size": 1,
            "reserve": 0,
            "works": [_label("a" * 64, "b" * 64, answer, by, note)],
        },
    )

    if kept:
        (label,) = scorer.read_labels(labels).works
        assert (label.answer, label.by) == (answer, by)
    else:
        with pytest.raises(SystemExit) as refused:
            scorer.read_labels(labels)
        assert refused.value.code == scorer._NOT_LABELS
