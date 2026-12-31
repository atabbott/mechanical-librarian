"""Choices a library's options settle stay the owner's on every medium (#1310, #1661)."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    CurrentReviewCaseSnapshot,
    InspectCurrentReviewCase,
    RecordHumanDecision,
    ReviewWebError,
    _ask_destinations,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    ProviderClaim,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    publish_audiobook_preview,
)
from tests.support.genre_reports import genre_report, publish_genre_case
from tests.support.proposal_evidence import _claim

_TAGS_OFF = (
    "Tags are off in your settings, so your tags are left as they are and "
    "there is nothing to decide. You can still choose proposed tags."
)

_OWNER_CHOOSABLE = (
    "Nothing to decide. You can still keep the current value or choose a proposed one."
)


def _with_tags(
    report: MetadataReport, current: tuple[str, ...], tags: tuple[str, ...]
) -> MetadataReport:
    providers = tuple(
        replace(
            provider,
            candidates=tuple(
                replace(
                    candidate,
                    claims=candidate.claims
                    + tuple(
                        _claim(
                            "catalogue",
                            "edition-1",
                            ClaimKind.TAG,
                            value,
                            scope=ClaimScope.WORK,
                            order=40 + index,
                        )
                        for index, value in enumerate(tags)
                    ),
                )
                for candidate in provider.candidates
            ),
        )
        for provider in report.providers
    )
    fields = tuple(
        TargetField(TargetDestination.TAGS, TargetFieldState.VALUE, current)
        if field.destination is TargetDestination.TAGS
        else field
        for field in report.target.fields
    )
    return MetadataReport.create(
        target=TargetFacts(
            report.target.connection,
            report.target.library,
            report.target.item,
            fields,
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=providers,
    )


@pytest.mark.parametrize("genres_destination", ("automatic", "ask"))
def test_an_ebooks_tags_under_off_are_kept_and_still_choosable(
    tmp_path: Path, genres_destination: str
) -> None:
    """With tags off, an ebook's tags choice is optional, never 'nothing to decide'.

    The case page, the queue and the persisted facts agree, and an explicit Ask
    for genres still asks about genres.
    """
    report = _with_tags(
        genre_report(current=("Mystery",), genres=("Fantasy",)),
        ("old",),
        ("Espionage", "Moody"),
    )
    assert report.file.format == "epub"
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, proposal = publish_genre_case(repository, report, genres_destination)
    tags = next(r for r in proposal.results if r.destination is TargetDestination.TAGS)
    assert tags.outcome.value == "unresolved_choice"
    with closing(open_repository(database, create=False)) as repository:
        detail = InspectCurrentReviewCase(repository).run(case_id)
        field = next(f for f in detail["fields"] if f["destination"] == "tags")
        assert field["classification"] == "owner_choosable"
        assert field["needs_attention"] is False
        assert field["decision_actions"]
        assert field["classification_reason"] == _TAGS_OFF
        attention = BrowseReviewLibrary(repository).attention(
            search=None, limit=50, cursor=None
        )
        queued = {item["destination"] for item in attention["items"]}
        assert "tags" not in queued
        assert ("genres" in queued) is (genres_destination == "ask")
        assert attention["total"] == repository.count_current_attention_fields(None)
        assert (
            repository._connection.execute(
                "SELECT unresolved_choice FROM review_case_field_facts "
                "WHERE review_case_id=? AND destination='tags'",
                (case_id,),
            ).fetchone()[0]
            == 0
        )


def _tags_fact(repository: object, case_id: str) -> int:
    row = repository._connection.execute(
        "SELECT unresolved_choice FROM review_case_field_facts "
        "WHERE review_case_id=? AND destination='tags'",
        (case_id,),
    ).fetchone()
    return int(row[0])


def test_storing_a_cases_policy_later_re_derives_its_settled_facts(
    tmp_path: Path,
) -> None:
    """A case admitted before its resolved policy was stored keeps opening.

    Its facts are derived again when that policy's first row is stored, so the
    persisted facts equal what a fresh open derives.
    """
    report = _with_tags(
        genre_report(current=("Mystery",), genres=("Fantasy",)),
        ("old",),
        ("Espionage", "Moody"),
    )
    resolved = resolve_policy(MetadataPolicyProfile.builtin(), report.target.library)
    assert dict(resolved.options)["tags"] == "off"
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        proposal = evaluate_report(
            report, resolved.resolved_id, human_review_destinations(resolved)
        )
        repository.publish(report, lambda: True)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        # No row of the policy is stored yet, so nothing settles the choice.
        assert _tags_fact(repository, case_id) == 1
        assert resolved.resolved_id == (
            repository.bind_metadata_policy_resolution(resolved.canonical_json)
        )
        assert _tags_fact(repository, case_id) == 0
    with closing(open_repository(database, create=False)) as repository:
        assert _tags_fact(repository, case_id) == 0
        assert (
            repository.count_current_attention_fields(None)
            == BrowseReviewLibrary(repository).attention(
                search=None, limit=50, cursor=None
            )["total"]
        )


def _with_audiobook_tag(report: MetadataReport, tag: str) -> MetadataReport:
    """Add one work-scope tag claim to every candidate of a recording's report."""
    providers = tuple(
        replace(
            provider,
            candidates=tuple(
                replace(
                    candidate,
                    claims=candidate.claims
                    + (
                        ProviderClaim.create(
                            provider=provider.provider,
                            candidate=candidate.identity,
                            kind=ClaimKind.TAG,
                            value=tag,
                            state=FieldState.VALID,
                            scope=ClaimScope.WORK,
                            applicability="not_applicable",
                            raw_order=len(candidate.claims),
                        ),
                    ),
                )
                for candidate in provider.candidates
            ),
        )
        for provider in report.providers
    )
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=providers,
        audio=report.audio,
    )


