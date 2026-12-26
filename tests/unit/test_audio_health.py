"""The closed media-health vocabulary and the derivation that states it.

Every case here is semantic: a report built exactly as preparation builds one,
read through ``derive_audio_health``, and checked for the statement it should
make and the statements it must not. Nothing here opens a file or dispatches a
provider, because the derivation does neither.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace

import pytest

from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    qualify_provider_observation,
    recording_identity_basis,
)
from mechanical_librarian.domain.audio_health import (
    AUDIO_HEALTH_BOUNDS,
    AudioHealthError,
    AudioHealthKind,
    AudioHealthObservation,
    derive_audio_health,
    document_audio_health,
    hours_minutes,
    media_unreadable_observation,
)
from mechanical_librarian.domain.audio_inspection import (
    MAX_CHAPTERS,
    AudioChapter,
    AudioChapterComposition,
    AudioInspectionField,
    AudioObservation,
    AudioObservationKind,
    AudioTrackDigest,
)
from mechanical_librarian.domain.evidence_bounds import MAX_SHORT_TEXT_LENGTH
from mechanical_librarian.domain.metadata_report import (
    MAX_PROVIDER_CHAPTER_DURATIONS,
    AudioFacts,
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderChapterStructure,
    ProviderClaim,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetFacts,
    audio_set_content_digest,
    default_target_fields,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    asserted_asin_report,
    audio_local_claims,
    audio_target_fields,
    audiobook_candidate,
    chapter_runtime_report,
    corroborated_audiobook_report,
    manual_audiobook_observation,
    numbered_audiobook_report,
    qualified_audiobook,
    recorded_dispatch,
    recording_lookup_hint_report,
    recording_lookup_report,
    synthetic_audiobook_bibliographic_report,
    synthetic_audiobook_isbn_reason_report,
    synthetic_audiobook_original_date_report,
)
from tests.support.audiobook_synopsis import (
    recording_synopsis_report,
    synopsis_report,
)
from tests.support.band_admission import band_report
from tests.support.correctness_stores import audiobook_tags_report
from tests.support.duplicate_library import Copy
from tests.support.genre_reports import audiobook_genre_report
from tests.support.hardcover_work_route import audio_edition, hardcover_work_report
from tests.support.same_name_series import same_name_series_report

# The running time `audio_local_claims` states, rounded as the corroboration
# rules round it, and a running time the local recording is short of by more
# than the tight band and by less than the tenth that makes an edition far.
_LOCAL_SECONDS = 58_244
_LONG_PROVIDER_SECONDS = "61200.000"
_CORROBORATING_PROVIDER_SECONDS = "58200.000"
_LOCAL_ASIN = "B0SYNE7P1K"
# Every persisted observation kind that is about the files themselves. The one
# kind left out cites a provider candidate instead, so it has no track to name
# and is proved through the truncation cases.
_TRACK_CITED_KINDS = tuple(
    kind
    for kind in AudioObservationKind
    if kind is not AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER
)


def _asin_claim(value: str) -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.ASIN,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        basis="embedded_tag",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        occurrence=3,
    )


def _report(
    local_claims: tuple[LocalClaim, ...],
    *,
    audio: AudioFacts,
    content_digest: str = "b" * 64,
    providers: tuple[object, ...] = (),
) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", audio_target_fields()),
        file=FileFacts(0, "a" * 64, content_digest, "m4b"),
        local_claims=local_claims,
        local_reasons=tuple(
            sorted({f"{claim.basis}_{claim.kind.value}" for claim in local_claims})
        ),
        providers=providers,  # type: ignore[arg-type]
        audio=audio,
    )


def _single_track(
    *,
    chapters: tuple[AudioChapter, ...] = (),
    chapters_truncated: bool = False,
) -> AudioFacts:
    return AudioFacts(
        chapters=chapters,
        chapters_truncated=chapters_truncated,
        tracks=(AudioTrackDigest(1, "a" * 64, "b" * 64, "m4b", "book.m4b"),),
    )


def _corroborated_report(
    *,
    chapters: tuple[AudioChapter, ...] = (),
    chapters_truncated: bool = False,
    provider_chapters: ProviderChapterStructure | None = None,
) -> MetadataReport:
    """One recording whose identity the runtime band settled, with its chapters.

    Chapter structure survives publication only on a corroborated candidate, so
    this is the only shape the chapter class can ever be stated on.
    """
    claims = audio_local_claims()
    return _report(
        claims,
        audio=_single_track(chapters=chapters, chapters_truncated=chapters_truncated),
        providers=(qualified_audiobook(claims, chapters=provider_chapters),),
    )


def _running_chapters(durations_seconds: tuple[int, ...]) -> tuple[AudioChapter, ...]:
    """One embedded chapter table with exactly these durations, back to back."""
    chapters: list[AudioChapter] = []
    start = 0
    for ordinal, seconds in enumerate(durations_seconds, 1):
        chapters.append(AudioChapter(ordinal, start, start + seconds * 1_000))
        start += seconds * 1_000
    return tuple(chapters)


def _retained_asin_lane(
    claims: tuple[LocalClaim, ...],
    provider: str,
    duration: str = _LONG_PROVIDER_SECONDS,
) -> ProviderObservation:
    """One per-ASIN answer from one provider, qualified as the adapter does.

    The item's own surfaces name the ASIN, so ADR-0061 lets the answer through
    unshaped and its edition-scope running time survives into the report --
    which is what makes it a candidate the read-time derivation can compare.
    """
    return qualify_provider_observation(
        ProviderObservation(
            provider,
            ProviderStatus.CANDIDATES,
            (),
            (audiobook_candidate(claims, duration=duration, provider=provider),),
            ProviderQueryKind.ASIN,
            "audible_catalog",
        ),
        MetadataLookup(ProviderQueryKind.ASIN, claims),
    )


def _demoted_search_lane(
    claims: tuple[LocalClaim, ...],
    provider: str = "catalogue",
    identity: str = "audible-product-B0DEMOTED1",
    *,
    retain_runtime: bool = True,
) -> ProviderObservation:
    """A demoted answer retains informational runtime without recording authority.

    The item names no ASIN and the runtime band does not corroborate the answer.
    Qualification keeps its duration as informational evidence. The explicit
    absence fixture removes the source duration before qualification, preserving
    a candidate against which a persisted observation can still be read.
    """
    candidate = audiobook_candidate(
        claims,
        identity=identity,
        asin=identity.rsplit("-", 1)[-1],
        duration=_LONG_PROVIDER_SECONDS,
        provider=provider,
    )
    if not retain_runtime:
        candidate = replace(
            candidate,
            claims=tuple(
                claim
                for claim in candidate.claims
                if claim.kind is not ClaimKind.DURATION
            ),
        )
    return qualify_provider_observation(
        ProviderObservation(
            provider,
            ProviderStatus.CANDIDATES,
            (),
            (candidate,),
            ProviderQueryKind.ASIN,
            "audible_catalog",
        ),
        MetadataLookup(
            ProviderQueryKind.ASIN,
            claims,
            work_title="Ember Tide Protocol",
            work_authors=("Corin Halloway",),
        ),
    )


def test_every_health_kind_projects_with_its_citation_and_bound() -> None:
    """The vocabulary is closed, and every kind in it states a rule.

    A kind with no bound is an accusation with no rule behind it, and a kind
    the projection cannot carry is a statement that exists only in the domain.
    The count is asserted so widening the vocabulary is a deliberate edit here.
    """
    assert set(AUDIO_HEALTH_BOUNDS) == set(AudioHealthKind)
    assert len(AudioHealthKind) == 15

    projected = {
        kind: AudioHealthObservation(kind, ("cited evidence",), (1,)).to_data()
        for kind in AudioHealthKind
    }

    assert {str(value["kind"]) for value in projected.values()} == {
        kind.value for kind in AudioHealthKind
    }
    for kind, data in projected.items():
        assert set(data) == {
            "bound",
            "cited",
            "expected",
            "kind",
            "observed",
            "tracks",
        }
        assert data["bound"] == AUDIO_HEALTH_BOUNDS[kind]
        assert data["cited"] == ["cited evidence"]
        assert data["tracks"] == [1]
    # An observation citing nothing cannot be checked against the report, so
    # the shape refuses it rather than projecting an unsourced claim.
    with pytest.raises(AudioHealthError):
        AudioHealthObservation(AudioHealthKind.MEDIA_UNREADABLE, ())


def test_an_unreadable_track_is_named_by_its_ordinal() -> None:
    """The terminal class cites the one file an owner has to look at."""
    named = media_unreadable_observation(4)
    whole = media_unreadable_observation(None)

    assert (named.kind, named.tracks, named.cited) == (
        AudioHealthKind.MEDIA_UNREADABLE,
        (4,),
        ("track 4",),
    )
    assert (whole.tracks, whole.cited) == ((), ("this item's audio files",))
    with pytest.raises(AudioHealthError):
        media_unreadable_observation(0)


def test_a_short_recording_reads_short_of_its_provider_runtime() -> None:
    """The class the slice exists for, on the lane that retains a runtime.

    The item carries its own ASIN, so the per-ASIN answer passes through
    unshaped and its edition-scope running time survives into the report. That
    is the evidence the derivation compares, and the local claim references and
    the candidate identity are cited so an owner can check the comparison.
    """
    report = asserted_asin_report(
        provider_duration=_LONG_PROVIDER_SECONDS, local_asin=_LOCAL_ASIN
    )

    health = derive_audio_health(report)

    assert [value.kind for value in health] == [
        AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER
    ]
    stated = health[0]
    assert stated.tracks == ()
    # 58,244 s and 61,200 s, read in hours and minutes (#1286).
    assert stated.observed == (
        "16 h 11 min of local audio, 49 min shorter than this edition"
    )
    assert stated.expected == "17 h stated by this edition"
    assert stated.cited[-1] == "audible-product-B0SYNE7P1K"
    assert stated.cited[:-1] and all(
        value.startswith("local_") for value in stated.cited[:-1]
    )
    assert (
        stated.bound == AUDIO_HEALTH_BOUNDS[AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER]
    )


@pytest.mark.parametrize(
    "report",
    (
        pytest.param(
            asserted_asin_report(
                provider_duration=_CORROBORATING_PROVIDER_SECONDS,
                local_asin=_LOCAL_ASIN,
            ),
            id="within-the-tight-band",
        ),
        pytest.param(
            # Genuine absence is silent; demotion alone now retains runtime.
            _report(
                audio_local_claims(),
                audio=_single_track(),
                providers=(
                    _demoted_search_lane(audio_local_claims(), retain_runtime=False),
                ),
            ),
            id="no-retained-provider-runtime",
        ),
    ),
)
def test_a_recording_within_band_states_nothing(report: MetadataReport) -> None:
    assert derive_audio_health(report) == ()


def test_a_recording_without_its_own_runtime_states_nothing() -> None:
    """One side of a comparison is not a comparison."""
    claims = (*audio_local_claims(duration=None), _asin_claim(_LOCAL_ASIN))

    assert derive_audio_health(_report(claims, audio=_single_track())) == ()


def test_a_diverged_chapter_vector_is_a_mismatch() -> None:
    """Cuts that do not align inside the tolerance are a different recording.

    The same candidate whose aligned vector states nothing is the control: the
    class fires on the comparison, not on the presence of chapters.
    """
    diverged = _corroborated_report(
        chapters=(
            AudioChapter(1, 0, 100_000, "One"),
            AudioChapter(2, 100_000, 300_000, "Two"),
        )
    )
    aligned = _corroborated_report(
        chapters=(
            AudioChapter(1, 0, 29_100_000, "One"),
            AudioChapter(2, 29_100_000, 58_200_000, "Two"),
        )
    )

    health = derive_audio_health(diverged)

    assert [value.kind for value in health] == [
        AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH
    ]
    stated = health[0]
    assert stated.cited == (
        AudioChapterComposition.SINGLE_FILE.value,
        "audible-product-B0SYNE7P1K",
    )
    # Two counts are not a discrepancy: what the owner is told is the first cut
    # the two recordings disagree on and how long it runs on each side.
    assert stated.observed == "2 embedded chapters; chapter 1 runs 1 min 40 s"
    assert stated.expected == (
        "2 chapters stated by the matched edition; chapter 1 runs 8 h 5 min"
    )
    assert derive_audio_health(aligned) == ()


@pytest.mark.parametrize(
    ("local_seconds", "observed", "expected"),
    (
        pytest.param(
            # No end-skip makes these two comparable at all, so no cut was ever
            # compared and the counts are the whole of what can be said.
            (29_100, 29_100, 1_000, 2_000, 3_000, 4_000),
            "6 embedded chapters",
            "2 chapters stated by the matched edition",
            id="counts-alone",
        ),
        pytest.param(
            # The only alignment the skip grid admits drops this recording's
            # first and last chapters, so the cut is named under that alignment
            # and the statement says which end was skipped.
            (100, 200, 300, 400),
            "4 embedded chapters; chapter 2 runs 3 min 20 s, aligned past this "
            "recording’s first chapter",
            "2 chapters stated by the matched edition; chapter 1 runs 8 h 5 min",
            id="counts-and-a-cut",
        ),
    ),
)
def test_a_differing_chapter_count_states_both_counts(
    local_seconds: tuple[int, ...], observed: str, expected: str
) -> None:
    """Vectors of different lengths still name the cut that diverged, if one did.

    A recording whose cuts run out early diverges on count alone and there is
    no cut to point at; one that diverges inside the shared prefix is named
    there, because the count is the weaker of the two facts.
    """
    report = _corroborated_report(chapters=_running_chapters(local_seconds))

    health = derive_audio_health(report)

    assert [value.kind for value in health] == [
        AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH
    ]
    assert (health[0].observed, health[0].expected) == (observed, expected)


def test_a_chapter_discrepancy_stays_within_the_projection_bound() -> None:
    """The widest vectors either side admits still state a projectable string.

    Both bounds are at their maximum here -- `MAX_CHAPTERS` embedded chapters
    against `MAX_PROVIDER_CHAPTER_DURATIONS` stated ones -- with a skip in
    play, four-digit ordinals on both sides and the longest duration the
    vector admits on the stated side, which is the widest this sentence gets.
    The observation would refuse a value past `MAX_SHORT_TEXT_LENGTH`, so
    deriving it at all is half the proof and the lengths are asserted for the
    other half.
    """
    body = tuple(590 for _ in range(MAX_CHAPTERS - 1))
    stated_body = tuple(
        604_800 if position == MAX_CHAPTERS - 3 else 590
        for position in range(MAX_CHAPTERS - 1)
    )
    report = _corroborated_report(
        # A branded intro this recording carries and the edition does not, so
        # the alignment skips it and every ordinal after it is offset by one.
        chapters=_running_chapters((7, *body)),
        provider_chapters=ProviderChapterStructure(
            MAX_PROVIDER_CHAPTER_DURATIONS, 604_800, (*stated_body, 11), False
        ),
    )

    health = derive_audio_health(report)

    assert [value.kind for value in health] == [
        AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH
    ]
    stated = health[0]
    assert stated.observed == (
        f"{MAX_CHAPTERS} embedded chapters; chapter 1023 runs 9 min 50 s, aligned past "
        "this recording’s first chapter"
    )
    assert stated.expected == (
        f"{MAX_PROVIDER_CHAPTER_DURATIONS} chapters stated by the matched edition; "
        "chapter 1022 runs 168 h"
    )
    assert max(len(stated.observed), len(stated.expected)) <= MAX_SHORT_TEXT_LENGTH


def test_a_diverging_cut_is_named_under_the_alignment_the_gate_would_choose() -> None:
    """A branded intro shifts the ordinals; the cut named is the one compared.

    The agreement rule tolerates one skipped chapter at each end, so a
    recording whose first chapter the edition does not have is compared from
    its second. Naming the raw first pair instead would accuse chapter one of
    a discrepancy that the rule never looked at.
    """
    stated_seconds = (100, 200, 300, 400, 500)
    report = _corroborated_report(
        chapters=_running_chapters((10, 100, 200, 350, 400, 500)),
        provider_chapters=ProviderChapterStructure(
            len(stated_seconds), sum(stated_seconds), stated_seconds, False
        ),
    )

    health = derive_audio_health(report)

    assert [value.kind for value in health] == [
        AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH
    ]
    stated = health[0]
    assert stated.observed == (
        "6 embedded chapters; chapter 4 runs 5 min 50 s, aligned past this "
        "recording’s first chapter"
    )
    assert stated.expected == (
        "5 chapters stated by the matched edition; chapter 3 runs 5 min"
    )


def test_an_hour_long_chapter_cut_keeps_its_seconds() -> None:
    """Chapters are compared within seconds, so a cut reads to the second.

    3,700 s and 3,725 s both round to "1 h 2 min"; stated that way, the two
    sides of a mismatch would read the same and contradict it (#1286).
    """
    stated_seconds = (3_725, 3_660, 3_540)
    report = _corroborated_report(
        chapters=_running_chapters((3_700, 3_700, 3_700)),
        provider_chapters=ProviderChapterStructure(
            len(stated_seconds), sum(stated_seconds), stated_seconds, False
        ),
    )

    (stated,) = derive_audio_health(report)

    assert stated.kind is AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH
    assert stated.observed == "3 embedded chapters; chapter 1 runs 1 h 1 min 40 s"
    assert stated.expected == (
        "3 chapters stated by the matched edition; chapter 1 runs 1 h 2 min 5 s"
    )
    # Control: the running time itself still reads in whole minutes.
    assert hours_minutes(3_700) == "1 h 2 min"


def test_an_incomplete_vector_states_nothing() -> None:
    """A partial cut proves nothing about the rest of it."""
    truncated = _corroborated_report(
        chapters=(
            AudioChapter(1, 0, 100_000, "One"),
            AudioChapter(2, 100_000, 300_000, "Two"),
        ),
        chapters_truncated=True,
    )
    absent = _corroborated_report()

    assert derive_audio_health(truncated) == ()
    assert derive_audio_health(absent) == ()


def test_retained_set_observations_project_with_their_tracks() -> None:
    """Every track-cited observation reaches the owner with its sequences.

    A gap and a disorder are statements about what each file *declared*, so the
    ordinal alone is not enough: the citation binds each ordinal to the
    sequence the manifest published for it.  The container and stream kinds the
    probe states join them under the same rule.

    ``runtime_short_of_provider`` is the one persisted kind that is not about
    the track set -- it cites a provider candidate rather than a file -- so it
    is proved separately below and excluded here.
    """
    digests = (f"{1:064x}", f"{2:064x}")
    claims = audio_local_claims()
    report = _report(
        claims,
        content_digest=audio_set_content_digest(digests),
        audio=AudioFacts(
            composition=AudioChapterComposition.PER_TRACK,
            tracks=(
                AudioTrackDigest(1, "a" * 64, digests[0], "mp3", "01.mp3", sequence=1),
                AudioTrackDigest(2, "b" * 64, digests[1], "mp3", "02.mp3", sequence=3),
            ),
            observations=tuple(
                AudioObservation(
                    kind,
                    (1, 2),
                    (
                        AudioInspectionField.ASIN
                        if kind is AudioObservationKind.ASIN_DISAGREES_ACROSS_TRACKS
                        else None
                    ),
                )
                for kind in _TRACK_CITED_KINDS
            ),
        ),
    )

    health = derive_audio_health(report)

    assert {value.kind.value for value in health} == {
        kind.value for kind in _TRACK_CITED_KINDS
    }
    assert all(value.tracks == (1, 2) for value in health)
    gap = next(
        value for value in health if value.kind is AudioHealthKind.TRACK_SEQUENCE_GAP
    )
    assert gap.cited == ("track 1 declares sequence 1", "track 2 declares sequence 3")
    asin = next(
        value
        for value in health
        if value.kind is AudioHealthKind.ASIN_DISAGREES_ACROSS_TRACKS
    )
    assert asin.cited[0] == AudioInspectionField.ASIN.value


def test_an_ebook_report_states_no_media_health() -> None:
    """Nothing derives a media statement from an item with no audio at all."""
    report = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-2", default_target_fields("Recorded work")
        ),
        file=FileFacts(0, "a" * 64, "b" * 64, "epub"),
        local_claims=(),
        local_reasons=("no_local_claims",),
        providers=(),
    )

    assert derive_audio_health(report) == ()
    with pytest.raises(AudioHealthError):
        derive_audio_health("not a report")  # type: ignore[arg-type]


@pytest.mark.parametrize("retain_runtime", (False, True))
def test_a_persisted_truncation_is_stated_once_with_runtime_precedence(
    retain_runtime: bool,
) -> None:
    """Retained informational runtime wins; genuine absence uses the record."""
    claims = audio_local_claims()
    report = _report(
        claims,
        audio=AudioFacts(
            tracks=(AudioTrackDigest(1, "a" * 64, "b" * 64, "m4b", "book.m4b"),),
            observations=(
                AudioObservation(
                    AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER,
                    candidate="audible-product-B0DEMOTED1",
                ),
            ),
        ),
        providers=(_demoted_search_lane(claims, retain_runtime=retain_runtime),),
    )

    health = derive_audio_health(report)

    assert [value.kind for value in health] == [
        AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER
    ]
    stated = health[0]
    assert stated.tracks == ()
    assert stated.cited[-1] == "audible-product-B0DEMOTED1"
    candidate = report.providers[0].candidates[0]
    assert all(
        evidence.kind is not ProviderEvidenceKind.ASIN_MARKETPLACE
        for evidence in candidate.evidence
    )
    assert recording_identity_basis(report) is None
    durations = tuple(
        claim.value for claim in candidate.claims if claim.kind is ClaimKind.DURATION
    )
    if retain_runtime:
        assert durations == (_LONG_PROVIDER_SECONDS,)
        assert stated.observed == (
            "16 h 11 min of local audio, 49 min shorter than this edition"
        )
        assert stated.expected == "17 h stated by this edition"
    else:
        assert durations == ()
        assert stated.observed == "16 h 11 min of local audio"
        assert stated.expected is not None and "did not retain" in stated.expected
    assert (
        stated.bound == AUDIO_HEALTH_BOUNDS[AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER]
    )


def test_one_candidate_short_of_this_recording_is_stated_exactly_once() -> None:
    """The precedence rule, written down and proved rather than relied on.

    Retained runtime and a preparation-time record may describe the same
    candidate. The retained evidence wins because it carries both running
    times; the persisted record must not add a duplicate statement.
    """
    report = asserted_asin_report(
        provider_duration=_LONG_PROVIDER_SECONDS, local_asin=_LOCAL_ASIN
    )
    identity = report.providers[0].candidates[0].identity
    doubled = _report(
        report.local_claims,
        audio=AudioFacts(
            tracks=(AudioTrackDigest(1, "a" * 64, "b" * 64, "m4b", "book.m4b"),),
            observations=(
                AudioObservation(
                    AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER,
                    candidate=identity,
                ),
            ),
        ),
        providers=report.providers,
    )

    health = derive_audio_health(doubled)

    assert [value.kind for value in health] == [
        AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER
    ]
    # The derived statement is the one kept: it carries both running times.
    assert health[0].expected == "17 h stated by this edition"


def test_a_persisted_truncation_without_a_candidate_states_nothing() -> None:
    """An observation naming no edition is a comparison against nothing."""
    report = _report(
        audio_local_claims(),
        audio=AudioFacts(
            tracks=(AudioTrackDigest(1, "a" * 64, "b" * 64, "m4b", "book.m4b"),),
            observations=(
                AudioObservation(AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER),
            ),
        ),
    )

    assert derive_audio_health(report) == ()


def test_two_providers_answering_about_one_edition_state_it_once() -> None:
    """One edition, one statement, however many providers named it.

    Two audiobook authorities answering about the same product retain the same
    candidate identity, and because the item carries its own ASIN both keep the
    edition-scope running time unshaped. Reading each in turn would state the
    same truncation twice about one edition, which an owner cannot tell apart
    from two separate findings.
    """
    claims = (*audio_local_claims(), _asin_claim(_LOCAL_ASIN))
    providers = tuple(
        sorted(
            (
                _retained_asin_lane(claims, "audnexus"),
                _retained_asin_lane(claims, "catalogue"),
            ),
            key=lambda value: value.provider,
        )
    )
    report = _report(claims, audio=_single_track(), providers=providers)

    assert {
        candidate.identity
        for observation in report.providers
        for candidate in observation.candidates
    } == {"audible-product-B0SYNE7P1K"}

    health = derive_audio_health(report)

    assert [value.kind for value in health] == [
        AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER
    ]
    assert health[0].cited[-1] == "audible-product-B0SYNE7P1K"


def test_a_retained_running_time_decides_the_edition_a_record_also_names() -> None:
    """Evidence the report still holds outranks a record of evidence it lost.

    Two authorities answered about one edition. One answer survived
    publication with its running time and puts this recording inside the band;
    the other was demoted before publication and left only preparation's
    record behind. Reading the record anyway would tell the owner that the
    edition their report can still be checked against is an hour longer than
    this recording, on the authority of a number the report no longer has.
    """
    claims = (*audio_local_claims(), _asin_claim(_LOCAL_ASIN))
    providers = tuple(
        sorted(
            (
                _retained_asin_lane(claims, "audnexus", f"{_LOCAL_SECONDS}.000"),
                _retained_asin_lane(claims, "catalogue", f"{_LOCAL_SECONDS + 30}.000"),
            ),
            key=lambda value: value.provider,
        )
    )
    report = _report(
        claims,
        audio=AudioFacts(
            tracks=(AudioTrackDigest(1, "a" * 64, "b" * 64, "m4b", "book.m4b"),),
            observations=(
                AudioObservation(
                    AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER,
                    candidate="audible-product-B0SYNE7P1K",
                ),
            ),
        ),
        providers=providers,
    )

    assert {
        candidate.identity
        for observation in report.providers
        for candidate in observation.candidates
    } == {"audible-product-B0SYNE7P1K"}

    assert derive_audio_health(report) == ()


def test_a_persisted_truncation_states_no_local_runtime_it_does_not_have() -> None:
    """The record survives an item that states no single running time of its own.

    Preparation made the comparison when this recording still stated one
    running time; what the published report holds may be nothing comparable at
    all -- two tracks disagreeing, or a total past the domain's ceiling. The
    statement is still true and is still made, and it says nothing about a
    local running time rather than inventing one.
    """
    claims = audio_local_claims(duration=None)
    report = _report(
        claims,
        audio=AudioFacts(
            tracks=(AudioTrackDigest(1, "a" * 64, "b" * 64, "m4b", "book.m4b"),),
            observations=(
                AudioObservation(
                    AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER,
                    candidate="audible-product-B0DEMOTED1",
                ),
            ),
        ),
        providers=(_demoted_search_lane(claims, retain_runtime=False),),
    )

    health = derive_audio_health(report)

    assert [value.kind for value in health] == [
        AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER
    ]
    assert health[0].cited == ("audible-product-B0DEMOTED1",)
    assert health[0].observed is None
    assert health[0].expected is not None and "did not retain" in health[0].expected


def test_runtime_reads_in_hours_and_minutes_and_states_the_difference() -> None:
    """A running time reads as the owner reads a clock, never as seconds (#1286).

    30,846 s against 31,680 s is 834 s apart, far outside the 90 s band: it
    is stated, and the difference is the one between the two times as shown.
    """
    from mechanical_librarian.domain.audio_health import _shown_seconds, hours_minutes

    assert hours_minutes(30_846) == "8 h 34 min"
    assert hours_minutes(31_680) == "8 h 48 min"
    assert hours_minutes(_shown_seconds(31_680) - _shown_seconds(30_846)) == "14 min"
    assert hours_minutes(90) == "1 min 30 s"
    assert hours_minutes(45) == "45 s"
    assert hours_minutes(0) == "0 s"
    assert hours_minutes(7_200) == "2 h"
    assert AUDIO_HEALTH_BOUNDS[AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER] == (
        "A complete recording runs within 1 min 30 s of the edition’s stated "
        "running time."
    )

    def stated(provider_seconds: int) -> list[str | None]:
        report = asserted_asin_report(
            provider_duration=f"{provider_seconds}.000", local_asin=_LOCAL_ASIN
        )
        return [value.observed for value in derive_audio_health(report)]

    assert stated(_LOCAL_SECONDS + 834) == [
        "16 h 11 min of local audio, 14 min shorter than this edition"
    ]
    # Negative control: a recording within the band is not short of it.
    assert stated(_LOCAL_SECONDS + 90) == []
    for value in stated(_LOCAL_SECONDS + 834):
        assert value is not None and "seconds" not in value


@pytest.mark.parametrize(
    ("kind", "bound"),
    (
        (
            AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH,
            "The embedded chapter lengths match the edition’s, allowing one "
            "skipped chapter at each end.",
        ),
        (
            AudioHealthKind.RUNTIME_SHORT_OF_EVERY_EDITION,
            "A complete recording runs within 10 min or 10% of at least one "
            "edition’s stated running time.",
        ),
        (
            AudioHealthKind.RUNTIME_LONGER_THAN_EVERY_EDITION,
            "A complete recording runs within 10 min or 10% of at least one "
            "edition’s stated running time.",
        ),
        (AudioHealthKind.TRACK_SEQUENCE_GAP, "The track numbers run without a gap."),
        (
            AudioHealthKind.TRACK_SEQUENCE_DISORDER,
            "The track numbers rise in file order.",
        ),
        (
            AudioHealthKind.TAG_DISAGREES_ACROSS_TRACKS,
            "All files of a book give the same value for each tag.",
        ),
        (
            AudioHealthKind.ASIN_DISAGREES_ACROSS_TRACKS,
            "All files of a book give the same ASIN.",
        ),
        (
            AudioHealthKind.CONTAINER_UNEXPECTED,
            "Each file’s container matches its file extension.",
        ),
        (
            AudioHealthKind.DURATION_UNSTATED,
            "Each file’s container states the running time of what it holds.",
        ),
        (AudioHealthKind.STREAM_ENCRYPTED, "No file is protected by DRM."),
        (
            AudioHealthKind.MEDIA_UNREADABLE,
            "Every file opens and reads within Mechanical Librarian’s limits.",
        ),
    ),
)
def test_each_rule_reads_in_the_owners_words(kind: AudioHealthKind, bound: str) -> None:
    """The rule line is what the owner reads under each observation (#1765)."""
    assert AUDIO_HEALTH_BOUNDS[kind] == bound


def test_the_rules_use_one_apostrophe() -> None:
    """One apostrophe style across the table, the typographic one (#1765)."""
    assert not [bound for bound in AUDIO_HEALTH_BOUNDS.values() if "'" in bound]
    assert AUDIO_HEALTH_BOUNDS[AudioHealthKind.CODEC_UNEXPECTED].startswith(
        "Each file’s audio stream is "
    )


def _read_document(report: MetadataReport) -> tuple[AudioHealthObservation, ...]:
    document = json.loads(report.to_json())
    return document_audio_health(
        None if document["audio"] is None else json.dumps(document["audio"]),
        json.dumps(document["local"]["claims"]),
        json.dumps(document["providers"]),
    )


def _two_running_times() -> MetadataReport:
    """An edition stating two running times states none that can be compared."""
    claims = audio_local_claims()
    candidate = audiobook_candidate(claims, duration=_LONG_PROVIDER_SECONDS)
    second = ProviderClaim.create(
        provider="catalogue",
        candidate=candidate.identity,
        kind=ClaimKind.DURATION,
        value="73000.000",
        state=FieldState.VALID,
        scope=ClaimScope.EDITION,
        applicability="not_applicable",
        raw_order=max(claim.raw_order for claim in candidate.claims) + 1,
    )
    lane = manual_audiobook_observation(
        "catalogue",
        "audible_catalog",
        replace(candidate, claims=(*candidate.claims, second)),
    )
    report = _report(
        claims, audio=_single_track(), providers=(recorded_dispatch(lane),)
    )
    (retained,) = report.providers[0].candidates
    assert [claim.kind for claim in retained.claims].count(ClaimKind.DURATION) == 2
    return report


def _cover_only_lane() -> MetadataReport:
    """A cover-only authority's running time accuses nothing (#1779)."""
    claims = audio_local_claims()
    lane = manual_audiobook_observation(
        "store",
        "itunes_search",
        audiobook_candidate(claims, duration=_LONG_PROVIDER_SECONDS, provider="store"),
    )
    return _report(claims, audio=_single_track(), providers=(recorded_dispatch(lane),))


def _persisted_short() -> MetadataReport:
    claims = audio_local_claims()
    return _report(
        claims,
        audio=replace(
            _single_track(),
            observations=(
                AudioObservation(
                    AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER,
                    candidate="audible-product-B0DEMOTED1",
                ),
            ),
        ),
        providers=(_demoted_search_lane(claims, retain_runtime=False),),
    )


_EVERY = {
    AudioHealthKind.RUNTIME_SHORT_OF_EVERY_EDITION,
    AudioHealthKind.RUNTIME_LONGER_THAN_EVERY_EDITION,
}


def _stated_by(
    local: str | None, *stated: tuple[tuple[str, ...], str | None]
) -> MetadataReport:
    """A recording beside candidates, each its ASINs and its running time.

    Each comes from a source of its own, which names it under an identity of
    its own whatever ASINs it states, as Audible, Audnexus and AudioSilo do.
    """
    claims = audio_local_claims(local)
    providers = []
    for number, (asins, duration) in enumerate(stated, 1):
        provider = f"source-{number}"
        candidate = audiobook_candidate(
            claims,
            identity=f"{provider}-product",
            asin=asins[0],
            duration=duration or "1.000",
            provider=provider,
        )
        kept = tuple(
            claim
            for claim in candidate.claims
            if duration is not None or claim.kind is not ClaimKind.DURATION
        )
        siblings = tuple(
            ProviderClaim.create(
                provider=provider,
                candidate=candidate.identity,
                kind=ClaimKind.ASIN,
                value=asin,
                state=FieldState.VALID,
                scope=ClaimScope.EDITION,
                applicability="not_applicable",
                raw_order=len(candidate.claims) + order,
            )
            for order, asin in enumerate(asins[1:])
        )
        providers.append(
            recorded_dispatch(
                manual_audiobook_observation(
                    provider,
                    "audible_catalog",
                    replace(candidate, claims=(*kept, *siblings)),
                )
            )
        )
    return _report(claims, audio=_single_track(), providers=tuple(providers))


def _every_edition(report: MetadataReport) -> list[AudioHealthObservation]:
    """What both readers state about every edition, which has to be the same."""
    derived = derive_audio_health(report)
    assert _read_document(report) == derived
    return [value for value in derived if value.kind in _EVERY]


_A, _B, _C = ("B0EDITIONA",), ("B0EDITIONB",), ("B0EDITIONC",)
_SHORTER = AudioHealthKind.RUNTIME_SHORT_OF_EVERY_EDITION
_LONGER = AudioHealthKind.RUNTIME_LONGER_THAN_EVERY_EDITION


@pytest.mark.parametrize(
    ("local", "stated", "kind"),
    (
        # Ten minutes decide a short recording, where a tenth is less.
        pytest.param("3601.000", ("4201.000",), _SHORTER, id="short-600s"),
        pytest.param("3602.000", ("4201.000",), None, id="short-599s"),
        pytest.param("3601.000", ("3001.000",), _LONGER, id="long-600s"),
        pytest.param("3600.000", ("3001.000",), None, id="long-599s"),
        # A tenth of the edition decides a long one, past the ten minutes.
        pytest.param("58244.000", ("64716.000",), _SHORTER, id="short-a-tenth"),
        pytest.param("58244.000", ("64715.000",), None, id="short-under-a-tenth"),
        pytest.param("58244.000", ("52949.000",), _LONGER, id="long-a-tenth"),
        pytest.param("58244.000", ("52950.000",), None, id="long-under-a-tenth"),
        # A whole minute runs up to 59 seconds past it, on the longer side only.
        pytest.param("3659.000", ("3000.000",), _LONGER, id="long-minute-600s"),
        pytest.param("3658.000", ("3000.000",), None, id="long-minute-599s"),
        pytest.param("3600.000", ("4200.000",), _SHORTER, id="short-minute-600s"),
        pytest.param("3601.000", ("4200.000",), None, id="short-minute-599s"),
        pytest.param("58244.000", ("52860.000",), _LONGER, id="long-minute-tenth"),
        pytest.param("58244.000", ("52920.000",), None, id="long-minute-under-tenth"),
        # The tenth is of the minute's last second, 12,059.
        pytest.param("13265.000", ("12000.000",), _LONGER, id="long-minute-end-tenth"),
        pytest.param("13264.000", ("12000.000",), None, id="long-minute-end-under"),
        # Every edition has to be far, and on the same side.
        pytest.param("36000.000", ("72000.000", "50400.000"), _SHORTER, id="both"),
        pytest.param("36000.000", ("72000.000", "36060.000"), None, id="one-near"),
        pytest.param("36000.000", ("72000.000", "18000.000"), None, id="between"),
        pytest.param("36000.000", ("18000.000", None), _LONGER, id="one-untimed"),
        pytest.param("36000.000", (None,), None, id="none-timed"),
        pytest.param("36000.000", (), None, id="no-edition"),
        pytest.param(None, ("72000.000",), None, id="no-local-time"),
    ),
)
def test_a_recording_far_from_every_edition_is_stated_at_the_bound(
    local: str | None, stated: tuple[str | None, ...], kind: AudioHealthKind | None
) -> None:
    """Ten minutes and a tenth of the edition's running time, both (#1343)."""
    report = _stated_by(local, *zip((_A, _B), stated, strict=False))

    assert [value.kind for value in _every_edition(report)] == (
        [] if kind is None else [kind]
    )


@pytest.mark.parametrize(
    ("stated", "observed", "expected"),
    (
        pytest.param(
            ((_A, "37080.000"),),
            "5 h 15 min of local audio, 5 h 3 min shorter than the edition",
            "10 h 18 min stated by the only edition compared",
            id="one-edition",
        ),
        pytest.param(
            ((_A, "37080.000"), (_A, "37140.000"), (_A, None)),
            "5 h 15 min of local audio, 5 h 3 min shorter than the edition",
            "10 h 18 min stated by the only edition compared",
            id="one-edition-of-three-sources",
        ),
        pytest.param(
            ((_A, "37080.000"), (_B, "37080.000"), ((*_B, *_A), "37080.000")),
            "5 h 15 min of local audio, 5 h 3 min shorter than the edition",
            "10 h 18 min stated by the only edition compared",
            id="siblings-join-two-sources",
        ),
        pytest.param(
            (((*_A, *_B), "37080.000"), (_B, "37080.000"), (_A, "37080.000")),
            "5 h 15 min of local audio, 5 h 3 min shorter than the edition",
            "10 h 18 min stated by the only edition compared",
            id="siblings-stated-first",
        ),
        pytest.param(
            ((_A, "39600.000"), (_B, "37080.000"), (_C, None)),
            "5 h 15 min of local audio, 5 h 3 min shorter than the shortest edition",
            "10 h 18 min stated by the shortest of the 2 editions compared",
            id="two-timed-editions",
        ),
        pytest.param(
            ((_A, "7200.000"), (_B, "10800.000"), (_C, "3600.000")),
            "5 h 15 min of local audio, 2 h 15 min longer than the longest edition",
            "3 h stated by the longest of the 3 editions compared",
            id="longer-than-three",
        ),
    ),
)
def test_a_far_recording_names_how_many_editions_it_was_compared_with(
    stated: tuple[tuple[tuple[str, ...], str | None], ...],
    observed: str,
    expected: str,
) -> None:
    """An edition is counted once however many sources state it.

    In the retained library every such recording had one edition, stated by up
    to three sources, so counting candidates would claim editions there are not.
    """
    report = _stated_by("18900.000", *stated)

    (value,) = _every_edition(report)
    assert (value.observed, value.expected, value.tracks) == (observed, expected, ())
    assert [name for name in value.cited if name.startswith("source-")] == [
        f"source-{number}-product"
        for number, (_, duration) in enumerate(stated, 1)
        if duration is not None
    ]
    assert value.cited[0].startswith("local_")


def test_an_edition_stating_two_running_times_is_not_compared() -> None:
    assert _every_edition(_two_running_times()) == []
    assert _every_edition(_cover_only_lane()) == []
    assert _every_edition(_persisted_short()) == []


def _short_of(report: MetadataReport) -> list[AudioHealthObservation]:
    return [
        value
        for value in derive_audio_health(report)
        if value.kind is AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER
    ]


def test_an_audio_edition_hardcover_lists_is_one_of_the_editions() -> None:
    """It is kept only when it runs as long as the file, so the far one is not
    every edition (ADR-0090). It is a witness, so the shortfall against the
    other edition is still stated."""
    far = _stated_by("58244.000", (_A, "72000.000")).providers

    def kinds(report: MetadataReport) -> set[AudioHealthKind]:
        derived = derive_audio_health(report)
        assert _read_document(report) == derived
        return {value.kind for value in derived} & {*_EVERY, *_SHORT}

    witnessed = hardcover_work_report(editions=(audio_edition(1),), providers=far)
    assert any(value.audio_editions for value in witnessed.providers)
    assert kinds(witnessed) == _SHORT
    assert kinds(hardcover_work_report(providers=far)) == {_SHORTER, *_SHORT}


def test_sources_naming_one_edition_state_a_shortfall_once() -> None:
    """Each source names a product under its own identity; the ASIN joins them."""
    one = _short_of(_stated_by("18900.000", (_A, "37140.000"), (_A, "37080.000")))
    two = _short_of(_stated_by("18900.000", (_A, "37140.000"), (_B, "37080.000")))

    (value,) = one
    assert value.expected == "10 h 18 min stated by this edition"
    assert value.cited[-2:] == ("source-1-product", "source-2-product")
    assert len(two) == 2


def test_a_source_that_finds_the_edition_within_the_band_silences_it() -> None:
    assert (
        _short_of(_stated_by("18900.000", (_A, "37140.000"), (_A, "18960.000"))) == []
    )


def test_a_record_is_not_stated_of_an_edition_another_source_settled() -> None:
    """The record names one source's identity, the running time is another's."""
    report = _stated_by(
        "18900.000", (_A, None), (_A, "18960.000"), (_B, None), (_B, None)
    )

    def recorded(*candidates: str) -> list[AudioHealthObservation]:
        assert report.audio is not None
        return _short_of(
            MetadataReport.create(
                target=report.target,
                file=report.file,
                local_claims=report.local_claims,
                local_reasons=report.local_reasons,
                providers=report.providers,
                audio=replace(
                    report.audio,
                    observations=tuple(
                        AudioObservation(
                            AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER,
                            candidate=candidate,
                        )
                        for candidate in candidates
                    ),
                ),
            )
        )

    assert recorded("source-1-product") == []
    (value,) = recorded("source-1-product", "source-3-product")
    assert value.cited[-1] == "source-3-product"
    # A second record of the same edition says nothing new.
    assert len(recorded("source-3-product", "source-4-product")) == 1


_DIVERGED = (
    AudioChapter(1, 0, 100_000, "One"),
    AudioChapter(2, 100_000, 300_000, "Two"),
)
_SHORT = {AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER}
_MISMATCH = {AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH}


@pytest.mark.parametrize(
    ("build", "kinds"),
    (
        pytest.param(admitted_audiobook_report, set(), id="admitted"),
        pytest.param(
            lambda: admitted_audiobook_report(chapters=_DIVERGED),
            _MISMATCH,
            id="admitted-diverged",
        ),
        pytest.param(corroborated_audiobook_report, set(), id="corroborated"),
        pytest.param(
            lambda: asserted_asin_report(
                provider_duration=_LONG_PROVIDER_SECONDS, local_asin=_LOCAL_ASIN
            ),
            _SHORT,
            id="asserted-asin",
        ),
        pytest.param(chapter_runtime_report, None, id="chapter-runtime"),
        pytest.param(recording_lookup_report, None, id="recording-lookup"),
        pytest.param(recording_lookup_hint_report, None, id="recording-hints"),
        pytest.param(
            synthetic_audiobook_bibliographic_report, None, id="bibliographic"
        ),
        pytest.param(
            lambda: synthetic_audiobook_isbn_reason_report("conflict"),
            None,
            id="product-lookup",
        ),
        pytest.param(
            synthetic_audiobook_original_date_report, None, id="original-date"
        ),
        pytest.param(
            lambda: numbered_audiobook_report(library="audio", item="item-1"),
            {
                AudioHealthKind.CONTAINER_UNEXPECTED,
                AudioHealthKind.TRACK_SEQUENCE_GAP,
                AudioHealthKind.TRACK_SEQUENCE_DISORDER,
            },
            id="numbered",
        ),
        pytest.param(
            Copy("copy", audio=True, format="m4b", duration="3600").report,
            set(),
            id="no-provider",
        ),
        pytest.param(band_report, None, id="band"),
        pytest.param(
            lambda: same_name_series_report("audiobook"), None, id="same-name-series"
        ),
        pytest.param(hardcover_work_report, None, id="hardcover-work"),
        pytest.param(
            lambda: audiobook_genre_report(None, ("Fantasy",)), None, id="genres"
        ),
        pytest.param(synopsis_report, None, id="synopsis"),
        pytest.param(recording_synopsis_report, None, id="recording-synopsis"),
        pytest.param(audiobook_tags_report, None, id="tags"),
        pytest.param(_two_running_times, set(), id="two-running-times"),
        pytest.param(_cover_only_lane, set(), id="cover-only"),
        pytest.param(
            lambda: _corroborated_report(chapters=_DIVERGED, chapters_truncated=True),
            set(),
            id="truncated-chapters",
        ),
        pytest.param(
            lambda: _corroborated_report(
                chapters=_DIVERGED,
                provider_chapters=ProviderChapterStructure(
                    MAX_PROVIDER_CHAPTER_DURATIONS + 1,
                    58_200,
                    (10,) * MAX_PROVIDER_CHAPTER_DURATIONS,
                    True,
                ),
            ),
            set(),
            id="truncated-edition-chapters",
        ),
        pytest.param(_persisted_short, _SHORT, id="persisted-short"),
    ),
)
def test_a_reports_document_states_what_the_report_does(
    build: Callable[[], MetadataReport], kinds: set[AudioHealthKind] | None
) -> None:
    """File health reads the document, a work's page the report (#1343).

    ``kinds`` is what the shape is here for; None where the builder is only
    one more real report the two readers have to agree about.
    """
    report = build()
    derived = derive_audio_health(report)

    assert report.audio is not None
    assert _read_document(report) == derived
    if kinds is not None:
        assert {value.kind for value in derived} == kinds


@pytest.mark.parametrize(
    ("audio", "claims", "providers"),
    (
        pytest.param("{}", "[]", "[]", id="audio-without-its-members"),
        pytest.param(None, "[]", "[]", id="no-audio"),
        pytest.param("audio", '[{"kind":"duration"}]', "[]", id="partial-claim"),
        pytest.param("audio", "[]", '[{"authority":null}]', id="partial-provider"),
        pytest.param("audio", "[]", "{", id="not-json"),
    ),
)
def test_a_document_part_that_does_not_read_is_refused(
    audio: str | None, claims: str, providers: str
) -> None:
    if audio is None:
        assert document_audio_health(audio, claims, providers) == ()
        return
    if audio == "audio":
        audio = json.dumps(json.loads(admitted_audiobook_report().to_json())["audio"])
    with pytest.raises(AudioHealthError):
        document_audio_health(audio, claims, providers)
