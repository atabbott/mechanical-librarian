"""Owner-link vocabularies, grammars, digest and anchor predicate (#1477)."""

from __future__ import annotations

from dataclasses import replace
from itertools import accumulate, pairwise

import pytest

from mechanical_librarian.domain.audio_inspection import AudioChapter
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderChapterStructure,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
    target_performance_claims,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLink,
    OwnerLinkContradiction,
    OwnerLinkError,
    OwnerLinkLookup,
    OwnerLinkScope,
    OwnerLinkState,
    OwnerLinkTarget,
    OwnerSearchContradiction,
    OwnerSearchRecord,
    OwnerSearchWork,
    WithheldScopeReason,
    link_authorities,
    link_digest,
    link_record_identity,
    link_state,
    owner_asin,
    owner_isbn,
    owner_link_anchors,
    owner_link_claim,
    owner_link_contradiction,
    owner_search_cards,
    record_identity_valid,
)
from tests.support.audiobook_reports import audio_local_claims, audiobook_candidate
from tests.support.metadata_report_doubles import single_track_audio_facts


@pytest.mark.parametrize(
    ("scope", "provider", "identity", "valid"),
    [
        pytest.param(OwnerLinkScope.WORK, "hardcover", "4321", True, id="hc-book"),
        pytest.param(
            OwnerLinkScope.WORK, "hardcover", "0123", False, id="hc-leading-zero"
        ),
        pytest.param(
            OwnerLinkScope.WORK, "open_library", "/works/OL7W", True, id="ol-work"
        ),
        pytest.param(
            OwnerLinkScope.WORK, "open_library", "/books/OL7M", True, id="ol-edition"
        ),
        pytest.param(
            OwnerLinkScope.WORK, "open_library", "/authors/OL7A", False, id="ol-author"
        ),
        pytest.param(OwnerLinkScope.WORK, "inventaire", "wd:Q42", True, id="inv-wd"),
        pytest.param(
            OwnerLinkScope.WORK, "inventaire", "inv:" + "a" * 32, True, id="inv-own"
        ),
        pytest.param(
            OwnerLinkScope.WORK,
            "inventaire",
            "isbn:9780306406157",
            False,
            id="inv-isbn",
        ),
        pytest.param(
            OwnerLinkScope.WORK, "google_books", "9780306406157", True, id="gb-isbn"
        ),
        pytest.param(
            OwnerLinkScope.WORK,
            "google_books",
            "9780306406158",
            False,
            id="gb-checksum",
        ),
        pytest.param(
            OwnerLinkScope.WORK, "audible_catalog", "B000000001", True, id="audible"
        ),
        pytest.param(
            OwnerLinkScope.EDITION, "open_library", "9780306406157", True, id="edition"
        ),
        pytest.param(
            OwnerLinkScope.EDITION,
            "audible_catalog",
            "9780306406157",
            False,
            id="edition-audible",
        ),
        pytest.param(
            OwnerLinkScope.RECORDING,
            "audible_catalog",
            "B000000001",
            True,
            id="recording",
        ),
        pytest.param(
            OwnerLinkScope.RECORDING,
            "hardcover",
            "B000000001",
            False,
            id="recording-hc",
        ),
    ],
)
def test_record_identity_grammar(
    scope: OwnerLinkScope, provider: str, identity: str, valid: bool
) -> None:
    assert record_identity_valid(scope, provider, identity) is valid


@pytest.mark.parametrize(
    ("value", "family"),
    [
        pytest.param("9780306406157", "9780306406157", id="isbn13"),
        pytest.param("0306406152", "9780306406157", id="isbn10"),
        pytest.param("080442957X", "9780804429573", id="isbn10-x"),
    ],
)
def test_owner_isbn_returns_its_family(value: str, family: str) -> None:
    assert owner_isbn(value) == family


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("978-0306406157", id="hyphen"),
        pytest.param("9780306406158", id="checksum"),
        pytest.param("X306406152", id="x-first"),
        pytest.param(" 0306406152", id="space"),
        pytest.param(9780306406157, id="number"),
        pytest.param("080442957X   ", id="padded-to-thirteen"),
    ],
)
def test_owner_isbn_refuses_rather_than_repairs(value: object) -> None:
    with pytest.raises(OwnerLinkError):
        owner_isbn(value)


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        pytest.param("B000000001", True, id="canonical"),
        pytest.param("b000000001", False, id="lower"),
        pytest.param("B00000001", False, id="short"),
    ],
)
def test_owner_asin_is_canonical_only(value: str, valid: bool) -> None:
    if valid:
        assert owner_asin(value) == value
    else:
        with pytest.raises(OwnerLinkError):
            owner_asin(value)


