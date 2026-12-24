"""The LibraForge benchmark scorer (#1882).

Verdicts are pinned on a small database holding only the columns the scorer
reads, and the scorer's queries are then run against the product's own empty
application and catalogue schemas so a renamed table or column fails here.
Every book, ASIN and name below is invented.
"""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest
import scripts.libraforge_score as score

from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository

_ANSWER = score.Answer("B000000001", "The Copper Road", ("Ann Author",))


def _candidate(
    identity: str,
    title: str = "The Copper Road",
    creators: tuple[str, ...] = ("Ann Author",),
    asins: tuple[str, ...] = (),
) -> score.Candidate:
    match = score._ASIN_IDENTITY.match(identity)
    found = set(asins) | ({match.group(1)} if match else set())
    return score.Candidate(identity, frozenset(found), title, creators)


@pytest.mark.parametrize(
    ("left", "right", "match"),
    [
        ("The Copper Road", "the copper road", "exact"),
        ("Café Nights", "Cafe Nights", "exact"),
        ("The Copper Road", "The Copper Road: Book 1", "prefix"),
        ("The Copper Road", "The Copper Roadhouse", None),
        ("", "The Copper Road", None),
    ],
    ids=["case", "accent", "subtitle", "word_break", "empty"],
)
def test_titles_match_folded_or_at_a_word_break(
    left: str, right: str, match: str | None
) -> None:
    assert score.title_match(left, right) == match


def test_authors_match_by_name_or_surname() -> None:
    assert score.author_match(("Ann Author",), ("ann author", "Bo Other")) == "full"
    assert score.author_match(("Ann Author",), ("Ann Author and Bo Other",)) == "full"
    assert score.author_match(("Ann Author",), ("A. Author",)) == "surname"
    assert score.author_match(("Ann Author",), ("Bo Other",)) is None
    assert score.author_match((), ("Bo Other",)) is None


def test_judge_names_right_another_recording_and_wrong() -> None:
    assert score.judge(_candidate("audible-product-B000000001"), _ANSWER) == "right"
    assert (
        score.judge(_candidate("audnexus-book-B000000002"), _ANSWER)
        == "another_recording"
    )
    assert (
        score.judge(
            _candidate("audible-product-B000000003", title="Glass Hours"), _ANSWER
        )
        == "wrong"
    )
    # A candidate with no ASIN is judged as a book: right only on the exact
    # title and a full author name, since the next book of a series passes a
    # looser match.
    assert score.judge(_candidate("hardcover-work-17"), _ANSWER) == "right"
    assert (
        score.judge(
            _candidate("hardcover-work-19", title="The Copper Road Returns"), _ANSWER
        )
        == "unconfirmed"
    )
    assert (
        score.judge(_candidate("hardcover-work-20", creators=("Zed Author",)), _ANSWER)
        == "unconfirmed"
    )
    assert (
        score.judge(_candidate("hardcover-work-18", creators=("Bo Other",)), _ANSWER)
        == "wrong"
    )
    # An ASIN claim counts like one in the identity.
    assert (
        score.judge(
            _candidate("hardcover-edition-9", asins=("B000000001",), title="x"), _ANSWER
        )
        == "right"
    )


def test_a_value_takes_its_best_source_and_a_book_its_worst_value() -> None:
    right, sibling = (
        _candidate("audible-product-B000000001"),
        _candidate("audnexus-book-B000000002"),
    )
    wrong = _candidate("audible-product-B000000003", title="Glass Hours")
    assert score.alternative_verdict((sibling, right), _ANSWER) == "right"
    assert score.alternative_verdict((sibling,), _ANSWER) == "another_recording"
    assert score.alternative_verdict((wrong, sibling), _ANSWER) == "another_recording"
    assert score.alternative_verdict((wrong,), _ANSWER) == "wrong"
    assert score.alternative_verdict((), _ANSWER) is None
    loose = _candidate("hardcover-work-19", title="The Copper Road Returns")
    assert score.alternative_verdict((loose, right), _ANSWER) == "right"
    assert score.alternative_verdict((loose, wrong), _ANSWER) == "unconfirmed"
    assert score.worst(["right", "unconfirmed"]) == "unconfirmed"
    assert score.worst(["right", "another_recording"]) == "another_recording"
    assert score.worst(["right", "wrong", "another_recording"]) == "wrong"
    assert score.worst([]) is None


