"""A later release's description instruction, everywhere a build reads it."""

from __future__ import annotations

import pytest

from mechanical_librarian.adapters.persistence import description_advice as store
from mechanical_librarian.adapters.reviewers import lab, openrouter
from mechanical_librarian.application import description_advice as service
from mechanical_librarian.domain import description_advice as domain


def reword(monkeypatch: pytest.MonkeyPatch, *, listed: bool = True) -> None:
    """Reword the instruction as a release would, with the wordings it
    replaced ``listed`` (ADR-0112, #2973) or, as a control, left out."""
    changed = domain.DESCRIPTION_INSTRUCTION + " Keep it short."
    wordings = (
        domain.DescriptionWording(changed, domain.DESCRIPTION_OUTPUT_SCHEMA),
        *(domain.DESCRIPTION_WORDINGS if listed else ()),
    )
    for module in (domain, openrouter, lab):
        monkeypatch.setattr(module, "DESCRIPTION_INSTRUCTION", changed)
    for module in (domain, service, store):
        monkeypatch.setattr(module, "DESCRIPTION_WORDINGS", wordings)