def test_digest_names_the_source_only_for_a_work_link() -> None:
    edition = [
        link_digest("ebook", OwnerLinkScope.EDITION, "9780306406157", provider)
        for provider in ("open_library", "hardcover")
    ]
    work = [
        link_digest("ebook", OwnerLinkScope.WORK, "9780306406157", provider)
        for provider in ("google_books", "open_library")
    ]
    assert edition[0] == edition[1]
    assert work[0] != work[1]
    assert link_digest("audiobook", OwnerLinkScope.WORK, "4321", "hardcover") != (
        link_digest("ebook", OwnerLinkScope.WORK, "4321", "hardcover")
    )


def test_every_scope_anchors_by_the_owners_choice() -> None:
    assert [owner_link_anchors(scope) for scope in OwnerLinkScope] == [True] * 3


@pytest.mark.parametrize(
    ("scope", "provider", "identity", "kind"),
    [
        pytest.param(
            OwnerLinkScope.EDITION,
            "hardcover",
            "9780306406157",
            ClaimKind.ISBN,
            id="edition",
        ),
        pytest.param(
            OwnerLinkScope.WORK,
            "google_books",
            "9780306406157",
            ClaimKind.ISBN,
            id="gb-work",
        ),
        pytest.param(
            OwnerLinkScope.RECORDING,
            "audible_catalog",
            "B000000001",
            ClaimKind.ASIN,
            id="recording",
        ),
        pytest.param(
            OwnerLinkScope.WORK,
            "audible_catalog",
            "B000000001",
            ClaimKind.ASIN,
            id="audible-work",
        ),
        pytest.param(OwnerLinkScope.WORK, "hardcover", "4321", None, id="key-lookup"),
    ],
)
def test_identifier_links_carry_a_lane_input_claim(
    scope: OwnerLinkScope, provider: str, identity: str, kind: ClaimKind | None
) -> None:
    claim = owner_link_claim(scope, provider, identity)
    assert (None if claim is None else claim.kind) is kind
    if claim is not None:
        assert claim.basis == "owner_link" and claim.canonical == identity


def test_link_lanes_go_to_the_medium_identifier_sources() -> None:
    assert link_authorities(OwnerLinkScope.RECORDING, "audible_catalog") == {
        "audible_catalog",
        "audnexus",
        "audiosilo",
    }
    assert link_authorities(OwnerLinkScope.WORK, "inventaire") == {"inventaire"}
    assert link_authorities(OwnerLinkScope.WORK, None) == frozenset()


@pytest.mark.parametrize(
    ("provider", "key", "record"),
    [
        pytest.param(
            "open_library", "/works/OL7W", "open-library-work-OL7W", id="ol-work"
        ),
        pytest.param(
            "open_library", "/books/OL7M", "open-library-edition-OL7M", id="ol-edition"
        ),
        pytest.param("inventaire", "wd:Q42", "inventaire-work-wd-Q42", id="inv-wd"),
        pytest.param(
            "inventaire",
            "inv:" + "a" * 32,
            "inventaire-work-inv-" + "a" * 32,
            id="inv-own",
        ),
    ],
)
def test_a_key_link_names_the_record_its_source_answers_with(
    provider: str, key: str, record: str
) -> None:
    lookup = OwnerLinkLookup("ebook", OwnerLinkScope.WORK, provider, key)
    assert link_record_identity(lookup) == record


