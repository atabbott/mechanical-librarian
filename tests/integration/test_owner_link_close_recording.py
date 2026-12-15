"""A recording the owner linked up to ten minutes from their files (#2220).

The owner chose the record from a search, where the confirmation shows both
running times, so the link keeps it past the tight band. Its values reach
review and decide nothing. Everything the app matches itself, and a link from
an identifiers file, keep the tight band.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import httpx
import pytest

from mechanical_librarian.adapters.persistence.cover_considerations import (
    SQLiteCoverConsiderationRepository,
)
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    FieldEffectError,
    _cover_automatic_decision_value,
    _validate_automatic_decision_authority,
)
from mechanical_librarian.adapters.persistence.metadata_policy import (
    cover_aware_qualified_policy_options,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.owner_links import (
    OwnerLinkItem,
    current_owner_link,
    owner_link_bound,
    record_owner_link,
)
from mechanical_librarian.adapters.providers.audiosilo_metadata import (
    AudioSiloMetadataProvider,
)
from mechanical_librarian.application.configuration import (
    MediaMountConfiguration,
    ReportLimits,
)
from mechanical_librarian.application.cover_policy import (
    SCHEMA_VERSION as POLICY_REPORT_SCHEMA_VERSION,
)
from mechanical_librarian.application.description_advice import (
    admit_staged_description,
)
from mechanical_librarian.application.metadata_report import (
    AudioInspectionResult,
    InspectionResult,
    ProviderBinding,
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.application.owner_link_preparation import (
    medium_changed_phase,
)
from mechanical_librarian.application.provider_retry_successor import (
    ConfiguredProviderRetry,
    GenerateProviderRetrySuccessor,
)
from mechanical_librarian.domain import shadow_outcome
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
    admitted_recording_asin,
    owner_band_recordings,
    recording_identity_decides,
    recording_unmatched,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverSource,
    CoverSourceState,
)
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    AudioChapter,
    ClaimKind,
    MetadataReport,
    OwnerLinkFacts,
    ProviderStatus,
    TargetDestination,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLink,
    OwnerLinkAction,
    OwnerLinkError,
    OwnerLinkLookup,
    OwnerLinkScope,
    OwnerLinkTarget,
    OwnerSearchCard,
    OwnerSearchRecord,
    OwnerSearchWork,
    WithheldScopeReason,
    link_state,
    owner_search_cards,
)
from mechanical_librarian.domain.proposal_set import evaluate_report, owner_link_reached
from mechanical_librarian.domain.review_case import ReviewCase
from tests.integration import test_owner_link_preparation as prep
from tests.integration import test_owner_link_shadow_first as shadow
from tests.support.audiobook_providers import payload
from tests.support.cover_producers import _preview
from tests.support.metadata_report_doubles import (
    FakeAudioInspector,
    FakeInspector,
    FakeTarget,
    audio_result,
)
from tests.unit.test_cover_consideration import _audiobook_case
from tests.unit.test_owner_link_recovery import _Repository
from tests.unit.test_owner_link_report import _DescriptionRepository

ASIN = payload("audible_search")["products"][0]["asin"]
STATED = 58_200  # 970 minutes, in every source's copy of the recording.
CLOSE = STATED - 230
FAR = STATED - 660
LINK = OwnerLinkTarget(OwnerLinkScope.RECORDING, "audible_catalog", ASIN, "A")
FILED = OwnerLinkTarget(OwnerLinkScope.RECORDING, None, ASIN, None)
SUBTITLE = "A Drowned Moon Story"
_OWN_ASIN = (ClaimKind.ASIN, ASIN, "embedded_tag", None)
_D = TargetDestination
_EMPTY = dict.fromkeys(set(_D) - {_D.TITLE, _D.AUTHORS, _D.COVER})
# An item already named as the record is, which a search may match itself.
_NAMED = _EMPTY | {_D.TITLE: shadow.AUDIO_TITLE, _D.AUTHORS: (shadow.AUDIO_AUTHOR,)}


def _local(
    seconds: int | None, *facts: tuple[ClaimKind, str, str, str | None]
) -> AudioInspectionResult:
    duration = (
        ()
        if seconds is None
        else ((ClaimKind.DURATION, f"{seconds}.000", "embedded_tag", None),)
    )
    return audio_result((*duration, *facts))


def _audible(
    change: Callable[[dict[str, Any]], object] = lambda _: None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Audible's search and product answers, with a subtitle the capture lacks."""
    body = payload("audible_search")
    product = body["products"][0]
    product["subtitle"] = SUBTITLE
    body |= {"products": [product], "total_results": 1}
    change(product)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/products"):
            return prep._json(body)
        return prep._json({"product": product})

    return handle


