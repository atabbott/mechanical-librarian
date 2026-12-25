"""Kill the real service, or cut its power, at any moment of four real runs.

Each run is recorded once and crashed at moments a fixed seed chooses.
Recordings differ a little, so a failure keeps the recording and the data
directory in the test's own folder, and `--replay` crashes it there again.
`tests/support/crash_consistency.py` says what must hold after each crash, and
looks wider from the command line.

`tests/integration/test_crash_recorder.py` is the required test of the
recorder and its replay, and the `*_kill.py` tests beside it are the required
tests of the start after a kill. This one adds breadth: every store together,
under the whole service, at moments nobody chose.
"""

from __future__ import annotations

import itertools
import random
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support.crash_consistency import RUNS, Bench, bench, explore, random_cases

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="LD_PRELOAD recorder")

_SEED = 2539
_CASES = 12


@pytest.fixture
def crash_bench() -> Iterator[Bench]:
    with bench() as made:
        yield made


@pytest.mark.parametrize("run", RUNS)
def test_a_crash_at_any_moment_loses_nothing(
    crash_bench: Bench, tmp_path: Path, run: str
) -> None:
    recording = RUNS[run](crash_bench)
    cases = itertools.islice(random_cases(recording, random.Random(_SEED)), _CASES)
    broken = explore(crash_bench, recording, cases, tmp_path, run)
    assert not broken, "\n\n".join([f"kept in {tmp_path}", *broken])