@pytest.mark.parametrize(
    "display",
    [
        pytest.param({"display_title": ""}, id="empty"),
        pytest.param({"display_creators": ("a",) * 11}, id="too-many-creators"),
        pytest.param({"display_title": "x" * 513}, id="long"),
    ],
)
def test_display_snapshot_is_bounded(display: dict[str, object]) -> None:
    values: dict[str, object] = {
        "scope": OwnerLinkScope.WORK,
        "provider": "hardcover",
        "identity": "1",
        "display_title": "T",
        **display,
    }
    with pytest.raises(OwnerLinkError):
        OwnerLinkTarget(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("scope", "identity", "valid"),
    [
        (OwnerLinkScope.EDITION, "9780306406157", True),
        (OwnerLinkScope.EDITION, "0306406152", False),
        (OwnerLinkScope.RECORDING, "B00TEST001", True),
        (OwnerLinkScope.RECORDING, "b00test001", False),
        (OwnerLinkScope.WORK, "9780306406157", False),
        (OwnerLinkScope.WORK, "1", False),
    ],
)
def test_a_file_link_names_an_edition_or_recording_without_a_source(
    scope: OwnerLinkScope, identity: str, valid: bool
) -> None:
    """A file link (#1478) has no source and no snapshot, and never a work."""
    if not valid:
        with pytest.raises(OwnerLinkError):
            OwnerLinkTarget(scope, None, identity, None)
        return
    target = OwnerLinkTarget(scope, None, identity, None)
    assert target.source == "file"
    medium = "ebook" if scope is OwnerLinkScope.EDITION else "audiobook"
    link = OwnerLink("owner_link_" + "a" * 64, medium, scope, None, identity)
    assert link.source == "file"
    assert link.lookup.provider is None


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"display_title": "T"}, id="title-without-source"),
        pytest.param({"display_creators": ("A",)}, id="creators-without-source"),
        pytest.param({"provider": "open_library"}, id="source-without-title"),
    ],
)
def test_a_file_link_keeps_no_snapshot(values: dict[str, object]) -> None:
    arguments: dict[str, object] = {
        "scope": OwnerLinkScope.EDITION,
        "provider": None,
        "identity": "9780306406157",
        "display_title": None,
        **values,
    }
    with pytest.raises(OwnerLinkError):
        OwnerLinkTarget(**arguments)  # type: ignore[arg-type]


def test_a_file_link_prepares_as_a_search_link_to_the_same_record() -> None:
    """The digest a report binds ignores the source for an edition or recording."""
    for medium, scope, identity in (
        ("ebook", OwnerLinkScope.EDITION, "9780306406157"),
        ("audiobook", OwnerLinkScope.RECORDING, "B00TEST001"),
    ):
        provider = "open_library" if medium == "ebook" else "audible_catalog"
        searched = OwnerLink(
            "owner_link_" + "b" * 64, medium, scope, provider, identity
        )
        filed = OwnerLink("owner_link_" + "c" * 64, medium, scope, None, identity)
        assert (searched.source, filed.source) == ("search", "file")
        assert filed.digest == searched.digest
        # Only a search showed the owner a recording's running time (#2220).
        confirmed = scope is OwnerLinkScope.RECORDING
        assert searched.lookup.runtime_confirmed is confirmed
        assert filed.lookup == replace(searched.lookup, runtime_confirmed=False)
        assert filed.lookup.digest == searched.lookup.digest


# -- Owner search cards, eligibility and contradictions (S9, S15) ------------


def _claim(
    candidate: str,
    kind: ClaimKind,
    value: str,
    order: int,
    *,
    scope: ClaimScope = ClaimScope.WORK,
    role: str | None = None,
    applicability: str = "not_applicable",
) -> ProviderClaim:
    return ProviderClaim.create(
        provider="search",
        candidate=candidate,
        kind=kind,
        value=value,
        state=FieldState.VALID,
        scope=scope,
        applicability=applicability,
        role=role,
        raw_order=order,
    )


