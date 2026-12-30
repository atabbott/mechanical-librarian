"""The file-health read: every work with something wrong with its files (#1343)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence import file_health as store
from mechanical_librarian.application.catalogue import EXCLUDED_CODES
from mechanical_librarian.application.file_health import (
    EXCLUDED_KINDS,
    FILE_HEALTH_KINDS,
    read_file_health,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_web import library_work_id
from mechanical_librarian.domain.audio_health import AudioHealthError
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.interfaces.web.app import _FileHealthCount
from tests.support.audiobook_reports import (
    NAMED_CHAPTERS,
    admitted_audiobook_report,
    asserted_asin_report,
    numbered_audiobook_report,
    one_chapter_audiobook_report,
    per_file_audiobook_report,
)
from tests.support.file_health_library import (
    FINGERPRINT,
    FileHealthLibrary,
    audio_files,
    catalogued,
    ebook_file,
    over_512,
    several_epubs,
)
from tests.support.kindle_fixtures import KindleBook, kindle_report
from tests.support.preparation_pipeline import PRODUCER
from tests.support.signed_in_app import _signed_in

ROUTE = "/api/v1/library/file-health"


@pytest.fixture
def library(tmp_path: Path) -> Iterator[FileHealthLibrary]:
    value = FileHealthLibrary(tmp_path)
    yield value
    value.close()


def _read(
    root: Path, library: FileHealthLibrary, query: str = "", **composition: Any
) -> dict[str, Any]:
    with _signed_in(root, library.repository, **composition) as live:
        return cast("dict[str, Any]", live.call("GET", ROUTE + query)[3])


def _listed(
    library: FileHealthLibrary,
    kind: str | None = None,
    page: int = 1,
    labels: dict[tuple[str, str], str] | None = None,
    search: str | None = None,
    selected: str | None = None,
) -> dict[str, Any]:
    return cast(
        "dict[str, Any]",
        read_file_health(library.repository, labels, kind, page, search, selected),
    )


def _counts(body: dict[str, Any]) -> dict[str, int]:
    return {value["kind"]: value["works"] for value in body["counts"]}


def _items(body: dict[str, Any]) -> list[str]:
    return [item["item"] for item in body["items"]]


def test_every_source_of_a_file_problem_is_listed_and_counted(
    tmp_path: Path, library: FileHealthLibrary
) -> None:
    library.publish(numbered_audiobook_report(library="audiobooks", item="numbered"))
    library.scan(
        over_512("audiobooks", "wide", "Wide work"),
        catalogued("audiobooks", "flac", "Flac work", audio_files(2, "flac")),
        catalogued("ebooks", "pdf", "Pdf work", ebook_file("pdf")),
        catalogued("ebooks", "fine", "Fine work", ebook_file("epub")),
    )
    body = _read(tmp_path, library)

    assert body["counts"] == [
        {"kind": "track_sequence_gap", "works": 1},
        {"kind": "track_sequence_disorder", "works": 1},
        {"kind": "container_unexpected", "works": 1},
        {"kind": "multi_file_budget_exceeded", "works": 1},
        {"kind": "format_not_prepared", "works": 2},
    ]
    assert (body["works"], body["total"], body["page"]) == (4, 4, 1)
    items = {item["item"]: item for item in body["items"]}
    assert list(items) == ["numbered", "flac", "pdf", "wide"]
    assert [value["kind"] for value in items["numbered"]["media_health"]] == [
        "container_unexpected",
        "track_sequence_disorder",
        "track_sequence_gap",
    ]
    assert items["wide"]["preparation"] == {
        "status": "multi_file_budget_exceeded",
        "reason": "This audiobook has more than 512 audio files.",
        "recovery": (
            "Split its files into smaller works, then scan this library again."
        ),
    }
    assert [items[item]["excluded"] for item in ("pdf", "flac")] == [
        {"reason": "format_not_prepared", "format": "pdf", "audiobook": False},
        {"reason": "format_not_prepared", "format": "flac", "audiobook": True},
    ]


def _publish_running_times_far_from_every_edition(library: FileHealthLibrary) -> None:
    for item, provider in (("short", "72000.000"), ("long", "36000.000")):
        library.publish(
            asserted_asin_report(
                provider_duration=provider,
                local_asin="B0SYNE7P1K",
                library="audiobooks",
                item=item,
            )
        )


def test_running_times_far_from_every_edition_are_counted(
    library: FileHealthLibrary,
) -> None:
    """Both directions, though a work's own Media health holds them back (#1343)."""
    _publish_running_times_far_from_every_edition(library)
    assert _counts(_listed(library)) == {
        "runtime_short_of_provider": 1,
        "runtime_short_of_every_edition": 1,
        "runtime_longer_than_every_edition": 1,
    }