def _claim(reference: str, kind: str, value: str) -> dict[str, object]:
    return {"reference": reference, "kind": kind, "state": "valid", "value": value}


def _report(*candidates: tuple[str, str, str, str]) -> dict[str, object]:
    """Candidates as (identity, claim reference prefix, title, author)."""
    return {
        "providers": [
            {
                "candidates": [
                    {
                        "identity": identity,
                        "claims": [
                            _claim(f"{prefix}-title", "title", title),
                            _claim(f"{prefix}-creator", "creator", author),
                            _claim(f"{prefix}-narrator", "contributor", "Nia Reader"),
                        ],
                    }
                    for identity, prefix, title, author in candidates
                ]
            }
        ]
    }


def _proposal(*results: tuple[str, str, list[str], bool]) -> dict[str, object]:
    """Results as (destination, alternative id, evidence references, selected)."""
    return {
        "results": [
            {
                "destination": destination,
                "selected_alternative_id": alternative if selected else None,
                "alternatives": [
                    {"alternative_id": alternative, "evidence_references": references}
                ],
            }
            for destination, alternative, references, selected in results
        ]
    }


def _application() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE current_review_packages (connection_name, library_name, item_id, outcome,"
        " review_case_id, proposal_set_id, report_id);"
        "CREATE TABLE proposal_sets (proposal_set_id, document);"
        "CREATE TABLE metadata_reports (report_id, document);"
        "CREATE TABLE automatic_decisions (review_case_id, destination, document, policy_generation);"
        "CREATE TABLE metadata_policy_state (generation);"
        "INSERT INTO metadata_policy_state VALUES (2);"
    )
    return connection


def _catalogue(*paths: str) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE catalogue_generations (generation, current);"
        "INSERT INTO catalogue_generations VALUES (1, 0), (2, 1);"
        "CREATE TABLE catalogue_entries (generation, connection, library, item_id, item_path);"
    )
    for number, path in enumerate(paths):
        connection.execute(
            "INSERT INTO catalogue_entries VALUES (2,'c','l',?,?)",
            (f"item-{number}", path),
        )
        connection.execute(
            "INSERT INTO catalogue_entries VALUES (1,'c','l',?,?)",
            (f"old-{number}", path),
        )
    return connection


def _case(
    connection: sqlite3.Connection,
    item: str,
    report: dict[str, object],
    proposal: dict[str, object],
    decisions: tuple[tuple[str, str, str, int], ...] = (),
    outcome: str = "admitted",
) -> None:
    case = f"case-{item}"
    connection.execute(
        "INSERT INTO current_review_packages VALUES ('c','l',?,?,?,?,?)",
        (
            item,
            outcome,
            case if outcome in {"admitted", "superseded"} else None,
            f"ps-{item}",
            f"r-{item}",
        ),
    )
    connection.execute(
        "INSERT INTO proposal_sets VALUES (?,?)", (f"ps-{item}", json.dumps(proposal))
    )
    connection.execute(
        "INSERT INTO metadata_reports VALUES (?,?)", (f"r-{item}", json.dumps(report))
    )
    for destination, decided, alternative, generation in decisions:
        connection.execute(
            "INSERT INTO automatic_decisions VALUES (?,?,?,?)",
            (
                case,
                destination,
                json.dumps({"outcome": decided, "candidate_id": alternative}),
                generation,
            ),
        )