def _record(
    identity: str | None,
    *,
    title: str | None = "Current title",
    creators: tuple[str, ...] = ("Ada Example",),
    isbn: str | None = None,
    language: str | None = None,
    compilation: bool = False,
) -> OwnerSearchRecord:
    name = "candidate-1"
    claims = [] if title is None else [_claim(name, ClaimKind.TITLE, title, 0)]
    claims += [
        _claim(name, ClaimKind.CREATOR, value, len(claims) + index, role="author")
        for index, value in enumerate(creators)
    ]
    if language is not None:
        claims.append(_claim(name, ClaimKind.LANGUAGE, language, len(claims)))
    return OwnerSearchRecord(
        ProviderCandidate(name, name, tuple(claims)),
        identity,
        isbn,
        compilation=compilation,
    )


def _work(**changes: object) -> OwnerSearchWork:
    values: dict[str, object] = {
        "medium": "ebook",
        "title": "Current title",
        "authors": ("Ada Example",),
        "isbn": None,
        "asin": None,
        "runtime_seconds": None,
        "library_languages": (),
        "local_claims": (),
    }
    values.update(changes)
    return OwnerSearchWork(**values)  # type: ignore[arg-type]


def test_a_card_carries_text_only_and_no_identity_to_the_browser() -> None:
    (card,), dropped = owner_search_cards(
        "open_library", (_record("/works/OL7W"),), _work()
    )
    assert dropped == 0
    data = card.to_data()
    assert "/works/OL7W" not in repr(data)
    assert (data["title"], data["creators"], data["choosable"]) == (
        "Current title",
        ["Ada Example"],
        True,
    )
    assert data["preview"] is False


def test_records_outside_the_grammar_or_repeated_are_dropped_and_counted() -> None:
    records = (
        _record("/works/OL7W"),
        _record("/works/OL7W"),
        _record("/authors/OL7A"),
        _record("/works/OL8W", title=None),
    )
    cards, dropped = owner_search_cards("open_library", records, _work())
    assert [card.identity for card in cards] == ["/works/OL7W"]
    assert dropped == 3


def test_a_record_with_no_identity_is_a_card_that_cannot_be_chosen() -> None:
    (card,), _ = owner_search_cards("google_books", (_record(None),), _work())
    assert (card.choosable, card.scopes) == (False, ())
    with pytest.raises(OwnerLinkError):
        card.target(OwnerLinkScope.WORK)


@pytest.mark.parametrize(
    ("provider", "isbn", "scopes", "withheld"),
    [
        (
            "open_library",
            "9780306406157",
            (OwnerLinkScope.WORK, OwnerLinkScope.EDITION),
            (),
        ),
        (
            "open_library",
            None,
            (OwnerLinkScope.WORK,),
            ((OwnerLinkScope.EDITION, WithheldScopeReason.NO_ISBN),),
        ),
        (
            "inventaire",
            "9780306406157",
            (OwnerLinkScope.WORK, OwnerLinkScope.EDITION),
            (),
        ),
        ("audible_catalog", "9780306406157", (OwnerLinkScope.WORK,), ()),
    ],
    ids=[
        "edition-offered",
        "edition-without-isbn",
        "inventaire-edition",
        "not-an-edition-authority",
    ],
)
def test_this_edition_is_offered_only_when_the_card_names_one(
    provider: str,
    isbn: str | None,
    scopes: tuple[OwnerLinkScope, ...],
    withheld: tuple[tuple[OwnerLinkScope, WithheldScopeReason], ...],
) -> None:
    identity = {
        "open_library": "/works/OL7W",
        "inventaire": "wd:Q7",
        "audible_catalog": "B000000001",
    }[provider]
    (card,), _ = owner_search_cards(provider, (_record(identity, isbn=isbn),), _work())
    assert (card.scopes, card.withheld) == (scopes, withheld)
    if OwnerLinkScope.EDITION in scopes:
        target = card.target(OwnerLinkScope.EDITION)
        assert (target.scope, target.identity) == (OwnerLinkScope.EDITION, isbn)


