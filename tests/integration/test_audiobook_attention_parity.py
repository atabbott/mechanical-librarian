"""A recording joins the attention queue under exactly an ebook's conditions.

#1249 removed the one audiobook-specific reason the shared attention predicate
held, so the persisted facts, the Library row, the Attention page and its count
are now medium-blind apart from the fields an EPUB never carries. A recording's
settled fill still stays choosable in its case, because only the queue moved.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _ATTENTION_FACT_SOURCE_SQL,
)
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
)
from mechanical_librarian.domain import audiobook_decision_qualification
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
)
from mechanical_librarian.domain.proposal_set import audiobook_review_scope
from tests.support.attention_states import _shadow_outcome
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    corroborated_audiobook_report,
    publish_audiobook_preview,
)
from tests.support.audiobook_synopsis import synopsis_report
from tests.support.proposal_evidence import _claim, _provider, _report

_FACTS_SQL = (
    "SELECT connection_name,library_name,item_id,report_id,destination,"
    "cover_consideration_id,cover_policy_reference,cover_refresh_admits "
    "FROM review_attention_facts"
)
_EPUB_OMITTED = frozenset({"narrators", "explicit"})


def _facts(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    facts = sorted(connection.execute(_FACTS_SQL).fetchall(), key=repr)
    assert facts == sorted(
        connection.execute(_ATTENTION_FACT_SOURCE_SQL).fetchall(), key=repr
    )
    return facts


def _as_medium(
    repository: SQLiteMetadataReportRepository, case_id: str, medium: str
) -> None:
    """Restate the case's report browse format; the triggers refresh its facts."""
    assert (
        repository._connection.execute(
            "UPDATE metadata_report_browse_facts SET format=? WHERE report_id="
            "(SELECT report_id FROM review_cases WHERE review_case_id=?)",
            (medium, case_id),
        ).rowcount
        == 1
    )


def _field_facts(
    repository: SQLiteMetadataReportRepository,
    case_id: str,
    destinations: tuple[str, ...],
    assignment: str,
) -> None:
    for destination in destinations:
        assert (
            repository._connection.execute(
                f"UPDATE review_case_field_facts SET {assignment} "
                "WHERE review_case_id=? AND destination=?",
                (case_id, destination),
            ).rowcount
            == 1
        ), destination


def _safety_refusal(
    repository: SQLiteMetadataReportRepository, case_id: str, targets: tuple[str, ...]
) -> None:
    _shadow_outcome(
        repository,
        case_id,
        tuple((destination, "applied", "automatic") for destination in targets),
    )
    assert (
        repository._connection.execute(
            "UPDATE automatic_safety_state SET paused=1"
        ).rowcount
        == 1
    )


_Condition = Callable[[SQLiteMetadataReportRepository, str, tuple[str, ...]], object]


def _policy_ask(key: str) -> _Condition:
    return lambda repository, case_id, targets: repository._connection.execute(
        "UPDATE metadata_policy_resolutions SET document=json_set(document,"
        f"'$.destinations.{key}','ask')"
    )


# Each condition, and the fields it asks about. The policy Ask check never
# names ASIN; narrators asks under the "Authors and narrators" key.
_CONDITIONS: dict[str, tuple[tuple[str, ...], _Condition]] = {
    "unresolved_choice": (
        ("asin", "narrators"),
        lambda repository, case_id, targets: _field_facts(
            repository, case_id, targets, "unresolved_choice=1"
        ),
    ),
    "policy_ask": (("series",), _policy_ask("series")),
    "policy_ask_narrators": (("narrators",), _policy_ask("contributor_names")),
    "abstention": (
        ("asin", "narrators"),
        lambda repository, case_id, targets: _shadow_outcome(
            repository,
            case_id,
            tuple((destination, "abstention", "ask") for destination in targets),
        ),
    ),
    "safety_refusal": (("asin", "narrators"), _safety_refusal),
    "manual_bibliographic": (
        ("asin", "narrators"),
        lambda repository, case_id, targets: _field_facts(
            repository, case_id, targets, "manual_bibliographic_attention=1"
        ),
    ),
}