def test_score_gives_each_book_one_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    application = _application()
    right = ("audible-product-B000000001", "ok", "The Copper Road", "Ann Author")
    sibling = ("audnexus-book-B000000002", "sib", "The Copper Road", "Ann Author")
    other = ("audible-product-B000000009", "bad", "Glass Hours", "Bo Other")
    # Written from the answer's recording, and a sibling stating the same value.
    _case(
        application,
        "item-0",
        _report(right, sibling),
        _proposal(("narrators", "alt-a", ["ok-narrator", "sib-narrator"], True)),
        (("narrators", "candidate", "alt-a", 2),),
    )
    # Written from another book.
    _case(
        application,
        "item-1",
        _report(other),
        _proposal(("title", "alt-b", ["bad-title"], True)),
        (("title", "candidate", "alt-b", 2),),
    )
    # Only a keep, and a candidate from an older policy generation: held instead.
    _case(
        application,
        "item-2",
        _report(sibling),
        _proposal(("series", "alt-c", ["sib-title"], False)),
        (("title", "keep_current", "alt-x", 2), ("series", "candidate", "alt-c", 1)),
    )
    # Prepared, nothing applied or held.
    _case(application, "item-3", _report(right), _proposal(), outcome="evidence_only")
    # Held on a field whose leading value is the book's own.
    _case(
        application,
        "item-4",
        _report(right),
        _proposal(("genres", "alt-d", ["local-1"], False)),
    )
    # Prepared again with a new case (superseded), written from a source
    # without an ASIN that names the next book: unconfirmed.
    loose = ("hardcover-work-19", "hc", "The Copper Road Returns", "Ann Author")
    _case(
        application,
        "item-5",
        _report(loose),
        _proposal(("title", "alt-e", ["hc-title"], True)),
        (("title", "candidate", "alt-e", 2),),
        outcome="superseded",
    )
    # Written only from the book's own tags.
    _case(
        application,
        "item-6",
        _report(right),
        _proposal(("genres", "alt-f", ["local-2"], True)),
        (("genres", "candidate", "alt-f", 2),),
    )
    held = {
        "case-item-2": {"series"},
        "case-item-4": {"genres"},
        "case-item-1": {"title"},
    }
    monkeypatch.setattr(score, "_held_fields", lambda _connection: held)
    monkeypatch.setattr(score, "provider_window_seconds", lambda _connection: 42)
    folders = [f"Author/Book {n}" for n in range(9)]
    catalogue = _catalogue(*folders[:8], "Elsewhere/" + folders[8])
    answers: list[tuple[str, score.Answer | None]] = [
        (folder, _ANSWER) for folder in folders
    ]
    answers.append(("Author/Unconfirmed", None))
    summary, hand_check = score.score(application, catalogue, answers)
    assert summary["verdicts"] == {
        "written_right": 1,
        "written_unconfirmed": 1,
        "written_another_recording": 0,
        "written_wrong": 1,
        "written_from_files": 1,
        "held_right": 0,
        "held_unconfirmed": 0,
        "held_another_recording": 1,
        "held_wrong": 0,
        "held_without_option": 1,
        "nothing_written": 1,
        "not_prepared": 2,
        "not_scored": 1,
    }
    assert summary["fields"]["written_right"] == {"narrators": 1}
    assert summary["provider_window_seconds"] == 42
    assert [(entry["folder"], entry["verdict"]) for entry in hand_check] == [
        ("Author/Book 1", "written_wrong"),
        ("Author/Book 2", "held_another_recording"),
        ("Author/Book 5", "written_unconfirmed"),
    ]
    assert hand_check[0]["candidates"] == [
        {
            "identity": other[0],
            "asins": ["B000000009"],
            "title": "Glass Hours",
            "creators": ["Bo Other"],
        }
    ]


def test_a_held_field_leads_with_its_first_replacement() -> None:
    def proposal(selected: str | None, *assessments: str) -> dict[str, object]:
        return {
            "results": [
                {
                    "destination": "title",
                    "selected_alternative_id": selected,
                    "alternatives": [
                        {"alternative_id": f"alt-{n}", "assessment": assessment}
                        for n, assessment in enumerate(assessments)
                    ],
                }
            ]
        }

    keep, replace = "preserves_target", "replaces_target"
    # Sorted by ID, the kept current value can come first; it is not offered.
    assert score.leading_alternative(proposal(None, keep, replace), "title") == "alt-1"
    assert score.leading_alternative(proposal(None, keep), "title") is None
    assert score.leading_alternative(proposal("alt-0", keep, replace), "title") is None
    assert (
        score.leading_alternative(proposal("alt-1", replace, replace), "title")
        == "alt-1"
    )
    assert score.leading_alternative(proposal(None, replace), "series") is None


