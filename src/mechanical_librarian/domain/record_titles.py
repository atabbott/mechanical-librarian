"""What a report and its records say a book is titled and which series it is in.

The plain readings `proven_record` and `proposal_set` compare, and the one
question both ask of them: whether the edition a record describes has another
book's title (`edition_names_another_book`, #3084).
"""

from __future__ import annotations

import re

from mechanical_librarian.domain.main_title import (
    edition_title_agrees,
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
from mechanical_librarian.domain.written_form import title_key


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
    record gives the work (`edition_title_agrees`), or is only the name of a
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
    # The title alone: the library's authors may name no one a search can ask
    # for, and a wider Book matching level still compares them.
    book = book_titles(report)
    if not editions or not book:
        return False
    names = (book[0], *works)
    if any(_closed_equal(edition, name) for edition in editions for name in names):
        return False
    series_names = stated_series(report)
    series = {_plain_name(name) for name in series_names}
    memberships = (
        *series_memberships(candidate),
        *((name, None) for name in series_names_alone(candidate)),
    )
    return not any(
        _plain_name(edition) in series
        or any(
            edition_title_agrees(
                name,
                edition,
                subtitles=book[1:] if index == 0 else (),
                memberships=memberships,
                series_names=series_names,
            )
            for index, name in enumerate(names)
        )
        for edition in editions
    )


def _plain_name(name: str) -> tuple[str, ...]:
    """A name's words without a leading "The". "Tide Cycle Trilogy" is not
    "Tide Cycle": it may be the set."""
    words = tuple(re.findall(r"\w+", title_key(name)))
    return words[1:] if words[1:] and words[0] == "the" else words
