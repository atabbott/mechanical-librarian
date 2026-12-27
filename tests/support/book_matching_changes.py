"""Change how strictly books are matched, and ask a standing choice again."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFacts
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.level_offers import (
    LIVE_SYNOPSIS,
    SYNOPSIS,
    choose,
    level_description_report,
)
from tests.support.owner_values import OwnerStore
from tests.unit import test_identity_refused_retention as retained

_IDENTIFIER = WorkIdentityLevel.IDENTIFIER


_EXACT = WorkIdentityLevel.TITLE_AND_CREATOR_EXACT


_WIDE = WorkIdentityLevel.TITLE_AND_CREATOR


def _report(item: str = "item-1", *, refused: bool = True) -> MetadataReport:
    """The level fixture's book as ``item``: a live description answer, and,
    with ``refused``, a refused WORK answer the wider levels admit."""
    base = level_description_report()
    providers = (
        base.providers
        if refused
        else tuple(
            value for value in base.providers if value.provider != retained.PROVIDER
        )
    )
    report = MetadataReport.create(
        target=TargetFacts("primary", "ebooks", item, retained._fields()),
        file=replace(base.file),
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=providers,
    )
    return MetadataReport.from_json(report.to_json())


def _store(
    root: Path, level: WorkIdentityLevel, *reports: MetadataReport
) -> OwnerStore:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = OwnerStore(root, None)
    _change(store, level, 0)
    for report in reports or (_report(),):
        store.publish(report)
    return store


def _change(store: OwnerStore, level: WorkIdentityLevel, at: int) -> None:
    """Configure ``level`` as a save or a restart does."""
    store.repository.bind_current_cover_authority(
        "cover_policy_" + "1" * 64, "cover_replay_" + "2" * 64, level.value
    )
    store.repository.align_book_matching(level.value, at)


def _check(store: OwnerStore, at: int, case_id: str | None = None) -> str:
    """The projection's first step, as `ReviewPipelineStages.project` runs it."""
    return store.repository.reconcile_case_level(
        case_id or store.case.review_case_id, at
    )


def _marker(store: OwnerStore, case_id: str | None = None) -> str | None:
    row = store.repository._connection.execute(
        "SELECT reconciled_level FROM review_case_level_reconciliation "
        "WHERE review_case_id=?",
        (case_id or store.case.review_case_id,),
    ).fetchone()
    return None if row is None else str(row[0])


def _record(
    store: OwnerStore, text: str, key: str, *, live: bool = False
) -> HumanDecision:
    decision = choose(
        store,
        text,
        offer=store.case.proposals if live else None,
        key=key,
    )
    store.repository.record_human_decision(decision)
    return decision


def _reask_store(
    tmp_path: Path, case: str
) -> tuple[OwnerStore, HumanDecision, WorkIdentityLevel]:
    """The store, the standing choice, and the level the case then changes to."""
    if case in {"substituted_offer_changed", "level_alternative_chosen"}:
        store = _store(tmp_path, _WIDE)
        text = SYNOPSIS if case == "level_alternative_chosen" else LIVE_SYNOPSIS
        return store, _record(store, text, "standing-choice-01"), _EXACT
    if case == "live_to_level":
        store = _store(tmp_path, _IDENTIFIER)
        return store, _record(store, LIVE_SYNOPSIS, "standing-choice-01"), _WIDE
    if case == "level_to_live":
        store = _store(tmp_path, _WIDE)
        return store, _record(store, LIVE_SYNOPSIS, "standing-choice-01"), _IDENTIFIER
    store = _store(tmp_path, _IDENTIFIER)
    proposal = next(
        value for value in store.case.proposals if value["destination"] == "title"
    )
    decision = HumanDecision.create(
        store.case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=store.case.target_fingerprint,
        destination="title",
        actor="owner",
        outcome=(
            "owner_entered" if case == "no_alternatives_to_alternatives" else "accept"
        ),
        selected_value=(
            {"kind": "text", "value": "Example Book"}
            if case == "no_alternatives_to_alternatives"
            else next(
                alternative["value"]
                for alternative in proposal["result"]["alternatives"]
                if alternative["assessment"] != "preserves_target"
            )
        ),
        idempotency_key="standing-choice-01",
        occurred_at=store.clock(),
        previous=store.previous().get("title"),
    )
    store.repository.record_human_decision(decision)
    return store, decision, _WIDE