@pytest.mark.parametrize(
    ("stated", "reason"),
    [
        pytest.param("Paperback", WithheldScopeReason.FORMAT_PRINT, id="print"),
        pytest.param("Audio CD", WithheldScopeReason.FORMAT_AUDIO, id="audio"),
        pytest.param("Audiobook", WithheldScopeReason.FORMAT_AUDIO, id="audiobook"),
        pytest.param("Ebook", None, id="ebook"),
    ],
)
def test_this_edition_is_withheld_for_a_stated_print_or_audio_format(
    stated: str, reason: WithheldScopeReason | None
) -> None:
    isbn = "9780306406157"
    name = "candidate-1"
    claims = (
        _claim(name, ClaimKind.TITLE, "Current title", 0),
        _claim(name, ClaimKind.CREATOR, "Ada Example", 1, role="author"),
        _claim(
            name,
            ClaimKind.ISBN,
            isbn,
            2,
            scope=ClaimScope.EDITION,
            applicability="unknown",
        ),
    )
    evidence = (
        ProviderEvidence(
            ProviderEvidenceKind.PHYSICAL_FORMAT, stated, ClaimScope.EDITION
        ),
    )
    record = OwnerSearchRecord(
        ProviderCandidate(name, name, claims, evidence), "/works/OL7W", isbn
    )
    (card,), _ = owner_search_cards("open_library", (record,), _work())
    if reason is None:
        assert (card.scopes, card.withheld) == (
            (OwnerLinkScope.WORK, OwnerLinkScope.EDITION),
            (),
        )
    else:
        assert (card.scopes, card.withheld) == (
            (OwnerLinkScope.WORK,),
            ((OwnerLinkScope.EDITION, reason),),
        )
        assert card.to_data()["withheld"] == [
            {"scope": "edition", "reason": reason.value}
        ]


def test_an_audible_card_without_a_runtime_withholds_this_recording() -> None:
    (card,), _ = owner_search_cards(
        "audible_catalog", (_record("B000000001"),), _work(medium="audiobook")
    )
    assert card.scopes == (OwnerLinkScope.WORK,)
    assert card.withheld == (
        (OwnerLinkScope.RECORDING, WithheldScopeReason.NO_RUNTIME),
    )


def test_contradictions_name_only_what_applies_with_their_values() -> None:
    record = _record(
        "/works/OL7W",
        creators=("Someone Else",),
        isbn="9780306406157",
        language="fre",
        compilation=True,
    )
    (card,), _ = owner_search_cards(
        "open_library",
        (record,),
        _work(isbn="9781861972712", library_languages=("en",)),
    )
    assert card.contradictions == (
        (
            OwnerSearchContradiction.IDENTIFIER,
            {"identifier": "isbn", "record": "9780306406157", "work": "9781861972712"},
        ),
        (OwnerSearchContradiction.COMPILATION, {}),
        (OwnerSearchContradiction.LANGUAGE, {"language": "fre"}),
        (OwnerSearchContradiction.CREATORS_DISJOINT, {}),
    )
    # A contradiction informs the confirmation; the card stays choosable.
    assert card.choosable


def _target_report(
    title: str | None, authors: tuple[str, ...] | None
) -> MetadataReport:
    fields = tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors)
        if value.destination is TargetDestination.AUTHORS and authors is not None
        else value
        for value in default_target_fields(title)
    )
    return MetadataReport.create(
        target=TargetFacts("abs", "books", "item-1", fields),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("opening_matter_title",),
        providers=(),
    )


def test_a_work_with_authors_and_no_title_keeps_its_authors() -> None:
    work = OwnerSearchWork.from_report(_target_report(None, ("Ada Example",)))
    assert (work.title, work.authors) == (None, ("Ada Example",))
    (card,), _ = owner_search_cards(
        "open_library", (_record("/works/OL7W", creators=("Someone Else",)),), work
    )
    assert (OwnerSearchContradiction.CREATORS_DISJOINT, {}) in card.contradictions


def test_a_work_credited_with_its_producer_is_searched_by_the_bare_name() -> None:
    work = OwnerSearchWork.from_report(
        _target_report("Current title", ("Ada Example - Graphic Audio",))
    )
    assert work.authors == ("Ada Example",)
    (card,), _ = owner_search_cards(
        "open_library", (_record("/works/OL7W", creators=("Ada Example",)),), work
    )
    assert (OwnerSearchContradiction.CREATORS_DISJOINT, {}) not in card.contradictions


