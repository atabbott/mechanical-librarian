"""One proven record: whether a source value may fill an empty field (#1311).

Automatic fills an empty series, description or genres field, and the
description adviser reads a source description, only when this module's one
check passes for the provider records that state the value (ADR-0070,
amendment 1). At least one of those records must be proven to be this book,
and none may be contradicted; a record that can be neither proven nor
contradicted, such as an Inventaire record, neither proves nor blocks, and a
record the book's own ISBN or ASIN lookup returned (`own_identifier_lookup`)
is never contradicted. A failed lookup the value depends on still abstains. A
record or title that names a part of a book, an adaptation, a translation the
book's known language does not hold, or another language refuses, and so do
two series shapes the evidence can already tell apart: one book's position
offered for a title that names a collection, and a series that only groups an
author's books. A record's own "Part N" at its own series position N is no
part, and for a series a stated language outranks the record's store.

The proof is `record_proves_book`. The title and creator comparison it rests
on is the one place a later comparison rule (#2250) changes. It also accepts
an ebook record the book's own ISBN lookup returned when only labels on the
book's title or the writing of an author's name part them
(`decorated_isbn_proof`, #2900, #2998), or when both have one main title and
the same authors (`main_title_isbn_proof`, #3075); a list of several series
keeps the strict proof. A record kept through the owner's link proves the book as
any other does (ADR-0104, #2893). While that link stands the book is the one
it names: titles are compared with the linked work's, and the file's own title,
ISBN and ASIN, which may name another book, prove and excuse nothing.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import replace
from decimal import Decimal
from functools import lru_cache
from typing import Final, Literal

from mechanical_librarian.domain.audio_inspection import AudioInspectionField
from mechanical_librarian.domain.audiobook_corroboration import (
    provider_claim_edition_asins,
)
from mechanical_librarian.domain.dropped_volume import (
    stated_number,
    volume_numbers_and_name,
)
from mechanical_librarian.domain.evidence_bounds import without_spelling_marks
from mechanical_librarian.domain.field_outcomes import language_equivalence_class
from mechanical_librarian.domain.main_title import (
    main_titles_agree,
    name_key,
    read_title,
    series_key,
    titled_series_first,
)
from mechanical_librarian.domain.metadata_report import (
    ASSERTED_ASIN_BASES,
    AUDIOBOOK_MARKETPLACE_LANGUAGES,
    ClaimKind,
    ClaimScope,
    ComparisonMethod,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    ProviderEvidenceKind,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFieldState,
    TargetSeries,
    WorkIdentityContradiction,
    canonical_asin,
    comma_inverted_name,
    creator_sequence_methods,
    discovery_lane_identity,
    echoed_target_values,
    field_evidence_providers,
    isbn_family,
    names_no_value,
    provider_candidate_has_work_identity_veto,
    provider_candidate_identity_title_claims,
    provider_candidate_work_identity_contradiction,
    report_work_identity_context,
)
from mechanical_librarian.domain.proposal_set import (
    ONE_WITNESS,
    LevelEvidence,
    names_another_book_than_the_link,
    owner_link_holds,
    provider_candidate_represents_target_series_work,
)
from mechanical_librarian.domain.work_identity import (
    WorkTitleTransformationFamily,
    band_stripped_series,
    comparison_author,
    decoration_names_volume,
    direct_work_title_election_matches,
    ebook_series_decoration,
    edition_label_holds,
    series_position_title_agrees,
    work_title_has_variant_marker,
)
from mechanical_librarian.domain.work_identity import (
    _closed_equal as _closed_title_equal,
)
from mechanical_librarian.domain.work_identity_levels import (
    creators_agree,
    omnibus_against_volume,
)
from mechanical_librarian.domain.written_form import (
    GENERIC_SUBTITLES,
    DecorationFamily,
    names_may_be_one_person,
    names_one_person,
    people_written_alike,
    title_decorations,
    title_key,
)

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
# "Part" and the number after it, read as `_PART_OF_BOOK` reads one: digits,
# a number word or a roman numeral, after a space or a hyphen. A number that
# goes on ("Part 2.5", "Part 2-3", "Part 2 of 3") is not that one part.
_PART_NUMBER: Final = re.compile(
    rf"part[\t\n\r\f\v \-\u2010\u2011]*([0-9]{{1,4}}\b|{_NUMBER_WORD})"
    r"(?:\.0+\b)?(?![\t\n\r\f\v ]*(?:[.,/&+\-\u2010-\u2014]|(?:and|of|or|to)\b)"
    rf"[\t\n\r\f\v ]*(?:[0-9]|{_NUMBER_WORD}))",
    re.IGNORECASE,
)
# The closed words a removed decoration names something other than the one
# book by, read only by the decorated-title proof (#2900): a preview, an
# extract, a bundle, or a count of novels, novellas or stories ("Two Novels", "Three Tide
# Cycle Novellas"), which `_COLLECTION` does not list.
_NOT_ONE_BOOK: Final = re.compile(
    r"\b(?:previews?|sneak[\t\n\r\f\v ]+peeks?|free[\t\n\r\f\v ]+chapters?|leseprobe"
    r"|extracts?|teasers?"
    r"|boxsets?|bundles?|(?:two|three|four|five|six|seven|eight|nine|ten|eleven"
    r"|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
    r"|twenty|[0-9]{1,3})"
    r"[\t\n\r\f\v ]+(?:[^\W\d_](?:[^\W\d_]|['\u2019\-\u2010\u2011])*[\t\n\r\f\v ]+){0,3}"
    r"(?:novels|novellas|stories)|(?:and|&)[\t\n\r\f\v ]+other"
    r"[\t\n\r\f\v ]+(?:stories|novellas))\b",
    re.IGNORECASE,
)
# The closed words a record's own title or subtitle names a translation or an
# adaptation by. An abridgement is the same work and is not refused here.
_TRANSLATION: Final = re.compile(r"\btranslat(?:ion|ions|ed|or|ors)\b", re.IGNORECASE)
_ADAPTATION: Final = re.compile(r"\badapt(?:ation|ations|ed)\b", re.IGNORECASE)
_TRANSLATION_ROLES: Final = frozenset({"translator"})
_ADAPTATION_ROLES: Final = frozenset({"adapter"})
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
# The closed words a source says "one volume of several books" by (ADR-0119,
# #3074). A trilogy's or a collection's name is no such word here: "Book Two
# of the Tide Trilogy" is one book.
_COUNT: Final = "two|three|four|five|six|seven|eight|nine|ten|[1-9][0-9]?"
_BOOK_RANGE: Final = (
    rf"\b(?:books|volumes)\s+(?:one|{_COUNT}|[ivx]{{1,4}})"
    rf"\s*(?:[-\u2013\u2014&,]|(?:and|to|through)\b)\s*(?:{_COUNT}|[ivx]{{1,4}})\b"
)
_ONE_VOLUME_WORDS: Final = (
    r"\bomnibus\b|\b(?:in|into)\s+(?:(?:this\s+)?one|a\s+single)\s+volume\b"
)
_SEVERAL_BOOKS_TITLE: Final = re.compile(
    rf"{_ONE_VOLUME_WORDS}|{_BOOK_RANGE}|\bbox(?:ed)?[ -]?sets?\b"
    r"|\b(?:first|second|last|final)\s+half\s+of\b"
    rf"|\b(?:{_COUNT})(?:\s+(?:complete\s+)?(?:books|novels|novellas)\s+in\s+"
    r"|-in-)(?:one|1)\b(?!\s+(?!volume|book|edition|collection|bundle)\w)",
    re.IGNORECASE,
)
# In a description the words count only beside the books they join, in one
# sentence: "the first two books of the quartet in one volume".
_ONE_VOLUME: Final = re.compile(
    rf"{_ONE_VOLUME_WORDS}|\bsingle\s+volume\b(?!\s+(?:novel|novella|story)\b)"
    r"|\b(?:one|single)-volume\s+(?:edition|collection)\b",
    re.IGNORECASE,
)
_ITS_BOOKS: Final = re.compile(
    rf"\b(?:both|all|{_COUNT})\s+(?:[\w'\u2019-]+\s+){{0,3}}"
    rf"(?:books|novels|novellas|volumes|parts)\b|{_BOOK_RANGE}"
    r"|\b(?:duology|trilogy|quartet|tetralogy)\b",
    re.IGNORECASE,
)
# A source may wrap a sentence over lines, so only an empty line ends one alone.
_SENTENCE_END: Final = re.compile(r"[.!?][\"'\u2019\u201d)]*\s|\n\s*\n")
# Where an ISBN claim is the file's own statement about itself, not text a page
# of the book prints (#3075).
_METADATA_BASES: Final = frozenset({"package_metadata", "kindle_header"})
# One book's position: one unsigned number, never a range or a list.
_ONE_POSITION: Final = re.compile(r"^[0-9]{1,4}(?:\.[0-9]{1,2})?$")

# The most labels a book's title may carry around the record's title (#2998).
_MAX_TITLE_LABELS: Final = 4
_COMES_OFF_FIRST: Final = frozenset(
    {
        WorkTitleTransformationFamily.BRACKET_SOURCE_TAG,
        WorkTitleTransformationFamily.EXPLICIT_IDENTIFIER,
    }
)
# The first number a label gives in digits ("2nd" and "Vol.2" too, never a
# year), and a second one listed beside it ("1 & 2", "3-4"), unless that one
# counts an edition ("3, 2nd Edition").
_LABEL_NUMBER: Final = re.compile(
    r"(?<!\d)(?<!\d\.)([0-9]{1,3}(?:\.[0-9]{1,2})?)(?:st|nd|rd|th)?(?!\w)"
    r"(?:\s*(?:[&+,;/\-\u2010-\u2015\u2212]|(?:and|to)\b)\s*#?\s*"
    r"([0-9]{1,3})(?:(?:st|nd|rd|th)(?!\s+ed))?(?!\w))?",
    re.IGNORECASE,
)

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
    "target_work_applicability_unproved",
)


def record_proves_book(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: LevelEvidence | None = None,
    *,
    strict: bool = False,
    field: ProvenRecordField | None = None,
    main_title: bool = True,
) -> bool:
    """Whether one record is proven to be this book.

    Main's strict target-work admission, then ADR-0070's ISBN-lane fallback
    (`provider_candidate_represents_target_series_work` runs both), or, on a
    wider Book matching level's projection, that level's admission. Unless
    ``strict``, an ebook record the book's own ISBN lookup returned also
    proves it when only labels part the titles and only their writing parts
    the authors' names (`decorated_isbn_proof`, #2900, #2998), or when both
    have one main title (`main_title_isbn_proof`, #3075), which reads a series
    more strictly where that is the `field` to fill and which ``main_title``
    leaves out, for a field another proof already fills. While an owner's link
    stands that gave no work to compare with, only the linked record itself is
    known to be the book, whatever the file's own identifiers name (#2893).
    """
    if (
        _link_stands(report)
        and report_work_identity_context(report) is None
        and not owner_link_holds(report, provider.provider, candidate)
    ):
        return False
    if level is not None and level.admits(provider, candidate):
        return True
    return candidate in provider.candidates and (
        provider_candidate_represents_target_series_work(report, provider, candidate)
        or (
            not strict
            and (
                decorated_isbn_proof(report, provider, candidate)
                or (
                    main_title
                    and main_title_isbn_proof(
                        report, provider, candidate, for_series=field == "series"
                    )
                )
            )
        )
    )


def _own_isbn_lanes(
    report: MetadataReport, provider: ProviderObservation, candidate: ProviderCandidate
) -> tuple[ProviderLaneObservation, ...]:
    """The book's own ISBN lookups that returned this record."""
    return tuple(
        lane
        for lane in provider.lanes
        if lane.kind is ProviderQueryKind.ISBN
        and lane.status is ProviderStatus.CANDIDATES
        and any(
            member.edition_identity == candidate.identity
            and member.work_identity == candidate.work_identity
            for member in lane.candidates
        )
        and _own_isbn_lane(report, lane, candidate)
    )


def decorated_isbn_proof(
    report: MetadataReport, provider: ProviderObservation, candidate: ProviderCandidate
) -> bool:
    """Whether a title or author written another way still names the book its
    own ISBN found (#2900, #2998).

    An ebook record the book's own ISBN lookup returned
    (`own_identifier_lookup`, ISBN lanes only) proves the book when the
    record's title is left once up to four labels are removed from the book's
    title (`_labels_leave_title`), and the authors are the same people:
    ADR-0070's ordered creator comparison, equal creator sets with dotted
    initials folded, or the same names one to one with only initials, accents,
    word order or a middle name written differently (`names_one_person`). None
    of these proves it: an omnibus or box set against one volume; a label
    naming a part, excerpt, sample, preview, volume, collection or a count of
    novels or stories; a series label in brackets or in front that is not one
    the record states, where it states any, or gives another position; a
    record any other lookup found. Where nothing is written differently,
    main's proof decides alone. Where no label comes off, or the authors agree
    only by `names_one_person`, the lookup must have found one work.
    """
    context = report_work_identity_context(report)
    claims = provider_candidate_identity_title_claims(candidate)
    lanes = _own_isbn_lanes(report, provider, candidate)
    if (
        report.audio is not None
        or context is None
        or claims is None
        or candidate not in provider.candidates
        or not (lanes or _linked_by_identifier(report, provider, candidate))
    ):
        return False
    title, authors = context
    record_title, _, record_authors = claims
    if omnibus_against_volume(title, record_title) or omnibus_against_volume(
        record_title, title
    ):
        return False
    methods = creator_sequence_methods(record_authors, authors)
    in_order = bool(methods)
    same_title = _closed_title_equal(title, record_title)
    if (
        in_order
        and same_title
        and not (
            candidate.work_identity == "unresolved"
            and ComparisonMethod.CONSERVATIVE_COMMA_INVERSION in methods
        )
    ):
        # Nothing is written differently, so main's proof alone decides. It
        # reads "Family, Given" only on a record whose source names its work.
        return False
    agree = in_order or creators_agree(authors, record_authors)
    if not agree and not people_written_alike(
        authors, record_authors, names_one_person
    ):
        return False
    if (same_title or title_key(title) == title_key(record_title) or not agree) and any(
        member.work_identity != candidate.work_identity
        or (
            member.work_identity == "unresolved"
            and member.edition_identity != candidate.identity
        )
        for lane in lanes
        for member in lane.candidates
    ):
        # The ISBN names more than one work, or records no work joins, so a
        # looser name picks none.
        return False
    return _labels_leave_title(title, record_title, candidate)


def main_title_isbn_proof(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    *,
    for_series: bool = False,
) -> bool:
    """Whether a record the book's own ISBN found has its main title and its
    authors, however the text around the title is written (#3075).

    Wider than `decorated_isbn_proof`: text either side carries is set aside
    (`main_titles_agree`), a leading article and punctuation are not compared,
    a credited translator is none of the comparison where the record is the
    book's own language (`_translation_or_adaptation`). A record that names no
    author, only some of the book's, more, or one by an initial proves the
    book only beside another record of the same ISBN that proves it with the
    authors named. Every other record the lookup returned must be of the same
    work: this ISBN alone, the same main title, nobody else's name. No other
    source's record of the ISBN may name another book (`_names_another_book`).

    An ISBN printed on a page of the text may be a later book's, so there a
    subtitle or other name only the record gives refuses; one the file's own
    metadata or header states is the file's.
    """
    if not _own_isbn_main_title(report, provider, candidate, for_series=for_series):
        return False
    families = {
        lane.matched_family for lane in _own_isbn_lanes(report, provider, candidate)
    }
    same_isbn = [
        (source, other)
        for source in field_evidence_providers(report)
        for other in source.candidates
        if other is not candidate
        and any(
            lane.matched_family in families
            for lane in _own_isbn_lanes(report, source, other)
        )
    ]
    return (
        _authors_agree(report, candidate) is True
        or any(
            _authors_agree(report, other) is True
            and (
                provider_candidate_represents_target_series_work(report, source, other)
                or decorated_isbn_proof(report, source, other)
                or _own_isbn_main_title(report, source, other)
            )
            for source, other in same_isbn
        )
    ) and not any(
        _names_another_book(report, other)
        for source, other in same_isbn
        if source is not provider
    )


def _own_isbn_main_title(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    *,
    for_series: bool = False,
) -> bool:
    """`main_title_isbn_proof` on this source's own lookups: the main title
    agrees, nobody else is named, and every record returned is of one work."""
    lanes = _own_isbn_lanes(report, provider, candidate)
    if (
        report.audio is not None
        or candidate not in provider.candidates
        or not (lanes or _linked_by_identifier(report, provider, candidate))
        or not _main_title_agrees(
            report,
            candidate,
            printed=bool(lanes)
            and not any(_metadata_isbn(report, lane.matched_family) for lane in lanes),
            for_series=for_series,
        )
    ):
        return False
    held = {
        (value.identity, value.work_identity): value for value in provider.candidates
    }
    for lane in lanes:
        for member in lane.candidates:
            other = held.get((member.edition_identity, member.work_identity))
            if other is None or (
                other is not candidate
                and not (
                    "unresolved" in {other.work_identity, candidate.work_identity}
                    or other.work_identity == candidate.work_identity
                )
                or not _own_isbn_lane(report, lane, other)
                or not _main_title_agrees(
                    report, other, printed=False, for_series=False
                )
                or _authors_agree(report, other) is False
            ):
                return False
    return _authors_agree(report, candidate) is not False


def _names_another_book(report: MetadataReport, other: ProviderCandidate) -> bool:
    """Whether another source's record of the same ISBN is of another book: it
    names somebody else, or its edition's title is not this one's.

    It need not prove the book. A stated series in front of the title ("Slough
    House: Real Tigers") says nothing against it, nor does a work titled
    otherwise, as in its first language, beside an edition of this title, nor a
    series in brackets that only the book's own title gives. A title that holds
    this one with other words ("Real Tigers Omnibus") still does."""
    context = report_work_identity_context(report)
    if context is None:
        return True
    titles = frozenset(_record_texts(other, frozenset({ClaimKind.TITLE})))
    own = {
        claim.value
        for claim in other.claims
        if claim.kind is ClaimKind.TITLE
        and claim.scope is ClaimScope.EDITION
        and claim.value in titles
    } or titles
    series = frozenset(map(name_key, _stated_series(report)))
    main = f" {' '.join(read_title(context[0]).main)} "
    agree = {
        title: _main_title_agrees(
            report, other, printed=False, for_series=False, only=title
        )
        or titled_series_first(title, context[0], series)
        or titled_series_first(context[0], title, series)
        for title in titles
    }
    if any(
        title in own or main in f" {' '.join(_words(title_key(title)))} "
        for title, same in agree.items()
        if not same
    ):
        return True
    named = any(
        claim.kind is ClaimKind.CREATOR
        and claim.value is not None
        and not names_no_value(claim.value)
        for claim in other.claims
    )
    return named and _authors_agree(report, other) is False


def _metadata_isbn(report: MetadataReport, family: str | None) -> bool:
    """Whether the file's metadata or header states an ISBN of this family,
    beyond any page of the text that prints one."""
    return any(
        claim.kind is ClaimKind.ISBN
        and claim.basis in _METADATA_BASES
        and claim.canonical is not None
        and isbn_family(claim.canonical) == family
        for claim in report.local_claims
    )


def _without_translators(candidate: ProviderCandidate) -> ProviderCandidate:
    kept = tuple(
        claim
        for claim in candidate.claims
        if not (
            claim.kind is ClaimKind.CONTRIBUTOR and claim.role in _TRANSLATION_ROLES
        )
    )
    return candidate if kept == candidate.claims else replace(candidate, claims=kept)


def _main_title_agrees(
    report: MetadataReport,
    candidate: ProviderCandidate,
    *,
    printed: bool,
    for_series: bool,
    only: str | None = None,
) -> bool:
    """Whether a record is an edition of a book with this one's main title,
    by every title it states: a source may give its work and its edition one
    each. With `only`, by that title of a record that is not to prove the book,
    and without the series names in brackets the book's own title gives."""
    context = report_work_identity_context(report)
    titles = (
        frozenset(_record_texts(candidate, frozenset({ClaimKind.TITLE})))
        if only is None
        else {only}
    )
    if (
        context is None
        or not titles
        or _translation_or_adaptation(candidate, item_languages(report))
        or provider_candidate_has_work_identity_veto(_without_translators(candidate))
    ):
        return False
    book = read_title(context[0], book_titles(report)[1:])
    if only is not None:
        book = replace(
            book,
            labels=tuple(
                label
                for label in book.labels
                if not label.bracket or volume_numbers_and_name(label.text)[0]
            ),
        )
    subtitles = _record_texts(candidate, frozenset({ClaimKind.SUBTITLE}))
    records = [read_title(title, subtitles) for title in titles]
    memberships = (
        *_series_memberships(candidate),
        *((name, None) for name in _series_names(candidate)),
    )
    series_names = _stated_series(report)
    return all(
        main_titles_agree(
            book,
            record,
            memberships=memberships,
            series_names=series_names,
            book_subtitle_needed=printed,
            for_series=for_series,
        )
        for record in records
    ) and not any(
        _states_another_position(label.text, candidate)
        for title in (book, *records)
        for label in title.labels
    )


def _stated_series(report: MetadataReport) -> tuple[str, ...]:
    """Every series name a source or the library gives this book."""
    return tuple(
        dict.fromkeys(
            (
                *(
                    member.name
                    for field in report.target.fields
                    if field.destination is TargetDestination.SERIES
                    and type(field.value) is tuple
                    for member in field.value
                    if type(member) is TargetSeries
                ),
                *(
                    name
                    for provider in field_evidence_providers(report)
                    for candidate in provider.candidates
                    for name in _record_texts(candidate, frozenset({ClaimKind.SERIES}))
                ),
            )
        )
    )


def _authors_agree(report: MetadataReport, candidate: ProviderCandidate) -> bool | None:
    """Whether a record names the book's authors: True for the same people,
    None where it names none, only some of them, others beside them or one by
    an initial, and False where it names somebody else."""
    context = report_work_identity_context(report)
    if context is None:
        return False
    stated = tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR
        and claim.scope is ClaimScope.WORK
        and claim.role in {"author", None}
        and claim.state is not FieldState.ABSENT
    )
    if any(
        claim.state is not FieldState.VALID
        or claim.value is None
        or names_no_value(claim.value)
        for claim in stated
    ):
        return False
    names = tuple(claim.value for claim in stated if claim.value is not None)
    return _same_people(names, context[1])