def _condition_facts(
    directory: Path, medium: str, condition: str
) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    """Facts before and after one condition, on one medium of one recording."""
    directory.mkdir(mode=0o700)
    with closing(open_repository(directory / "application.sqlite3")) as repository:
        # Series, authors and narrators go to Automatic so that nothing asks
        # before the condition.
        case_id, _ = publish_audiobook_preview(
            repository,
            corroborated_audiobook_report(),
            ("series", "contributor_names"),
        )
        connection = repository._connection
        # The conditions write the rows a real projection would, without the
        # parents a real write would also create; facts read none of them.
        connection.execute("PRAGMA foreign_keys=OFF")
        _as_medium(repository, case_id, medium)
        before = _facts(connection)
        targets, apply = _CONDITIONS[condition]
        apply(repository, case_id, targets)
        after = _facts(connection)
        connection.commit()
    return before, after


@pytest.mark.parametrize("condition", sorted(_CONDITIONS))
def test_each_attention_condition_holds_alike_on_both_media(
    tmp_path: Path, condition: str
) -> None:
    recording = _condition_facts(tmp_path / "m4b", "m4b", condition)
    ebook = _condition_facts(tmp_path / "epub", "epub", condition)
    targets, _ = _CONDITIONS[condition]

    assert recording[0] == ebook[0] == []
    assert {row[4] for row in recording[1]} == set(targets)
    assert ebook[1] == [row for row in recording[1] if row[4] not in _EPUB_OMITTED]
    assert {row[4] for row in ebook[1]} == set(targets) - _EPUB_OMITTED


def _ebook_asin_report() -> MetadataReport:
    """An ebook whose one provider states an ebook ASIN the target lacks."""
    return _report(
        providers=(
            _provider(
                "catalogue",
                "edition-1",
                (
                    _claim(
                        "catalogue",
                        "edition-1",
                        ClaimKind.ASIN,
                        "B012345678",
                        scope=ClaimScope.EDITION,
                        applicability="ebook",
                    ),
                ),
            ),
        )
    )


@pytest.mark.parametrize("medium", ("m4b", "epub"), ids=("m4b", "epub"))
def test_a_settled_asin_fill_leaves_the_queue_and_stays_choosable(
    tmp_path: Path, medium: str
) -> None:
    """Under all-Ask a single-candidate ASIN fill asks for nothing.

    The queue reads alike on both media, and the case page agrees with it: the
    fill is an optional choice it still offers the owner, not a field needing
    review, with the same reason on a recording and an ebook (#1249, #1707).
    """
    report = admitted_audiobook_report() if medium == "m4b" else _ebook_asin_report()
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        # Activation needs one Automatic option; isbn forms no field here.
        case_id, _ = publish_audiobook_preview(repository, report, ("isbn_form",))
        browser = BrowseReviewLibrary(repository)
        detail = InspectCurrentReviewCase(repository).run(case_id)

        assert report.file.format == medium
        assert "asin" not in {row[4] for row in _facts(repository._connection)}
        attention = browser.attention(search=None, limit=50, cursor=None)
        items = attention["items"]
        assert type(items) is list
        # Only the recording's narrators ask, under "Authors and narrators".
        asking = {"narrators"} if medium == "m4b" else set()
        assert {item["destination"] for item in items} == asking
        rows = browser.library(lens="all", search=None, limit=50, cursor=None)["items"]
        assert type(rows) is list
        (row,) = rows
        assert row["attention_count"] == attention["total"]
        assert attention["total"] == repository.count_current_attention_fields(None)
        assert attention["total"] == len(items)
        asin = next(f for f in detail["fields"] if f["destination"] == "asin")
        assert asin["deterministic_disposition"] == "propose_change"
        assert asin["decision_actions"] == ["keep_current", "accept"]
        assert attention["total"] == len(asking)
        # The fill stays choosable without asking on either medium: the
        # ebook's field is set to Ask me (#1707).
        assert asin["classification"] == "owner_choosable"
        assert asin["classification_reason"] == _OWNER_CHOOSABLE
        assert asin["needs_attention"] is False
        assert asin["editable"] is True
        if medium == "m4b":
            narrators = next(
                f for f in detail["fields"] if f["destination"] == "narrators"
            )
            assert narrators["classification"] == "needs_attention"
            assert narrators["needs_attention"] is True
        # The case page, its Library row and the queue count the same fields.
        assert (
            sum(f["needs_attention"] for f in detail["fields"])
            == row["attention_count"]
        )