@pytest.mark.parametrize(
    ("kind", "item", "observed", "expected"),
    (
        (
            "runtime_short_of_every_edition",
            "short",
            "16 h 11 min of local audio, 3 h 49 min shorter than the edition",
            "20 h stated by the only edition compared",
        ),
        (
            "runtime_longer_than_every_edition",
            "long",
            "16 h 11 min of local audio, 6 h 11 min longer than the edition",
            "10 h stated by the only edition compared",
        ),
    ),
    ids=("short", "long"),
)
def test_a_running_time_far_from_every_edition_is_listed(
    library: FileHealthLibrary, kind: str, item: str, observed: str, expected: str
) -> None:
    _publish_running_times_far_from_every_edition(library)
    (listed,) = _listed(library, kind)["items"]
    assert listed["item"] == item
    assert [
        (value["observed"], value["expected"])
        for value in listed["media_health"]
        if value["kind"] == kind
    ] == [(observed, expected)]


def test_chapter_findings_are_counted_and_listed(library: FileHealthLibrary) -> None:
    """The two a work's own Media health holds back beside the mismatch (#1521)."""
    library.publish(per_file_audiobook_report(library="audiobooks", item="files"))
    library.publish(one_chapter_audiobook_report(library="audiobooks", item="one"))
    body = _listed(library)

    assert _counts(body) == {
        "chapter_structure_mismatch": 2,
        "chapters_absent": 1,
        "chapter_titles_positional": 1,
    }
    assert {
        item["item"]: [
            (value["kind"], value["observed"], value["expected"])
            for value in item["media_health"]
        ]
        for item in body["items"]
    } == {
        "files": [
            (
                "chapter_structure_mismatch",
                "3 files, one chapter each; chapter 1 runs 5 h 23 min 20 s",
                "2 chapters stated by the matched edition; chapter 1 runs 8 h 5 min",
            ),
            (
                "chapter_titles_positional",
                "3 chapters, titled only by a word such as “Chapter” and a number",
                None,
            ),
        ],
        "one": [
            (
                "chapter_structure_mismatch",
                "1 embedded chapter; chapter 1 runs 16 h 10 min",
                "2 chapters stated by the matched edition; chapter 1 runs 8 h 5 min",
            ),
            (
                "chapters_absent",
                "1 chapter in 16 h 11 min of local audio",
                "2 chapters stated by the matched edition",
            ),
        ],
    }
    assert [item["item"] for item in _listed(library, "chapters_absent")["items"]] == [
        "one"
    ]


def test_a_work_is_listed_for_its_newest_reading_only(
    library: FileHealthLibrary,
) -> None:
    """A stopped preparation comes before the catalogue's reason, and that
    before the report's own statements."""
    library.publish(numbered_audiobook_report(library="audiobooks", item="work"))
    assert _counts(_listed(library)) == {
        "container_unexpected": 1,
        "track_sequence_gap": 1,
        "track_sequence_disorder": 1,
    }

    library.scan(catalogued("audiobooks", "work", "Flac work", audio_files(2, "flac")))
    body = _listed(library)
    assert (_counts(body), body["works"]) == ({"format_not_prepared": 1}, 1)
    (item,) = body["items"]
    assert item["excluded"] == {
        "reason": "format_not_prepared",
        "format": "flac",
        "audiobook": True,
    }
    assert (item["media_health"], item["preparation"]) == ([], None)
    # Library still shows the report, so the row reads as Library's does.
    assert (item["title"], item["authors"]) == (
        "Ember Tide Protocol",
        ["Corin Halloway"],
    )

    library.scan(over_512("audiobooks", "work", "Wide work"))
    library.scan(catalogued("audiobooks", "work", "Flac work", audio_files(2, "flac")))
    library.scan(over_512("audiobooks", "work", "Wide work"))
    body = _listed(library)
    assert (_counts(body), body["works"]) == ({"multi_file_budget_exceeded": 1}, 1)
    (item,) = body["items"]
    assert item["preparation"]["status"] == "multi_file_budget_exceeded"
    assert (item["media_health"], item["excluded"]) == ([], None)


