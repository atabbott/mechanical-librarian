"""The Names view's read model: names held under several forms (#1522).

Within one library and one role, author or narrator, two stored forms are one
group when `creator_name_key` gives them one key. The store groups the forms
of the reports Library shows, in SQL, from the rows each report's insert
derived; this model states each group's folds, marks its composition-only
forms and bounds what one response lists. Nothing is preferred, proposed or
written. A form is named in a request only by the opaque token the server
issued for it, never by its text.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from mechanical_librarian.application.review_web import (
    ReviewWebError,
    _decode_cursor,
    _encode_cursor,
    library_work_id,
)
from mechanical_librarian.domain.name_variants import composition_only, needed_folds

NameRole = Literal["authors", "narrators"]
ReviewNameVariantsSchemaVersion = Literal["review-name-variants-v1"]
REVIEW_NAME_VARIANTS_SCHEMA: Final[ReviewNameVariantsSchemaVersion] = (
    "review-name-variants-v1"
)
NAME_ROLES: Final[tuple[NameRole, ...]] = ("authors", "narrators")
# The bounds the security review set: Library's page, the per-field member
# bound, and one short page of title reads.
NAME_GROUPS_PER_PAGE: Final = 50
NAME_FORMS_PER_GROUP: Final = 16
NAME_WORKS_PER_PAGE: Final = 20
_FORM_TOKEN = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class NameVariantCount:
    """One library and role's groups, and the works they touch."""

    connection: str
    library: str
    role: NameRole
    groups: int
    works: int


@dataclass(frozen=True, slots=True)
class HeldNameForm:
    form: str
    digest: str
    works: int


@dataclass(frozen=True, slots=True)
class HeldNameGroup:
    """Every form of one group, in code-point order, and its works counted once."""

    works: int
    forms: tuple[HeldNameForm, ...]


@dataclass(frozen=True, slots=True)
class NameGroupsPage:
    total_groups: int
    total_works: int
    groups: tuple[HeldNameGroup, ...]


@dataclass(frozen=True, slots=True)
class NameWork:
    item_id: str
    title: str | None
    authors: tuple[str, ...]
    review_case_id: str | None


@dataclass(frozen=True, slots=True)
class NameWorksPage:
    """A form's works; `form` is None when no work Library shows holds it."""

    form: str | None
    total: int
    works: tuple[NameWork, ...]


class NameVariantStore(Protocol):
    def read_name_variant_counts(self) -> tuple[NameVariantCount, ...]: ...
    def read_name_groups(
        self, connection: str, library: str, role: NameRole, limit: int, offset: int
    ) -> NameGroupsPage: ...
    def read_name_works(
        self,
        connection: str,
        library: str,
        role: NameRole,
        form_digest: str,
        limit: int,
        offset: int,
    ) -> NameWorksPage: ...


Labels = Mapping[tuple[str, str], str]


def _configured(labels: Labels, connection: str, library: str, role: str) -> NameRole:
    if (connection, library) not in labels or role not in NAME_ROLES:
        raise ReviewWebError("request")
    return "authors" if role == "authors" else "narrators"


def _cursors(
    offset: int, size: int, more: bool, kind: str, role: str, binding: str
) -> dict[str, str | None]:
    return {
        "next_cursor": _encode_cursor(offset + size, kind, role, binding)
        if more
        else None,
        "previous_cursor": _encode_cursor(max(offset - size, 0), kind, role, binding)
        if offset > 0
        else None,
    }


def _group(group: HeldNameGroup) -> dict[str, object]:
    forms = sorted(group.forms, key=lambda held: held.form)
    texts = [held.form for held in forms]
    return {
        "token": forms[0].digest,
        "works": group.works,
        "forms": [
            {
                "form": held.form,
                "token": held.digest,
                "works": held.works,
                "composition_only": composition_only(held.form, texts),
            }
            for held in forms[:NAME_FORMS_PER_GROUP]
        ],
        "more_forms": max(len(forms) - NAME_FORMS_PER_GROUP, 0),
        "folds": [fold.value for fold in needed_folds(texts)],
    }


