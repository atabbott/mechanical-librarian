"""Activity's canonical page inside the container's real 64 MiB temp space."""

from __future__ import annotations

import json
import resource

from tests.support.activity_seed import SEED_NOW
from tests.unit.test_activity_fact_witness import _Ledger, ledger  # noqa: F401
from tests.unit.test_activity_temp_space import _read

ATTEMPTS = 300_000
TEMP_BYTES = 64 * 1024 * 1024


def test_a_long_history_reads_inside_the_container_temp_space(
    ledger: _Ledger,  # noqa: F811
) -> None:
    connection = ledger.root._connection
    (case_id,) = connection.execute(
        "SELECT review_case_id FROM review_cases LIMIT 1"
    ).fetchone()
    connection.execute(
        "WITH RECURSIVE n(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM n WHERE i<?-1) "
        "INSERT INTO description_advice_attempts "
        "SELECT printf('description_attempt_%032x',i),?,?,'openai','oracle',"
        "'succeeded',NULL,?,?+i FROM n",
        (
            ATTEMPTS,
            "e" * 64,
            json.dumps({"review_case_id": case_id}),
            SEED_NOW,
            SEED_NOW,
        ),
    )
    connection.commit()
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (TEMP_BYTES, hard))
    try:
        assert int(str(_read(ledger.canonical)["total"])) >= ATTEMPTS
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