def _report(
    path: Path,
    seconds: int | None = CLOSE,
    *facts: tuple[ClaimKind, str, str, str | None],
    link: OwnerLinkTarget | None = LINK,
    **changes: Any,
) -> MetadataReport:
    path.mkdir(mode=0o700, exist_ok=True)
    options: dict[str, Any] = {
        "current": _EMPTY,
        "audible": _audible(),
        "audio": _local(seconds, *facts),
    } | changes
    recorded = prep._link if link is not None else lambda *_: None
    with mock.patch.object(prep, "_link", recorded):
        return shadow._audio_report(path, link=link or LINK, **options)


def _outcome(report: MetadataReport) -> tuple[str, str | None]:
    assert report.owner_link is not None
    return report.owner_link.outcome, report.owner_link.reason


def _alternatives(report: MetadataReport) -> dict[TargetDestination, list[object]]:
    return {
        result.destination: [value.value.value for value in result.alternatives]
        for result in evaluate_report(report).results
    }


def _linked_references(report: MetadataReport) -> set[str]:
    band = owner_band_recordings(report)
    return {
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        if (provider.provider, candidate.identity) in band
        for claim in candidate.claims
    }


def _automatic(
    path: Path, report: MetadataReport
) -> tuple[set[str], dict[str, tuple[str, str]]]:
    """What is decided with every qualified category Automatic, and the routes."""
    path.mkdir(mode=0o700)
    options = dict(DEFAULT_OPTIONS) | {
        "genres": "fill_empty",
        "tags": "fill_empty",
        "explicit": "adult_product",
        "date_precision": "full_date",
    }
    qualified = cover_aware_qualified_policy_options()
    profile = MetadataPolicyProfile.create(
        "Everything",
        options,
        {
            key: "automatic" if f"{key}:{value}" in qualified else "ask"
            for key, value in options.items()
        },
    )
    resolved = resolve_policy(profile, report.target.library)
    with closing(open_repository(path / "state.sqlite3")) as repository:
        repository.enter_shadow_preview(1, ())
        repository.create_metadata_policy_draft(profile.canonical_json)
        repository.activate_metadata_policy(
            profile.policy_id,
            MetadataPolicyProfile.builtin().policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            2,
            expected_active_generation=1,
        )
        repository.activate_qualified_automatic(3)
        proposal = evaluate_report(
            report, resolved.resolved_id, human_review_destinations(resolved)
        )
        repository.publish(report, lambda: True)
        repository.publish_proposal(proposal)
        case = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        if case is None:
            return set(), {}
        outcomes = json.loads(repository.persist_shadow_outcome(case, 4))["outcomes"]
        decided = {
            json.loads(raw)["destination"]
            for raw in repository.get_review_case_decisions(case)
        }
    return decided, {
        value["destination"]: (value["disposition"], value["reason_code"])
        for value in outcomes
    }


# --- B1 and B2: the card ----------------------------------------------------


@pytest.fixture(scope="module")
def prepared(tmp_path_factory: pytest.TempPathFactory) -> MetadataReport:
    """An audiobook Audible's search matched, for its work and its record."""
    return _report(
        tmp_path_factory.mktemp("card") / "state", STATED, link=None, current=_NAMED
    )


def _card(
    report: MetadataReport,
    own: int | None,
    *facts: tuple[ClaimKind, str, str, str | None],
    stated: bool = True,
) -> OwnerSearchCard:
    work = OwnerSearchWork.from_report(report)
    local = _local(own, *facts).claims
    (candidate,) = (
        value
        for value in prep._provider(report, "audible_catalog").candidates
        if value.identity.endswith(ASIN)
    )
    if not stated:
        candidate = replace(
            candidate,
            claims=tuple(
                claim
                for claim in candidate.claims
                if claim.kind is not ClaimKind.DURATION
            ),
        )
    (card,), _ = owner_search_cards(
        "audible_catalog",
        (OwnerSearchRecord(candidate, ASIN),),
        replace(work, runtime_seconds=own, local_claims=local),
    )
    return card


def _running_times(card: OwnerSearchCard) -> tuple[object, object] | None:
    return next(
        (
            (values["work"], values["record"])
            for code, values in card.contradictions
            if code.value == "runtime"
        ),
        None,
    )