def test_a_recording_lookup_can_be_a_held_value_only_evidence() -> None:
    application = _application()
    lookup = _report(
        ("audnexus-book-B000000002", "rl", "The Copper Road", "Ann Author")
    )
    providers = lookup["providers"]
    assert type(providers) is list
    providers[0] = {
        "candidates": [],
        "recording_lookup_candidates": providers[0]["candidates"],
    }
    _case(
        application,
        "item-0",
        lookup,
        _proposal(("narrators", "alt-a", ["rl-narrator"], False)),
    )
    package = application.execute(score._PACKAGES_SQL).fetchone()
    result = score.score_case(application, package, frozenset({"narrators"}), _ANSWER)
    assert result.verdict == "held_another_recording"


def test_a_written_value_without_its_alternative_is_refused() -> None:
    application = _application()
    _case(
        application,
        "item-0",
        _report(("audible-product-B000000001", "ok", "The Copper Road", "Ann Author")),
        _proposal(("title", "alt-a", ["ok-title"], True)),
        (("title", "candidate", "alt-gone", 2),),
    )
    package = application.execute(score._PACKAGES_SQL).fetchone()
    with pytest.raises(score.ScoreError, match="alternative"):
        score.score_case(application, package, frozenset(), _ANSWER)


def test_queries_run_on_the_product_schemas(tmp_path: Path) -> None:
    """Every query the scorer sends reads tables and columns that exist."""
    open_repository(tmp_path / "application.sqlite3").close()
    open_catalogue(tmp_path / "catalogue.sqlite3", create=True).close()
    application = score._open_read_only(tmp_path / "application.sqlite3")
    catalogue = score._open_read_only(tmp_path / "catalogue.sqlite3")
    try:
        summary, hand_check = score.score(
            application, catalogue, [("Author/Book", _ANSWER)]
        )
        application.execute(score._APPLIED_SQL, ("case",)).fetchall()
        for statement in score._DOCUMENT_SQL.values():
            application.execute(statement, ("x",)).fetchall()
    finally:
        application.close()
        catalogue.close()
    assert summary["verdicts"]["not_prepared"] == 1
    assert summary["provider_window_seconds"] is None
    assert hand_check == []


def test_main_writes_the_hand_check_list_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_repository(tmp_path / "application.sqlite3").close()
    open_catalogue(tmp_path / "catalogue.sqlite3", create=True).close()
    books = tmp_path / "books.json"
    books.write_text(
        json.dumps(
            {
                "books": [
                    {
                        "folder": "A/B",
                        "file": "b.m4b",
                        "minutes": 2,
                        "tags": {},
                        "answer": {
                            "asin": "B000000001",
                            "title": "T",
                            "authors": "Ann Author",
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    out = io.StringIO()
    arguments = [
        "--database",
        str(tmp_path / "application.sqlite3"),
        "--catalogue",
        str(tmp_path / "catalogue.sqlite3"),
        "--books",
        str(books),
        "--hand-check",
        str(tmp_path / "private" / "hand-check.json"),
    ]
    assert score.main(arguments, out) == 0
    assert json.loads(out.getvalue())["verdicts"]["not_prepared"] == 1
    written = tmp_path / "private" / "hand-check.json"
    assert json.loads(written.read_text(encoding="utf-8")) == []
    assert oct(written.stat().st_mode & 0o777) == "0o600"
    assert oct(written.parent.stat().st_mode & 0o777) == "0o700"
    assert score.main(arguments, io.StringIO()) == 2


def test_main_refuses_a_missing_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    books = tmp_path / "books.json"
    books.write_text(
        json.dumps(
            {"books": [{"folder": "A", "file": "a.m4b", "minutes": 1, "tags": {}}]}
        ),
        encoding="utf-8",
    )
    code = score.main(
        [
            "--database",
            str(tmp_path / "none.sqlite3"),
            "--catalogue",
            str(tmp_path / "none2.sqlite3"),
            "--books",
            str(books),
            "--hand-check",
            str(tmp_path / "h.json"),
        ]
    )
    assert code == 2
    assert "no database copy" in capsys.readouterr().err
