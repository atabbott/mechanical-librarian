"""Public, aggregate-safe F20 qualification envelope.

This module deliberately contains no candidate values or private evidence. It
pins the published F20 candidate and its exact option-level authority.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final, Mapping

# Retained wire name: SHA-256 of the canonical current authority object only.
F20_QUALIFICATION_CANDIDATE_SHA256: Final = (
    "99a158c00b299aa80e0ea2fd641d12ba38fc893bdd486b7fd4b9bd19503aa8ab"
)
F20_RICH_FIELDS: Final = (
    "subtitle",
    "series",
    "genres",
    "tags",
    "description_fill",
    "isbn_form",
    "asin",
    "explicit",
)
F20_OPTION_DISPOSITIONS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "subtitle:fill_empty": "passing_automatic",
        "subtitle:corroborated_split": "not_qualified",
        "series:primary_narrative": "passing_automatic",
        "series:source_order": "passing_automatic",
        "series:all_qualified": "passing_automatic",
        "genres:fill_empty": "passing_automatic",
        "genres:add": "passing_automatic",
        "genres:replace": "passing_automatic",
        "tags:off": "policy_only",
        "tags:fill_empty": "passing_automatic",
        "tags:add": "passing_automatic",
        "tags:replace": "passing_automatic",
        "description_fill:safe_plain_text": "passing_automatic",
        "description_fill:google_visible_text": "not_qualified",
        "isbn_form:preserve_exact": "passing_automatic",
        "isbn_form:prefer_isbn13": "passing_automatic",
        "asin:preserve_exact": "insufficient_coverage",
        "asin:ebook_manifestation": "insufficient_coverage",
        "explicit:unsupported": "passing_human_only",
    }
)
F20_PASSING_AUTOMATIC_OPTIONS: Final[frozenset[str]] = frozenset(
    {
        "subtitle:fill_empty",
        "series:primary_narrative",
        "series:source_order",
        "series:all_qualified",
        "genres:fill_empty",
        "genres:add",
        "genres:replace",
        "tags:fill_empty",
        "tags:add",
        "tags:replace",
        "description_fill:safe_plain_text",
        "isbn_form:preserve_exact",
        "isbn_form:prefer_isbn13",
    }
)


# An empty ebook ISBN the file itself states is a broader write under the
# `isbn_form` options above, so each of its two cases waits for its own owner
# qualification record (ADR-0080 amendment, ADR-0087, #2253). No record exists
# yet; a record sets the matching digest.
FILE_STATED_ISBN_QUALIFICATION_SHA256: str | None = None
FILE_PAGE_ISBN_QUALIFICATION_SHA256: str | None = None
# Replacing a current ISBN that is not valid, under the evidence that fills an
# empty one, has its own qualification identity, held the same way for ebooks
# and audiobooks (ADR-0080 amendment, #2429). No record exists yet.
MALFORMED_ISBN_REPLACEMENT_QUALIFICATION_SHA256: str | None = None


def held_isbn_refusal(reason: str | None, *, replaces_invalid: bool) -> str | None:
    """The refusal holding an elected ISBN until its record exists, if any.

    A replacement of an invalid ISBN waits for its own record first, whatever
    rule elected it. Read on each ask, like the cover records, so a record
    activates its case without another edit.
    """
    if replaces_invalid and MALFORMED_ISBN_REPLACEMENT_QUALIFICATION_SHA256 is None:
        return "malformed_isbn_unqualified"
    if reason == "file_stated_isbn" and FILE_STATED_ISBN_QUALIFICATION_SHA256 is None:
        return "file_isbn_unqualified"
    if reason == "file_page_isbn" and FILE_PAGE_ISBN_QUALIFICATION_SHA256 is None:
        return "file_page_isbn_unqualified"
    return None


def disposition(field: object, option: object) -> str:
    """Return the terminal public disposition for one closed F20 option."""
    if type(field) is not str or type(option) is not str:
        raise ValueError("rich qualification option is invalid")
    try:
        return F20_OPTION_DISPOSITIONS[f"{field}:{option}"]
    except KeyError as error:
        raise ValueError("rich qualification option is unavailable") from error


def public_summary() -> tuple[dict[str, object], ...]:
    """Describe every closed F20 option without disclosing qualification cases."""
    return tuple(
        {
            "automatic_available": identity in F20_PASSING_AUTOMATIC_OPTIONS,
            "candidate_sha256": F20_QUALIFICATION_CANDIDATE_SHA256,
            "disposition": disposition(*identity.split(":", 1)),
            "field": field,
            "option": option,
        }
        for identity in sorted(F20_OPTION_DISPOSITIONS)
        for field, option in (identity.split(":", 1),)
    )


__all__ = [
    "F20_OPTION_DISPOSITIONS",
    "F20_PASSING_AUTOMATIC_OPTIONS",
    "F20_QUALIFICATION_CANDIDATE_SHA256",
    "F20_RICH_FIELDS",
    "FILE_PAGE_ISBN_QUALIFICATION_SHA256",
    "FILE_STATED_ISBN_QUALIFICATION_SHA256",
    "MALFORMED_ISBN_REPLACEMENT_QUALIFICATION_SHA256",
    "disposition",
    "held_isbn_refusal",
    "public_summary",
]