def test_a_stopped_work_comes_before_the_catalogues_reason(
    library: FileHealthLibrary,
) -> None:
    library.scan(catalogued("audiobooks", "work", "Work", audio_files(2)))
    library.fail("audiobooks", "work", "unreadable_media", "track_2")
    assert _counts(_listed(library)) == {"unreadable_media": 1}
    # A refresh no scan has read yet leaves the failure standing.
    flac = catalogued("audiobooks", "work", "Work", audio_files(2, "flac"))
    library.refresh(flac)
    assert _counts(_listed(library)) == {"unreadable_media": 1}
    # A failure that says nothing about the files does not hide the reason.
    library.fail("audiobooks", "work", "multi_file_time_exceeded")
    assert _counts(_listed(library)) == {"format_not_prepared": 1}
    # The scan retires the failure.
    library.fail("audiobooks", "work", "unreadable_media", "track_2")
    library.scan(flac)
    assert _counts(_listed(library)) == {"format_not_prepared": 1}


def test_only_the_latest_preparation_counts(library: FileHealthLibrary) -> None:
    """A store may hold an item's work under more than one scan; Library reads
    the latest, and so does this."""
    library.scan(over_512("audiobooks", "work", "Work"))
    for table, changed in (
        ("review_preparation_scans", {"scan_id": f"review_scan_{1:064x}"}),
        (
            "review_preparation_work",
            {
                "scan_id": f"review_scan_{1:064x}",
                "work_id": f"review_work_{1:064x}",
                "state": "stale",
                "failure_code": "stale",
                "failure_root": None,
                "updated_at": 100,
            },
        ),
    ):
        read = library.connection.execute(f"SELECT * FROM {table}")
        names = [name for name, *_ in read.description]
        row = dict(zip(names, read.fetchone(), strict=True)) | changed
        library.connection.execute(
            f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})",
            tuple(row.values()),
        )
    library.connection.commit()
    assert _counts(_listed(library)) == {}


def test_the_cause_moves_with_a_known_work_that_grows_past_512_files(
    library: FileHealthLibrary,
) -> None:
    """The scan replaces the cause an earlier failure left on the same work."""
    library.scan(catalogued("audiobooks", "work", "Work", audio_files(512)))
    library.fail("audiobooks", "work", "parser_refused", "track_3")
    library.scan(over_512("audiobooks", "work", "Work"))
    (item,) = _listed(library)["items"]
    assert (item["preparation"]["status"], item["preparation"]["reason"]) == (
        "multi_file_budget_exceeded",
        "This audiobook has more than 512 audio files.",
    )
    assert library.connection.execute(
        "SELECT failure_code,failure_root FROM review_preparation_work"
    ).fetchall() == [("multi_file_budget_exceeded", "file_count")]


def test_a_work_that_left_the_library_is_not_listed(library: FileHealthLibrary) -> None:
    """Its report and findings are kept, and two scans confirm that it is gone."""
    report = numbered_audiobook_report(library="audiobooks", item="gone")
    library.publish(report)
    proposal = evaluate_report(report)
    library.repository.publish_proposal(proposal)
    library.repository.admit_review_case(proposal)
    repository = library.repository
    repository.request_review_scan(
        "primary", "audiobooks", "audiobooks-id", PRODUCER, 10
    )
    # One empty catalogue may be a fault; the second confirms the absence.
    for now, generation, listed in ((11, 1, ["gone"]), (14, 2, [])):
        discovery = repository.claim_review_pipeline_action(now)
        assert discovery is not None
        repository.complete_review_discovery(
            discovery, generation, FINGERPRINT, (), now + 1
        )
        assert repository.claim_review_pipeline_action(now + 2) is None
        assert _items(_listed(library)) == listed
    assert library.connection.execute(
        "SELECT count(*) FROM metadata_report_media_health"
    ).fetchone() == (3,)


