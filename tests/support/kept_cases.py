"""A work whose title the owner had written, and its reading after (#1523).

Shared by the kept-case tests and the settled-library report's: the write
goes through the guarded path over the fake library. Synthetic fixtures only.
"""

from __future__ import annotations

from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.owner_values import OwnerStore
from tests.support.review_cases import _report

# The opening matter's title: once written, its read-back keeps the title
# (nothing to decide) while a source still returns it, so the field keeps its
# owner control on the kept case.
WRITTEN = "Exact evaluator candidate"


def write_owner_title(store: OwnerStore) -> int:
    """Write the owner's title and return when the write was verified."""
    store.write(store.decide("owner_entered", {"kind": "text", "value": WRITTEN}))
    return store.repository._connection.execute(
        "SELECT MAX(occurred_at) FROM field_effect_events WHERE kind='verified'"
    ).fetchone()[0]


def read_back(title: str = WRITTEN) -> MetadataReport:
    """The work read again with nothing left to decide."""
    return _report(title, competing=False)