@pytest.mark.parametrize(
    ("medium", "tags_option"),
    (("epub", "off"), ("m4b", "off"), ("epub", "fill_empty"), ("m4b", "fill_empty")),
    ids=("epub_off", "m4b_off", "epub_fill_empty", "m4b_fill_empty"),
)
def test_a_single_proposed_tag_list_under_off_is_kept_and_still_choosable(
    tmp_path: Path, medium: str, tags_option: str
) -> None:
    """One proposed list for empty Tags is the owner's to choose.

    On every medium, with tags off the case page says tags are off and left as
    they are rather than "nothing to decide" (#1661). With tags on and set to
    Ask me, the fill is the same optional choice on an ebook as on a recording
    (#1707). Either way the queue and facts are unchanged, and the owner can
    still accept the proposed list.
    """
    if medium == "epub":
        report = genre_report(current=("Mystery",), genres=("Fantasy",))
    else:
        report = _with_audiobook_tag(admitted_audiobook_report(), "Espionage")
    assert report.file.format == medium
    assert {field.destination: field.state for field in report.target.fields}[
        TargetDestination.TAGS
    ] is TargetFieldState.MISSING
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        if medium == "epub" and tags_option == "off":
            case_id, proposal = publish_genre_case(repository, report, "ask")
        else:
            case_id, resolved = publish_audiobook_preview(
                repository,
                report,
                ("isbn_form",),
                selected_options={"tags": tags_option},
            )
            repository.persist_shadow_outcome(case_id, 4)
            proposal = evaluate_report(
                report, resolved.resolved_id, human_review_destinations(resolved)
            )
    tags = next(r for r in proposal.results if r.destination is TargetDestination.TAGS)
    assert tags.outcome.value == "propose_change"
    with closing(open_repository(database, create=False)) as repository:
        detail = InspectCurrentReviewCase(repository).run(case_id)
        field = next(f for f in detail["fields"] if f["destination"] == "tags")
        assert field["deterministic_disposition"] == "propose_change"
        assert field["decision_actions"] == ["keep_current", "accept"]
        assert field["needs_attention"] is False
        assert field["classification"] == "owner_choosable"
        assert field["editable"] is True
        assert field["classification_reason"] == (
            _TAGS_OFF if tags_option == "off" else _OWNER_CHOOSABLE
        )
        attention = BrowseReviewLibrary(repository).attention(
            search=None, limit=50, cursor=None
        )
        assert "tags" not in {item["destination"] for item in attention["items"]}
        assert attention["total"] == repository.count_current_attention_fields(None)
        assert _tags_fact(repository, case_id) == 0
        (proposed,) = field["proposed_values"]
        RecordHumanDecision(repository, clock=lambda: 10).run(
            case_id,
            proposal_id=field["proposal_id"],
            target_fingerprint=field["target_fingerprint"],
            destination="tags",
            actor="owner",
            outcome="accept",
            selected_value=proposed,
            idempotency_key=f"owner-accepts-tags-{medium}",
        )
        decided = next(
            f
            for f in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if f["destination"] == "tags"
        )
        assert decided["classification"] == "human_recorded"
        assert decided["classification_reason"] == (
            "You decided this field. You can change it here."
        )
        assert _tags_fact(repository, case_id) == 0


@pytest.mark.parametrize(
    "document", ("not json", '{"destinations": 7}'), ids=("not_json", "wrong_shape")
)
def test_an_unreadable_live_policy_makes_the_case_read_unavailable(
    document: str,
) -> None:
    """The Ask set comes from the live policy; an unreadable one is refused (#1707).

    It is read the way the automatic-withheld note reads it, so the case page
    reports unavailable rather than guessing which fields are set to Ask me.
    """
    snapshot = cast(
        CurrentReviewCaseSnapshot,
        SimpleNamespace(resolved_policy_document=document),
    )
    proposal: dict[str, object] = {"destination": "tags"}
    with pytest.raises(ReviewWebError, match="^unavailable$"):
        _ask_destinations(snapshot, (proposal,), "ebook")
    absent = cast(
        CurrentReviewCaseSnapshot, SimpleNamespace(resolved_policy_document=None)
    )
    assert _ask_destinations(absent, (proposal,), "ebook") == frozenset()
