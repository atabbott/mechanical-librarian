"""A connection that reports another Unicode version than this Python."""

from __future__ import annotations

import sqlite3
import unicodedata
from pathlib import Path

from scripts import database_copy

# No supported Python has this Unicode version, so it always differs.
OTHER = "1.0.0"


def other_unicode(database: Path) -> str:
    """Record another Unicode version in a copy; return the refusal it gets.

    The script tests run under whichever Python the tier uses, so the expected
    text is this module's for that Python. `test_database_copy` pins the wording.
    """
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE browse_fact_identity SET unicode_version=?", (OTHER,)
        )
        connection.commit()
    finally:
        connection.close()
    refusal = database_copy.unicode_refusal(database)
    assert refusal is not None
    assert refusal.startswith(f"This copy uses Unicode {OTHER}, and Python ")
    assert f" uses Unicode {unicodedata.unidata_version}. " in refusal
    return refusal
