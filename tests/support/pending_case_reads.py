"""Prove the case-scoped pending read partitions the whole read (#2115).

The write worker reads one case's pending decisions when that case changes
instead of reading them all. `assert_case_reads_partition` reads every case the
store names and asserts that together they return exactly the whole read's
documents, each once, in the whole read's order.
"""

from __future__ import annotations

from collections import Counter

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)

_CASES = (
    "SELECT review_case_id FROM review_cases "
    "UNION SELECT review_case_id FROM current_review_case_lineages "
    "WHERE review_case_id IS NOT NULL "
    "UNION SELECT review_case_id FROM human_decisions "
    "UNION SELECT review_case_id FROM automatic_decisions "
    "UNION SELECT review_case_id FROM cover_considerations "
    "UNION SELECT review_case_id FROM owner_authored_descriptions "
    "UNION SELECT review_case_id FROM automatic_description_decisions"
)


def assert_case_reads_partition(repository: SQLiteMetadataReportRepository) -> None:
    whole = repository.pending_field_effect_decision_documents(100)
    assert len(whole) < 100, "the store must fit one whole page"
    position = {document: index for index, document in enumerate(whole)}
    assert len(position) == len(whole)
    read: Counter[str] = Counter()
    for (review_case_id,) in repository._connection.execute(_CASES).fetchall():
        documents = repository.pending_field_effect_case_decision_documents(
            review_case_id
        )
        assert len(documents) < 100
        assert all(document in position for document in documents), review_case_id
        assert list(documents) == sorted(documents, key=position.__getitem__)
        read.update(documents)
    assert read == Counter(whole)