def test_a_catalogue_read_under_other_settings_gives_no_reason(
    library: FileHealthLibrary,
) -> None:
    library.scan(catalogued("ebooks", "pdf", "Pdf work", ebook_file("pdf")))
    assert _counts(_listed(library)) == {"format_not_prepared": 1}
    bound = library.repository._library_catalogue
    assert bound is not None
    library.repository._library_catalogue = None
    library.repository.bind_library_catalogue(library.catalogue, "b" * 64)
    assert _counts(_listed(library)) == {}


def test_a_kind_narrows_the_works_and_not_the_counts(
    library: FileHealthLibrary,
) -> None:
    library.publish(numbered_audiobook_report(library="audiobooks", item="numbered"))
    library.scan(
        catalogued("audiobooks", "flac", "Flac work", audio_files(2, "flac")),
        catalogued("ebooks", "pdf", "Pdf work", ebook_file("pdf")),
    )
    every = _listed(library)
    for kind, items in (
        ("track_sequence_gap", ["numbered"]),
        ("format_not_prepared", ["flac", "pdf"]),
        ("stream_encrypted", []),
    ):
        body = _listed(library, kind)
        assert (_items(body), body["total"]) == (items, len(items))
        assert (body["counts"], body["works"]) == (every["counts"], 3)
    # A kept work shows everything wrong with it.
    (numbered,) = _listed(library, "track_sequence_gap")["items"]
    assert len(numbered["media_health"]) == 3


def test_the_works_are_paged_in_title_order(library: FileHealthLibrary) -> None:
    library.scan(
        *(
            catalogued("ebooks", f"b-{index:02}", "Same work", ebook_file("pdf"))
            for index in range(51)
        ),
        catalogued("audiobooks", "z", "same WORK", audio_files(1, "flac")),
        catalogued("ebooks", "last", "Then work", ebook_file("pdf")),
        catalogued("ebooks", "first", "able work", ebook_file("pdf")),
    )
    first, second, third = (_listed(library, page=page) for page in (1, 2, 3))
    assert _items(first) == ["first", "z", *(f"b-{index:02}" for index in range(48))]
    assert _items(second) == ["b-48", "b-49", "b-50", "last"]
    assert _items(third) == []
    for page, body in enumerate((first, second, third), start=1):
        assert (body["page"], body["total"], body["works"]) == (page, 54, 54)
        assert _counts(body) == {"format_not_prepared": 54}
    # Even the last title on a later page can be found from the first.
    assert _items(_listed(library, search="tHEN")) == ["last"]
    assert _items(_listed(library, search="same", selected="audiobooks")) == ["z"]
    assert _items(_listed(library, search="same", selected="ebooks", page=2)) == [
        "b-50"
    ]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("%_", ["pdf"]),
        ("raübér", ["pdf"]),
        ("Rauber", ["pdf"]),
        ("family", ["pdf"]),
        ("EMBER TIDE PROTOCOL", ["numbered"]),
        ("Corin Halloway", ["numbered"]),
        ("missing", []),
    ],
    ids=("symbols", "accents", "plain", "library", "title", "author", "nothing"),
)
def test_search_matches_the_listed_values_and_leaves_the_counts_alone(
    library: FileHealthLibrary, query: str, expected: list[str]
) -> None:
    library.publish(numbered_audiobook_report(library="audiobooks", item="numbered"))
    library.scan(
        catalogued("ebooks", "pdf", "100%_true Räuber", ebook_file("pdf")),
        catalogued("audiobooks", "flac", "Elsewhere", audio_files(2, "flac")),
    )
    labels = {
        ("primary", "ebooks"): "Family shelf",
        ("primary", "audiobooks"): "Spoken words",
    }
    everything = _listed(library, labels=labels)
    found = _listed(library, labels=labels, search=query)
    assert _items(found) == expected
    assert found["total"] == len(expected)
    assert (found["works"], found["counts"]) == (3, everything["counts"])


