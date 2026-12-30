"""The offline written-form replay (#2250) over a synthetic application store.

Every report is built here with the written-form tests' own builders and
stored through the real repository in ``tmp_path``; no snapshot data is used.
The store is prepared with the #2250 seams switched off, as a deployment on
the build before #2250 prepared it: owner answers are given against that
build's offers and Automatic decides by its rules.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from scripts import written_form_replay as replay_script

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as CONSIDERATION_SCHEMA,
)
from mechanical_librarian.application.cover_identity import (
    CLASSIFIER_REFERENCE,
    _preview_reference,
)
from mechanical_librarian.application.cover_identity import (
    SCHEMA_VERSION as IDENTITY_SCHEMA,
)
from mechanical_librarian.application.cover_packets import prepare_cover_packet
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverProvenance,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    MetadataReport,
    canonical_json,
    report_content_address,
)
from mechanical_librarian.domain.proposal_set import ProposalOutcome, evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_producers import _preview, _source
from tests.support.evidence_led_titles import isbn_title_report

SERIES_PREFIX = "Saga 05 - Example Title"
BLURB = "Example Title: The brand new epic Saga novel from the international bestseller"
SAGA_NOVEL = "Example Title (Saga Book 5)"

# Each report as the written-form tests build it, by name.
_OPTIONS: dict[str, dict[str, object]] = {
    # Rule 4: asks before, takes the clean title after.
    "tidy_prefix": {
        "current": SERIES_PREFIX,
        "titles": ("Example Title", "Example Title", SERIES_PREFIX),
    },
    "tidy_blurb": {
        "current": BLURB,
        "titles": ("Example Title", "Example Title", BLURB),
    },
    # Rule 2: asks before, keeps the current title after.
    "keep_plus_prefix": {
        "current": "Example Title",
        "titles": ("Example Title", SERIES_PREFIX),
    },
    # Rule 3: asks before, takes the title the sources agree on after.
    "agree_accent": {
        "current": "Saga 05 - Example Cafe",
        "titles": ("Example Caf\u00e9", "Example Cafe"),
    },
    # Asks before and after, refused with a new reason after.
    "edition_refusal": {
        "current": "Example Title (Illustrated Edition)",
        "titles": (
            "Example Title",
            "Example Title",
            "Example Title (Illustrated Edition)",
        ),
    },
    # Decided by the ISBN-led election before and after: unchanged.
    "unchanged_existing": {
        "current": SERIES_PREFIX,
        "titles": ("Example Title", "Example Title"),
    },
    # Rule 6: the authors ask before and are kept after.
    "authors_dotted": {
        "current": "Example Title",
        "titles": ("Example Title", "Example Title"),
        "local_authors": ("R. F. Example",),
        "target_authors": ("R. F. Example",),
        "each_provider_authors": (("R.F. Example",), ("R.F. Example",)),
    },
    "authors_turned": {
        "current": "Example Title",
        "titles": ("Example Title", "Example Title"),
        "local_authors": ("Example, Robin F.",),
        "target_authors": ("Example, Robin F.",),
        "each_provider_authors": (("Robin Example",), ("Robin F. Example",)),
    },
}

# What the build before #2250 (c95cf4e) decides for each report, read from it
# by evaluating these reports with that commit's `src` on the path: title and
# authors outcome, reasons and offered values.
_MAIN = {
    "tidy_prefix": {
        "title": (
            "unresolved_choice",
            ("isbn_title_material_conflict",),
            {"Example Title", SERIES_PREFIX},
        ),
        "authors": ("keep", ("positive_preservation_evidence",), {("Ada Author",)}),
    },
    "tidy_blurb": {
        "title": (
            "unresolved_choice",
            ("isbn_title_material_conflict",),
            {"Example Title", BLURB},
        ),
        "authors": ("keep", ("positive_preservation_evidence",), {("Ada Author",)}),
    },
    "keep_plus_prefix": {
        "title": (
            "unresolved_choice",
            ("isbn_title_material_conflict",),
            {"Example Title", SERIES_PREFIX},
        ),
        "authors": ("keep", ("positive_preservation_evidence",), {("Ada Author",)}),
    },
    "agree_accent": {
        "title": (
            "unresolved_choice",
            ("isbn_title_material_conflict",),
            {"Saga 05 - Example Cafe", "Example Caf\u00e9", "Example Cafe"},
        ),
        "authors": ("keep", ("positive_preservation_evidence",), {("Ada Author",)}),
    },
    "edition_refusal": {
        "title": (
            "unresolved_choice",
            ("isbn_title_material_conflict",),
            {"Example Title", "Example Title (Illustrated Edition)"},
        ),
        "authors": ("keep", ("positive_preservation_evidence",), {("Ada Author",)}),
    },
    "unchanged_existing": {
        "title": (
            "propose_change",
            ("isbn_creator_supported_title",),
            {"Example Title", SERIES_PREFIX},
        ),
        "authors": ("keep", ("positive_preservation_evidence",), {("Ada Author",)}),
    },
    "authors_dotted": {
        "title": (
            "unresolved_choice",
            ("isbn_title_material_conflict",),
            {"Example Title"},
        ),
        "authors": (
            "unresolved_choice",
            ("competing_evidence",),
            {("R. F. Example",), ("R.F. Example",)},
        ),
    },
    "authors_turned": {
        "title": (
            "unresolved_choice",
            ("isbn_title_material_conflict",),
            {"Example Title"},
        ),
        "authors": (
            "unresolved_choice",
            ("competing_evidence",),
            {("Example, Robin F.",), ("Robin Example",), ("Robin F. Example",)},
        ),
    },
}


def _report(name: str) -> MetadataReport:
    return isbn_title_report(**_OPTIONS[name])  # type: ignore[arg-type]  # reason: the builder's keywords are typed one by one; the table holds them by name.


def _as_item(report: MetadataReport, item: str) -> MetadataReport:
    """The same report for another library item, so each is its own case."""
    data = json.loads(report.to_json())
    data["target"]["item"] = item
    data.pop("report_id")
    data["report_id"] = report_content_address(data)
    return MetadataReport.from_json(canonical_json(data))


def _cover_case(
    item: str = "item-cover",
) -> tuple[MetadataReport, dict[str, object]]:
    """A report whose one cover comes from a Hardcover work titled "Example
    Title", and the stored comparison's parts the replay reads: before #2250
    the title one decoration away names another work, so the cover is held.

    The identity rows verify the work, as the classifier would for a record
    of this book; the replay never classifies again.
    """
    base = isbn_title_report(
        current=SAGA_NOVEL, titles=("Example Title", "Other Title")
    )
    payload = _preview(3)
    source = replace(
        _source(3, payload),
        provenance=CoverProvenance(
            "hardcover", CoverDesignation.WORK, "hardcover-work", None
        ),
    )
    report = _as_item(
        MetadataReport.create(
            target=base.target,
            file=base.file,
            local_claims=base.local_claims,
            local_reasons=base.local_reasons,
            providers=base.providers,
            cover_sources=(source,),
        ),
        item,
    )
    packet = prepare_cover_packet(report.to_json(), lambda _a, _v: payload)
    value = json.loads(packet.document)
    identity = {
        "candidates": [
            {
                "candidate_reference": candidate["reference"],
                "evidence_references": [],
                "outcome": "verified_work_match",
                "preview_reference": _preview_reference(
                    value["packet_reference"], candidate
                ),
                "reasons": ["work_identity_verified"],
            }
            for candidate in value["candidates"]
        ],
        "classifier_reference": CLASSIFIER_REFERENCE,
        "cover_packet_reference": value["packet_reference"],
        "report_reference": report.report_id,
        "schema_version": IDENTITY_SCHEMA,
        "work_identity_level": "identifier",
        "work_target_reference": "work_target_ref_" + "b" * 64,
    }
    return report, {
        "schema_version": CONSIDERATION_SCHEMA,
        "report_id": report.report_id,
        "packet_document": packet.document,
        "identity_document": canonical_json(identity),
        "policy_document": CoverPolicy().document,
        "provider_fetching": False,
        "work_identity_level": "identifier",
    }


def _policy() -> ResolvedMetadataPolicy:
    base = MetadataPolicyProfile.builtin()
    destinations = {
        key: "unsupported" if key == "explicit" else "ask"
        for key, _ in base.destinations
    }
    destinations["title_layout"] = "automatic"
    profile = MetadataPolicyProfile.create(
        "Written-form replay", dict(base.options), destinations
    )
    return resolve_policy(profile, "ebooks")


def _case(repository: SQLiteMetadataReportRepository, case_id: str) -> ReviewCase:
    document = repository.get_review_case(case_id)
    return ReviewCase.create_from_data(json.loads(document)["case"])


def _answer(
    repository: SQLiteMetadataReportRepository,
    case: ReviewCase,
    destination: str,
    outcome: str,
    value: object,
    key: str,
) -> None:
    proposal = next(p for p in case.proposals if p["destination"] == destination)
    decision = HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination=destination,
        actor="owner",
        outcome=outcome,
        selected_value=None if value is None else {"kind": "text", "value": value},
        idempotency_key=key,
        occurred_at=50,
    )
    repository.record_human_decision(decision)


def _store(path: Path) -> tuple[Path, dict[str, str]]:
    """A store a pre-#2250 build prepared, with owner answers on two titles
    and one current cover comparison; returns it and each item's case."""
    repository = open_repository(path)
    policy = _policy()
    base = MetadataPolicyProfile.builtin()
    cases: dict[str, str] = {}
    cover_report, consideration = _cover_case()
    reports = {
        **{name: _as_item(_report(name), f"item-{name}") for name in _OPTIONS},
        "cover": cover_report,
    }
    try:
        repository.enter_shadow_preview(1, ())
        repository.create_metadata_policy_draft(
            MetadataPolicyProfile.create(
                "Written-form replay",
                dict(base.options),
                dict(policy.destinations),
            ).canonical_json
        )
        repository.activate_metadata_policy(
            policy.profile_id,
            base.policy_id,
            (("ebooks", policy.resolved_id, policy.canonical_json),),
            2,
            expected_active_generation=1,
        )
        repository.activate_qualified_automatic(3)
        with replay_script.before_2250():
            for at, (name, stored) in enumerate(reports.items(), 10):
                repository.publish(stored, lambda: True)
                proposal = evaluate_report(
                    stored, policy.resolved_id, dict(policy.destinations)
                )
                repository.publish_proposal(proposal)
                case_id = json.loads(repository.admit_review_case(proposal))[
                    "review_case_id"
                ]
                repository.persist_shadow_outcome(case_id, at)
                cases[name] = case_id
            # The owner takes the clean title on one book and keeps the
            # current one on another.
            _answer(
                repository,
                _case(repository, cases["tidy_prefix"]),
                "title",
                "accept",
                "Example Title",
                "owner-agrees-on-title",
            )
            _answer(
                repository,
                _case(repository, cases["agree_accent"]),
                "title",
                "keep_current",
                None,
                "owner-disagrees-on-title",
            )
        _consider(repository._connection, cases["cover"], cover_report, consideration)
    finally:
        repository.close()
    return path, cases


