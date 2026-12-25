"""Kill the real service, or cut its power, at any moment of three real runs.

Each run is recorded once and crashed at moments a fixed seed chooses, so a
failure names a case that repeats. `tests/support/crash_consistency.py` says
what must hold after each crash. To look wider, give it a longer time and
another seed on the command line.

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

import pytest

from tests.support.crash_consistency import RUNS, Bench, bench, random_cases
from tests.support.crash_service import Broken

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="LD_PRELOAD recorder")

_SEED = 2539
_CASES = 12


@pytest.fixture
def crash_bench() -> Iterator[Bench]:
    with bench() as made:
        yield made


@pytest.mark.parametrize("run", RUNS)
def test_a_crash_at_any_moment_loses_nothing(crash_bench: Bench, run: str) -> None:
    recording = RUNS[run](crash_bench)
    broken = []
    for case in itertools.islice(random_cases(recording, random.Random(_SEED)), _CASES):
        try:
            crash_bench.check(recording, case)
        except Broken as error:
            broken.append(f"{case}: {error}")
    assert not broken, "\n\n".join(broken)
