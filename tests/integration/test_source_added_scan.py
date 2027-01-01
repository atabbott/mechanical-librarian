"""A save that gives a library a metadata source scans the library (#1495).

The save marks or asks for the scan in its own transaction, and the start or
Resume after it runs the scan under the library's new producer. Most cases
play one owner step on the preparation store model, which is the real
pipeline, scheduler and Settings store over one file; the time never moves,
so no poll can scan a library here. The case that reopens a scan during a
pause uses one work prepared under Automatic.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import owner_settings
from mechanical_librarian.adapters.persistence.review_preparation import (
    requeue_case_projection,
)
from mechanical_librarian.adapters.persistence.review_scans import (
    request_source_scans,
)
from mechanical_librarian.application.review_pipeline import (
    ReviewPreparationSupervisor,
)
from mechanical_librarian.domain.owner_settings import OwnerSettingsDocument
from tests.support.preparation_store_model import (
    SOURCE,
    PreparationStoreModel,
    Step,
    _libraries,
)
from tests.support.prepared_library import (
    PRODUCER,
    Library,
    changed_policy,
    prepared,
)

NEW_PRODUCER = "e" * 64
SECOND_SOURCE = "itunes_search"


@pytest.fixture
def model(tmp_path: Path) -> Iterator[PreparationStoreModel]:
    """One library whose first scan has completed, with no source."""
    value = PreparationStoreModel(tmp_path / "store.sqlite3")
    value.healthy = True
    try:
        _work_through(value)
        assert _scans(value) == {"ebooks": "completed"}
        value.discoveries = 0
        yield value
    finally:
        value.close()


def _work_through(model: PreparationStoreModel) -> None:
    for _ in range(64):
        if not model._work(1):
            return
    raise AssertionError("preparation did not settle")


def _scans(model: PreparationStoreModel) -> dict[str, str]:
    """Each library's scan state; a scan open under an old producer says so."""
    states = {}
    for library, state, producer in model.root._connection.execute(
        "SELECT library_name,state,producer_fingerprint FROM review_preparation_scans "
        "ORDER BY requested_at,scan_id"
    ):
        current = state == "completed" or producer == model._producer(library)
        states[library] = state if current else f"{state} (old producer)"
    return states


def _triggers(model: PreparationStoreModel) -> dict[str, int]:
    shown = model.root.preparation_presentation(model.now)
    assert shown is not None
    return {str(record.trigger): record.accepted_count for record in shown.triggers}


def _save(
    model: PreparationStoreModel,
    names: tuple[str, ...] = ("ebooks",),
    sources: tuple[str, ...] = (SOURCE,),
) -> None:
    """Save these libraries, each with `sources`."""
    model.sources += 1
    libraries = _libraries(names, set())
    for library in libraries:
        library["provider_connections"] = sorted(sources)
    model._save(
        {
            "providers": [
                {"name": name, "adapter": name, "enabled": True}
                for name in (SOURCE, SECOND_SOURCE)
            ],
            "libraries": libraries,
        }
    )


def test_a_library_that_gains_a_source_is_scanned_at_once(
    model: PreparationStoreModel,
) -> None:
    _save(model)

    assert _scans(model) == {"ebooks": "queued"}
    assert _triggers(model) == {"source_added": 1}
    _work_through(model)
    assert model.discoveries == 1


