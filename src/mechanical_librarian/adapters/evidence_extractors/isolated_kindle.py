"""Parent-side Kindle inspection: digest one file and read its header (#751).

The child reads the header through the passed descriptor. The parent digests
the whole file before the child starts and again once it has finished, so a
file replaced while it was read is refused, and turns the child's decoded
values into claims under the shared projection grammar.
"""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata

from mechanical_librarian.adapters.evidence_extractors.local_media import (
    LocalMediaError,
    LocalMediaLimitError,
    open_local_media,
    sha256_descriptor,
)
from mechanical_librarian.adapters.evidence_extractors.process import (
    run_kindle_inspector_child,
)
from mechanical_librarian.adapters.providers.visible_text import stated_description
from mechanical_librarian.application.configuration import MediaMountConfiguration
from mechanical_librarian.application.metadata_report import (
    InspectionResult,
    ItemInspectionError,
    MetadataReportError,
)
from mechanical_librarian.domain.epub_inspection import (
    DateEvent,
    DatePrecision,
    normalize_date_value,
)
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion
from mechanical_librarian.domain.kindle_inspection import (
    KINDLE_HEADER_BASIS,
    KindleHeaderLimits,
    KindleHeaderSection,
    KindleHeaderValue,
    KindleInspectionOutcome,
    KindleRecord,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FieldState,
    LocalClaim,
    ReportValueError,
    canonical_asin,
    isbn_family,
    normalize_file_title,
)

# The EPUB package's language grammar, applied to the header's language.
_LANGUAGE = re.compile(
    r"^(?:[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8}){0,7}|"
    r"[xX](?:-[A-Za-z0-9]{1,8}){1,7})$"
)
_ISBN_LABEL = re.compile(r"^(?:urn:isbn:|isbn(?:-1[03])?\s*:?)\s*", re.I)
_ISBN_SHAPE = re.compile(r"^(?:\d{9}[\dX]|\d{13})$")
_DESCRIPTION_CHARACTERS = 512
_OVERSIZED = "oversized-source-text-sha256:"