@lru_cache(maxsize=256)
def _same_people(names: tuple[str, ...], authors: tuple[str, ...]) -> bool | None:
    """`_authors_agree` on the names alone."""
    if (
        names == authors
        or creator_sequence_methods(names, authors)
        or creators_agree(authors, names)
        or people_written_alike(authors, names, names_one_person)
    ):
        return True
    fewer, more = sorted((names, authors), key=len)
    if all(any(names_may_be_one_person(one, other) for other in more) for one in fewer):
        return None
    return False


def _labels_leave_title(
    title: str, record_title: str, candidate: ProviderCandidate
) -> bool:
    """Whether the book's title is the record's title and labels around it.

    Up to `_MAX_TITLE_LABELS` labels come off, one at a time, each allowed by
    `_without_one_label`. Only the book's own title loses labels: a record
    whose title carries them keeps main's proof (#2900). A title with a
    variant, translation, adaptation or abridgement marker never agrees here
    (ADR-0018).
    """
    if work_title_has_variant_marker(title) or work_title_has_variant_marker(
        record_title
    ):
        return False
    title = without_spelling_marks(title)
    key = title_key(record_title)

    def found(values: Iterable[str]) -> bool:
        return any(
            title_key(value) == key or _closed_title_equal(value, record_title)
            for value in values
        )

    if found((title, *_without_one_label(title, candidate))):
        return True
    # Beside a record titled as a series, a title with more than one label
    # keeps its colon text, which is the book's own title: "Tide Cycle: The
    # Salt Road (Tide Cycle Book 2)".
    series = series_key(record_title)
    words = f" {' '.join(_words(title_key(title)))} "
    keep_text = (
        series in _record_series_keys(candidate)
        or len(re.findall(rf"(?= {re.escape(series)} )", words)) > 1
    )
    left = {title}
    for _ in range(_MAX_TITLE_LABELS):
        left = {
            clean
            for value in left
            for clean in _without_one_label(
                value, candidate, stacked=True, keep_text=keep_text
            )
        }
        if found(left):
            return True
    return False