def _consider(
    connection: sqlite3.Connection,
    case_id: str,
    report: MetadataReport,
    consideration: dict[str, object],
) -> None:
    """Store the case's current cover comparison, as the cover stage keeps it.

    Its stored policy report is the build before #2250's, which held the
    cover; the replay's fidelity count reads it.
    """
    with replay_script.before_2250():
        stage = replay_script.cover_stage(report.to_json(), consideration)
    document = {
        **consideration,
        "report_id": report.report_id,
        "review_case_id": case_id,
        "policy_report_document": canonical_json({"stage": stage}),
        "report_document_digest": hashlib.sha256(report.to_json().encode()).hexdigest(),
    }
    consideration_id = "cover_consideration_" + "c" * 64
    with connection:
        connection.execute(
            "INSERT INTO cover_considerations(consideration_id,review_case_id,"
            "report_id,replay_digest,document_digest,occurred_at,"
            "currentness_document,document) VALUES(?,?,?,?,?,?,?,?)",
            (
                consideration_id,
                case_id,
                report.report_id,
                "d" * 64,
                "e" * 64,
                30,
                '{"current":true}',
                canonical_json(document),
            ),
        )
        connection.execute(
            "INSERT INTO current_cover_considerations VALUES(?,?)",
            (case_id, consideration_id),
        )


