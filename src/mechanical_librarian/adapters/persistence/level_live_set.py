"""The live ProposalSet at the configured Book matching level (#2899).

The level fills an empty description or genre list inside the live set, so
publication, admission and the level check ask here what that set is now. It
imports no store, so preparation can use it below the schema.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from mechanical_librarian.adapters.persistence.genre_lists import current_genre_list
from mechanical_librarian.adapters.persistence.ledger_meta import derived_epoch
from mechanical_librarian.adapters.persistence.level_sql import _TARGET_LEVEL_SQL
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.genre_list import GenreList
from mechanical_librarian.domain.level_proposal_set import live_proposal_set
from mechanical_librarian.domain.metadata_policy import ResolvedMetadataPolicy
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import ProposalSet
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

if TYPE_CHECKING:
    from mechanical_librarian.adapters.persistence.activity_documents import (
        ActivityDocuments,
    )

__all__ = ("level_fills_changed", "live_proposal_now", "target_level")


def live_proposal_now(
    connection: sqlite3.Connection,
    report: MetadataReport,
    policy: ResolvedMetadataPolicy,
    genre_list: GenreList | None = None,
    documents: ActivityDocuments | None = None,
) -> ProposalSet:
    """The set that decides ``report`` under ``policy`` at the configured level.

    Publication compares a new set with it whole, and admission and the level
    check compare a stored set's level fills, so a set whose empty fields
    another level filled is never decided (#2899). Its genres are read
    through ``genre_list``, or the library's current list when None (#1347).
    """
    if genre_list is None:
        genre_list = current_genre_list(connection, report.target.library, documents)[
            1
        ].reader
    return live_proposal_set(
        report,
        policy,
        target_level(connection),
        derived_epoch(connection),
        genre_list,
    )


def level_fills_changed(
    connection: sqlite3.Connection,
    report: MetadataReport,
    policy: ResolvedMetadataPolicy | None,
    proposal: ProposalSet,
    documents: ActivityDocuments | None = None,
) -> bool:
    """Whether the configured level now fills other empty fields than ``proposal``.

    Only for a set of the policy in force: another policy's set is proposed
    again for that reason already.
    """
    return (
        policy is not None
        and policy.resolved_id == proposal.resolved_policy_id
        and live_proposal_now(
            connection, report, policy, documents=documents
        ).level_fills
        != proposal.level_fills
    )


def target_level(connection: sqlite3.Connection) -> WorkIdentityLevel:
    """The configured level every case is reconciled to (amendment 5)."""
    row = connection.execute("SELECT " + _TARGET_LEVEL_SQL).fetchone()
    try:
        return WorkIdentityLevel(row[0])
    except (TypeError, ValueError) as error:
        raise MetadataReportError("work identity level is invalid") from error
