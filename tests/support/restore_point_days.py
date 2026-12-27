"""The days on which a restore point was taken and is deleted."""

from __future__ import annotations

import calendar
from datetime import UTC, datetime

# The copy is deleted at noon UTC 40 days from now, a day still ahead, which
# the browser, in en-GB and UTC, reads with the year only in another year
# ("Sun 20 Dec", "Sun, 3 Jan 2027"). It is past the 30 days a copy made now
# keeps from its arrival (#2769), so the copy's file time decides the day.
# en-GB writes September "Sept" where Python writes "Sep", so a day in
# September moves 30 days on, into October.
_TODAY = datetime.now(UTC)
_DELETES_AT = calendar.timegm((_TODAY.year, _TODAY.month, _TODAY.day, 12, 0, 0)) + (
    40 * 86_400
)
if datetime.fromtimestamp(_DELETES_AT, UTC).month == 9:
    _DELETES_AT += 30 * 86_400
_TAKEN = _DELETES_AT - 30 * 86_400
_DAY = datetime.fromtimestamp(_DELETES_AT, UTC)
_KEPT_UNTIL = (
    f"{_DAY:%a} {_DAY.day} {_DAY:%b}"
    if _DAY.year == _TODAY.year
    else f"{_DAY:%a}, {_DAY.day} {_DAY:%b} {_DAY.year}"
)
