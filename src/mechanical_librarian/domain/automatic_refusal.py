"""The owner's sentence for each reason a value is not chosen automatically (#1819).

This is the one copy of these sentences. The review case and the metadata
policy preview both say why a value was not chosen for you, and Activity names
an ISBN refusal, so all three read this table rather than keeping their own
wording; a state is said in the same words on every page (#1765).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

__all__ = ["AUTOMATIC_REFUSAL_TEXT"]

AUTOMATIC_REFUSAL_TEXT: Final[Mapping[str, str]] = MappingProxyType(
    {
        "isbn_title_material_conflict": "The sources disagree about the work or title. Choose the title yourself.",
        "no_candidate": "No source offered a value that can be used here.",
        "ambiguous_evidence": "The sources do not agree on one value.",
        "no_eligible_action": "No source value meets the rules for choosing one for you.",
        "ambiguous_eligible_actions": "More than one source value meets the rules, so the choice is left to you.",
        "unique_supported_preservation": "No change is needed, so the current value stays.",
        "unique_supported_candidate": "This change is not made for you on this book, so it is left to you.",
        "target_work_contradicted": "The sources suggest this value belongs to a different work.",
        "target_work_applicability_unproved": "The sources do not show that this value describes this work.",
        "target_state_unusable": "The current value cannot be changed for you.",
        "automatic_unqualified": "Automatic is not offered for this kind of change, so it is left to you.",
        "manifestation_verification_required": "The sources do not confirm this ISBN for this edition.",
        "description_quality_floor_not_met": "No source description meets the rules for choosing one for you.",
        "candidate_language_differs": "The value comes from a source in a different language from this book.",
        "source_translation_or_adaptation": "The value comes from a source marked as a translation or an adaptation.",
        "book_part_or_excerpt": "This book or the source is part of a book, such as a prologue, an excerpt or a sample.",
        "series_position_in_collection": "The title names more than one book, so one book's place in a series is left to you.",
        "series_author_grouping": "A series offered is named after an author, so the choice is left to you.",
        "series_other_edition": "A series offered lists a dramatised, adapted or split edition, so the choice is left to you.",
        "series_several_books": "This may be several books in one volume, so its place in a series is left to you.",
        # The sentences of the series lookup failures, for a description or a
        # genre list that depends on the failed lookup (#1311).
        "provider_failure_isbn": "An ISBN lookup did not return a usable answer.",
        "provider_failure_work": "A title and author lookup did not return a usable answer.",
        "provider_failure_asin": "An ASIN lookup did not return a usable answer.",
        "candidate_credit_prefixed": 'The proposed value starts with a credit label such as "Narrated by", so it is never written for you.',
        "candidate_strips_marks": "The proposed value drops accents or other marks from the one you already have, so it is never written for you.",
        "candidate_changes_script": "The proposed title uses none of the writing systems in the title you already have, so it is never written for you.",
        "candidate_promotional_title": 'The proposed title carries an announcement such as "Now a Major Motion Picture", so it is never written for you.',
        "title_drops_series": "The proposed title leaves out a series name or number that this book keeps nowhere else. Choose a title here, or set Series and Automatic writes this title.",
        "title_drops_edition": "The proposed title leaves out words that say this is several books in one volume or another edition. Choose a title here, or set Series and Automatic writes this title.",
        "insufficient_support": "Not enough sources agree to choose a value for you.",
        "target_only_preservation": "No source confirms the current value, so changing it is left to you.",
        "series_membership_incomplete": "The sources give an incomplete or unreadable series or position.",
        "series_conflicting_membership": "The sources disagree about the series.",
        "series_provider_evidence_required": "No source confirms this series.",
        "series_repeats_title": "The title already contains this series' name, so adding the series is left to you.",
        "series_several_offered": "A source lists more than one series for this book, so the choice is left to you.",
        "subtitle_local_corroboration_required": "No other source confirms this subtitle.",
        "subtitle_restates_series": "The proposed subtitle only repeats the series, so it is never written for you.",
        "subtitle_segment_provider_dissent": "The sources disagree with splitting the title this way.",
        "subtitle_segment_decorated_consensus": "The sources do not support splitting this text into a subtitle.",
        "atomic_bundle_unavailable": "A linked field this choice depends on is unavailable.",
        "corroborated_split_unavailable": "The confirmed title and subtitle do not match the current combined title.",
        "option_evidence_unavailable": "The source details your chosen option needs are unavailable.",
        "policy_option_unavailable": "The option you chose does not apply to this field.",
        "target_projection_oversized": "The result would be longer than the library accepts.",
        "policy_off": "Tag handling is off.",
        "explicit_unsupported": "Explicit content is never marked for you with this setting.",
        "source_value_malformed_or_incomplete": "The sources give an unreadable or incomplete ISBN.",
        "source_values_conflict": "The sources give different ISBNs.",
        "source_value_insufficient_association": "The sources do not tie this ISBN closely enough to this recording.",
        "source_unavailable": "The sources could not be read.",
        "source_value_absent": "No source supplied an ISBN.",
        "series_provider_failure_isbn": "An ISBN lookup did not return a usable answer.",
        "series_provider_failure_work": "A title and author lookup did not return a usable answer.",
        "series_provider_failure_asin": "An ASIN lookup did not return a usable answer.",
        "malformed_isbn_unqualified": "The current ISBN is not a valid one, but replacing it for you is not checked yet, so it is left to you.",
    }
)