def _record_series_keys(candidate: ProviderCandidate) -> frozenset[str]:
    names = (name for name, _ in _series_memberships(candidate))
    return frozenset(map(series_key, (*names, *_series_names(candidate))))


def _without_one_label(
    title: str,
    candidate: ProviderCandidate,
    *,
    stacked: bool = False,
    keep_text: bool = False,
) -> Iterable[str]:
    """The title less each one label it may lose and still name the book.

    The labels are ADR-0067's: a bracket, the text after the last colon, an
    ISBN, a source tag, a year, or a series and number in front. On a title
    with more than one (`stacked`), colon text never gives the record's series
    another position; alone, the series field weighs that number itself. With
    `keep_text`, colon text comes off only when it says no more than "A Novel".
    """
    matches = direct_work_title_election_matches(title, ())
    for decoration in title_decorations(title, lambda _: False):
        if (
            decoration.family is DecorationFamily.ORDER_INVERTED_SERIES_PREFIX
            and not _names_no_one_book(decoration.removed)
            and _names_records_series(decoration.removed, candidate)
        ):
            yield decoration.clean_title
    head, colon, tail = (part.strip() for part in title.rpartition(":"))
    if (
        colon
        and head
        and tail
        # A bracket, source tag or ISBN after the text comes off first.
        and not tail.endswith(")")
        and not any(match.family in _COMES_OFF_FIRST for match in matches)
        and not _names_no_one_book(tail)
        and not decoration_names_volume(tail)
        and not (stacked and _states_another_position(tail, candidate))
        and (not keep_text or title_key(tail) in GENERIC_SUBTITLES)
    ):
        yield head
    for match in matches:
        label = match.preserved_component or ""
        if match.family is WorkTitleTransformationFamily.SUBTITLE_SEGMENT or (
            _names_no_one_book(label)
        ):
            continue
        if match.family not in _BRACKETED_SERIES_FAMILIES or _names_records_series(
            label, candidate
        ):
            yield match.clean_title