@pytest.mark.parametrize("sign", [-1, 1], ids=["files-shorter", "files-longer"])
@pytest.mark.parametrize(
    ("gap", "offered", "shown"),
    [
        pytest.param(89, True, False, id="inside-the-tight-band"),
        pytest.param(230, True, True, id="between-the-bands"),
        pytest.param(600, True, True, id="at-the-loose-band"),
        pytest.param(601, False, True, id="beyond-it"),
    ],
)
def test_this_recording_is_offered_up_to_ten_minutes_and_shows_both_times(
    prepared: MetadataReport, sign: int, gap: int, offered: bool, shown: bool
) -> None:
    own = STATED + sign * gap
    card = _card(prepared, own)
    assert (OwnerLinkScope.RECORDING in card.scopes) is offered
    assert card.withheld == (
        () if offered else ((OwnerLinkScope.RECORDING, WithheldScopeReason.RUNTIME),)
    )
    assert _running_times(card) == ((own, STATED) if shown else None)


def test_the_running_time_line_uses_the_admissions_own_measure(
    prepared: MetadataReport,
) -> None:
    # Audible states whole minutes, so up to 59 s past the stated minute is
    # still inside the tight band: no line, and the recording is offered.
    inside, outside = _card(prepared, STATED + 149), _card(prepared, STATED + 150)
    assert _running_times(inside) is None
    assert _running_times(outside) == (STATED + 150, STATED)
    for card in (inside, outside):
        assert OwnerLinkScope.RECORDING in card.scopes


def test_a_missing_running_time_never_widens(prepared: MetadataReport) -> None:
    unread = _card(prepared, None)
    unstated = _card(prepared, CLOSE, stated=False)
    for card, reason in (
        (unread, WithheldScopeReason.RUNTIME),
        (unstated, WithheldScopeReason.NO_RUNTIME),
    ):
        assert card.scopes == (OwnerLinkScope.WORK,)
        assert card.withheld == ((OwnerLinkScope.RECORDING, reason),)
        assert _running_times(card) is None


@pytest.mark.parametrize(
    ("fact", "reason"),
    [
        pytest.param(
            (ClaimKind.CONTRIBUTOR, "Someone Else", "embedded_tag", "narrator"),
            WithheldScopeReason.NARRATORS,
            id="other-narrators",
        ),
        pytest.param(
            (ClaimKind.LANGUAGE, "german", "embedded_tag", None),
            WithheldScopeReason.VARIANT,
            id="another-version",
        ),
    ],
)
def test_a_close_recording_is_still_withheld_for_what_else_disagrees(
    prepared: MetadataReport,
    fact: tuple[ClaimKind, str, str, str | None],
    reason: WithheldScopeReason,
) -> None:
    card = _card(prepared, CLOSE, fact)
    assert card.withheld == ((OwnerLinkScope.RECORDING, reason),)
    assert OwnerLinkScope.RECORDING in _card(prepared, CLOSE).scopes


# --- B4 and B5: preparation -------------------------------------------------


