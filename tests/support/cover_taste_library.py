"""A library whose covers a taste judge can rank."""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import cast

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverDesignation,
    CoverProvenance,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.cover_rules import (
    COLOUR_BINS,
    LAYOUT_VALUES,
    CoverMeasures,
)
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFieldState
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_producers import (
    _preview,
    _qualified_cover_report,
    incumbent_identity,
)
from tests.support.cover_taste import _Library
from tests.support.owner_field_record import insert_record_row, mark_cover_taken_over

SAME_ART = CoverMeasures("0" * 16, "0" * 16, (1,) * COLOUR_BINS, (0,) * LAYOUT_VALUES)


# Each work's options for `_qualified_cover_report`, with `extra` more arts,
# `drop_candidate` to leave only the current art, and `hold` for a current
# cover whose identity contradicts the read (the stage holds).
WORKS: dict[str, dict[str, object]] = {
    # J1 a: a fault-free keep of a readable cover beside another art.
    "keep": {},
    # Twelve provider arts, the most a report can carry: the cap is reached.
    "keep_many": {"extra": 11},
    # J1 b: a fault the stage would cure.
    "wrong_shape": {"incumbent_size": (600, 600), "extra": 1},
    "below_floor": {
        "different_art": True,
        "incumbent_size": (200, 300),
        "incumbent_duplicate_size": (2000, 3000),
    },
    "unreadable": {
        "readable_current": False,
        "abs_state": CoverSourceState.DECODE_FAILED,
        "extra": 1,
    },
    # Due by the statement, but the full report leaves one alternative.
    "larger_copy_alone": {
        "different_art": True,
        "incumbent_size": (200, 300),
        "incumbent_duplicate_size": (2000, 3000),
        "drop_candidate": True,
    },
    # Never due.
    "same_art": {"shared_measures": SAME_ART},
    # A sharper copy of the current art is one art: branch b needs two.
    "sharper_copy_alone": {
        "incumbent_size": (400, 600),
        "candidate_size": (1200, 1800),
        "shared_measures": SAME_ART,
    },
    "unknown_read": {
        "readable_current": False,
        "abs_state": CoverSourceState.TIMEOUT,
    },
    "fault_one_art": {"incumbent_size": (600, 600), "drop_candidate": True},
    "fill": {
        "readable_current": False,
        "target_state": TargetFieldState.EMPTY,
        "extra": 1,
    },
    "hold": {"hold": True},
    "owner_decided": {},
    "held_for_owner": {},
    "released_hold": {},
}


def _extra(root: Path, index: int) -> CoverSource:
    artifacts = CoverArtifactStore(root / "artifacts")
    payload = _preview(40 + index)
    original = f"judge-extra-{index}".encode()
    artifact = CoverArtifact.create(
        original, payload, "image/png", 320 + index, 480 + index
    )
    artifacts.stage(artifact, original, payload)
    # A report holds at most eight Hardcover covers and twelve in all.
    kind = CoverSourceKind.HARDCOVER if index < 7 else CoverSourceKind.INVENTAIRE
    return CoverSource(
        cover_source_id(kind, f"judge-extra-{index}"),
        kind,
        CoverSourceState.RETRIEVED,
        artifact,
        provenance=CoverProvenance(
            kind.value, CoverDesignation.EXACT_EDITION, "work-3", "edition-3"
        ),
    )


def _report(root: Path, item: str, options: dict[str, object]) -> MetadataReport:
    options = dict(options)
    options.pop("hold", None)
    extra = cast(int, options.pop("extra", 0))
    drop_candidate = options.pop("drop_candidate", False)
    base, _ = _qualified_cover_report(root, **options)  # type: ignore[arg-type]  # reason: the options are the producer's own keywords
    sources = [
        source
        for source in base.cover_sources
        if not drop_candidate
        or source.source_id != cover_source_id(CoverSourceKind.HARDCOVER, "source-3")
    ]
    sources.extend(_extra(root, index) for index in range(extra))
    return MetadataReport.create(
        target=replace(base.target, item=item),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        cover_sources=tuple(sorted(sources, key=lambda source: source.source_id)),
    )


def _library(root: Path, works: dict[str, dict[str, object]]) -> _Library:
    repository = open_repository(root / "application.sqlite3", cross_thread=True)
    artifacts = CoverArtifactStore(root / "artifacts")
    reports = {item: _report(root, item, options) for item, options in works.items()}
    previews = {
        source.artifact.artifact_id: artifacts.preview(source.artifact)
        for report in reports.values()
        for source in report.cover_sources
        if source.artifact is not None
    }
    service = CoverConsiderationService(
        repository,
        read_preview=lambda artifact_id, _variant: previews[artifact_id],
        read_preview_digest=artifacts.read_preview_digest,
        require_artifact=artifacts.require_artifact,
        clock=lambda: 10,
        bind_policy=repository.bind_current_cover_authority,
        retained_original=repository.retained_cover_original,
        require_retained=lambda _digest: None,
        provider_fetching=lambda _report: False,
    )
    repository.bind_cover_consideration_currentness(lambda *_facts: False)
    repository.bind_owner_cover_validation(service.require_owner_cover)
    library = _Library(repository, artifacts, service, {})
    for item, report in reports.items():
        hold = works[item].get("hold")
        with incumbent_identity("conflict") if hold else nullcontext():
            repository.publish(report, lambda: True)
            proposal_set = evaluate_report(report)
            repository.publish_proposal(proposal_set)
            case_id = json.loads(repository.admit_review_case(proposal_set))[
                "review_case_id"
            ]
            case = ReviewCase.create_from_data(
                json.loads(repository.get_review_case(case_id))["case"]
            )
            proposal = next(
                row for row in case.proposals if row["destination"] == "cover"
            )
            ensured = service.ensure(case_id, report.to_json(), proposal)
            library.considerations[item] = json.loads(
                repository._connection.execute(
                    "SELECT document FROM cover_considerations WHERE consideration_id=?",
                    (ensured["consideration_id"],),
                ).fetchone()[0]
            )
        library.cases[item] = case_id
    service.refresh_authority()
    return library


def _took_over_for_owner(library: _Library, item: str) -> None:
    """Point the item's record cover row at the owner's one cover choice,
    marked as taking the cover over from Automatic."""
    connection = library.repository._connection
    (selection,) = connection.execute(
        "SELECT selection_id FROM owner_cover_selections"
    ).fetchone()
    # The owner's real choice took nothing over.
    mark_cover_taken_over(connection, selection)
    insert_record_row(
        connection,
        library.cases[item],
        "cover",
        answer_id="human_decision_" + "7" * 64,
        cover_selection_id=selection,
    )
