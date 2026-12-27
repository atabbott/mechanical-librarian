"""Names written in different forms, and a report that holds them."""

from __future__ import annotations

from dataclasses import replace

from mechanical_librarian.domain.metadata_report import (
    CreatorFold,
    FileFacts,
    MetadataReport,
    ProviderObservation,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from tests.support.review_cases import _report

COMPOSITION = CreatorFold.COMPOSITION


CASE = CreatorFold.CASE


SPACING = CreatorFold.SPACING


PUNCTUATION = CreatorFold.PUNCTUATION


NAME_ORDER = CreatorFold.NAME_ORDER


# Forms that are one group, and the folds that group needs.
GROUPED: tuple[tuple[str, tuple[str, ...], tuple[CreatorFold, ...]], ...] = (
    ("composition", ("Zoe\u0301 Family", "Zo\u00e9 Family"), (COMPOSITION,)),
    ("case", ("Given Family", "GIVEN FAMILY"), (CASE,)),
    ("sharp_s", ("Given Strau\u00df", "Given Strauss"), (CASE,)),
    # S4: `str.casefold` joins a ligature to its letters, under case.
    ("ligature", ("\ufb01ona Family", "fiona Family"), (CASE,)),
    ("spacing_run", ("Given  Family", "Given Family"), (SPACING,)),
    ("no_break_space", ("Given\u00a0Family", "Given Family"), (SPACING,)),
    (
        "double_quotes",
        ("Given \u201cNick\u201d Family", 'Given "Nick" Family'),
        (PUNCTUATION,),
    ),
    (
        "single_quotes",
        ("Given \u2018Nick\u2019 Family", "Given 'Nick' Family"),
        (PUNCTUATION,),
    ),
    ("apostrophe", ("Given O\u2019Family", "Given O'Family"), (PUNCTUATION,)),
    ("en_dash", ("Given Family\u2013Name", "Given Family-Name"), (PUNCTUATION,)),
    ("em_dash", ("Given Family\u2014Name", "Given Family-Name"), (PUNCTUATION,)),
    ("name_order", ("Family, Given", "Given Family"), (NAME_ORDER,)),
    (
        "initials_inverted",
        ("Family, G. H.", "G. H. Family"),
        (NAME_ORDER,),
    ),
    (
        "author_demonstration",
        ("Given O'Family", "Given O\u2019Family", "O'Family, Given"),
        (PUNCTUATION, NAME_ORDER),
    ),
    (
        "narrator_demonstration",
        ("Reader One", "READER ONE", "One, Reader"),
        (CASE, NAME_ORDER),
    ),
    (
        "inverted_variant",
        ("FAMILY,  Given", "Given Family"),
        (CASE, SPACING, NAME_ORDER),
    ),
    # Spacing around an inversion's comma is spacing, not name order.
    ("comma_doubled_space", ("Family, Given", "Family,  Given"), (SPACING,)),
    ("comma_without_space", ("Family, Given", "Family,Given"), (SPACING,)),
    ("comma_spaced_before", ("Family, Given", "Family , Given"), (SPACING,)),
    (
        "comma_without_space_inverted",
        ("Family,Given", "Given Family"),
        (SPACING, NAME_ORDER),
    ),
)


# Pairs of forms that are never one group, by design.
NEVER_GROUPED: tuple[tuple[str, str, str], ...] = (
    ("initial_and_full_name", "G. Family", "Given Family"),
    ("full_stops_between_initials", "G.H. Family", "G. H. Family"),
    ("initials_without_stops", "G. H. Family", "GH Family"),
    ("added_middle_name", "Given Middle Family", "Given Family"),
    ("added_initial", "Given M. Family", "Given Family"),
    ("accent", "Zo\u00e9 Family", "Zoe Family"),
    ("other_script", "\u0410nna Family", "Anna Family"),
    ("full_width", "\uff27iven Family", "Given Family"),
    ("family_first_without_comma", "Family Given", "Given Family"),
    ("several_names", "Given One and Given Two", "Given One"),
    ("several_names_semicolon", "Given One; Given Two", "Given One"),
    ("credit_line", "Narrated by Reader One", "Reader One"),
    ("two_commas", "Family, Given, Other", "Given, Other Family"),
    ("suffix", "Family, Given Jr", "Given Jr Family"),
    ("lone_v_suffix", "Family, Given V", "Given V Family"),
    ("doctorate_suffix", "Family, Given PhD", "Given PhD Family"),
    ("organisation_word", "Family Press, Given", "Given Family Press"),
    ("joining_word", "Family, Given and Other", "Given and Other Family"),
    ("joining_ampersand", "Family, Given & Other", "Given & Other Family"),
    ("semicolon", "Family, Given; Other", "Given; Other Family"),
    ("slash", "Family, Given/Other", "Given/Other Family"),
    ("nine_word_side", "Family, A B C D E F G H I", "A B C D E F G H I Family"),
    ("side_over_128", "Family, " + "G" * 129, "G" * 129 + " Family"),
    ("unpaired_quote", "Family, \u201cGiven", "\u201cGiven Family"),
    ("side_without_letter", "Family, .-", ".- Family"),
    ("digit_in_side", "Family, Given 2", "Given 2 Family"),
)


NamesOrState = tuple[str, ...] | TargetFieldState


def _named_field(field: TargetField, value: NamesOrState) -> TargetField:
    if type(value) is TargetFieldState:
        return replace(field, state=value)
    return replace(field, state=TargetFieldState.VALUE, value=value)


def named_report(
    index: int,
    authors: NamesOrState,
    narrators: NamesOrState = TargetFieldState.MISSING,
    *,
    library: str = "ebooks",
    title: str | None = None,
) -> MetadataReport:
    """A report whose target holds `authors` and `narrators`: forms, or a state."""
    stated = {
        TargetDestination.AUTHORS: authors,
        TargetDestination.NARRATORS: narrators,
    }
    source = _report()
    return MetadataReport.create(
        target=TargetFacts(
            "primary",
            library,
            f"work-{index:04d}",
            tuple(
                _named_field(field, stated[field.destination])
                if field.destination in stated
                else field
                for field in default_target_fields(title or f"Named work {index:04d}")
            ),
        ),
        file=FileFacts(0, f"{index + 1:064x}", f"{index + 5001:064x}"),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=(ProviderObservation(f"provider-{index}", ProviderStatus.NO_MATCH),),
    )