def test_search_reads_within_the_chosen_finding_and_library(
    library: FileHealthLibrary,
) -> None:
    library.scan(
        catalogued("ebooks", "pdf", "100%_true Räuber", ebook_file("pdf")),
        catalogued("audiobooks", "flac", "Elsewhere", audio_files(2, "flac")),
    )
    assert _items(
        _listed(library, "format_not_prepared", search="Ada Example", selected="ebooks")
    ) == ["pdf"]
    assert (
        _items(
            _listed(
                library,
                labels={("primary", "ebooks"): "Family"},
                selected="audiobooks",
                search="Elsewhere",
            )
        )
        == []
    )


def test_only_the_configured_libraries_are_listed(library: FileHealthLibrary) -> None:
    library.publish(numbered_audiobook_report(library="audiobooks", item="numbered"))
    library.scan(
        over_512("audiobooks", "wide", "Wide work"),
        catalogued("audiobooks", "flac", "Flac work", audio_files(2, "flac")),
        catalogued("ebooks", "pdf", "Pdf work", ebook_file("pdf")),
    )
    body = _listed(library, labels={("primary", "ebooks"): "My shelf"})
    assert (_items(body), body["works"], body["total"]) == (["pdf"], 1, 1)
    assert _counts(body) == {"format_not_prepared": 1}
    assert body["items"][0]["library_display_name"] == "My shelf"
    assert _listed(library, labels={("other", "ebooks"): "My shelf"})["items"] == []
    assert _listed(library, labels={})["items"] == []


def test_a_work_with_nothing_wrong_with_its_files_is_not_listed(
    library: FileHealthLibrary,
) -> None:
    library.publish(
        admitted_audiobook_report(
            library="audiobooks", item="fine", chapters=NAMED_CHAPTERS
        )
    )
    library.scan(
        catalogued("audiobooks", "slow", "Slow work", audio_files(2)),
        catalogued("ebooks", "fine", "Fine work", ebook_file("epub")),
    )
    # The machine ran out of time; nothing is known to be wrong with the files.
    library.fail("audiobooks", "slow", "multi_file_time_exceeded")
    body = _listed(library)
    assert (body["counts"], body["works"], body["items"]) == ([], 0, [])


def test_a_listed_work_opens_what_library_opens(library: FileHealthLibrary) -> None:
    case = numbered_audiobook_report(library="audiobooks", item="cased")
    library.publish(
        case, numbered_audiobook_report(library="audiobooks", item="reported")
    )
    proposal = evaluate_report(case)
    library.repository.publish_proposal(proposal)
    library.repository.admit_review_case(proposal)
    library.scan(
        over_512("audiobooks", "wide", "Wide work"),
        catalogued("ebooks", "pdf", "Pdf work", ebook_file("pdf")),
    )
    links = {item["item"]: item["link"] for item in _listed(library)["items"]}
    ((review_case_id,),) = library.connection.execute(
        "SELECT review_case_id FROM review_cases"
    ).fetchall()
    ((work_id,),) = library.connection.execute(
        "SELECT work_id FROM review_preparation_work WHERE item_id='wide'"
    ).fetchall()
    assert links == {
        "cased": {"key": "preview", "value": review_case_id},
        "reported": {
            "key": "work",
            "value": library_work_id("primary", "audiobooks", "reported"),
        },
        "wide": {"key": "work", "value": work_id},
        "pdf": None,
    }


def test_an_encrypted_epub_says_so(library: FileHealthLibrary) -> None:
    library.scan(catalogued("ebooks", "locked", "Locked work", ebook_file("epub")))
    library.fail("ebooks", "locked", "unsupported_media", "encrypted")
    (item,) = _listed(library, labels={("primary", "ebooks"): "Ebooks"})["items"]
    assert item["preparation"] == {
        "status": "unsupported_media",
        "reason": "This EPUB is protected by DRM.",
        "recovery": (
            "Replace it with an edition sold without DRM, then scan this library again."
        ),
    }