class NameVariants:
    """Reads the Names view's summary, a role's groups and a form's works."""

    def __init__(self, store: NameVariantStore) -> None:
        self._store = store

    def summary(self, labels: Labels) -> dict[str, object]:
        counts = {
            (count.connection, count.library, count.role): count
            for count in self._store.read_name_variant_counts()
        }

        def role(connection: str, library: str, name: NameRole) -> dict[str, int]:
            count = counts.get((connection, library, name))
            return {
                "groups": 0 if count is None else count.groups,
                "works": 0 if count is None else count.works,
            }

        return {
            "schema_version": REVIEW_NAME_VARIANTS_SCHEMA,
            "libraries": [
                {
                    "connection": connection,
                    "library": library,
                    "label": label,
                    "authors": role(connection, library, "authors"),
                    "narrators": role(connection, library, "narrators"),
                }
                for (connection, library), label in labels.items()
            ],
        }

    def groups(
        self,
        labels: Labels,
        connection: str,
        library: str,
        role: str,
        cursor: str | None,
    ) -> dict[str, object]:
        named = _configured(labels, connection, library, role)
        binding = repr((connection, library))
        offset = _decode_cursor(cursor, "name-groups", named, binding)
        page = self._store.read_name_groups(
            connection, library, named, NAME_GROUPS_PER_PAGE + 1, offset
        )
        return {
            "schema_version": REVIEW_NAME_VARIANTS_SCHEMA,
            "connection": connection,
            "library": library,
            "role": named,
            "total_groups": page.total_groups,
            "total_works": page.total_works,
            "groups": [_group(group) for group in page.groups[:NAME_GROUPS_PER_PAGE]],
            **_cursors(
                offset,
                NAME_GROUPS_PER_PAGE,
                len(page.groups) > NAME_GROUPS_PER_PAGE,
                "name-groups",
                named,
                binding,
            ),
        }

    def works(
        self,
        labels: Labels,
        connection: str,
        library: str,
        role: str,
        form: str,
        cursor: str | None,
    ) -> dict[str, object]:
        named = _configured(labels, connection, library, role)
        if type(form) is not str or _FORM_TOKEN.fullmatch(form) is None:
            raise ReviewWebError("request")
        binding = repr((connection, library, form))
        offset = _decode_cursor(cursor, "name-works", named, binding)
        page = self._store.read_name_works(
            connection, library, named, form, NAME_WORKS_PER_PAGE + 1, offset
        )
        return {
            "schema_version": REVIEW_NAME_VARIANTS_SCHEMA,
            "connection": connection,
            "library": library,
            "role": named,
            # A token for a form no work holds any longer is an empty page.
            "form": None
            if page.form is None
            else {"form": page.form, "works": page.total},
            "works": [
                {
                    "title": work.title or "Untitled",
                    "authors": list(work.authors),
                    "review_case_id": work.review_case_id,
                    "work_id": library_work_id(connection, library, work.item_id),
                }
                for work in page.works[:NAME_WORKS_PER_PAGE]
            ],
            "total": page.total,
            **_cursors(
                offset,
                NAME_WORKS_PER_PAGE,
                len(page.works) > NAME_WORKS_PER_PAGE,
                "name-works",
                named,
                binding,
            ),
        }


__all__ = [
    "NAME_FORMS_PER_GROUP",
    "NAME_GROUPS_PER_PAGE",
    "NAME_ROLES",
    "NAME_WORKS_PER_PAGE",
    "REVIEW_NAME_VARIANTS_SCHEMA",
    "HeldNameForm",
    "HeldNameGroup",
    "NameGroupsPage",
    "NameRole",
    "NameVariantCount",
    "NameVariantStore",
    "NameVariants",
    "NameWork",
    "NameWorksPage",
]