def _plain(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _claim(
    kind: ClaimKind,
    observed: str,
    canonical: str | None,
    *,
    state: FieldState | None = None,
    checksum: str = "not_applicable",
    applicability: str = "not_applicable",
    applicability_basis: str = "not_applicable",
    date_event: DateEvent | None = None,
    date_precision: DatePrecision | None = None,
) -> LocalClaim:
    return LocalClaim.create(
        kind=kind,
        observed=observed,
        canonical=canonical,
        excerpt=observed,
        applicability=applicability,
        basis=KINDLE_HEADER_BASIS,
        checksum=checksum,
        applicability_basis=applicability_basis,
        state=state
        or (FieldState.VALID if canonical is not None else FieldState.MALFORMED),
        date_event=date_event,
        date_precision=date_precision,
    )


def _description(text: str) -> LocalClaim:
    if len(text) > _DESCRIPTION_CHARACTERS:
        sentinel = _OVERSIZED + hashlib.sha256(text.encode("utf-8")).hexdigest()
        return _claim(ClaimKind.DESCRIPTION, sentinel, None, state=FieldState.OVERSIZED)
    shown = stated_description(text)
    return _claim(ClaimKind.DESCRIPTION, text, shown if type(shown) is str else None)


def _isbn(text: str) -> LocalClaim:
    compact = re.sub(r"[\s-]", "", _ISBN_LABEL.sub("", text)).upper()
    valid = (
        _ISBN_SHAPE.fullmatch(compact) is not None and isbn_family(compact) is not None
    )
    # Recorded unlabelled: the header says nothing about which edition it names.
    return _claim(
        ClaimKind.ISBN,
        text,
        compact if valid else None,
        checksum=f"valid_isbn_{len(compact)}" if valid else "invalid",
        applicability="unknown",
        applicability_basis="unlabelled",
    )


def _value_claim(value: KindleHeaderValue) -> LocalClaim | None:
    """One header value as a claim, or None when it is not stated as one."""
    text = value.text
    record = value.record
    if record in {KindleRecord.LONG_TITLE, KindleRecord.FULL_NAME}:
        canonical = normalize_file_title(text)
        return _claim(ClaimKind.TITLE, text, canonical or None)
    if record is KindleRecord.AUTHOR:
        return _claim(ClaimKind.CREATOR, text, _plain(text) or None)
    if record is KindleRecord.PUBLISHER:
        return _claim(ClaimKind.PUBLISHER, text, _plain(text) or None)
    if record is KindleRecord.DESCRIPTION:
        return _description(text)
    if record is KindleRecord.ISBN:
        return _isbn(text)
    if record is KindleRecord.PUBLISHING_DATE:
        try:
            canonical, precision = normalize_date_value(text)
        except ValueError:
            return _claim(
                ClaimKind.PUBLICATION_DATE,
                text,
                None,
                date_event=DateEvent.MANIFESTATION_PUBLICATION,
            )
        return _claim(
            ClaimKind.PUBLICATION_DATE,
            text,
            canonical,
            date_event=DateEvent.MANIFESTATION_PUBLICATION,
            date_precision=precision,
        )
    if record is KindleRecord.LANGUAGE:
        return _claim(
            ClaimKind.LANGUAGE, text, text if _LANGUAGE.fullmatch(text) else None
        )
    # An ASIN record that is not an ASIN (a converter writes its own book
    # identifier there) states nothing this product reads.
    asin = canonical_asin(text)
    return None if asin is None else _claim(ClaimKind.ASIN, text, asin)


def kindle_claims(
    values: tuple[KindleHeaderValue, ...],
) -> tuple[tuple[LocalClaim, ...], tuple[tuple[str, KindleRecord], ...]]:
    """The header's claims in record order, and the record each was read from.

    The title is the long title when one is usable, otherwise the full name.
    A value the projection grammar or its claim bound refuses is dropped
    whole; nothing is truncated or repaired.
    """
    built: list[tuple[LocalClaim, KindleRecord]] = []
    titles: list[tuple[LocalClaim, KindleRecord]] = []
    for value in values:
        try:
            claim = _value_claim(value)
        except ReportValueError:
            continue
        if claim is None:
            continue
        if claim.kind is ClaimKind.TITLE:
            if claim.state is FieldState.VALID:
                titles.append((claim, value.record))
            continue
        built.append((claim, value.record))
    title = next(
        (entry for entry in titles if entry[1] is KindleRecord.LONG_TITLE),
        next(iter(titles), None),
    )
    ordered = ([] if title is None else [title]) + built
    claims: list[LocalClaim] = []
    records: list[tuple[str, KindleRecord]] = []
    for occurrence, (claim, record) in enumerate(ordered, 1):
        numbered = LocalClaim.create(
            kind=claim.kind,
            observed=claim.observed,
            canonical=claim.canonical,
            excerpt=claim.excerpt,
            applicability=claim.applicability,
            basis=claim.basis,
            checksum=claim.checksum,
            applicability_basis=claim.applicability_basis,
            scope=claim.scope,
            state=claim.state,
            occurrence=occurrence,
            date_event=claim.date_event,
            date_precision=claim.date_precision,
        )
        claims.append(numbered)
        records.append((numbered.reference, record))
    return tuple(claims), tuple(records)


class IsolatedKindleInspector:
    """The ebook inspector for an AZW3 or MOBI primary file."""

    def inspect(
        self, mount: MediaMountConfiguration, relative_path: str, maximum_bytes: int
    ) -> InspectionResult:
        opened = None
        try:
            opened = open_local_media(mount.container_path, relative_path)
            digest = sha256_descriptor(
                opened.descriptor, opened.length, maximum=maximum_bytes
            )
            source = Fingerprint("sha256", SchemaVersion("local-file-v1"), digest)
            inspection = run_kindle_inspector_child(
                opened.descriptor, source, KindleHeaderLimits()
            )
            if not inspection.outcome.succeeded or inspection.facts is None:
                raise ItemInspectionError(inspection.outcome)
            if (
                sha256_descriptor(
                    opened.descriptor, opened.length, maximum=maximum_bytes
                )
                != digest
            ):
                raise ItemInspectionError(KindleInspectionOutcome.UNSTABLE_SOURCE)
            claims, records = kindle_claims(inspection.values)
            return InspectionResult(
                digest,
                claims,
                kindle=KindleHeaderSection(inspection.facts, records),
            )
        except MetadataReportError:
            raise
        except LocalMediaLimitError as error:
            raise ItemInspectionError(KindleInspectionOutcome.RESOURCE_LIMIT) from error
        except LocalMediaError as error:
            raise ItemInspectionError(
                KindleInspectionOutcome.UNAVAILABLE_SOURCE
            ) from error
        except OSError as error:
            raise ItemInspectionError(
                KindleInspectionOutcome.UNAVAILABLE_SOURCE
            ) from error
        except ValueError as error:
            raise ItemInspectionError(KindleInspectionOutcome.CHILD_FAILURE) from error
        finally:
            if opened is not None:
                os.close(opened.descriptor)


__all__ = ["IsolatedKindleInspector", "kindle_claims"]
