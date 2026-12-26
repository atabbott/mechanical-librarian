"""No name, title or item id reaches a process event (#1522).

A work is prepared through the real pipeline with sentinel author and
narrator forms and a sentinel title, its next reading failing, then the
three Names routes read it. Each answer carries the forms and the title, as
the owner reads them; none of them, nor the item id, reaches stderr.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.name_variants import name_form_digest
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from tests.support.prepared_library import PRODUCER, prepared
from tests.unit.test_browser_wire_fixtures import _signed_in

AUTHORS = ("Sentinelauthor Quillfeather", "SENTINELAUTHOR QUILLFEATHER")
NARRATORS = ("Quietvoice, Sentinelreader", "Sentinelreader Quietvoice")
TITLE = "Sentineltitle of the Hidden Shelf"


def test_no_name_title_or_item_reaches_a_process_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = OwnerSettingsOperations(
        FileOwnerSettingsRepository(
            OwnerSettingsDocument.model_validate(
                {
                    "schema_version": OWNER_SETTINGS_SCHEMA,
                    "revision": 1,
                    "connections": [
                        {
                            "name": "primary",
                            "endpoint": "https://library.example.invalid",
                        }
                    ],
                    "libraries": [
                        {
                            "name": "ebooks",
                            "connection": "primary",
                            "library_id": "lib-1",
                            "media_kind": "ebook",
                        }
                    ],
                }
            )
        )
    )
    with prepared(tmp_path, automatic=False, library_model="publication") as library:
        held = library.held
        assert held is not None
        item = held.target.item
        # The library now holds the sentinels: a scan prepares the work again
        # and publishes its report, and the next scan's reading fails, which
        # writes the preparation's failure event.
        held.write(TargetDestination.TITLE, TITLE)
        held.write(TargetDestination.AUTHORS, AUTHORS)
        held.write(TargetDestination.NARRATORS, NARRATORS)
        for at in (12, 14):
            if at == 14:
                held.revision += 1
                held.failures.append("unknown")
            library.root.request_review_scan("primary", "ebooks", "lib-1", PRODUCER, at)
            library.now[0] = at + 1
            library.drain()
        with _signed_in(tmp_path, library.root, settings=settings) as live:
            answers = [
                live.call("GET", "/api/v1/library/names")[3],
                *(
                    live.call(
                        "GET",
                        "/api/v1/library/names/groups?connection=primary"
                        f"&library=ebooks&role={role}",
                    )[3]
                    for role in ("authors", "narrators")
                ),
                live.call(
                    "GET",
                    "/api/v1/library/names/works?connection=primary&library=ebooks"
                    f"&role=narrators&form={name_form_digest(NARRATORS[0])}",
                )[3],
            ]
    text = json.dumps(answers, ensure_ascii=False)
    # The answers are the owner's view of the sentinels.
    for value in (*AUTHORS, *NARRATORS, TITLE):
        assert value in text
    stderr = capsys.readouterr().err
    events = [json.loads(line) for line in stderr.splitlines()]
    assert events, "the failed reading wrote its event"
    for sentinel in ("sentinelauthor", "sentinelreader", "sentineltitle", item):
        assert sentinel.lower() not in stderr.lower()