def test_a_recording_link_to_a_reading_of_a_dramatisation_is_a_variant() -> None:
    from dataclasses import replace

    from tests.support.audiobook_reports import (
        audio_local_claims,
        audio_target_fields,
        audiobook_candidate,
    )

    dramatised = target_performance_claims(
        tuple(
            replace(field, state=TargetFieldState.VALUE, value=("Radio Drama",))
            if field.destination is TargetDestination.GENRES
            else field
            for field in audio_target_fields()
        )
    )
    claims = (*dramatised, *audio_local_claims())
    candidate = audiobook_candidate(claims)
    stated = replace(
        candidate,
        evidence=tuple(
            sorted(
                (
                    *candidate.evidence,
                    ProviderEvidence(
                        ProviderEvidenceKind.EDITION_STATEMENT,
                        "unabridged",
                        ClaimScope.EDITION,
                    ),
                ),
                key=lambda value: (value.scope.value, value.kind.value, value.value),
            )
        ),
    )

    def contradiction(value: ProviderCandidate) -> OwnerLinkContradiction | None:
        return owner_link_contradiction(
            OwnerLinkScope.RECORDING,
            value,
            link_claim=None,
            local_claims=claims,
            work_title="Ember Tide Protocol",
        )

    assert contradiction(stated) is OwnerLinkContradiction.VARIANT
    assert contradiction(candidate) is not OwnerLinkContradiction.VARIANT


def _recording(
    language: str = "en",
    statement: str = "unabridged",
    duration: str = "58200.000",
    chapters: ProviderChapterStructure | None = None,
) -> OwnerSearchRecord:
    """An Audible product in the running-time band of `audio_local_claims`."""
    asin = "B0SYNE7P1K"
    base = audiobook_candidate(
        audio_local_claims(), asin=asin, duration=duration, chapters=chapters
    )
    candidate = replace(
        base,
        claims=(
            *base.claims,
            _claim(base.identity, ClaimKind.LANGUAGE, language, len(base.claims)),
        ),
        evidence=tuple(
            sorted(
                (
                    *base.evidence,
                    ProviderEvidence(
                        ProviderEvidenceKind.EDITION_STATEMENT,
                        statement,
                        ClaimScope.EDITION,
                    ),
                ),
                key=lambda value: (value.scope.value, value.kind.value, value.value),
            )
        ),
    )
    return OwnerSearchRecord(candidate, asin)


def _recording_work(**changes: object) -> OwnerSearchWork:
    values: dict[str, object] = {
        "medium": "audiobook",
        "title": "Ember Tide Protocol",
        "authors": ("Corin Halloway",),
        "local_claims": audio_local_claims(),
        **changes,
    }
    return _work(**values)


@pytest.mark.parametrize(
    ("record", "work", "reason"),
    [
        (_recording(), {}, None),
        (
            _recording(language="fr"),
            {"library_languages": ("en",)},
            WithheldScopeReason.VARIANT,
        ),
        (
            _recording(language="fr"),
            {"echoed_languages": ("en",)},
            WithheldScopeReason.VARIANT,
        ),
        (
            _recording(statement="abridged"),
            {"title": "Ember Tide Protocol (Unabridged)"},
            WithheldScopeReason.VARIANT,
        ),
        (
            _recording(),
            {"echoed_narrators": ("Someone Else",)},
            WithheldScopeReason.NARRATORS,
        ),
    ],
    ids=[
        "agreeing",
        "language-outside-the-library",
        "language-the-record-states",
        "title-of-another-cut",
        "narrator-the-record-states",
    ],
)
def test_this_recording_is_withheld_for_what_the_works_own_record_states(
    record: OwnerSearchRecord,
    work: dict[str, object],
    reason: WithheldScopeReason | None,
) -> None:
    (card,), _ = owner_search_cards(
        "audible_catalog", (record,), _recording_work(**work)
    )
    assert card.withheld == (
        () if reason is None else ((OwnerLinkScope.RECORDING, reason),)
    )
    assert (OwnerLinkScope.RECORDING in card.scopes) is (reason is None)


