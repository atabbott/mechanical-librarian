"""Name variants (#1522): one library's stored forms of a name that fold alike.

Two author forms, or two narrator forms, of one library are one group when
`creator_name_key` gives them one key: ADR-0018's creator comparison, with its
comma inversion applied to every form. Nothing here prefers, merges or
proposes a form. A group states the folds it needs, each one without which
its forms would not all share a key, and marks the forms that differ from
another only in Unicode composition, which look identical on screen.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Collection

from mechanical_librarian.domain.metadata_report import CreatorFold, creator_name_key


def name_form_digest(form: str) -> str:
    """The opaque token that names one stored form, never its text, in a URL."""
    return hashlib.sha256(("review-name-form-v1\0" + form).encode("utf-8")).hexdigest()


def needed_folds(forms: Collection[str]) -> tuple[CreatorFold, ...]:
    """The folds, in comparison order, that a group of forms sharing one key
    needs: leaving any one out splits the group."""
    return tuple(
        fold
        for fold in CreatorFold
        if len({creator_name_key(form, skip=fold) for form in forms}) > 1
    )


def composition_only(form: str, forms: Collection[str]) -> bool:
    """Whether `form` differs from another of `forms` only in composition."""
    composed = unicodedata.normalize("NFC", form)
    return any(
        other != form and unicodedata.normalize("NFC", other) == composed
        for other in forms
    )


__all__ = ["composition_only", "name_form_digest", "needed_folds"]
