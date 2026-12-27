"""Policy preview captures over synthetic reports."""

from __future__ import annotations

from mechanical_librarian.application.metadata_policy import (
    PolicyPreviewCapture,
    PolicyPreviewCover,
    PolicyPreviewLibraryCapture,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

BUILTIN = MetadataPolicyProfile.builtin()


class _Capture:
    """The capture seam over in-memory reports, bound to the active policy."""

    def __init__(
        self,
        reports: tuple[MetadataReport, ...],
        active: MetadataPolicyProfile = BUILTIN,
        covers: tuple[PolicyPreviewCover | None, ...] = (),
    ) -> None:
        self.reports, self.active, self.covers = reports, active, covers

    def capture_policy_preview(
        self,
        libraries: tuple[str, ...],
        limit: int,
        drafts: tuple[ResolvedMetadataPolicy, ...] = (),
    ) -> PolicyPreviewCapture:
        captured = []
        for library in libraries:
            resolved = resolve_policy(self.active, library)
            pairs = tuple(
                (
                    report,
                    evaluate_report(
                        report, resolved.resolved_id, dict(resolved.destinations)
                    ),
                )
                for report in self.reports
                if report.target.library == library
            )
            captured.append(
                PolicyPreviewLibraryCapture(
                    library,
                    resolved,
                    len(pairs),
                    pairs,
                    WorkIdentityLevel.IDENTIFIER,
                    self.covers,
                )
            )
        return PolicyPreviewCapture(self.active, 2, tuple(captured))
