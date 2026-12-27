"""Write an owner's six fields, and read them back after a regeneration."""

from __future__ import annotations

from typing import Any, cast

from mechanical_librarian.domain.metadata_report import TargetDestination
from tests.support.ledger_partition import regenerate
from tests.support.owner_values import OwnerStore
from tests.support.prepared_library import PRODUCER, Library, planned
from tests.support.prepared_library import library as library


def _authors(library: Library) -> list[str]:
    """Every automatic authors decision, in recorded order."""
    return [
        str(decision_id)
        for (decision_id,) in library.root._connection.execute(
            "SELECT decision_id FROM automatic_decisions WHERE destination='authors' "
            "ORDER BY rowid"
        )
    ]


def _writes(target: Any, writes: list[str] | None = None) -> list[str]:
    """Every decision the fake target is asked to write, in order."""
    recorded = [] if writes is None else writes
    apply = target.apply

    def recording(plan: Any) -> Any:
        recorded.append(plan.authority.decision_id)
        return apply(plan)

    target.apply = recording
    return recorded


def _write_all(
    library: Library, scheduler: Any, service: Any, target: Any, at: int
) -> None:
    """Plan what is pending and apply every planned plan to the fake target."""
    library.now[0] = at
    scheduler.schedule()
    for operation in planned(library).values():
        if library.root.get_field_effect(operation.plan.plan_id).state == "planned":
            target.seed(operation.plan)
            service.apply(operation.plan.plan_id)


def _read_back(library: Library, authors: tuple[str, ...], at: int) -> None:
    """The library holds `authors` now, and a scan reads the work again."""
    held = library.held
    assert held is not None
    held.write(TargetDestination.AUTHORS, authors)
    library.root.request_review_scan("primary", "ebooks", "lib-1", PRODUCER, at)
    library.now[0] = at + 1
    library.drain()


def _fields(library: Library) -> dict[str, dict[str, Any]]:
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase

    detail = InspectCurrentReviewCase(library.root).run(library.case_id())
    return {
        str(field["destination"]): field
        for field in cast(list[dict[str, Any]], detail["fields"])
    }


def _regenerated(store: OwnerStore) -> OwnerStore:
    """Close the store, run the real `regenerate-derived` over it, and
    reopen it on the same policy (#2039, T-W)."""
    resolved, ticks = store.resolved, store.ticks
    store.close()
    regenerate(store.root / "owner.sqlite")
    reopened = OwnerStore(store.root, None)
    reopened.resolved, reopened.ticks = resolved, ticks
    return reopened