def _audiosilo() -> AudioSiloMetadataProvider:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chapters"):
            return httpx.Response(404, json={})
        name = "lookup" if request.url.path.endswith("/lookup") else "work"
        return prep._json(payload(f"audiosilo_{name}"))

    return AudioSiloMetadataProvider(
        "audiosilo",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


_AUTHORITIES: dict[str, Callable[[], Any]] = {
    "audible_catalog": lambda: shadow._audio_client(
        shadow.AudibleCatalogMetadataProvider, "audible_catalog", _audible()
    ),
    "audnexus": lambda: shadow._audio_client(
        shadow.AudnexusMetadataProvider, "audnexus", shadow._audnexus
    ),
    "audiosilo": _audiosilo,
}


@pytest.mark.parametrize("authority", sorted(_AUTHORITIES))
@pytest.mark.parametrize(
    ("seconds", "provider", "outcome"),
    [
        pytest.param(STATED, "audible_catalog", ("admitted", None), id="tight"),
        pytest.param(CLOSE, "audible_catalog", ("admitted", None), id="close"),
        pytest.param(STATED - 600, "audible_catalog", ("admitted", None), id="edge"),
        pytest.param(FAR, "audible_catalog", ("contradicted", "runtime"), id="far"),
        pytest.param(None, "audible_catalog", ("contradicted", "runtime"), id="unread"),
        pytest.param(STATED, None, ("admitted", None), id="file-tight"),
        pytest.param(CLOSE, None, ("contradicted", "runtime"), id="file-close"),
    ],
)
def test_preparation_keeps_a_close_recording_the_owner_chose_from_a_search(
    tmp_path: Path,
    authority: str,
    seconds: int | None,
    provider: str | None,
    outcome: tuple[str, str | None],
) -> None:
    # Each authority alone reads the linked ASIN, as when the others are off.
    with mock.patch.object(prep, "ASIN", ASIN):
        report = prep._recording_report(
            tmp_path,
            None,
            provider=provider,
            binding=ProviderBinding(
                authority, True, _AUTHORITIES[authority], authority=authority
            ),
            audio=_local(seconds),
        )
    assert _outcome(report) == outcome
    facts = report.owner_link
    assert facts is not None
    assert facts.runtime_confirmed is (provider is not None)
    assert bool(facts.anchor) is (outcome[0] == "admitted")
    close = seconds is not None and 150 < STATED - seconds <= 600
    assert bool(owner_band_recordings(report)) is (close and outcome[0] == "admitted")


@pytest.mark.parametrize(
    ("fact", "reason"),
    [
        pytest.param(
            (ClaimKind.CONTRIBUTOR, "Someone Else", "embedded_tag", "narrator"),
            "narrators",
            id="other-narrators",
        ),
        pytest.param(
            (ClaimKind.LANGUAGE, "german", "embedded_tag", None),
            "variant",
            id="another-version",
        ),
    ],
)
def test_a_close_recording_is_still_contradicted_by_what_else_disagrees(
    tmp_path: Path, fact: tuple[ClaimKind, str, str, str | None], reason: str
) -> None:
    report = _report(tmp_path, CLOSE, fact)
    assert _outcome(report) == ("contradicted", reason)
    assert not owner_band_recordings(report)
    assert not admitted_audiobook_identity(report)


@pytest.mark.parametrize(
    ("link", "named", "band", "decides"),
    [
        pytest.param(FILED, False, False, False, id="from-a-file"),
        pytest.param(LINK, False, True, False, id="from-a-search"),
        pytest.param(FILED, True, False, True, id="from-a-file-work-matched"),
        pytest.param(LINK, True, False, True, id="from-a-search-work-matched"),
    ],
)
def test_a_gap_the_chapters_explain_keeps_either_link(
    tmp_path: Path, link: OwnerLinkTarget, named: bool, band: bool, decides: bool
) -> None:
    # The files lack the 230 s of closing credits Audnexus lists. That keeps a
    # link from a file too. The owner's band adds the values for review, and
    # takes no authority from a recording the sources admit themselves.
    lengths = [5_000 + 333 * index for index in range(9)]
    lengths.append(CLOSE - sum(lengths))
    ends = [sum(lengths[: index + 1]) * 1_000 for index in range(10)]
    chapters = tuple(
        AudioChapter(index + 1, end - lengths[index] * 1_000, end, None)
        for index, end in enumerate(ends)
    )

    book = shadow._audnexus

    def audnexus(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/chapters"):
            return book(request)
        return prep._json(
            payload("audnexus_chapters")
            | {
                "runtimeLengthSec": STATED,
                "runtimeLengthMs": STATED * 1_000,
                "chapters": [
                    {"lengthMs": length * 1_000, "title": "Chapter"}
                    for length in (*lengths, STATED - CLOSE)
                ],
            }
        )

    with mock.patch.object(shadow, "_audnexus", audnexus):
        report = _report(
            tmp_path,
            link=link,
            current=_NAMED if named else _EMPTY,
            audible=lambda _: prep._json({"products": [], "total_results": 0}),
            audio=audio_result(
                ((ClaimKind.DURATION, f"{CLOSE}.000", "embedded_tag", None),),
                chapters=chapters,
            ),
        )
    assert _outcome(report) == ("admitted", None)
    assert bool(owner_band_recordings(report)) is band
    assert admitted_audiobook_identity(report) is (band or decides)
    assert recording_identity_decides(report) is decides


def test_the_band_is_a_recording_links_alone_and_leaves_its_digest() -> None:
    searched, filed = (
        OwnerLinkLookup("audiobook", OwnerLinkScope.RECORDING, None, ASIN, confirmed)
        for confirmed in (True, False)
    )
    assert searched.digest == filed.digest
    with pytest.raises(OwnerLinkError):
        OwnerLinkLookup("audiobook", OwnerLinkScope.WORK, "audible_catalog", ASIN, True)
    with pytest.raises(OwnerLinkError):
        OwnerLinkLookup("ebook", OwnerLinkScope.EDITION, None, prep.ISBN, True)


def test_a_report_says_whose_band_kept_its_link_and_replays_from_itself(
    tmp_path: Path,
) -> None:
    report = _report(tmp_path)
    document = json.loads(report.to_json())
    assert document["owner_link"]["runtime_confirmed"] is True
    again = MetadataReport.from_json(report.to_json())
    assert again == report
    assert owner_band_recordings(again) == owner_band_recordings(report) != frozenset()
    assert evaluate_report(again) == evaluate_report(report)
    # The report alone carries the owner's word: without it, the same record
    # is no recording of these files.
    facts = cast(OwnerLinkFacts, report.owner_link)
    unconfirmed = _unconfirmed(report)
    assert unconfirmed.owner_link == replace(facts, runtime_confirmed=False)
    assert not owner_band_recordings(unconfirmed)
    assert not admitted_audiobook_identity(unconfirmed)


def test_a_medium_change_keeps_whose_band_the_link_has() -> None:
    link = OwnerLink(
        "owner_link_" + "a" * 64,
        "audiobook",
        OwnerLinkScope.RECORDING,
        "audible_catalog",
        ASIN,
    )
    facts = medium_changed_phase(link).facts
    assert facts is not None
    assert (facts.outcome, facts.runtime_confirmed) == ("medium_changed", True)
    assert facts.reads(link.lookup)
    assert not facts.reads(replace(link, provider=None).lookup)


def _unconfirmed(report: MetadataReport) -> MetadataReport:
    """The same report, its link read as an identifiers file's would be."""
    facts = cast(OwnerLinkFacts, report.owner_link)
    values = {
        name: getattr(report, name)
        for name in inspect.signature(MetadataReport.create).parameters
        if hasattr(report, name)
    }
    return MetadataReport.create(
        **values | {"owner_link": replace(facts, runtime_confirmed=False)}
    )


def _replace_link(
    path: Path, target: OwnerLinkTarget, expected: str, request: str
) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        record_owner_link(
            connection,
            item=OwnerLinkItem(prep.CONNECTION, "audio", prep.ITEM),
            action=OwnerLinkAction.REPLACE,
            expected_current=expected,
            target=target,
            source="search",
            medium="audiobook",
            actor="owner",
            occurred_at=1_700_000_001,
            request_id=request,
            request_sha256="c" * 64,
        )
        connection.execute("COMMIT")


def test_choosing_the_filed_asin_from_a_search_waits_for_a_new_reading(
    tmp_path: Path,
) -> None:
    # Both links have one digest, so only the band says the report read
    # another link (#2220).
    filed = _report(tmp_path, STATED, link=FILED)
    searched = _report(tmp_path / "searched", STATED)
    assert _outcome(filed) == ("admitted", None)
    path = tmp_path / "state.sqlite3"
    with closing(open_repository(path)) as repository:
        proposal = evaluate_report(filed)
        repository.publish_proposal(proposal)
        case = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        connection = repository._connection

        def current() -> OwnerLink:
            link = current_owner_link(connection, prep.CONNECTION, "audio", prep.ITEM)
            assert link is not None
            return link

        def state(report: MetadataReport) -> str:
            return link_state(
                current(),
                report.owner_link,
                paused=False,
                preparation_failed=False,
            ).state

        first = current()
        assert owner_link_bound(connection, case)
        assert state(filed) == "linked"
        _replace_link(path, LINK, first.row_id, "request-0000000002")
        second = current()
        assert second.lookup.digest == first.lookup.digest
        assert second.row_id != first.row_id
        assert not owner_link_bound(connection, case)
        assert state(filed) == "preparing"
        assert state(searched) == "linked"


# --- B6: the recording's values reach the owner -----------------------------


def test_a_close_recordings_values_are_offered_for_review(tmp_path: Path) -> None:
    report = _report(tmp_path)
    assert admitted_audiobook_identity(report)
    assert not recording_unmatched(report)
    offered = _alternatives(report)
    assert offered[_D.SUBTITLE] == [SUBTITLE]
    assert offered[_D.PUBLISHER] == ["Quillfeather Audio"]
    assert offered[_D.NARRATORS] == [("Ilsa Brandt",)]
    assert offered[_D.LANGUAGE] == ["English"]
    for destination in (_D.TITLE, _D.AUTHORS, _D.DESCRIPTION, _D.GENRES, _D.TAGS):
        assert offered[destination], destination
    # A recording's release date is no book's publication date (#1052), and
    # no link proposes an identifier.
    assert any(
        claim.kind is ClaimKind.PUBLICATION_DATE and claim.value == "2021-05-04"
        for provider in report.providers
        for candidate in provider.candidates
        for claim in candidate.claims
    )
    for destination in (
        _D.PUBLISHED_DATE,
        _D.PUBLISHED_YEAR,
        _D.ISBN,
        _D.ASIN,
    ):
        assert offered[destination] == [], destination
    # The same record inside the tight band offers exactly the same values.
    assert offered == _alternatives(_report(tmp_path / "tight", STATED))


def test_the_same_reading_without_the_owners_word_offers_no_recording_value(
    tmp_path: Path,
) -> None:
    for report in (
        _unconfirmed(_report(tmp_path / "searched")),
        _report(tmp_path / "filed", link=FILED),
        _report(tmp_path / "far", FAR),
    ):
        assert not admitted_audiobook_identity(report)
        offered = _alternatives(report)
        for destination in (_D.SUBTITLE, _D.PUBLISHER, _D.NARRATORS, _D.LANGUAGE):
            assert offered[destination] == []


# --- B7: nothing becomes automatic ------------------------------------------

_OWN_VALUES = (
    (ClaimKind.PUBLISHER, "Own Publisher", "embedded_tag", None),
    (ClaimKind.SUBTITLE, "Own Subtitle", "embedded_tag", None),
    (ClaimKind.GENRE, "Mystery", "embedded_tag", None),
    (ClaimKind.CONTRIBUTOR, "Ilsa Brandt", "embedded_tag", "narrator"),
)
# The file agrees with the linked record, so its values do not rest on the
# link alone.
_SAME_VALUES = (
    (ClaimKind.PUBLISHER, "Quillfeather Audio", "embedded_tag", None),
    (ClaimKind.SUBTITLE, "A Drowned Moon Story", "embedded_tag", None),
    (ClaimKind.LANGUAGE, "English", "embedded_tag", None),
    (ClaimKind.CONTRIBUTOR, "Ilsa Brandt", "embedded_tag", "narrator"),
)


@pytest.mark.parametrize(
    "facts",
    [
        pytest.param((), id="linked-record"),
        pytest.param((_OWN_ASIN,), id="own-asin-is-the-link"),
        pytest.param(_OWN_VALUES, id="local-values"),
        pytest.param((_OWN_ASIN, *_OWN_VALUES), id="own-asin-and-local-values"),
        pytest.param(_SAME_VALUES, id="local-values-agree"),
    ],
)
def test_a_close_link_makes_no_field_automatic(
    tmp_path: Path, facts: tuple[tuple[ClaimKind, str, str, str | None], ...]
) -> None:
    close = _report(tmp_path / "close", CLOSE, *facts)
    assert _outcome(close) == ("admitted", None)
    decided, outcomes = _automatic(tmp_path / "a", close)
    without, _ = _automatic(tmp_path / "b", _unconfirmed(close))
    # The same report without the owner's band decides nothing either, so no
    # destination gained an automatic outcome.
    assert decided == without == set()
    assert outcomes
    # A value only the link reached keeps its Automatic route and is withheld
    # for that reason, so review can say why.
    assert outcomes["description"] == ("abstention", "owner_link_unqualified")
    assert "candidate" not in {disposition for disposition, _ in outcomes.values()}
    assert not recording_identity_decides(close)
    # Control: the same settings decide for a recording its own ASIN admits.
    control, _ = _automatic(
        tmp_path / "c",
        _report(tmp_path / "own", STATED, _OWN_ASIN, link=None, current=_NAMED),
    )
    assert {"publisher", "language", "narrators", "description"} <= control


def test_a_record_another_lane_also_holds_counts_as_the_links(tmp_path: Path) -> None:
    report = _report(tmp_path, CLOSE, _OWN_ASIN)
    band = owner_band_recordings(report)
    assert {provider for provider, _ in band} == {"audible_catalog", "audnexus"}
    for name, identity in band:
        provider = prep._provider(report, name)
        (candidate,) = (
            value for value in provider.candidates if value.identity == identity
        )
        assert owner_link_reached(report, provider, candidate) == "owner_link"
    # The file's own ASIN may be offered; nothing proposes it from the record.
    linked = _linked_references(report)
    for result in evaluate_report(report).results:
        if result.destination in {_D.ASIN, _D.ISBN}:
            for value in result.alternatives:
                assert not linked & set(value.evidence_references)


def _beside_another_listing(path: Path, **changes: Any) -> MetadataReport:
    """The files' own ASIN names another listing, inside their tight band.

    That listing admits a recording by itself.
    """
    own = (ClaimKind.ASIN, "B0SYNE7P2K", "embedded_tag", None)

    def handle(request: httpx.Request) -> httpx.Response:
        body = payload("audible_search")
        product = body["products"][0]
        other = product | {"asin": "B0SYNE7P2K", "runtime_length_min": CLOSE // 60}
        if request.url.path.endswith("/products"):
            return prep._json(body | {"products": [other], "total_results": 1})
        linked = request.url.path.endswith(ASIN)
        return prep._json({"product": product if linked else other})

    return _report(path, CLOSE, own, audible=handle, current=_NAMED, **changes)


def test_another_record_decides_nothing_beside_a_close_link(tmp_path: Path) -> None:
    report = _beside_another_listing(tmp_path / "r")
    audible = prep._provider(report, "audible_catalog")
    assert {value.identity[-10:] for value in audible.candidates} == {
        ASIN,
        "B0SYNE7P2K",
    }
    assert owner_band_recordings(report)
    assert recording_identity_decides(_unconfirmed(report))
    assert not recording_identity_decides(report)
    decided, _ = _automatic(tmp_path / "a", report)
    without, _ = _automatic(tmp_path / "b", _unconfirmed(report))
    assert decided == set() < without


def test_a_value_supported_beyond_the_link_is_still_not_automatic(
    tmp_path: Path,
) -> None:
    report = _report(tmp_path / "r", CLOSE, *_SAME_VALUES)
    # Read every value as one another source supports too.
    with mock.patch.object(shadow_outcome, "owner_link_only", lambda *_: False):
        decided, outcomes = _automatic(tmp_path / "a", report)
        assert decided == set()
        for destination in ("subtitle", "description", "tags"):
            assert outcomes[destination][0] == "manual"


class _Covers(shadow._DescriptorObserver):
    """Retrieves one cover for each descriptor a source's record states."""

    def observe(self, *args: Any, **keywords: Any) -> tuple[CoverSource, ...]:
        super().observe(*args, **keywords)
        return tuple(
            CoverSource(
                value.source_id,
                value.kind,
                CoverSourceState.RETRIEVED,
                CoverArtifact.create(
                    b"cover-%d" % index, _preview(51 + index), "image/png", 640, 640
                ),
                provenance=value.provenance,
            )
            for index, value in enumerate(self.descriptors)
        )


def test_a_cover_beside_a_close_link_is_the_owners_choice_alone(
    tmp_path: Path,
) -> None:
    def gallery(report: MetadataReport) -> list[dict[str, object]]:
        service, _document, _dispatches, proposal = _audiobook_case()
        case = "review_case_" + "e" * 64
        previews = {
            source.artifact.preview_digest: _preview(51 + index)
            for index in range(4)
            for source in report.cover_sources
            if source.artifact is not None
            and source.artifact.preview_digest
            == hashlib.sha256(_preview(51 + index)).hexdigest()
        }
        with (
            mock.patch.object(service, "_read_preview_digest", previews.__getitem__),
            mock.patch.object(
                service,
                "_read_preview",
                lambda artifact, _variant: next(
                    previews[source.artifact.preview_digest]
                    for source in report.cover_sources
                    if source.artifact is not None
                    and source.artifact.artifact_id == artifact
                ),
            ),
        ):
            projected = service.ensure(case, report.to_json(), proposal)
            candidates = cast("list[dict[str, object]]", projected["candidates"])
            service.validate_decision(
                case,
                cast(str, projected["consideration_id"]),
                "accept",
                {"kind": "cover", "value": candidates[0]["artifact_id"]},
            )
        return candidates

    for report in (
        _report(tmp_path / "close", cover_observer=_Covers()),
        _beside_another_listing(tmp_path / "other", cover_observer=_Covers()),
    ):
        candidates = gallery(report)
        assert candidates
        assert all(value["manual_eligible"] is True for value in candidates)
        assert not any(value["selectable"] for value in candidates)


class _Read(Exception):
    """The caller got past the recording's own gate."""


def _decide_field(report: MetadataReport) -> None:
    decision = mock.Mock()
    type(decision).target = mock.PropertyMock(side_effect=_Read)
    _validate_automatic_decision_authority(
        decision, decision, report, decision, decision
    )


def _decide_cover(report: MetadataReport) -> None:
    connection = mock.Mock()
    connection.execute.side_effect = _Read
    _cover_automatic_decision_value(
        connection, mock.Mock(), mock.Mock(), report, mock.Mock(), ""
    )


@pytest.mark.parametrize("decide", [_decide_field, _decide_cover])
def test_the_write_path_refuses_an_automatic_decision_beside_a_close_link(
    tmp_path: Path, decide: Callable[[MetadataReport], None]
) -> None:
    report = _beside_another_listing(tmp_path)
    with pytest.raises(FieldEffectError, match="authority_binding"):
        decide(report)
    with pytest.raises(_Read):
        decide(_unconfirmed(report))


def test_no_cover_is_elected_beside_a_close_link(tmp_path: Path) -> None:
    def basis(report: MetadataReport) -> object:
        proposals = evaluate_report(report)
        case = ReviewCase.create(proposals, report)
        connection = mock.Mock()
        connection.execute.side_effect = [
            mock.Mock(fetchone=lambda: (case.to_json(),)),
            _Read,
        ]
        policy = {
            "schema_version": POLICY_REPORT_SCHEMA_VERSION,
            "owner_ready": True,
            "stage": {},
        }
        return SQLiteCoverConsiderationRepository._cover_admission_basis(
            cast(Any, SimpleNamespace(_connection=connection)),
            json.dumps(
                {
                    "provider_fetching": False,
                    "policy_report_document": json.dumps(policy),
                    "review_case_id": case.review_case_id,
                    "report_id": report.report_id,
                    "report_document": report.to_json(),
                }
            ),
        )

    report = _beside_another_listing(tmp_path)
    assert basis(report) is None
    with pytest.raises(_Read):
        basis(_unconfirmed(report))


def test_no_description_is_admitted_beside_a_close_link(tmp_path: Path) -> None:
    report = _report(tmp_path, CLOSE, _OWN_ASIN)
    repository = _DescriptionRepository(report)
    admit_staged_description(
        cast(Any, repository),
        cast(
            Any,
            SimpleNamespace(
                review_case_id="review_case_" + "0" * 64, report_id=report.report_id
            ),
        ),
    )
    assert repository.store_reads == 0


# --- B8: the app's own matches keep the tight band --------------------------


def test_the_app_matches_nothing_itself_between_the_bands(tmp_path: Path) -> None:
    for name, facts in (("search", ()), ("own-asin", (_OWN_ASIN,))):
        report = _report(tmp_path / name, CLOSE, *facts, link=None, current=_NAMED)
        assert not admitted_audiobook_identity(report)
        assert recording_unmatched(report)
        assert not owner_band_recordings(report)
        matched = _report(
            tmp_path / f"{name}-tight", STATED, *facts, link=None, current=_NAMED
        )
        assert admitted_audiobook_identity(matched)


def test_a_close_link_is_never_carried(tmp_path: Path) -> None:
    assert admitted_recording_asin(_report(tmp_path / "close", current=_NAMED)) is None
    # Control: the same search, inside the tight band, carries its ASIN.
    matched = _report(tmp_path / "tight", STATED, link=None, current=_NAMED)
    assert admitted_recording_asin(matched) == ASIN


def test_a_work_link_to_the_same_record_keeps_no_recording_value(
    tmp_path: Path,
) -> None:
    report = _report(tmp_path, link=replace(LINK, scope=OwnerLinkScope.WORK))
    facts = report.owner_link
    assert facts is not None and facts.outcome == "admitted"
    assert not facts.runtime_confirmed
    assert not admitted_audiobook_identity(report)
    offered = _alternatives(report)
    assert offered[_D.DESCRIPTION]
    for destination in (_D.SUBTITLE, _D.PUBLISHER, _D.NARRATORS, _D.LANGUAGE):
        assert offered[destination] == []


# --- B9: a recovery successor reads the same link ----------------------------


@pytest.mark.parametrize(
    ("provider", "outcome"),
    [
        pytest.param("audible_catalog", ("admitted", None), id="from-a-search"),
        pytest.param(None, ("contradicted", "runtime"), id="from-a-file"),
    ],
)
def test_a_recovery_successor_settles_the_link_in_its_own_band(
    tmp_path: Path, provider: str | None, outcome: tuple[str, str | None]
) -> None:
    answers: list[Callable[[httpx.Request], httpx.Response]] = [
        lambda _: httpx.Response(502)
    ]
    binding = ProviderBinding(
        "audnexus",
        True,
        lambda: shadow._audio_client(
            shadow.AudnexusMetadataProvider,
            "audnexus",
            lambda request: answers[-1](request),
        ),
        authority="audnexus",
    )
    audio = _local(CLOSE)
    with mock.patch.object(prep, "ASIN", ASIN):
        source = prep._recording_report(
            tmp_path, None, provider=provider, binding=binding, audio=audio
        )
    assert _outcome(source)[0] == "unavailable"
    answers.append(shadow._audnexus)
    observation = prep._provider(source, "audnexus")
    selected = TargetFile("a" * 64, "book.m4b", "m4b")
    snapshot = TargetSnapshot(
        "audiobook", prep.LOCAL_TITLE, (selected,), fields=prep._fields()
    )
    configured = ConfiguredProviderRetry(binding, "audnexus", 1)
    successor = MetadataReport.from_json(
        GenerateProviderRetrySuccessor(
            target=FakeTarget([snapshot] * 4),
            inspector=FakeInspector(InspectionResult("c" * 64, ())),
            audio_inspector=FakeAudioInspector(audio),
            repository_factory=lambda: cast(Any, _Repository(source)),
            provider_resolver=cast(Any, lambda *_: configured),
            mount=MediaMountConfiguration("audiobooks", "/media", "/library", True),
            limits=ReportLimits(),
            after_publication=lambda *_: None,
        ).run(
            source.report_id,
            tuple(
                sorted(
                    lane.identity
                    for lane in observation.lanes
                    if lane.status is ProviderStatus.UNAVAILABLE
                )
            ),
            provider_name="audnexus",
            adapter="audnexus",
            generation=1,
        )
    )
    assert _outcome(successor) == outcome
    facts = successor.owner_link
    assert facts is not None and source.owner_link is not None
    assert facts.runtime_confirmed is source.owner_link.runtime_confirmed
    assert admitted_audiobook_identity(successor) is (outcome[0] == "admitted")