@pytest.mark.parametrize(
    ("chapters_read", "withheld"),
    [
        (True, ()),
        (False, ((OwnerLinkScope.RECORDING, WithheldScopeReason.RUNTIME),)),
    ],
    ids=["chapters-explain-it", "no-chapters"],
)
def test_a_longer_recording_is_offered_only_when_its_chapters_explain_it(
    chapters_read: bool,
    withheld: tuple[tuple[OwnerLinkScope, WithheldScopeReason], ...],
) -> None:
    """An added opening and closing chapter outweigh the running time."""
    local = (7_000, 7_100, 7_200, 7_300, 7_400, 7_500, 7_600, 7_144)
    ends = tuple(accumulate(local, initial=0))
    chapters = tuple(
        AudioChapter(ordinal, start * 1000, end * 1000)
        for ordinal, (start, end) in enumerate(pairwise(ends), 1)
    )
    stated = (300, *(seconds + 2 for seconds in local), 290)
    runtime = sum(stated)
    record = _recording(
        duration=f"{runtime}.000",
        chapters=ProviderChapterStructure(len(stated), runtime, stated, False),
    )
    audio = single_track_audio_facts(chapters=chapters) if chapters_read else None
    (card,), _ = owner_search_cards(
        "audible_catalog", (record,), _recording_work(audio=audio)
    )
    assert card.withheld == withheld


def test_a_work_with_a_title_and_no_authors_keeps_its_title() -> None:
    work = OwnerSearchWork.from_report(_target_report("Current title", None))
    assert (work.title, work.authors) == ("Current title", ())


@pytest.mark.parametrize(
    ("language", "isbn", "work_isbn"),
    [
        ("eng", None, None),
        ("und", None, None),
        ("eng", "9780306406157", None),
        ("eng", "9780306406157", "9780306406157"),
    ],
    ids=["agreed", "undetermined-language", "isbn-the-work-lacks", "same-isbn"],
)
def test_a_card_that_agrees_with_the_work_states_no_contradiction(
    language: str, isbn: str | None, work_isbn: str | None
) -> None:
    (card,), _ = owner_search_cards(
        "open_library",
        (_record("/works/OL7W", isbn=isbn, language=language),),
        _work(isbn=work_isbn, library_languages=("en",)),
    )
    assert card.contradictions == ()


# -- Link state (S29) ----------------------------------------------------------

_LINK = OwnerLink(
    "owner_link_" + "0" * 64, "ebook", OwnerLinkScope.WORK, "hardcover", "4321"
)


def _facts(outcome: str, reason: str | None = None) -> OwnerLinkFacts:
    return OwnerLinkFacts("ebook", "work", "hardcover", "4321", outcome, reason=reason)


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (None, OwnerLinkState("preparing", paused=True)),
        (_facts("admitted"), OwnerLinkState("linked", paused=True)),
        (_facts("unavailable"), OwnerLinkState("waiting", retry_at=900, paused=True)),
        (
            _facts("contradicted", "format"),
            OwnerLinkState("contradicted", "format", paused=True),
        ),
        (_facts("missing"), OwnerLinkState("needs_replacing", "missing", paused=True)),
        (_facts("merged"), OwnerLinkState("needs_replacing", "merged", paused=True)),
        (
            _facts("source_disabled"),
            OwnerLinkState("needs_replacing", "source_disabled", paused=True),
        ),
        (
            _facts("medium_changed"),
            OwnerLinkState("needs_replacing", "medium_changed", paused=True),
        ),
    ],
    ids=[
        "preparing",
        "linked",
        "waiting",
        "contradicted",
        "missing",
        "merged",
        "source-disabled",
        "medium-changed",
    ],
)
def test_link_state_reads_the_reports_outcome(
    facts: OwnerLinkFacts | None, expected: OwnerLinkState
) -> None:
    assert (
        link_state(
            _LINK, facts, paused=True, preparation_failed=False, next_retry_at=900
        )
        == expected
    )