@pytest.mark.parametrize("paused", (False, True), ids=("running", "paused"))
def test_automatic_asin_leaves_an_ebooks_suggestion_to_the_owner(
    tmp_path: Path, paused: bool
) -> None:
    """Automatic on ASIN fills recordings alone, so an ebook's reads as Ask (#3059).

    The suggestion stays an optional choice on the book's page, and pausing
    Automatic asks nothing about a fill Automatic never makes.
    """
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository, _ebook_asin_report(), ("isbn_form", "asin")
        )
        # Automatic never fills it, so the page never says why it did not.
        before = InspectCurrentReviewCase(repository).run(case_id)["fields"]
        assert (
            next(f for f in before if f["destination"] == "asin")[
                "automatic_withheld_reason"
            ]
            is None
        )
        repository.persist_shadow_outcome(case_id, 4)
        repository.pause_automatic_safety(paused, 5)
        detail = InspectCurrentReviewCase(repository).run(case_id)
        asin = next(f for f in detail["fields"] if f["destination"] == "asin")
        assert asin["decision_actions"] == ["keep_current", "accept"]
        assert asin["classification"] == "owner_choosable"
        assert asin["classification_reason"] == _OWNER_CHOOSABLE
        assert asin["editable"] is True
        assert repository.count_current_attention_fields(None) == 0


def test_a_policy_decided_asin_fill_has_no_fact_on_either_medium(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        frozenset({audiobook_decision_qualification.F46_ASIN_IDENTITY}),
    )
    monkeypatch.setattr(
        audiobook_decision_qualification, "F46_QUALIFICATION_MANIFEST_SHA256", "7" * 64
    )
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository, admitted_audiobook_report(), ("asin",)
        )
        repository.persist_shadow_outcome(case_id, 4)
        connection = repository._connection
        assert [("asin",)] == connection.execute(
            "SELECT destination FROM automatic_decisions"
        ).fetchall()

        assert "asin" not in {row[4] for row in _facts(connection)}
        _as_medium(repository, case_id, "epub")
        assert "asin" not in {row[4] for row in _facts(connection)}
        connection.rollback()


@pytest.mark.parametrize("destination", ("ask", "automatic", "ignore"))
def test_a_recordings_narrators_ask_only_under_authors_and_narrators_ask(
    tmp_path: Path, destination: str
) -> None:
    """Narrators follow the Policy control they share with authors (#1249)."""
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        # Activation needs one Automatic option; isbn forms no field here.
        publish_audiobook_preview(
            repository,
            admitted_audiobook_report(),
            ("isbn_form",),
            selected_destinations={"contributor_names": destination},
        )
        destinations = {row[4] for row in _facts(repository._connection)}

    assert ("narrators" in destinations) is (destination == "ask")
    assert "asin" not in destinations


_OWNER_CHOOSABLE = (
    "Nothing to decide. You can still keep the current value or choose a proposed one."
)
_INCUMBENT = "A voyage reveals a hidden city. The crew must choose who returns home."
_IMMATERIAL = (
    "The proposed values only shorten or extend the current one, so there is "
    "nothing to decide. You can still keep the current value or choose a proposed one."
)
_KEPT_BY_FILL_POLICY = (
    "Your setting only fills empty fields, so the current value is kept and "
    "there is nothing to decide. You can still choose a proposed one."
)