def _names_no_one_book(label: str) -> bool:
    return (
        _PART_OF_BOOK.search(label) is not None
        or _NOT_ONE_BOOK.search(label) is not None
    )


def _names_records_series(label: str, candidate: ProviderCandidate) -> bool:
    """Whether a series label is the record's own series, or names no volume
    where the record states none (#1499).

    A series name is compared without a leading "The" or a closing "Series"
    or "Trilogy", as series values are; a position both state must be equal.
    """
    if ebook_series_decoration(
        f"Title ({label})", _series_memberships(candidate), _series_names(candidate)
    ):
        return True
    stripped = band_stripped_series(
        WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME, f"Title ({label})"
    )
    return (
        stripped is not None
        and series_key(stripped[0]) in _record_series_keys(candidate)
        and not _states_another_position(label, candidate)
    )


def _states_another_position(label: str, candidate: ProviderCandidate) -> bool:
    """Whether a label holds the name of a series the record numbers and,
    outside that name, gives another number in digits or a list of them: "Tide
    Cycle No. 3" or "Tide Cycle 2 & 3" beside position 2."""
    text, agrees = title_key(label), []
    for name, sequence in _series_memberships(candidate):
        words = series_key(name).split()
        if (
            sequence is None
            or not words
            or not _ONE_POSITION.fullmatch(sequence.strip())
        ):
            continue
        named = r"(?<!\w)" + r"\W+".join(map(re.escape, words)) + r"(?!\w)"
        rest, found = re.subn(named, " ", text, count=1)
        number = _LABEL_NUMBER.search(rest) if found else None
        if number is not None:
            agrees.append(
                number[2] is None and Decimal(number[1]) == Decimal(sequence.strip())
            )
    return bool(agrees) and not any(agrees)


