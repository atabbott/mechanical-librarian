"""Author writes that Audiobookshelf would read back otherwise (#2884).

Audiobookshelf keeps the authors a book has in their order and spelling, known
by small letters, and adds new names after them. A keep or an accept on the
case that already wrote authors, and an owner entry that changes only
capitals, would be read back differently from what was recorded, so each is
refused, as #2880 refuses another order.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.application.review_web import (
    InspectCurrentReviewCase,
    RecordHumanDecision,
    ReviewWebError,
)
from mechanical_librarian.domain.human_decision import HumanDecisionError
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    ProviderClaim,
)
from tests.support.genre_reports import genre_report
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.proposal_evidence import _claim


def _names(*names: str) -> dict[str, object]:
    return {"kind": "list", "value": list(names)}


def _credited(*authors: str) -> MetadataReport:
    """The genre work, its source crediting these authors in this order."""
    report = genre_report(authors[0])
    providers = tuple(
        replace(
            provider,
            candidates=tuple(
                replace(
                    candidate,
                    claims=tuple(
                        added
                        for claim in candidate.claims
                        for added in (
                            (claim, *_creators(authors[1:]))
                            if claim.kind is ClaimKind.CREATOR
                            else (claim,)
                        )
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
    )


def _creators(authors: tuple[str, ...]) -> tuple[ProviderClaim, ...]:
    # Credited after the first author, in the same raw position.
    return tuple(
        _claim(
            "catalogue",
            "edition-1",
            ClaimKind.CREATOR,
            author,
            scope=ClaimScope.WORK,
            role="author",
        )
        for author in authors
    )


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OwnerStore]:
    value = OwnerStore(
        tmp_path, rewritten(genre_report(), authors=("Ada Example", "Bo Writer"))
    )
    yield value
    value.close()


def _refused(store: OwnerStore, code: str, *args, **kwargs) -> None:
    with pytest.raises(HumanDecisionError) as error:
        store.decide(*args, **kwargs)
    assert error.value.code == code


def test_a_keep_that_would_come_back_in_another_order_is_refused(
    store: OwnerStore,
) -> None:
    # The case read Ada, Bo; the owner's Bo alone was written. Writing Ada, Bo
    # back would leave Bo, Ada.
    store.write(
        store.decide("owner_entered", _names("Bo Writer"), destination="authors")
    )
    _refused(store, "unsupported", "keep_current", destination="authors")


def test_a_write_that_ends_after_the_page_read_it_still_refuses_the_keep(
    store: OwnerStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recording transaction reads the written authors again."""
    store.write(
        store.decide("owner_entered", _names("Bo Writer"), destination="authors")
    )
    monkeypatch.setattr(store.repository, "written_field_values", lambda _case: ())
    _refused(store, "unsupported", "keep_current", destination="authors")


def test_the_web_command_refuses_that_keep(store: OwnerStore) -> None:
    store.write(
        store.decide("owner_entered", _names("Bo Writer"), destination="authors")
    )
    field = next(
        value
        for value in InspectCurrentReviewCase(store.repository).run(
            store.case.review_case_id
        )["fields"]
        if value["destination"] == "authors"
    )
    with pytest.raises(ReviewWebError) as refused:
        RecordHumanDecision(store.repository, clock=store.clock).run(
            store.case.review_case_id,
            proposal_id=str(field["proposal_id"]),
            target_fingerprint=str(field["target_fingerprint"]),
            destination="authors",
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="owner-command-keep-authors-0001",
            offered_alternatives_digest=str(field["offer_digest"]),
        )
    assert refused.value.code == "unsupported"


def test_a_paused_field_still_shows_what_its_write_left(store: OwnerStore) -> None:
    """The page then hides the way back that would be refused, entry or not."""
    store.write(
        store.decide("owner_entered", _names("Bo Writer"), destination="authors")
    )
    store.repository.suspend_field_effect_capability(
        scope="destination",
        connection=str(store.case.target["connection"]),
        destination="authors",
        reason="field_unavailable",
        changed_at=store.clock(),
    )
    (control,) = (
        value["owner_control"]
        for value in InspectCurrentReviewCase(store.repository).run(
            store.case.review_case_id
        )["fields"]
        if value["destination"] == "authors"
    )
    assert (control["names"], control["current"]) == (None, ["Bo Writer"])


def test_a_keep_that_comes_back_as_sent_is_taken(store: OwnerStore) -> None:
    store.write(
        store.decide("owner_entered", _names("Ada Example"), destination="authors")
    )
    written = store.write(store.decide("keep_current", destination="authors"))
    assert written.plan.desired_value == ["Ada Example", "Bo Writer"]


def test_an_accept_that_would_come_back_in_another_order_is_refused(
    tmp_path: Path,
) -> None:
    store = OwnerStore(tmp_path, _credited("Ada Example", "Bo Writer"))
    try:
        (alternative,) = next(
            value["result"]["alternatives"]
            for value in store.case.proposals
            if value["destination"] == "authors"
        )
        assert alternative["value"]["value"] == ["Ada Example", "Bo Writer"]
        store.write(
            store.decide("owner_entered", _names("Bo Writer"), destination="authors")
        )
        _refused(
            store, "unsupported", "accept", alternative["value"], destination="authors"
        )
    finally:
        store.close()


def test_an_owner_entry_takes_the_capitals_the_library_keeps(
    store: OwnerStore,
) -> None:
    _refused(
        store,
        "owner_value_invalid",
        "owner_entered",
        _names("ada example", "Bo Writer", "Cy Writer"),
        destination="authors",
    )
    written = store.write(
        store.decide(
            "owner_entered",
            _names("Ada Example", "Bo Writer", "Cy Writer"),
            destination="authors",
        )
    )
    assert written.plan.desired_value == ["Ada Example", "Bo Writer", "Cy Writer"]
