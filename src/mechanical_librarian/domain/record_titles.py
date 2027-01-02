"""What a report and its records say a book is titled and which series it is in.

The plain readings `proven_record` and `proposal_set` compare, and the one
question both ask of them: whether the edition a record describes has another
book's title (`edition_names_another_book`, #3084).
"""

from __future__ import annotations

import re
from dataclasses import replace

from mechanical_librarian.domain.main_title import (
    Memberships,
    TitleReading,
    main_titles_agree,
    name_key,
    read_title,
    titled_series_first,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    TargetDestination,
    TargetFieldState,
    TargetSeries,
    field_evidence_providers,
    report_work_identity_context,
)
from mechanical_librarian.domain.work_identity import _closed_equal
from mechanical_librarian.domain.written_form import GENERIC_SUBTITLES, title_key


def link_stands(report: MetadataReport) -> bool:
    return report.owner_link is not None and report.owner_link.stands


def target_text(report: MetadataReport, destination: TargetDestination) -> str | None:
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


def book_titles(report: MetadataReport) -> tuple[str, ...]:
    """The book's title and subtitle, or the linked work's title alone.

    While the owner's link stands, the file's own may name another book
    (ADR-0104, #2893).
    """
    if link_stands(report):
        context = report_work_identity_context(report)
        return () if context is None else (context[0],)
    return tuple(
        text
        for destination in (TargetDestination.TITLE, TargetDestination.SUBTITLE)
        if (text := target_text(report, destination)) is not None
    )


def record_texts(
    candidate: ProviderCandidate, kinds: frozenset[ClaimKind]
) -> tuple[str, ...]:
    return tuple(
        claim.value
        for claim in candidate.claims
        if claim.kind in kinds
        and claim.state is FieldState.VALID
        and type(claim.value) is str
    )


def series_memberships(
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


def series_names_alone(candidate: ProviderCandidate) -> tuple[str, ...]:
    """Each series name a record states with no position after it."""
    positioned = {name for name, _ in series_memberships(candidate)}
    return tuple(
        claim.value
        for claim in candidate.claims
        if claim.kind is ClaimKind.SERIES
        and claim.state is FieldState.VALID
        and type(claim.value) is str
        and claim.value
        and claim.value not in positioned
    )


def stated_series(report: MetadataReport) -> tuple[str, ...]:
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
                    for name in record_texts(candidate, frozenset({ClaimKind.SERIES}))
                ),
            )
        )
    )


def edition_names_another_book(
    report: MetadataReport, candidate: ProviderCandidate
) -> bool:
    """Whether a record gives its edition a title that is not this book's.

    A source can state one title for the work and one for the edition. The
    edition is this book's where any title it states is the book's or one the
    record gives the work, by `_one_books_titles`, or is only the name of a
    series the evidence gives the book ("Tide Cycle" for "The Salt Road"), as
    sources often file a volume. So a work titled in its first language beside
    an edition of this title says nothing against the book, and neither does a
    record that states no edition title.
    """
    editions, works = (
        tuple(
            claim.value
            for claim in candidate.claims
            if claim.kind is ClaimKind.TITLE
            and claim.scope is scope
            and claim.state is FieldState.VALID
            and type(claim.value) is str
        )
        for scope in (ClaimScope.EDITION, ClaimScope.WORK)
    )
    context = report_work_identity_context(report)
    if not editions or context is None:
        return False
    names = (context[0], *works)
    if any(_closed_equal(edition, name) for edition in editions for name in names):
        return False
    series_names = stated_series(report)
    series = frozenset(map(name_key, series_names))
    memberships = (
        *series_memberships(candidate),
        *((name, None) for name in series_names_alone(candidate)),
    )
    books = (
        read_title(context[0], book_titles(report)[1:]),
        *map(read_title, works),
    )
    return not any(
        (not edition.labels and name_key(" ".join(edition.main)) in series)
        or any(
            _one_books_titles(book, edition, series_names, memberships)
            for book in books
        )
        or any(
            titled_series_first(*pair, series)
            for name in names
            for pair in ((edition.whole, name), (name, edition.whole))
        )
        for edition in map(read_title, editions)
    )


def _one_books_titles(
    book: TitleReading,
    edition: TitleReading,
    series_names: tuple[str, ...],
    memberships: Memberships,
) -> bool:
    """Whether an edition's title is the book's with other text around it or
    other punctuation: "The Glass Harbour: A Novel", "Glass Harbour: Stories"."""
    return _words(book) == _words(edition) or main_titles_agree(
        _without_generic_subtitle(book),
        _without_generic_subtitle(edition),
        memberships=memberships,
        series_names=series_names,
        book_subtitle_needed=False,
        for_series=False,
    )


def _words(title: TitleReading) -> tuple[str, ...]:
    """Every word of a title but a leading article."""
    words = tuple(re.findall(r"\w+", title_key(title.whole)))
    return words[1:] if title.article and words[:1] == (title.article,) else words


def _without_generic_subtitle(title: TitleReading) -> TitleReading:
    return replace(
        title,
        labels=tuple(
            label
            for label in title.labels
            if title_key(label.text) not in GENERIC_SUBTITLES
        ),
    )
