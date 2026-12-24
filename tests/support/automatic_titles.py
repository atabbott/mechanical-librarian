"""A store whose title Automatic decides, and the decision it writes next.

The owner-answer tests (ADR-0085, Amendment 1) and the settled-library
report's write-queue tests share it. Synthetic fixtures only.
"""

from __future__ import annotations

import json
from pathlib import Path

from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.owner_values import OwnerStore


def title_profile(name: str, title: str) -> MetadataPolicyProfile:
    base = MetadataPolicyProfile.builtin()
    destinations = {
        key: "unsupported" if key == "explicit" else "ask"
        for key, _ in base.destinations
    }
    destinations["title_layout"] = title
    destinations["publisher_preference"] = "automatic"
    return MetadataPolicyProfile.create(name, dict(base.options), destinations)


def activate_policy(
    store: OwnerStore,
    profile: MetadataPolicyProfile,
    previous: MetadataPolicyProfile,
    library: str,
) -> None:
    repository = store.repository
    resolved = resolve_policy(profile, library)
    generation = repository._connection.execute(
        "SELECT generation FROM metadata_policy_state"
    ).fetchone()[0]
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        previous.policy_id,
        ((library, resolved.resolved_id, resolved.canonical_json),),
        store.clock(),
        expected_active_generation=generation,
    )
    store.resolved = resolved


def automatic_title_store(
    tmp_path: Path, *, title: str = "automatic", posture: str = "automatic"
) -> tuple[OwnerStore, MetadataReport, MetadataPolicyProfile]:
    report = isbn_title_report()
    store = OwnerStore(tmp_path, None)
    store.repository.enter_shadow_preview(1, ())
    profile = title_profile("First policy", title)
    activate_policy(
        store, profile, MetadataPolicyProfile.builtin(), report.target.library
    )
    if posture == "automatic":
        store.repository.activate_qualified_automatic(store.clock())
    return store, report, profile


def automatic_decisions(store: OwnerStore, destination: str) -> list[AutomaticDecision]:
    return [
        AutomaticDecision.from_json(row[0])
        for row in store.repository._connection.execute(
            "SELECT document FROM automatic_decisions WHERE destination=? "
            "ORDER BY rowid",
            (destination,),
        )
    ]


def queued_decision(
    store: OwnerStore, destination: str = "title"
) -> AutomaticDecision | None:
    """The automatic decision the scheduler would write next."""
    pending = {
        json.loads(document)["decision_id"]
        for document in store.repository.pending_field_effect_decision_documents(32)
    }
    queued = [
        value
        for value in automatic_decisions(store, destination)
        if value.decision_id in pending
    ]
    return queued[-1] if queued else None
