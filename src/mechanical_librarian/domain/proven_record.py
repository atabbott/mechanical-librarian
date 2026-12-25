"""One proven record: whether a source value may fill an empty field (#1311).

Automatic fills an empty series, description or genres field, and the
description adviser reads a source description, only when this module's one
check passes for the provider records that state the value (ADR-0070,
amendment 1). At least one of those records must be proven to be this book,
and none may be contradicted; a record that can be neither proven nor
contradicted, such as an Inventaire record, neither proves nor blocks. A failed
lookup the value depends on still abstains. A record or title that names a
part of a book, a translation or adaptation, or another language refuses, and
so do two series shapes the evidence can already tell apart: one book's
position offered for a title that names a collection, and a series that only
groups an author's books.

The proof is `record_proves_book`. The title and creator comparison it rests
on is the one place a later comparison rule (#2250) changes. A record that
reached the report only through the owner's link or its anchor
(`owner_link_reached`, #1477) proves nothing by itself: a value only such
records prove is `OWNER_LINK_ONLY`, which the rich preview hands to the
link gate citing only those records, so it is withheld and offered as on main.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Final, Literal

from mechanical_librarian.domain.audio_inspection import AudioInspectionField
from mechanical_librarian.domain.field_outcomes import language_equivalence_class
from mechanical_librarian.domain.metadata_report import (
    AUDIOBOOK_MARKETPLACE_LANGUAGES,
    ClaimKind,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFieldState,
    TargetSeries,
    WorkIdentityContradiction,
    comma_inverted_name,
    echoed_target_values,
    field_evidence_providers,
    provider_candidate_work_identity_contradiction,
    report_work_identity_context,
)
from mechanical_librarian.domain.proposal_set import (
    LevelEvidence,
    owner_link_reached,
    provider_candidate_represents_target_series_work,
)
from mechanical_librarian.domain.work_identity import comparison_author

ProvenRecordField = Literal["series", "description", "genres"]
Record = tuple[ProviderObservation, ProviderCandidate]

EMPTY_TARGET_STATES: Final = frozenset(
    {TargetFieldState.MISSING, TargetFieldState.NULL, TargetFieldState.EMPTY}
)
FAILED_LOOKUP_STATUSES: Final = frozenset(
    {
        ProviderStatus.AUTHENTICATION,
        ProviderStatus.AUTHORIZATION,
        ProviderStatus.RATE_LIMITED,
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.INCOMPLETE,
        ProviderStatus.MALFORMED,
        ProviderStatus.OVERSIZED,
        ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
        ProviderStatus.QUERY_LIMIT_EXCEEDED,
    }
)
_PROVIDER_FAILURE_KINDS: Final = frozenset(
    {ProviderQueryKind.ISBN, ProviderQueryKind.WORK, ProviderQueryKind.ASIN}
)
# The closed words a title, subtitle or edition statement names part of a
# book by: a prologue, an excerpt, a sample or one part (#1311).
# "Part" heading a hyphenated compound ("Part-Time") names no part; "Part 2",
# "Part-2", "Part-Two" and "Part-II" do: a number word or a roman numeral
# after the hyphen still names one.
_NUMBER_WORD: Final = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty"
    r"|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth"
    r"|m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})(?<=[ivxlcdm]))"
    r"\b"
)
_PART_OF_BOOK: Final = re.compile(
    r"\b(?:prologue|excerpts?|samples?|sampler"
    rf"|part(?![-\u2010\u2011](?!{_NUMBER_WORD})[^\W\d_]))\b",
    re.IGNORECASE,
)
# The closed words a record's own title or subtitle names a translation or an
# adaptation by. An abridgement is the same work and is not refused here.
_TRANSLATION_OR_ADAPTATION: Final = re.compile(
    r"\b(?:translat(?:ion|ions|ed|or|ors)|adapt(?:ation|ations|ed))\b",
    re.IGNORECASE,
)
_TRANSLATION_OR_ADAPTATION_ROLES: Final = frozenset({"translator", "adapter"})
# The closed words and book range a title names several books by: an
# omnibus, a bundle or box set, a collection or anthology, a trilogy, "Books
# 1-3". ADR-0096's collection words without "complete", which also reads
# "Complete and Unabridged" and "The Complete Guide".
_COLLECTION: Final = re.compile(
    r"\b(?:omnibus|bundle|anthology|books|collection|collected|duology|trilogy"
    r"|quartet|tetralogy|volumes|box(?:ed)?[\t\n\r\f\v -]?sets?)\b"
    r"|[0-9]{1,3}[\t\n\r\f\v ]*[-\u2013\u2014][\t\n\r\f\v ]*[0-9]{1,3}",
    re.IGNORECASE,
)
# One book's position: one unsigned number, never a range or a list.
_ONE_POSITION: Final = re.compile(r"^[0-9]{1,4}(?:\.[0-9]{1,2})?$")

# The value only records the owner's link reached prove: main's link gate
# reason, which the rich preview leaves to that gate (#1477, S26).
OWNER_LINK_ONLY: Final = "owner_link_unqualified"

# The reasons this check records, in the order a field reports the first that
# applies to any of its alternatives (`first_refusal`).
REFUSAL_PRECEDENCE: Final = (
    "series_provider_failure_isbn",
    "series_provider_failure_work",
    "series_provider_failure_asin",
    "provider_failure_isbn",
    "provider_failure_work",
    "provider_failure_asin",
    "target_work_contradicted",
    "source_translation_or_adaptation",
    "candidate_language_differs",
    "book_part_or_excerpt",
    "series_position_in_collection",
    "series_author_grouping",
    OWNER_LINK_ONLY,
    "target_work_applicability_unproved",
)


def record_proves_book(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: LevelEvidence | None = None,
) -> bool:
    """Whether one record is proven to be this book.

    Main's strict target-work admission, then ADR-0070's ISBN-lane fallback
    (`provider_candidate_represents_target_series_work` runs both), or, on a
    wider Book matching level's projection, that level's admission.
    """
    if level is not None and level.admits(provider, candidate):
        return True
    return candidate in provider.candidates and (
        provider_candidate_represents_target_series_work(report, provider, candidate)
    )


def failed_lookup_kind(
    report: MetadataReport, records: Iterable[Record]
) -> ProviderQueryKind | None:
    """The first failed lookup kind any of these records depends on (rule 3).

    A provider with no lanes counts by its own status; otherwise every lane
    whose dispatch also returned one of the records counts. The kinds sort by
    value, so the same record set always names the same kind.
    """
    held = tuple(records)
    identities = {
        (provider.provider, candidate.identity) for provider, candidate in held
    }
    providers = field_evidence_providers(report)
    dispatches = {
        (provider.provider, lane.kind, lane.input_references, lane.matched_family)
        for provider in providers
        for lane in provider.lanes
        if any(
            (provider.provider, member.edition_identity) in identities
            for member in lane.candidates
        )
    }
    kinds = sorted(
        {
            provider.query_kind
            for provider, _ in held
            if not provider.lanes
            and provider.status in FAILED_LOOKUP_STATUSES
            and provider.query_kind in _PROVIDER_FAILURE_KINDS
        }
        | {
            lane.kind
            for provider in providers
            for lane in provider.lanes
            if lane.status in FAILED_LOOKUP_STATUSES
            and (
                provider.provider,
                lane.kind,
                lane.input_references,
                lane.matched_family,
            )
            in dispatches
        },
        key=lambda kind: kind.value,
    )
    return kinds[0] if kinds else None


def item_languages(report: MetadataReport) -> frozenset[tuple[str, str | None]]:
    """The book's own languages: its local language claims, else its library's one.

    An `.opf` or `.nfo` language withheld as the target's echo still counts:
    this only refuses, so the target's value stands in for it (#1481). With
    neither, the language is unknown and nothing is refused for it (#1315).
    """
    local = frozenset(
        language
        for value in (
            *(
                claim.canonical
                for claim in report.local_claims
                if claim.kind is ClaimKind.LANGUAGE and claim.state is FieldState.VALID
            ),
            *echoed_target_values(
                report.audio, report.target.fields, AudioInspectionField.LANGUAGE
            ),
        )
        if value is not None
        and (language := language_equivalence_class(value)) is not None
    )
    if local or len(report.library_languages) != 1:
        return local
    declared = language_equivalence_class(report.library_languages[0])
    return frozenset() if declared is None else frozenset({declared})


def source_language_differs(
    source: ProviderCandidate,
    known: frozenset[tuple[str, str | None]],
    *,
    taxonomy: bool,
) -> bool:
    """Whether a record is in a language other than the book's (#1317).

    A stated language decides. A record resolved in a marketplace whose
    catalogue is in none of the book's languages also differs: always for a
    taxonomy or series label, which a store files in its own language, and
    for a synopsis only when the record states no language.
    """
    stated = {
        language
        for claim in source.claims
        if claim.kind is ClaimKind.LANGUAGE
        and claim.state is FieldState.VALID
        and type(claim.value) is str
        and (language := language_equivalence_class(claim.value)) is not None
    }
    if not stated <= known:
        return True
    return (taxonomy or not stated) and any(
        evidence.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
        and not any(
            base in AUDIOBOOK_MARKETPLACE_LANGUAGES.get(evidence.value, ())
            for base, _ in known
        )
        for evidence in source.evidence
    )


def proven_record_refusal(
    report: MetadataReport,
    records: Iterable[Record],
    field: ProvenRecordField,
    *,
    level: LevelEvidence | None = None,
    offered: tuple[TargetSeries, ...] = (),
    every: bool = False,
) -> str | None:
    """Why the value these records state may not fill an empty field, or None.

    ``records`` are the provider records the value's alternative cites.
    ``offered`` is a series value's memberships. ``every`` keeps main's rule
    that every record is proven, strictly, for a list of several series
    (#987). A record only the owner's link reached proves nothing by itself:
    beside one that does, it still counts as proven, and where only such
    records prove the value, the answer is `OWNER_LINK_ONLY`.
    """
    held = tuple(dict.fromkeys(records))
    if not held:
        return "target_work_applicability_unproved"
    failed = failed_lookup_kind(report, held)
    if failed is not None:
        prefix = "series_" if field == "series" else ""
        return f"{prefix}provider_failure_{failed.value}"
    context = report_work_identity_context(report)
    if context is not None and any(
        (
            provider_candidate_work_identity_contradiction(candidate, *context)
            if level is None
            else level.contradiction(candidate, *context)
        )
        is WorkIdentityContradiction.EXPLICIT
        for _, candidate in held
    ):
        return "target_work_contradicted"
    if any(_translation_or_adaptation(candidate) for _, candidate in held):
        return "source_translation_or_adaptation"
    known = item_languages(report)
    if known and any(
        source_language_differs(
            candidate, known, taxonomy=field in {"series", "genres"}
        )
        for _, candidate in held
    ):
        return "candidate_language_differs"
    if _names_part_of_book(report, held):
        return "book_part_or_excerpt"
    if field == "series":
        title = _target_text(report, TargetDestination.TITLE)
        if (
            title is not None
            and _COLLECTION.search(title) is not None
            and any(
                member.sequence is not None
                and _ONE_POSITION.fullmatch(member.sequence.strip()) is not None
                for member in offered
            )
        ):
            return "series_position_in_collection"
        if len(offered) == 1 and _author_grouping(report, held, offered[0].name):
            return "series_author_grouping"
    proofs = tuple(_proof(report, record, level, every) for record in held)
    if every and None in proofs:
        return "target_work_applicability_unproved"
    if "proven" in proofs:
        return None
    if "link" in proofs:
        return OWNER_LINK_ONLY
    return "target_work_applicability_unproved"


def proof_records(
    report: MetadataReport,
    records: Iterable[Record],
    *,
    level: LevelEvidence | None = None,
    every: bool = False,
    link_only: bool = False,
) -> tuple[Record, ...]:
    """The records a fill cites: each proven to be this book (#1311).

    With ``link_only``, for an `OWNER_LINK_ONLY` value, only those the owner's
    link reached, so the link gate sees the value stand on them alone.
    """
    return tuple(
        record
        for record in dict.fromkeys(records)
        if (proof := _proof(report, record, level, every)) is not None
        and (not link_only or proof == "link")
    )


def _proof(
    report: MetadataReport,
    record: Record,
    level: LevelEvidence | None,
    every: bool,
) -> Literal["proven", "link"] | None:
    """Whether a record proves the book by itself, only through the link, or not.

    With ``every`` (a list of several series) the proof is main's strict
    series rule, never a Book matching level's admission.
    """
    provider, candidate = record
    if not record_proves_book(report, provider, candidate, None if every else level):
        return None
    return (
        "proven" if owner_link_reached(report, provider, candidate) is None else "link"
    )


def first_refusal(reasons: Iterable[str]) -> str | None:
    """The reason a field records when none of its alternatives may fill it."""
    present = set(reasons)
    return next((reason for reason in REFUSAL_PRECEDENCE if reason in present), None)


def _target_text(report: MetadataReport, destination: TargetDestination) -> str | None:
    value = next(
        (
            field.value
            for field in report.target.fields
            if field.destination is destination
            and field.state is TargetFieldState.VALUE
        ),
        None,
    )
    return value if type(value) is str and value else None


def _record_texts(
    candidate: ProviderCandidate, kinds: frozenset[ClaimKind]
) -> tuple[str, ...]:
    return tuple(
        claim.value
        for claim in candidate.claims
        if claim.kind in kinds
        and claim.state is FieldState.VALID
        and type(claim.value) is str
    )


_TITLE_KINDS: Final = frozenset({ClaimKind.TITLE, ClaimKind.SUBTITLE})


def _translation_or_adaptation(candidate: ProviderCandidate) -> bool:
    return (
        any(
            claim.kind is ClaimKind.CONTRIBUTOR
            and claim.role in _TRANSLATION_OR_ADAPTATION_ROLES
            for claim in candidate.claims
        )
        or any(
            evidence.kind is ProviderEvidenceKind.TRANSLATION_STATEMENT
            for evidence in candidate.evidence
        )
        or any(
            _TRANSLATION_OR_ADAPTATION.search(text) is not None
            for text in _record_texts(candidate, _TITLE_KINDS)
        )
    )


def _names_part_of_book(report: MetadataReport, records: tuple[Record, ...]) -> bool:
    texts = [
        text
        for destination in (TargetDestination.TITLE, TargetDestination.SUBTITLE)
        if (text := _target_text(report, destination)) is not None
    ]
    for _, candidate in records:
        texts.extend(_record_texts(candidate, _TITLE_KINDS))
        texts.extend(
            evidence.value
            for evidence in candidate.evidence
            if evidence.kind is ProviderEvidenceKind.EDITION_STATEMENT
        )
    return any(_PART_OF_BOOK.search(text) is not None for text in texts)


def _words(text: str) -> list[str]:
    """Case-folded word runs: punctuation and spacing never part a name."""
    return _WORD.findall(unicodedata.normalize("NFC", text).casefold())


_WORD: Final = re.compile(r"\w+")


def _author_grouping(
    report: MetadataReport, records: tuple[Record, ...], series: str
) -> bool:
    """Whether a series name holds a whole author name (#987 tells them apart)."""
    authors = next(
        (
            field.value
            for field in report.target.fields
            if field.destination is TargetDestination.AUTHORS
            and field.state is TargetFieldState.VALUE
            and type(field.value) is tuple
        ),
        (),
    )
    names = [value for value in authors if type(value) is str]
    for _, candidate in records:
        names.extend(_record_texts(candidate, frozenset({ClaimKind.CREATOR})))
    key = f" {' '.join(_words(series))} "
    for name in names:
        for form in (comparison_author(name), comma_inverted_name(name)):
            if form is None:
                continue
            words = _words(form)
            # Either name order: "Ada Example" and "Example Ada".
            orders = {tuple(words), tuple(reversed(words))} if words else set()
            if any(f" {' '.join(order)} " in key for order in orders):
                return True
    return False


__all__ = [
    "EMPTY_TARGET_STATES",
    "FAILED_LOOKUP_STATUSES",
    "OWNER_LINK_ONLY",
    "REFUSAL_PRECEDENCE",
    "ProvenRecordField",
    "failed_lookup_kind",
    "first_refusal",
    "item_languages",
    "proof_records",
    "proven_record_refusal",
    "record_proves_book",
    "source_language_differs",
]