def test_an_ebook_whose_header_declares_encryption_is_listed(
    tmp_path: Path, library: FileHealthLibrary
) -> None:
    """The work stays prepared, and one that declares none is not listed (#2845)."""
    library.publish(
        kindle_report("locked", "azw3", KindleBook(encryption=2)),
        kindle_report("older", "mobi", KindleBook(encryption=1)),
        kindle_report("open", "azw3", KindleBook()),
        numbered_audiobook_report(library="audiobooks", item="numbered"),
    )
    body = _read(tmp_path, library)
    assert _counts(body)["ebook_encrypted"] == 2
    assert body["works"] == 3
    assert {item["item"]: item["ebook_encrypted"] for item in body["items"]} == {
        "locked": True,
        "older": True,
        "numbered": False,
    }
    narrowed = _listed(library, "ebook_encrypted")
    assert sorted(_items(narrowed)) == ["locked", "older"]
    for item in narrowed["items"]:
        assert item["link"]["value"] == library_work_id(
            "primary", "ebooks", item["item"]
        )
        assert (item["media_health"], item["preparation"], item["excluded"]) == (
            [],
            None,
            None,
        )


def test_a_library_never_scanned_lists_what_its_reports_state(
    library: FileHealthLibrary,
) -> None:
    library.publish(numbered_audiobook_report(library="audiobooks", item="numbered"))
    assert _items(_listed(library)) == ["numbered"]


def test_no_path_or_file_name_reaches_the_response(
    tmp_path: Path, library: FileHealthLibrary
) -> None:
    library.publish(numbered_audiobook_report(library="audiobooks", item="numbered"))
    library.scan(
        over_512("audiobooks", "wide", "Wide work"),
        catalogued("ebooks", "pdf", "Pdf work", ebook_file("pdf")),
    )
    with sqlite3.connect(library.catalogue) as catalogue:
        stored = [
            value
            for row in catalogue.execute(
                "SELECT service_path,item_path FROM catalogue_entries"
            )
            for value in row
            if value is not None
        ]
    assert stored, "the catalogue holds paths the response must not carry"
    text = json.dumps(_read(tmp_path, library))
    for value in (*stored, "/library/", "/media/", "01.mp3", "part-001", "book.pdf"):
        assert value not in text


def test_a_report_that_does_not_read_makes_the_listing_unavailable(
    library: FileHealthLibrary, monkeypatch: pytest.MonkeyPatch
) -> None:
    library.publish(numbered_audiobook_report(library="audiobooks", item="numbered"))

    def refuse(*_: object) -> None:
        raise AudioHealthError("audio health input is invalid")

    monkeypatch.setattr(store, "document_audio_health", refuse)
    with pytest.raises(MetadataReportError):
        _listed(library)


def test_a_work_of_several_ebook_files_is_listed_with_their_format(
    tmp_path: Path, library: FileHealthLibrary
) -> None:
    """What an earlier preparation stopped on no longer says anything (#1344)."""
    library.scan(
        catalogued("ebooks", "one", "One work", ebook_file("epub")),
        catalogued("ebooks", "fine", "Fine work", ebook_file("epub")),
    )
    library.fail("ebooks", "one", "unsupported_media", "encrypted")
    library.scan(
        several_epubs("ebooks", "one", "One work"),
        catalogued("ebooks", "fine", "Fine work", ebook_file("epub")),
    )
    body = _read(tmp_path, library, "?kind=several_ebook_files")
    assert body["counts"] == [{"kind": "several_ebook_files", "works": 1}]
    (item,) = body["items"]
    assert (item["title"], item["link"], item["preparation"]) == (
        "One work",
        None,
        None,
    )
    assert item["excluded"] == {
        "reason": "several_ebook_files",
        "format": "epub",
        "audiobook": False,
    }


def test_the_response_states_the_listings_own_kinds() -> None:
    """One closed vocabulary, with no word for two things."""
    assert len(set(FILE_HEALTH_KINDS)) == len(FILE_HEALTH_KINDS)
    assert set(EXCLUDED_KINDS) == EXCLUDED_CODES - {"too_many_audio_files"}
    published = _FileHealthCount.model_json_schema()["properties"]["kind"]
    assert tuple(published["enum"]) == FILE_HEALTH_KINDS
