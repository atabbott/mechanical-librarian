"""Synthetic evidence an owner's book link brings into a report (#1477), and
links recorded against a work already read (#2246)."""

import sqlite3

from mechanical_librarian.adapters.persistence.owner_links import (
    OwnerLinkItem,
    current_owner_link_row,
    record_owner_link,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderClaim,
    ProviderLaneCandidate,
    ProviderLaneObservation,
    ProviderQueryKind,
    ProviderStatus,
    discovery_lane_identity,
    provider_lane_candidate_reference,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkAction,
    OwnerLinkScope,
    OwnerLinkTarget,
)

WORK_LINK = OwnerLinkTarget(
    OwnerLinkScope.WORK, "open_library", "/works/OL1W", "A Title"
)
OTHER_LINK = OwnerLinkTarget(
    OwnerLinkScope.WORK, "open_library", "/works/OL2W", "Another Title"
)
LINKED_TITLE = "Linked Title"
LINKED_AUTHOR = "Linked Author"


def linked_candidate(provider: str, identity: str, work: str) -> ProviderCandidate:
    return ProviderCandidate(
        identity,
        work,
        (
            ProviderClaim.create(
                provider=provider,
                candidate=identity,
                kind=ClaimKind.TITLE,
                value=LINKED_TITLE,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
            ),
            ProviderClaim.create(
                provider=provider,
                candidate=identity,
                kind=ClaimKind.CREATOR,
                value=LINKED_AUTHOR,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role="author",
                raw_order=1,
            ),
        ),
    )


def link_lane(
    provider: str,
    link: str,
    candidate: ProviderCandidate | None,
    *,
    status: ProviderStatus,
) -> ProviderLaneObservation:
    identity = discovery_lane_identity({"kind": "link", "link": link})
    return ProviderLaneObservation(
        identity,
        ProviderQueryKind.LINK,
        status,
        candidates=()
        if candidate is None
        else (
            ProviderLaneCandidate(
                provider_lane_candidate_reference(
                    provider, identity, candidate.identity, candidate.work_identity
                ),
                candidate.identity,
                candidate.work_identity,
            ),
        ),
    )


def read_under(report: MetadataReport, link: OwnerLinkTarget | None) -> MetadataReport:
    """The report as a reading of the work under `link` makes it. The link
    was made for the work's other medium, so it changes no evidence."""
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
        owner_link=None
        if link is None
        else OwnerLinkFacts(
            "audiobook",
            link.scope.value,
            link.provider if link.scope is OwnerLinkScope.WORK else None,
            link.identity,
            "medium_changed",
            runtime_confirmed=link.scope is OwnerLinkScope.RECORDING
            and link.provider is not None,
        ),
    )


def set_link(
    connection: sqlite3.Connection, report: MetadataReport, link: OwnerLinkTarget | None
) -> None:
    """Link the report's work to `link`, change its link to it, or (None)
    withdraw its link, as the owner's request commits it. A link with no
    source is an identifiers file's, which links only an unlinked work
    (#1478)."""
    target = report.target
    item = OwnerLinkItem(target.connection, target.library, target.item)
    current = current_owner_link_row(connection, item)
    from_file = link is not None and link.provider is None
    if from_file and current is not None:
        set_link(connection, report, None)
        current = None
    connection.execute("BEGIN IMMEDIATE")
    (count,) = connection.execute("SELECT count(*) FROM owner_links").fetchone()
    import_id = f"identifier_import_{count:064x}" if from_file else None
    if from_file:
        connection.execute(
            "INSERT INTO identifier_imports(import_id,connection_name,library_name,"
            "row_count,will_link,already_linked,no_item,ambiguous,invalid_identifier,"
            "wrong_medium,repeated,conflicting,unreadable,actor,created_at,request_id,"
            "request_sha256,preview_digest) "
            "VALUES(?,?,?,1,1,0,0,0,0,0,0,0,0,'owner',5,?,?,?)",
            (
                import_id,
                target.connection,
                target.library,
                f"import-request-{count:04d}",
                "a" * 64,
                "b" * 64,
            ),
        )
    record_owner_link(
        connection,
        item=item,
        action=OwnerLinkAction.WITHDRAW
        if link is None
        else OwnerLinkAction.LINK
        if current is None
        else OwnerLinkAction.REPLACE,
        expected_current=None if current is None else current.link_row_id,
        target=link,
        source="file" if from_file else "search",
        medium="audiobook",
        actor="owner",
        occurred_at=5,
        request_id=f"identifier_import_link_{count:064x}"
        if from_file
        else f"request-link-{count:04d}",
        request_sha256="a" * 64,
        import_id=import_id,
    )
    connection.execute("COMMIT")