def test_without_the_request_the_scan_stays_closed(
    model: PreparationStoreModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: nothing else in a save or its start scans the library."""
    monkeypatch.setattr(owner_settings, "request_source_scans", lambda *_args: None)

    _save(model)

    assert _scans(model) == {"ebooks": "completed"}


def test_several_sources_gained_together_request_one_scan(
    model: PreparationStoreModel,
) -> None:
    _save(model, sources=(SOURCE, SECOND_SOURCE))

    assert _triggers(model) == {"source_added": 1}
    _work_through(model)
    assert model.discoveries == 1


def test_a_source_added_while_paused_is_scanned_on_resume(
    model: PreparationStoreModel,
) -> None:
    model.play(Step(0, "pause"))
    _save(model)
    _work_through(model)

    assert _scans(model) == {"ebooks": "completed"}
    assert model.discoveries == 0

    model.play(Step(0, "resume"))

    assert _scans(model) == {"ebooks": "queued"}
    assert _triggers(model) == {"source_added": 1}
    _work_through(model)
    assert model.discoveries == 1
    model.play(Step(0, "pause"))
    model.play(Step(0, "resume"))
    assert _scans(model) == {"ebooks": "completed"}


def test_a_marked_library_removed_before_resume_is_passed_over(
    model: PreparationStoreModel,
) -> None:
    """Its scan row keeps the mark, and neither the save's own start nor
    Resume may ask for a library that Settings no longer has."""
    both = ("fiction", "ebooks")
    _save(model, both, ())
    _work_through(model)
    model.play(Step(0, "pause"))
    _save(model, both)
    _save(model, ("ebooks",))

    model.play(Step(0, "resume"))

    assert _scans(model)["ebooks"] == "queued"
    assert _scans(model)["fiction"].startswith("completed")
    assert _triggers(model)["source_added"] == 1


@pytest.mark.parametrize("paused", [False, True])
def test_a_scan_under_way_starts_again_with_the_new_source(
    model: PreparationStoreModel, paused: bool
) -> None:
    """Pause stops new scans, not one under way, so it needs no Resume."""
    model.play(Step(0, "scan_now"))
    model.play(Step(0, "work"))
    if paused:
        model.play(Step(0, "pause"))
    assert _scans(model) == {"ebooks": "processing"}
    model.discoveries = 0

    _save(model)

    assert _scans(model) == {"ebooks": "queued"}
    assert _triggers(model) == {"manual_scan": 1, "source_added": 1}
    _work_through(model)
    assert _scans(model) == {"ebooks": "completed"}
    assert model.discoveries == 1


def test_a_scan_still_waiting_to_start_takes_the_new_source_in(
    model: PreparationStoreModel,
) -> None:
    """The scan asked for already is the one that runs, and keeps its reason."""
    model.play(Step(0, "scan_now"))

    _save(model)

    assert _scans(model) == {"ebooks": "queued"}
    assert _triggers(model) == {"manual_scan": 1}
    _work_through(model)
    assert model.discoveries == 1


def test_a_source_added_during_discovery_is_not_lost(
    model: PreparationStoreModel,
) -> None:
    model.play(Step(0, "scan_now"))
    model.play(Step(0, "work", 0, "save_sources", 0))
    assert _scans(model) == {"ebooks": "queued"}
    assert _triggers(model) == {"manual_scan": 1, "source_added": 1}


@pytest.mark.parametrize("paused", [False, True])
def test_a_stop_between_the_save_and_its_start_keeps_the_request(
    model: PreparationStoreModel, paused: bool
) -> None:
    if paused:
        model.play(Step(0, "pause"))
    document = OwnerSettingsDocument.model_validate(
        {
            **model.document.model_dump(),
            "revision": model.document.revision + 1,
            "libraries": _libraries(("ebooks",), {"ebooks"}),
        }
    )
    model.root.owner_settings_store().write(
        document, model.document.revision, (), accepted_at=model.now
    )
    model.document = document
    model.sources += 1

    model.play(Step(0, "restart"))
    if paused:
        assert _scans(model) == {"ebooks": "completed"}
        model.play(Step(0, "resume"))

    assert _scans(model) == {"ebooks": "queued"}
    assert _triggers(model) == {"source_added": 1}


@pytest.mark.parametrize("paused", [False, True])
def test_a_library_added_in_the_same_save_keeps_its_own_reason(
    model: PreparationStoreModel, paused: bool
) -> None:
    if paused:
        model.play(Step(0, "pause"))
    _save(model, ("ebooks", "fiction"))
    if paused:
        model.play(Step(0, "resume"))

    assert _scans(model) == {"ebooks": "queued", "fiction": "queued"}
    assert _triggers(model) == {"library_added": 1, "source_added": 1}
    _work_through(model)
    assert model.discoveries == 2


def test_the_generation_a_save_replaces_leaves_its_scans_to_the_next(
    model: PreparationStoreModel,
) -> None:
    """The old lanes still tick between the commit and the new start, and do
    not know a library the save added."""
    old = model.process
    libraries = _libraries(("ebooks", "fiction"), {"ebooks"})
    document = OwnerSettingsDocument.model_validate(
        {
            **model.document.model_dump(),
            "revision": model.document.revision + 1,
            "libraries": libraries,
        }
    )
    old.supervisor.suspend_admission()
    model.root.owner_settings_store().write(
        document, model.document.revision, (), accepted_at=model.now
    )
    old.supervisor._next_schedule_at = None
    old.supervisor._schedule_due()
    model.document = document
    model.sources += 1

    model.play(Step(0, "restart"))

    assert _scans(model) == {"ebooks": "queued", "fiction": "queued"}
    assert _triggers(model) == {"library_added": 1, "source_added": 1}


# --- A scan reopened during the pause ----------------------------------------


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    with prepared(tmp_path, automatic=True, library_model="publication") as value:
        value.drain()
        yield value


def _scan(library: Library) -> tuple[str, str, int]:
    (row,) = library.root._connection.execute(
        "SELECT state,producer_fingerprint,source_added FROM review_preparation_scans"
    )
    return tuple(row)


def _policy_activated(library: Library) -> None:
    changed_policy(library, 32)


def _field_handed_back(library: Library) -> None:
    connection = library.root._connection
    case_id = library.case_id()
    with connection:
        requeue_case_projection(connection, case_id, 32)


def _failed_scan_tried_again(library: Library) -> None:
    connection = library.root._connection
    with connection:
        connection.execute(
            "UPDATE review_preparation_scans SET state='completed_with_failures',"
            "discovery_failure='library_unavailable'"
        )
    changed_policy(library, 32)


@pytest.mark.parametrize("settles", [False, True])
@pytest.mark.parametrize(
    ("reopen", "lists_library"),
    [
        (_policy_activated, False),
        (_field_handed_back, False),
        # A failed scan listed no library, so this one lists it, paused or not.
        (_failed_scan_tried_again, True),
    ],
)
def test_a_scan_reopened_while_paused_leaves_the_new_source_to_resume(
    library: Library,
    reopen: Callable[[Library], None],
    lists_library: bool,
    settles: bool,
) -> None:
    """Other work can open the finished scan again during the pause, under the
    producer from before the save. Whether or not it has finished by then,
    Resume scans the library under the new producer, and says why."""
    root = library.root
    root.set_review_pipeline_paused(True, 30)
    with root._connection:
        request_source_scans(root._connection, (("primary", "ebooks"),), 31)
    library.external.clear()
    library.now[0] = 32
    reopen(library)
    assert _scan(library) == (
        "queued" if lists_library else "processing",
        PRODUCER,
        1,
    )
    if settles:
        library.drain()
        assert _scan(library) == ("completed", PRODUCER, 1)
        assert ("discovery" in library.external) is lists_library

    root.resume_review_pipeline((("primary", "ebooks", "lib-1", NEW_PRODUCER),), 40)

    assert _scan(library) == ("queued", NEW_PRODUCER, 0)
    assert root._connection.execute(
        "SELECT accepted_count FROM review_preparation_presentation "
        "WHERE row_id='trigger:source_added'"
    ).fetchone() == (1,)
    library.external.clear()
    library.now[0] = 41
    library.drain()
    assert library.external.count("discovery") == 1
    assert _scan(library) == ("completed", NEW_PRODUCER, 0)


def test_a_reopened_scan_restarts_its_works_at_resume(library: Library) -> None:
    root = library.root
    root.set_review_pipeline_paused(True, 30)
    with root._connection:
        request_source_scans(root._connection, (("primary", "ebooks"),), 31)
    _policy_activated(library)

    root.resume_review_pipeline((("primary", "ebooks", "lib-1", NEW_PRODUCER),), 40)

    assert root._connection.execute(
        "SELECT DISTINCT stage,state,producer_fingerprint FROM review_preparation_work"
    ).fetchall() == [("extraction", "queued", NEW_PRODUCER)]


def test_a_restart_during_the_pause_keeps_the_reason_for_resume(
    library: Library,
) -> None:
    """Recovery restarts the reopened scan under the new producer, so Resume
    joins that scan and Activity still says what it is for."""
    root = library.root
    root.set_review_pipeline_paused(True, 30)
    with root._connection:
        request_source_scans(root._connection, (("primary", "ebooks"),), 31)
    _policy_activated(library)
    configured = (("primary", "ebooks", "lib-1", NEW_PRODUCER),)
    root.drain_library_additions(configured, 33)
    root.recover_review_pipeline(configured)
    assert _scan(library) == ("queued", NEW_PRODUCER, 1)

    root.resume_review_pipeline(configured, 40)

    assert _scan(library) == ("queued", NEW_PRODUCER, 0)
    assert root._connection.execute(
        "SELECT accepted_count FROM review_preparation_presentation "
        "WHERE row_id='trigger:source_added'"
    ).fetchone() == (1,)


@pytest.mark.parametrize(
    ("reopen", "stage"),
    [
        (_policy_activated, "_before_projection"),
        (_field_handed_back, "_before_projection"),
        (_failed_scan_tried_again, "_discover"),
    ],
)
def test_resume_lets_work_in_flight_finish_before_it_asks_for_the_source(
    library: Library,
    monkeypatch: pytest.MonkeyPatch,
    reopen: Callable[[Library], None],
    stage: str,
) -> None:
    """Lanes run through a pause, so Resume can land inside an action. That
    action settles, and the next pass after its scan closes asks for the
    source, with no poll due."""
    root, pipeline = library.root, library.pipeline
    pipeline._libraries[("primary", "ebooks")] = ("lib-1", NEW_PRODUCER)
    supervisor = ReviewPreparationSupervisor(
        pipeline, polling_interval_seconds=86_400, clock=lambda: library.now[0]
    )
    supervisor.set_paused(True)
    with root._connection:
        request_source_scans(root._connection, (("primary", "ebooks"),), 31)
    library.now[0] = 32
    reopen(library)
    run = getattr(pipeline, stage)
    resumed: list[tuple[str, str, int]] = []

    def resume_inside(*arguments: Any) -> Any:
        if not resumed:
            supervisor.set_paused(False)
            resumed.append(_scan(library))
        return run(*arguments)

    monkeypatch.setattr(pipeline, stage, resume_inside)
    library.drain()

    assert not pipeline.recovery_required
    assert [(producer, mark) for _state, producer, mark in resumed] == [(PRODUCER, 1)]
    assert _scan(library) == ("completed", PRODUCER, 1)

    library.external.clear()
    library.now[0] += 1
    supervisor._schedule_due()
    assert _scan(library) == ("queued", NEW_PRODUCER, 0)
    library.drain()
    library.now[0] += 1
    supervisor._schedule_due()
    assert library.external.count("discovery") == 1
    assert _scan(library) == ("completed", NEW_PRODUCER, 0)
    assert root._connection.execute(
        "SELECT accepted_count FROM review_preparation_presentation "
        "WHERE row_id='trigger:source_added'"
    ).fetchone() == (1,)