@pytest.mark.parametrize(
    ("summary", "destination", "counted", "reason"),
    (
        ("A voyage reveals a hidden city.", "automatic", False, _IMMATERIAL),
        ("A voyage reveals a hidden city.", "ask", True, None),
        (
            "An explorer crosses the sea and discovers an ancient city.",
            "automatic",
            False,
            _KEPT_BY_FILL_POLICY,
        ),
        (
            "An explorer crosses the sea and discovers an ancient city.",
            "ask",
            True,
            None,
        ),
    ),
)
def test_an_immaterial_work_description_is_choosable_without_asking(
    tmp_path: Path, summary: str, destination: str, counted: bool, reason: str | None
) -> None:
    """A trimmed or extended description leaves the queue (#1253), and so does
    any alternative to a current description that passes the floor while the
    description option only fills empty fields (#1310).

    It stays a choice the owner may make, and an explicit Ask still asks about
    it. The case page, the queue and the facts a fresh open derives all agree.
    """
    report = synopsis_report(_INCUMBENT, (summary,))
    assert audiobook_review_scope(report) == "work"
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        # Activation needs one Automatic option; isbn forms no field here.
        case_id, _ = publish_audiobook_preview(
            repository,
            report,
            ("isbn_form",),
            selected_destinations={"description_fill": destination},
        )
    with closing(open_repository(database, create=False)) as repository:
        detail = InspectCurrentReviewCase(repository).run(case_id)
        field = next(f for f in detail["fields"] if f["destination"] == "description")
        assert field["deterministic_disposition"] == "unresolved_choice"
        assert field["decision_actions"]
        assert field["needs_attention"] is counted
        assert field["classification"] == (
            "needs_attention" if counted else "owner_choosable"
        )
        # The optional choice's one statement says why no review is needed,
        # beside conditions that would otherwise ask the owner (#1450).
        if reason is not None:
            assert field["classification_reason"] == reason
        else:
            assert field["classification_reason"] not in {
                _IMMATERIAL,
                _KEPT_BY_FILL_POLICY,
            }
        attention = BrowseReviewLibrary(repository).attention(
            search=None, limit=50, cursor=None
        )
        items = attention["items"]
        assert type(items) is list
        queued = {item["destination"] for item in items}
        assert ("description" in queued) is counted
        assert (
            "description" in {row[4] for row in _facts(repository._connection)}
        ) is (counted)
        assert attention["total"] == repository.count_current_attention_fields(None)
        assert attention["total"] == sum(f["needs_attention"] for f in detail["fields"])


_MATERIAL = "An explorer crosses the sea and discovers an ancient city."
_SECOND_MATERIAL = "A sailor charts a storm and finds a buried kingdom."


@pytest.mark.parametrize(
    ("incumbent", "option", "candidates", "counted"),
    (
        (_INCUMBENT, "safe_plain_text", (_MATERIAL,), False),
        # Competing sources leave a populated value just as kept (#1310).
        (_INCUMBENT, "safe_plain_text", (_MATERIAL, _SECOND_MATERIAL), False),
        (_INCUMBENT, "replace_safe_plain_text", (_MATERIAL,), True),
        (_INCUMBENT, "replace_safe_plain_text", (_MATERIAL, _SECOND_MATERIAL), True),
        # A visibly cut-off description is below the floor, so every
        # alternative stays material under any option (ADR-0069).
        (
            "A voyage reveals a hidden city. The crew must...",
            "safe_plain_text",
            (_MATERIAL,),
            True,
        ),
    ),
)
def test_only_a_fill_only_option_keeps_a_description_that_passes_the_floor(
    tmp_path: Path,
    incumbent: str,
    option: str,
    candidates: tuple[str, ...],
    counted: bool,
) -> None:
    """A material alternative asks unless the option only fills and the value
    passes the floor (#1310); the case page, the queue and the facts agree."""
    report = synopsis_report(incumbent, candidates)
    assert audiobook_review_scope(report) == "work"
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = publish_audiobook_preview(
            repository,
            report,
            ("isbn_form",),
            selected_options={"description_fill": option},
            selected_destinations={"description_fill": "automatic"},
        )
    with closing(open_repository(database, create=False)) as repository:
        detail = InspectCurrentReviewCase(repository).run(case_id)
        field = next(f for f in detail["fields"] if f["destination"] == "description")
        assert field["deterministic_disposition"] == "unresolved_choice"
        assert field["decision_actions"]
        assert field["needs_attention"] is counted
        assert (field["classification_reason"] == _KEPT_BY_FILL_POLICY) is not counted
        queued = {
            item["destination"]
            for item in BrowseReviewLibrary(repository).attention(
                search=None, limit=50, cursor=None
            )["items"]
        }
        assert ("description" in queued) is counted
        assert (
            "description" in {row[4] for row in _facts(repository._connection)}
        ) is counted
