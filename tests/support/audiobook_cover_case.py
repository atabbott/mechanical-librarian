"""Cover comparison cases: an ebook with its service and store, and an audiobook
with two provider covers."""

from __future__ import annotations

from typing import cast

from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.reviewer_contracts import (
    ReviewerDispatch,
    ReviewerRunner,
)
from mechanical_librarian.domain.cover_evidence import CoverSourceKind
from tests.support.cover_consideration_store import (
    InMemoryCoverConsiderationStore as _Store,
)
from tests.support.cover_packet_cases import (
    _audiobook_cover_source,
    _audiobook_report,
    _report,
)
from tests.support.cover_producers import _preview, _source
from tests.support.cover_reviewer_results import _observer_result


class _Case:
    """The coupled service, store and clock a `setUp` used to carry."""

    def __init__(self) -> None:
        incumbent_payload = _preview(1)
        alternative_payload = _preview(2)
        self.sources = (
            _source(1, incumbent_payload, incumbent=True),
            _source(2, alternative_payload, embedded=True),
        )
        self.report = _report(self.sources)
        self.payload_by_artifact = {
            source.artifact.artifact_id: payload
            for source, payload in zip(
                self.sources, (incumbent_payload, alternative_payload), strict=True
            )
            if source.artifact is not None
        }
        self.payload_by_preview = {
            source.artifact.preview_digest: payload
            for source, payload in zip(
                self.sources, (incumbent_payload, alternative_payload), strict=True
            )
            if source.artifact is not None
        }
        self.store = _Store()
        self.now = 10
        self.service = CoverConsiderationService(
            self.store,
            read_preview=lambda artifact, _variant: self.payload_by_artifact[artifact],
            read_preview_digest=lambda digest: self.payload_by_preview[digest],
            clock=lambda: self.now,
        )
        self.proposal = {"proposal_id": "review_proposal_" + "a" * 64}


def _audiobook_case() -> tuple[
    CoverConsiderationService, str, list[str], dict[str, object]
]:
    """One audiobook report whose two provider covers were really retrieved."""
    payloads = (_preview(41), _preview(42))
    sources = (
        _audiobook_cover_source(
            41,
            payloads[0],
            CoverSourceKind.AUDIBLE_CATALOG,
            "audible",
            "0f1e2d3c4b5a6978",
        ),
        _audiobook_cover_source(
            42,
            payloads[1],
            CoverSourceKind.ITUNES_SEARCH,
            "store",
            "0f1e2d3c4b5a6979",
        ),
    )
    report = _audiobook_report(sources)
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    by_preview = {
        source.artifact.preview_digest: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    dispatches: list[str] = []

    def reviewer(*args: object, sent: object = None) -> str:
        dispatches.append("dispatched")
        return _observer_result(
            *cast(
                "tuple[bytes, bytes, bytes, bytes, tuple[tuple[str, str, bytes], ...]]",
                args,
            )
        )

    service = CoverConsiderationService(
        _Store(),
        read_preview=lambda artifact, _variant: by_artifact[artifact],
        read_preview_digest=lambda digest: by_preview[digest],
        clock=lambda: 10,
        reviewer_dispatch=lambda: ReviewerDispatch(
            7,
            "openrouter",
            "example/vision",
            b"profile",
            cast(ReviewerRunner, reviewer),
        ),
        reviewer_identity=lambda: (7, "openrouter", "example/vision", b"profile"),
        reviewer_revision_current=lambda revision: revision == 7,
    )
    return (
        service,
        report.to_json(),
        dispatches,
        {"proposal_id": "review_proposal_" + "c" * 64},
    )
