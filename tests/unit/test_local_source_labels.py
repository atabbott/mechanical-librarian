"""Prove a local value's source is named alike on the server and in the browser.

A choice, its evidence, the cover comparison and the write plan read
`LOCAL_SOURCE_LABELS` and `LOCAL_COVER_LABELS` on the server; the Evidence list
of a work reads `claimBasisLabels` in the browser. One place in a book's files
must not have two names (#1797).
"""

from __future__ import annotations

import re
from pathlib import Path

from mechanical_librarian.domain.cover_evidence import LOCAL_COVER_SOURCE_KINDS
from mechanical_librarian.domain.metadata_report import CLAIM_BASES
from mechanical_librarian.domain.owner_settings import (
    LOCAL_COVER_LABELS,
    LOCAL_SOURCE_LABELS,
)

_LABELS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "labels.ts"


def test_every_claim_basis_has_the_name_the_evidence_list_gives_it() -> None:
    block = re.search(
        r"export const claimBasisLabels = \{\n(.*?)\n\} satisfies",
        _LABELS.read_text(encoding="utf-8"),
        re.DOTALL,
    )
    assert block is not None
    browser = dict(re.findall(r"^  (\w+): '([^']+)',$", block[1], re.MULTILINE))
    assert set(LOCAL_SOURCE_LABELS) == CLAIM_BASES
    assert dict(LOCAL_SOURCE_LABELS) == browser


def test_every_local_cover_kind_is_named() -> None:
    assert set(LOCAL_COVER_LABELS) == LOCAL_COVER_SOURCE_KINDS
    # The current cover and any other current value are one source.
    assert LOCAL_COVER_LABELS["abs"] == LOCAL_SOURCE_LABELS["target_metadata"]