def names_collection(text: str) -> bool:
    """Whether a title or subtitle names several books."""
    return _COLLECTION.search(text) is not None


def says_several_books(title: str) -> bool:
    """Whether a title says the book is several in one volume, by the closed
    words that leave a series to the owner."""
    return names_collection(title) or _SEVERAL_BOOKS_TITLE.search(title) is not None


def holds_several_books(
    report: MetadataReport,
    records: tuple[Record, ...],
    offered: tuple[TargetSeries, ...],
    level: LevelEvidence | None,
) -> bool:
    """Whether the evidence says this book is one volume of several, while the
    offered series give it one book's number (ADR-0119, #3074).

    The book, the cited records and every other record proven to be this book
    are read, because the source that says so need not list the series.
    """
    if not any(
        _ONE_POSITION.fullmatch((member.sequence or "").strip()) for member in offered
    ):
        return False
    proven = (
        (provider, candidate)
        for provider in field_evidence_providers(report)
        for candidate in (
            provider.candidates if level is None else level.candidates(provider)
        )
        if record_proves_book(report, provider, candidate, level)
    )
    titles = [*book_titles(report)]
    descriptions = [_target_text(report, TargetDestination.DESCRIPTION)]
    for _, candidate in dict.fromkeys((*records, *proven)):
        titles.extend(_record_texts(candidate, _TITLE_KINDS))
        descriptions.extend(
            _record_texts(candidate, frozenset({ClaimKind.DESCRIPTION}))
        )
    return any(_SEVERAL_BOOKS_TITLE.search(title) for title in titles) or any(
        _ONE_VOLUME.search(sentence) and _ITS_BOOKS.search(sentence)
        for text in descriptions
        for sentence in _SENTENCE_END.split(text or "")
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


def any_failed_lookup_kind(report: MetadataReport) -> ProviderQueryKind | None:
    """The first kind of lookup of this book that failed, whatever it returned.

    A provider with no lanes counts by its own status, as in
    `failed_lookup_kind`; otherwise each of its lanes does. A value no source
    stands behind waits while one did not answer (#1347). A candidate limit is
    an answer (ADR-0102 decision 5): every later search meets it again, so a
    value that waited for it would wait for good (#2983).
    """
    kinds = sorted(
        {
            kind
            for provider in report.providers
            for kind, status in (
                [(lane.kind, lane.status) for lane in provider.lanes]
                or [(provider.query_kind, provider.status)]
            )
            if status in FAILED_LOOKUP_STATUSES
            and status is not ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        },
        key=lambda kind: (kind not in _PROVIDER_FAILURE_KINDS, kind.value),
    )
    return kinds[0] if kinds else None


def item_language_values(report: MetadataReport) -> tuple[str, ...]:
    """The languages the book's own files state.

    An `.opf` or `.nfo` language withheld as the target's echo still counts:
    this only refuses, so the target's value stands in for it (#1481).
    """
    return tuple(
        value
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
    )


def item_languages(report: MetadataReport) -> frozenset[tuple[str, str | None]]:
    """The book's own languages: its local language claims, else its library's one.

    With neither, the language is unknown and nothing is refused for it (#1315).
    """
    local = language_classes(item_language_values(report))
    if local or len(report.library_languages) != 1:
        return local
    return language_classes(report.library_languages)


def language_classes(values: Iterable[str]) -> frozenset[tuple[str, str | None]]:
    """The languages these values name, as equivalence classes."""
    return frozenset(
        language
        for value in values
        if (language := language_equivalence_class(value)) is not None
    )


def source_language_differs(
    source: ProviderCandidate,
    known: frozenset[tuple[str, str | None]],
    *,
    taxonomy: bool,
    stated_decides: bool = False,
) -> bool:
    """Whether a record is in a language other than the book's (#1317).

    A stated language decides. A record resolved in a marketplace whose
    catalogue is in none of the book's languages also differs: always for a
    taxonomy or series label, which a store files in its own language, and
    for a synopsis only when the record states no language. With
    ``stated_decides``, for a series name (#1311), a record that states one of
    the book's languages is not overridden by its marketplace.
    """
    stated = stated_languages(source)
    if not stated <= known:
        return True
    if stated_decides and stated:
        return False
    return (taxonomy or not stated) and any(
        evidence.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
        and not any(
            base in AUDIOBOOK_MARKETPLACE_LANGUAGES.get(evidence.value, ())
            for base, _ in known
        )
        for evidence in source.evidence
    )


def source_language_values(source: ProviderCandidate) -> tuple[str, ...]:
    """The languages a record states, as it writes them."""
    return tuple(
        claim.value
        for claim in source.claims
        if claim.kind is ClaimKind.LANGUAGE
        and claim.state is FieldState.VALID
        and type(claim.value) is str
    )


def stated_languages(
    source: ProviderCandidate,
) -> frozenset[tuple[str, str | None]]:
    """The languages a record states, as equivalence classes."""
    return language_classes(source_language_values(source))


def own_identifier_lookup(
    report: MetadataReport, provider: ProviderObservation, candidate: ProviderCandidate
) -> bool:
    """Whether the book's own ISBN or ASIN lookup returned this record (#1311).

    A successful lane that returned it and whose inputs are only the book's
    own identifiers: for an ISBN lane, every local ISBN claim of its matched
    family, with every ISBN the record states for its edition in that family;
    for an ASIN lane, ASIN claims read off the item itself (never the
    target's assertion or a carried admission, ADR-0061), naming the one ASIN
    the lane looked up and the record states for its edition. The lane's
    identity is recomputed from those inputs, so a title search, a feed from
    one, or a work link never counts. An edition or recording link names the
    book's own identifier, so its record counts (`_linked_by_identifier`), and
    while a link stands the file's identifier is the book's own only where the
    link names it too (`_link_shares_identifier`).
    """
    if candidate not in provider.candidates:
        return False
    if _linked_by_identifier(report, provider, candidate):
        return True
    return any(
        lane.status is ProviderStatus.CANDIDATES
        and bool(lane.input_references)
        and any(
            member.edition_identity == candidate.identity
            and member.work_identity == candidate.work_identity
            for member in lane.candidates
        )
        and (
            _own_isbn_lane(report, lane, candidate)
            if lane.kind is ProviderQueryKind.ISBN
            else lane.kind is ProviderQueryKind.ASIN
            and _own_asin_lane(report, lane, candidate)
        )
        for lane in provider.lanes
    )


def _link_stands(report: MetadataReport) -> bool:
    return report.owner_link is not None and report.owner_link.stands


def _linked_by_identifier(
    report: MetadataReport, provider: ProviderObservation, candidate: ProviderCandidate
) -> bool:
    """Whether the owner's edition or recording link was read as this record.

    As for the file's own lookup, the record must state that identifier for
    its edition, and no other edition's ISBN.
    """
    link = report.owner_link
    if (
        link is None
        or not link.stands
        or not owner_link_holds(report, provider.provider, candidate)
    ):
        return False
    if link.scope == "edition":
        return set(_edition_isbn_families(candidate)) == {isbn_family(link.identity)}
    return link.scope == "recording" and canonical_asin(
        link.identity
    ) in provider_claim_edition_asins(candidate.claims)


def _edition_isbn_families(candidate: ProviderCandidate) -> tuple[str | None, ...]:
    """The family of every ISBN a record states for its edition."""
    return tuple(
        isbn_family(claim.value)
        for claim in candidate.claims
        if claim.kind is ClaimKind.ISBN
        and claim.scope is ClaimScope.EDITION
        and claim.state is FieldState.VALID
        and type(claim.value) is str
    )


def _link_shares_identifier(report: MetadataReport, identifier: str | None) -> bool:
    """Whether the owner's link leaves this identifier of the file to the book.

    With no link standing it does. An edition link names the book's own ISBN
    and a recording link its ASIN, so the file's counts where it is the same;
    a work link names neither, and the file's may be another book's (#2893).
    """
    link = report.owner_link
    if link is None or not link.stands:
        return True
    return identifier is not None and identifier == (
        isbn_family(link.identity)
        if link.scope == "edition"
        else canonical_asin(link.identity)
        if link.scope == "recording"
        else None
    )


def _own_isbn_lane(
    report: MetadataReport, lane: ProviderLaneObservation, candidate: ProviderCandidate
) -> bool:
    family = lane.matched_family
    if family is None or not _link_shares_identifier(report, family):
        return False
    local = tuple(
        claim
        for claim in report.local_claims
        if claim.kind is ClaimKind.ISBN
        and claim.canonical is not None
        and isbn_family(claim.canonical) == family
    )
    families = _edition_isbn_families(candidate)
    return (
        bool(local)
        and lane.input_references == tuple(sorted(claim.reference for claim in local))
        and lane.identity
        == discovery_lane_identity(
            {
                "canonical_isbns": sorted(
                    {claim.canonical for claim in local if claim.canonical is not None}
                ),
                "input_references": list(lane.input_references),
                "kind": ProviderQueryKind.ISBN.value,
                "matched_family": family,
            }
        )
        and bool(families)
        and all(value == family for value in families)
    )


def _own_asin_lane(
    report: MetadataReport, lane: ProviderLaneObservation, candidate: ProviderCandidate
) -> bool:
    claims = {claim.reference: claim for claim in report.local_claims}
    asins = {
        canonical_asin(claim.canonical)
        if (claim := claims.get(reference)) is not None
        and claim.kind is ClaimKind.ASIN
        and claim.basis not in ASSERTED_ASIN_BASES
        else None
        for reference in lane.input_references
    }
    if len(asins) != 1:
        return False
    asin = next(iter(asins))
    return (
        asin is not None
        and _link_shares_identifier(report, asin)
        and asin in provider_claim_edition_asins(candidate.claims)
        and lane.identity
        == discovery_lane_identity(
            {
                "canonical_asin": asin,
                "input_references": list(lane.input_references),
                "kind": ProviderQueryKind.ASIN.value,
            }
        )
    )


def record_contradicts_book(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: LevelEvidence | None = None,
    *,
    identifier_lookups: bool = True,
) -> bool:
    """Whether a record explicitly names another work than this book (#1311).

    The work-identity contradiction, read three ways wider for an empty fill:
    a record the book's own ISBN or ASIN lookup returned never contradicts
    it; initials with or without full stops are one name ("George R R
    Martin", "George R. R. Martin"); and a book title that is only a series
    and a position ("Culture Book 8") agrees with a record whose own series
    names that series at that position, by the same authors. Without
    ``identifier_lookups`` the first is not read. A record of another book than
    the one the owner linked always contradicts it (#2936).
    """
    if names_another_book_than_the_link(report, provider, candidate):
        return True
    context = report_work_identity_context(report)
    if context is None or (
        identifier_lookups and own_identifier_lookup(report, provider, candidate)
    ):
        return False
    verdict = (
        provider_candidate_work_identity_contradiction(
            candidate, *context, fold_initials=True
        )
        if level is None
        else level.contradiction(candidate, *context)
    )
    if verdict is not WorkIdentityContradiction.EXPLICIT:
        return False
    title, authors = context
    claims = provider_candidate_identity_title_claims(candidate)
    return not (
        claims is not None
        and series_position_title_agrees(title, _series_memberships(candidate))
        and (
            bool(creator_sequence_methods(claims[2], authors))
            or creators_agree(authors, claims[2])
        )
    )


def proven_record_refusal(
    report: MetadataReport,
    records: Iterable[Record],
    field: ProvenRecordField,
    *,
    level: LevelEvidence | None = None,
    offered: tuple[TargetSeries, ...] = (),
    every: bool = False,
    main_title: bool = True,
) -> str | None:
    """Why the value these records state may not fill an empty field, or None.

    ``records`` are the provider records the value's alternative cites.
    ``offered`` is a series value's memberships. ``every`` keeps main's rule
    that every record is proven, strictly, for a list of several series
    (ADR-0119, #3074).
    """
    held = tuple(dict.fromkeys(records))
    if not held:
        return "target_work_applicability_unproved"
    failed = failed_lookup_kind(report, held)
    if failed is not None:
        prefix = "series_" if field == "series" else ""
        return f"{prefix}provider_failure_{failed.value}"
    if any(
        record_contradicts_book(report, provider, candidate, level)
        for provider, candidate in held
    ):
        return "target_work_contradicted"
    known = item_languages(report)
    if any(_translation_or_adaptation(candidate, known) for _, candidate in held):
        return "source_translation_or_adaptation"
    if known and any(
        source_language_differs(
            candidate,
            known,
            taxonomy=field in {"series", "genres"},
            stated_decides=field == "series",
        )
        for _, candidate in held
    ):
        return "candidate_language_differs"
    if _names_part_of_book(report, held):
        return "book_part_or_excerpt"
    if field == "series":
        title = (
            next(iter(book_titles(report)), None)
            if _link_stands(report)
            else _target_text(report, TargetDestination.TITLE)
        )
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
        if len(offered) == 1 and author_grouping(report, held, offered[0].name):
            return "series_author_grouping"
    proven = proof_records(
        report, held, level=level, every=every, field=field, main_title=main_title
    )
    if not proven or (every and proven != held):
        return "target_work_applicability_unproved"
    return None


def proof_records(
    report: MetadataReport,
    records: Iterable[Record],
    *,
    level: LevelEvidence | None = None,
    every: bool = False,
    field: ProvenRecordField | None = None,
    main_title: bool = True,
) -> tuple[Record, ...]:
    """The records a fill cites: each proven to be this book (#1311).

    With ``every`` (a list of several series) the proof is main's strict
    series rule, never a Book matching level's admission.
    """
    return tuple(
        (provider, candidate)
        for provider, candidate in dict.fromkeys(records)
        if record_proves_book(
            report,
            provider,
            candidate,
            None if every else level,
            strict=every,
            field=field,
            main_title=main_title,
        )
    )


_BRACKETED_SERIES_FAMILIES: Final = frozenset(
    {
        WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,
        WorkTitleTransformationFamily.PARENTHESIZED_BARE_NUMBER,
    }
)


def _series_memberships(
    candidate: ProviderCandidate,
) -> tuple[tuple[str, str | None], ...]:
    """Each series name a record states with the position right after it."""
    ordered = sorted(candidate.claims, key=lambda claim: claim.raw_order)
    return tuple(
        (
            name.value,
            sequence.value
            if sequence.state is FieldState.VALID and type(sequence.value) is str
            else None,
        )
        for name, sequence in zip(ordered, ordered[1:], strict=False)
        if name.kind is ClaimKind.SERIES
        and name.state is FieldState.VALID
        and type(name.value) is str
        and name.value
        and sequence.kind is ClaimKind.SERIES_SEQUENCE
        and sequence.raw_order == name.raw_order + 1
    )


def _series_names(candidate: ProviderCandidate) -> tuple[str, ...]:
    """Each series name a record states with no position after it."""
    positioned = {name for name, _ in _series_memberships(candidate)}
    return tuple(
        claim.value
        for claim in candidate.claims
        if claim.kind is ClaimKind.SERIES
        and claim.state is FieldState.VALID
        and type(claim.value) is str
        and claim.value
        and claim.value not in positioned
    )


def first_refusal(reasons: Iterable[str]) -> str | None:
    """The reason a field records when none of its alternatives may fill it."""
    present = set(reasons)
    return next((reason for reason in REFUSAL_PRECEDENCE if reason in present), None)


def book_titles(report: MetadataReport) -> tuple[str, ...]:
    """The book's title and subtitle, or the linked work's title alone.

    While the owner's link stands, the file's own may name another book
    (ADR-0104, #2893).
    """
    if _link_stands(report):
        context = report_work_identity_context(report)
        return () if context is None else (context[0],)
    return tuple(
        text
        for destination in (TargetDestination.TITLE, TargetDestination.SUBTITLE)
        if (text := _target_text(report, destination)) is not None
    )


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


def _translation_or_adaptation(
    candidate: ProviderCandidate, known: frozenset[tuple[str, str | None]]
) -> bool:
    """Whether a record names an adaptation, or a translation the book is not.

    An adaptation always refuses. A translation refuses unless the book's
    language is known and the record states only languages among it: an
    English edition of a translated novel is the English book (#1311).
    """

    def labelled(pattern: re.Pattern[str]) -> bool:
        return any(
            edition_label_holds(pattern, text, subtitle=kind is ClaimKind.SUBTITLE)
            for kind in _TITLE_KINDS
            for text in _record_texts(candidate, frozenset({kind}))
        )

    if any(
        claim.kind is ClaimKind.CONTRIBUTOR and claim.role in _ADAPTATION_ROLES
        for claim in candidate.claims
    ) or labelled(_ADAPTATION):
        return True
    translation = (
        any(
            claim.kind is ClaimKind.CONTRIBUTOR and claim.role in _TRANSLATION_ROLES
            for claim in candidate.claims
        )
        or any(
            evidence.kind is ProviderEvidenceKind.TRANSLATION_STATEMENT
            for evidence in candidate.evidence
        )
        or labelled(_TRANSLATION)
    )
    if not translation:
        return False
    stated = stated_languages(candidate)
    return not known or not stated or not stated <= known


def _names_part_of_book(report: MetadataReport, records: tuple[Record, ...]) -> bool:
    """Whether the book or a record names a part of a book.

    A record's own "Part N" is not a part where that record places the book
    at position N of a series it states (#1311): "Sand Part 2" is book 2.
    """
    texts = [*book_titles(report)]
    for _, candidate in records:
        positions = _series_positions(candidate)
        if any(
            _names_part(text, positions)
            for text in _record_texts(candidate, _TITLE_KINDS)
        ):
            return True
        texts.extend(
            evidence.value
            for evidence in candidate.evidence
            if evidence.kind is ProviderEvidenceKind.EDITION_STATEMENT
        )
    return any(_PART_OF_BOOK.search(text) is not None for text in texts)


def _names_part(text: str, positions: frozenset[float]) -> bool:
    for match in _PART_OF_BOOK.finditer(text):
        if match.group().casefold() != "part":
            return True
        number = _PART_NUMBER.match(text, match.start())
        if number is None or stated_number(number.group(1)) not in positions:
            return True
    return False


def _series_positions(candidate: ProviderCandidate) -> frozenset[float]:
    """The one-book positions a record states, each right after its series name."""
    ordered = sorted(candidate.claims, key=lambda claim: claim.raw_order)
    return frozenset(
        float(position)
        for name, sequence in zip(ordered, ordered[1:], strict=False)
        if name.kind is ClaimKind.SERIES
        and name.state is FieldState.VALID
        and name.value
        and sequence.kind is ClaimKind.SERIES_SEQUENCE
        and sequence.state is FieldState.VALID
        and sequence.raw_order == name.raw_order + 1
        and type(sequence.value) is str
        and _ONE_POSITION.fullmatch(position := sequence.value.strip()) is not None
    )


def _words(text: str) -> list[str]:
    """Case-folded word runs: punctuation and spacing never part a name."""
    return _WORD.findall(unicodedata.normalize("NFC", text).casefold())


_WORD: Final = re.compile(r"\w+")


def author_grouping(
    report: MetadataReport, records: tuple[Record, ...], series: str
) -> bool:
    """Whether a series name groups an author's books (ADR-0119, decision 11).

    It holds a whole author name, or it is an author's name or one word of it
    followed by "verse" or "universe" and one source alone gives it.
    """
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
    series_words = _words(series)
    key = f" {' '.join(series_words)} "
    # "The Herronverse", "Herron Universe" and "Herron's Universe" run together.
    joined = "".join(series_words[series_words[:1] == ["the"] :])
    alone = (
        len(
            {
                ONE_WITNESS.get(provider.authority or "", provider.authority)
                for provider, _ in records
            }
        )
        == 1
    )
    for name in names:
        for form in (comparison_author(name), comma_inverted_name(name)):
            if form is None:
                continue
            words = _words(form)
            # Either name order: "Ada Example" and "Example Ada".
            orders = {tuple(words), tuple(reversed(words))} if words else set()
            if any(f" {' '.join(order)} " in key for order in orders):
                return True
            if alone and any(
                joined == f"{stem}{ending}"
                for stem in {*words, *("".join(order) for order in orders)}
                for ending in ("verse", "sverse", "universe", "suniverse")
            ):
                return True
    return False


__all__ = [
    "EMPTY_TARGET_STATES",
    "FAILED_LOOKUP_STATUSES",
    "REFUSAL_PRECEDENCE",
    "ProvenRecordField",
    "any_failed_lookup_kind",
    "author_grouping",
    "book_titles",
    "decorated_isbn_proof",
    "failed_lookup_kind",
    "first_refusal",
    "holds_several_books",
    "item_languages",
    "main_title_isbn_proof",
    "names_collection",
    "says_several_books",
    "own_identifier_lookup",
    "proof_records",
    "proven_record_refusal",
    "record_contradicts_book",
    "record_proves_book",
    "source_language_differs",
]
