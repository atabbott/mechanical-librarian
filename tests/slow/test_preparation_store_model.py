"""Many longer random runs of the preparation store model.

`tests/integration/test_preparation_store_model.py` plays the same model on a
few short runs in the required tier, and says how to look at a failure. This
module is breadth: longer runs, over seeds that tier never plays.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.support.preparation_store_model import plan, run

_SEEDS = range(1_000, 1_020)
_STEPS = 80


@pytest.mark.parametrize("seed", _SEEDS)
def test_a_long_random_run_keeps_the_store_and_every_save(
    tmp_path: Path, seed: int
) -> None:
    run(tmp_path / "store.sqlite3", plan(seed, _STEPS))