def test_a_report_for_another_link_reads_as_preparing() -> None:
    other = OwnerLinkFacts("ebook", "work", "hardcover", "9999", "admitted")
    assert link_state(
        _LINK, other, paused=False, preparation_failed=False
    ) == OwnerLinkState("preparing")


@pytest.mark.parametrize(
    "facts",
    [None, OwnerLinkFacts("ebook", "work", "hardcover", "9999", "admitted")],
    ids=["no-report", "another-link"],
)
@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
def test_a_link_no_report_read_after_a_failed_preparation_says_so(
    facts: OwnerLinkFacts | None, paused: bool
) -> None:
    # #1941: no preparation is on its way to read the link, so it is not
    # `preparing`; the paused flag still travels.
    assert link_state(
        _LINK, facts, paused=paused, preparation_failed=True
    ) == OwnerLinkState("preparation_failed", paused=paused)


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("admitted", OwnerLinkState("linked")),
        ("unavailable", OwnerLinkState("waiting")),
        ("missing", OwnerLinkState("needs_replacing", "missing")),
    ],
    ids=["linked", "waiting", "missing"],
)
def test_a_report_that_read_the_link_outlasts_a_later_failed_preparation(
    outcome: str, expected: OwnerLinkState
) -> None:
    assert (
        link_state(_LINK, _facts(outcome), paused=False, preparation_failed=True)
        == expected
    )


# Thirteen digits with a valid check digit outside 978 and 979: an EAN-13
# product code, never an ISBN (#2452).
_EAN = "1234567890128"


def test_an_ean_is_not_an_owner_isbn() -> None:
    with pytest.raises(OwnerLinkError):
        owner_isbn(_EAN)


def test_a_new_search_never_names_an_ean() -> None:
    from mechanical_librarian.domain.owner_link import OwnerSearchQuery

    with pytest.raises(OwnerLinkError):
        OwnerSearchQuery("isbn", isbn=_EAN)
    assert owner_search_cards("google_books", (_record(_EAN),), _work()) == ((), 1)
    assert owner_search_cards(
        "open_library", (_record("/works/OL7W", isbn=_EAN),), _work()
    ) == ((), 1)


@pytest.mark.parametrize(
    ("scope", "provider"),
    [
        pytest.param(OwnerLinkScope.EDITION, "open_library", id="edition"),
        pytest.param(OwnerLinkScope.EDITION, None, id="file-edition"),
        pytest.param(OwnerLinkScope.WORK, "google_books", id="gb-work"),
    ],
)
def test_a_stored_ean_link_still_reads_but_sends_no_isbn_lane(
    scope: OwnerLinkScope, provider: str | None
) -> None:
    """A link made before #2452 loads by its check digit; it asks no ISBN lane."""
    link = OwnerLink("owner_link_" + "a" * 64, "ebook", scope, provider, _EAN)
    assert link.identity == _EAN
    assert link.lookup.claim is None
    assert link.lookup.authorities == frozenset()
    assert owner_link_claim(scope, provider, _EAN) is None
    assert not record_identity_valid(scope, provider, "1234567890127")


@pytest.mark.parametrize(
    ("scope", "provider"),
    [
        pytest.param(OwnerLinkScope.EDITION, "open_library", id="search"),
        pytest.param(OwnerLinkScope.EDITION, None, id="file"),
        pytest.param(OwnerLinkScope.WORK, "google_books", id="gb-work"),
    ],
)
def test_a_stored_ean_isbn_link_needs_replacing_as_not_an_isbn(
    scope: OwnerLinkScope, provider: str | None
) -> None:
    link = OwnerLink("owner_link_" + "a" * 64, "ebook", scope, provider, _EAN)
    assert link.lookup.not_an_isbn
    facts = OwnerLinkFacts(
        "ebook",
        scope.value,
        provider if scope is OwnerLinkScope.WORK else None,
        _EAN,
        "not_an_isbn",
    )
    assert link_state(
        link, facts, paused=False, preparation_failed=False
    ) == OwnerLinkState("needs_replacing", "not_an_isbn")
