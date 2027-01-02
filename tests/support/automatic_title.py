"""A store whose title is under qualified Automatic, and the readers its
tests share: the sources agree on a title the library does not hold, so
Automatic writes it first (ADR-0085, Amendments 1 and 7). Synthetic fixtures
only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.genre_reports import genre_report
from tests.support.owner_field_record import hold_token
from tests.support.owner_values import OwnerStore, rewritten

ORIGINAL = "Example Series 03 - Example Title"  # what the library holds
SOURCES = "Example Title"  # what the sources agree on
OWN = {"kind": "text", "value": "My Own Title"}


def title_profile(name: str, title: str) -> MetadataPolicyProfile:
    """A policy that asks every field but the title layout, which is `title`,
    and the publisher preference, which is Automatic."""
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


def title_store(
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


def queued_write(
    store: OwnerStore, destination: str = "title"
) -> AutomaticDecision | None:
    """The automatic decision the scheduler would write next. Keeping the
    current value is a decision with nothing to write."""
    pending = {
        json.loads(document)["decision_id"]
        for document in store.repository.pending_field_effect_decision_documents(32)
    }
    queued = [
        value
        for value in automatic_decisions(store, destination)
        if value.decision_id in pending and value.outcome != "keep_current"
    ]
    return queued[-1] if queued else None


def case_field(store: OwnerStore, destination: str) -> dict[str, object]:
    detail = InspectCurrentReviewCase(store.repository).run(store.case.review_case_id)
    return next(
        value for value in detail["fields"] if value["destination"] == destination
    )


def attention_item(store: OwnerStore, destination: str) -> dict[str, Any] | None:
    """The current case's Attention row for the field, if it is listed."""
    page = BrowseReviewLibrary(store.repository).attention(
        search=None, limit=50, cursor=None
    )
    return next(
        (
            item
            for item in cast(list[dict[str, Any]], page["items"])
            if item["review_case_id"] == store.case.review_case_id
            and item["destination"] == destination
        ),
        None,
    )


def automatic_writes_first(store: OwnerStore, report: MetadataReport) -> None:
    """Automatic writes the sources' title and the library reads it back."""
    store.publish(report)
    queued = queued_write(store)
    assert queued is not None
    first = store.write(queued)
    assert (first.plan.pre_value, first.plan.desired_value) == (ORIGINAL, SOURCES)
    store.publish(rewritten(report, title=SOURCES))  # the read-back
    assert queued_write(store) is None


GENRES = genre_report(current=("Drama",), genres=("Fantasy",))


def _hold(store: OwnerStore, destination: str = "title") -> str | None:
    return hold_token(store.repository, store.case.review_case_id, destination)