def _run(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = replay_script.main(list(argv), stdout, stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _shape(
    result: proposal_set.ProposalResult,
) -> tuple[str, tuple[str, ...], set[object]]:
    return (
        result.outcome.value,
        result.reasons,
        {
            tuple(value.value.value)
            if type(value.value.value) is tuple
            else value.value.value
            for value in result.alternatives
        },
    )


@pytest.mark.parametrize("name", sorted(_OPTIONS))
def test_before_decides_as_the_build_before_2250(name: str) -> None:
    """The before pass reproduces c95cf4e on reports it and #2250 decide
    differently, and leaves the seams as they were."""
    seams = (
        proposal_set._written_form_title_election,
        proposal_set._written_form_contributor_election,
    )
    with replay_script.before_2250():
        before = replay_script.evaluate(_report(name))
    after = replay_script.evaluate(_report(name))
    assert (
        proposal_set._written_form_title_election,
        proposal_set._written_form_contributor_election,
    ) == seams
    for field in ("title", "authors"):
        result = next(r for r in before.results if r.destination.value == field)
        assert _shape(result) == _MAIN[name][field]
    differs = {
        field
        for field in ("title", "authors")
        if next(r for r in before.results if r.destination.value == field).to_data()
        != next(r for r in after.results if r.destination.value == field).to_data()
    }
    assert differs == (
        set()
        if name == "unchanged_existing"
        # A record writing the initials undotted carries the book's authors
        # person by person (#2901), so the title is decided too; so is one
        # whose every record states it, whoever they name (#2999).
        else {"authors", "title"}
        if name.startswith("authors")
        else {"title"}
    )


def test_before_holds_the_cover_the_build_before_2250_held() -> None:
    """c95cf4e holds this cover for a title naming another work; #2250 fills
    it, through the title comparison alone (the title still asks)."""
    report, consideration = _cover_case()
    after = replay_script.cover_stage(report.to_json(), consideration)
    with replay_script.before_2250():
        before = replay_script.cover_stage(report.to_json(), consideration)
    with replay_script.before_2250(titles=False):
        titles_only = replay_script.cover_stage(report.to_json(), consideration)
    assert (before["outcome"], before["reason"]) == ("hold", "title_names_other_work")
    assert (titles_only["outcome"], titles_only["reason"]) == (
        "hold",
        "title_names_other_work",
    )
    assert (after["outcome"], after["reason"]) == ("fill", None)


def test_the_replay_counts_each_change_by_rule_and_compares_answers(
    tmp_path: Path,
) -> None:
    database, cases = _store(tmp_path / "application.sqlite3")
    before = _digest(database)
    detail = tmp_path / "detail.json"

    code, stdout, stderr = _run("--database", str(database), "--detail", str(detail))

    assert (code, stderr) == (0, "")
    assert _digest(database) == before
    summary = json.loads(stdout)
    assert summary["reports"] == {
        "read": 9,
        "replayed": 9,
        "not_replayed": {"schema_unsupported": 0, "replay_failed": 0},
    }
    title = summary["fields"]["title"]["ebook"]
    # Every title but the existing election's asks before (eight of nine);
    # the edition and the cover book still ask after. Every record of the
    # turned-author book states its title, so nothing is left to choose (#2999).
    # The same holds for the dotted-initials book.
    assert (title["asking_before"], title["asking_after"]) == (8, 2)
    assert title["settled"] == {
        "total": 6,
        "reasons": {
            "current_title_most_stated": 1,
            "decoration_tidy_order_inverted_series_prefix": 1,
            "decoration_tidy_sales_blurb_segment": 1,
            "positive_preservation_evidence": 2,
            "sources_agree_title": 1,
        },
    }
    assert title["refused"] == {"title_edition_named": 1}
    assert title["other"] == 0
    authors = summary["fields"]["authors"]["ebook"]
    assert (authors["asking_before"], authors["asking_after"]) == (2, 0)
    assert authors["settled"] == {
        "total": 2,
        "reasons": {
            "contributor_name_turned_round": 1,
            "contributor_names_written_alike": 1,
        },
    }
    cover = summary["fields"]["cover"]["ebook"]
    assert (cover["asking_before"], cover["asking_after"]) == (1, 0)
    assert cover["settled"] == {
        "total": 1,
        "reasons": {"title_written_alike:fill": 1},
    }
    assert summary["fields"]["title"]["audiobook"]["settled"]["total"] == 0
    assert summary["covers_not_replayed"]["no_comparison"] == 8
    # The owner took the clean title on one book (agrees) and kept the
    # current title on another (disagrees, also under the written-form key);
    # the other four settled titles have no answer. Automatic decided none
    # of the settled fields, since each asked before.
    assert summary["owner_answers"]["title"] == {
        "exact": {"agree": 1, "disagree": 1, "without_value": 0, "none": 4},
        "written_form": {"agree": 1, "disagree": 1, "without_value": 0, "none": 4},
    }
    assert summary["owner_answers"]["authors"]["exact"]["none"] == 2
    assert summary["automatic_decisions"]["title"]["exact"]["none"] == 6
    assert summary["owner_answers"]["cover"] == {"none": 1}
    # Both answers were given against the build before #2250's offer, which
    # the decided title no longer offers: regeneration asks them again.
    assert summary["answer_questions"]["title"]["set_aside_after_only"] == 2
    # Automatic decided the existing election's title; the rules, run
    # directly, elect the same clean title.
    direct = summary["automatic_titles_direct"]
    assert (direct["decided_by_automatic"], direct["spoken"], direct["agree"]) == (
        1,
        1,
        1,
    )
    # The store was prepared with the seams off, so "before" reproduces it.
    for field in ("title", "authors", "cover"):
        assert summary["fidelity"][field]["differs"] == 0
    assert summary["fidelity"]["title"]["same"] == 9
    assert summary["fidelity"]["cover"]["same"] == 1
    assert summary["front_matter_titles"]["claims"] == 0
    assert summary["detail_written"] is True
    # Counts only: no title, author or item reaches stdout.
    for value in ("Example", "Saga", "Ada Author", "item-", "review_case_"):
        assert value not in stdout

    assert detail.stat().st_mode & 0o777 == 0o600
    document = json.loads(detail.read_text(encoding="utf-8"))
    rows = {(row["item"], row["field"]): row for row in document["changed"]}
    assert set(rows) == {
        ("item-tidy_prefix", "title"),
        ("item-tidy_blurb", "title"),
        ("item-keep_plus_prefix", "title"),
        ("item-agree_accent", "title"),
        ("item-edition_refusal", "title"),
        ("item-authors_dotted", "authors"),
        ("item-authors_dotted", "title"),
        ("item-authors_turned", "authors"),
        ("item-authors_turned", "title"),
        ("item-cover", "cover"),
    }
    agreed = rows[("item-tidy_prefix", "title")]
    assert {
        key: agreed[key]
        for key in (
            "media",
            "change",
            "reason",
            "current_value",
            "new_value",
            "owner_answer",
            "automatic_decision",
            "owner_verdict",
            "offer_check",
        )
    } == {
        "media": "ebook",
        "change": "settled",
        "reason": "decoration_tidy_order_inverted_series_prefix",
        "current_value": SERIES_PREFIX,
        "new_value": "Example Title",
        "owner_answer": {"outcome": "accept", "value": "Example Title"},
        "automatic_decision": None,
        "owner_verdict": {"exact": "agree", "written_form": "agree"},
        "offer_check": "set_aside_after_only",
    }
    assert agreed["review_case_id"] == cases["tidy_prefix"]
    turned = rows[("item-authors_turned", "authors")]
    assert (turned["current_value"], turned["new_value"]) == (
        ["Example, Robin F."],
        ["Robin F. Example"],
    )
    (disagreement,) = document["disagreements"]
    assert (disagreement["with"], disagreement["item"]) == (
        "owner",
        "item-agree_accent",
    )
    assert disagreement["owner_answer"] == {
        "outcome": "keep_current",
        "value": "Saga 05 - Example Cafe",
    }
    assert rows[("item-cover", "cover")]["after"] == {"outcome": "fill", "reason": None}


def test_front_matter_headings_are_counted_and_listed() -> None:
    base = _report("unchanged_existing")
    headings = ("Copyright \u00a9", "Table of Contents", "Example Title")
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=(
            *base.local_claims,
            *(
                LocalClaim.create(
                    kind=ClaimKind.TITLE,
                    observed=heading,
                    canonical=heading,
                    excerpt=heading,
                    scope=ClaimScope.WORK,
                    basis="opening_matter",
                    applicability="not_applicable",
                    checksum="not_applicable",
                    applicability_basis="not_applicable",
                    state=FieldState.VALID,
                    occurrence=20 + index,
                )
                for index, heading in enumerate(headings)
            ),
        ),
        local_reasons=base.local_reasons,
        providers=base.providers,
    )
    replay = replay_script.Replay()
    replay_script._front_matter(report, replay)
    assert dict(replay.front_matter) == {"copyright": 1, "table of contents": 1}
    assert [row["claim"] for row in replay.front_matter_rows] == list(headings[:2])
    assert replay.front_matter_books == {("primary", "ebooks", report.target.item)}


def test_the_detail_file_is_never_replaced(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    open_repository(database).close()
    detail = tmp_path / "detail.json"
    detail.write_text("kept", encoding="utf-8")

    code, stdout, stderr = _run("--database", str(database), "--detail", str(detail))

    assert (code, stdout) == (2, "")
    assert stderr == "written_form_replay: detail path already exists\n"
    assert detail.read_text(encoding="utf-8") == "kept"


def test_without_detail_nothing_is_written(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    open_repository(database).close()
    code, stdout, _stderr = _run("--database", str(database))
    assert code == 0
    assert json.loads(stdout)["detail_written"] is False
    assert [path.name for path in tmp_path.iterdir()] == ["application.sqlite3"]


@pytest.mark.parametrize(
    ("name", "message"),
    (
        ("missing.sqlite3", "database not found"),
        ("other.sqlite3", "not an application database"),
        ("text.sqlite3", "database unreadable"),
    ),
    ids=("missing", "not_application", "not_sqlite"),
)
def test_a_missing_or_foreign_database_is_refused(
    tmp_path: Path, name: str, message: str
) -> None:
    sqlite3.connect(tmp_path / "other.sqlite3").execute(
        "CREATE TABLE unrelated(value TEXT)"
    ).connection.close()
    (tmp_path / "text.sqlite3").write_text("not a database " * 100, encoding="utf-8")
    code, stdout, stderr = _run("--database", str(tmp_path / name))
    assert (code, stdout) == (2, "")
    assert stderr == f"written_form_replay: {message}\n"


@pytest.mark.parametrize(
    ("text", "reason"),
    (
        ('{"schema_version": "metadata-report-v87"}', "schema_unsupported"),
        ("[]", "schema_unsupported"),
        (f'{{"schema_version": "{replay_script.REPORT_SCHEMA}"}}', "replay_failed"),
        ("not json", "replay_failed"),
    ),
    ids=("previous_schema", "not_an_object", "unparseable_current", "not_json"),
)
def test_a_report_off_the_current_schema_is_not_replayed(
    text: str, reason: str
) -> None:
    replay = replay_script.Replay()
    connection = sqlite3.connect(":memory:")
    try:
        replay_script.replay_case(
            connection, replay, replay_script.Store(), "case", text, None
        )
    finally:
        connection.close()
    assert (replay.read, replay.replayed) == (1, 0)
    assert dict(replay.not_replayed) == {reason: 1}
    assert not replay.changed and not replay.asking


def test_an_unchanged_field_is_not_counted() -> None:
    report = _report("unchanged_existing")
    after = replay_script.evaluate(report)
    with replay_script.before_2250():
        before = replay_script.evaluate(report)
    title = next(r for r in after.results if r.destination.value == "title")
    assert title.outcome is ProposalOutcome.PROPOSE_CHANGE
    assert (
        replay_script._change(
            next(r for r in before.results if r.destination.value == "title"), title
        )
        is None
    )


def test_the_help_says_what_it_does(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        replay_script.main(["--help"])
    assert raised.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "without changing it" in text
    assert "Nothing is sent anywhere" in text
    assert "Never run regenerate-derived on the copy" in text
