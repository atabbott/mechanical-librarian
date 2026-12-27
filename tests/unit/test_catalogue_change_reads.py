"""A scan reads an item's detail again only when its list row changed (#2373).

Audiobookshelf's `updatedAt` stays the same through library-wide renames
(tags, genres, authors, series, narrators) and track reordering, measured on
2.39.0 and 3.0.1, so the whole list row is the signal, and every entry is read
again at least once a day and on the first scan after the stages are composed.
"""

from __future__ import annotations

import copy
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import fields, replace
from pathlib import Path
from typing import cast

import httpx
import pytest

from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    AudiobookshelfCatalogueReader,
)
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.application.catalogue import (
    FULL_READ_SECONDS,
    CatalogueEntry,
    CatalogueError,
    CatalogueRepository,
    RefreshCurrentCatalogue,
    TargetConnectionError,
    catalogue_fingerprint,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    ReportLimits,
    ReviewWebConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.metadata_report import CurrentnessError
from mechanical_librarian.application.provider_recovery_evidence import (
    ProviderFailureObserver,
)
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineError,
    ReviewPipelineRepository,
)
from mechanical_librarian.application.review_pipeline_stages import ReviewPipelineStages
from mechanical_librarian.domain.owner_settings import ServerSettings
from mechanical_librarian.infrastructure.configuration import ReviewInput

START = 1_800_000_000


class FakeAudiobookshelf:
    """One book library whose rows and details the test edits between scans."""

    def __init__(self, count: int) -> None:
        self.rows: dict[str, dict[str, object]] = {}
        self.details: dict[str, dict[str, object]] = {}
        self.requests: list[str] = []
        for number in range(count):
            self.add(f"item-{number:04d}")

    def add(self, identifier: str) -> None:
        self.details[identifier] = {
            "id": identifier,
            "libraryId": "library-1",
            "updatedAt": 1,
            "media": {
                "metadata": {
                    "title": f"Title {identifier}",
                    "authors": [{"name": "Ada"}],
                },
                "ebookFile": {
                    "ebookFormat": "epub",
                    "ino": f"inode-{identifier}",
                    "metadata": {"relPath": f"{identifier}/book.epub", "size": 7},
                },
            },
        }
        self.rows[identifier] = {
            "id": identifier,
            "libraryId": "library-1",
            "updatedAt": 1,
            "media": {
                "metadata": {"title": f"Title {identifier}", "authorName": "Ada"}
            },
        }

    def rename_author(self, identifier: str, name: str) -> None:
        """What an author rename does: both change, `updatedAt` does not."""
        self.rows[identifier]["media"]["metadata"]["authorName"] = name
        self.details[identifier]["media"]["metadata"]["authors"] = [{"name": name}]

    def set_tags(self, identifier: str, *tags: str) -> None:
        """What a tag edit does: `media.tags` alone changes, in both."""
        self.rows[identifier]["media"]["tags"] = list(tags)
        self.details[identifier]["media"]["tags"] = list(tags)

    def detail_requests(self) -> list[str]:
        return [path for path in self.requests if path.startswith("/api/items/")]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        if path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if path == "/api/libraries/library-1/items":
            page = int(request.url.params["page"])
            limit = int(request.url.params["limit"])
            ordered = [self.rows[key] for key in sorted(self.rows)]
            return httpx.Response(
                200,
                json={
                    "total": len(ordered),
                    "results": copy.deepcopy(
                        ordered[page * limit : (page + 1) * limit]
                    ),
                },
            )
        return httpx.Response(
            200, json=copy.deepcopy(self.details[path.rsplit("/", 1)[1]])
        )

    def reader(self) -> AudiobookshelfCatalogueReader:
        return AudiobookshelfCatalogueReader(
            client_factory=lambda _: httpx.Client(
                transport=httpx.MockTransport(self.handler),
                base_url="https://abs.invalid",
            ),
            mounts={},
            maximum_bytes=65_536,
            timeout_seconds=1,
        )


def _configuration(timeout: int = 10) -> ApplicationConfiguration:
    return ApplicationConfiguration(
        (TargetConnectionConfiguration("primary", "https://abs.invalid", "/token"),),
        (LibraryConfiguration("books", "primary", "library-1", "book", None, ()),),
        (),
        (),
        ReportLimits(timeout_seconds=timeout),
    )


@pytest.fixture
def repository() -> Iterator[CatalogueRepository]:
    with tempfile.TemporaryDirectory() as directory:
        value = open_catalogue(Path(directory) / "catalogue.sqlite3", create=True)
        try:
            yield value
        finally:
            value.close()


def _scan(
    service: FakeAudiobookshelf,
    repository: CatalogueRepository,
    now: int,
    *,
    valid_from: int = START,
    configuration: ApplicationConfiguration | None = None,
) -> dict[str, CatalogueEntry]:
    configuration = configuration or _configuration()
    service.requests.clear()
    RefreshCurrentCatalogue(service.reader(), repository).refresh_library(
        configuration, "primary", "books", now=now, valid_from=valid_from
    )
    return {
        entry.item_id: entry
        for entry in repository.inspect(catalogue_fingerprint(configuration).digest)
    }


def test_second_scan_of_an_unchanged_library_reads_only_the_list(
    repository: CatalogueRepository,
) -> None:
    service = FakeAudiobookshelf(1_000)
    first = _scan(service, repository, START)
    # The libraries list, ten full list pages and the short page that ends
    # the list (#2621), then every item's detail.
    assert len(service.requests) == 1 + 11 + 1_000
    second = _scan(service, repository, START + 300)
    # The libraries list and the eleven list pages; no item's detail.
    assert len(service.requests) == 12
    assert service.detail_requests() == []
    assert second == first
    assert {entry.read_at for entry in second.values()} == {START}


def test_a_row_change_without_a_new_change_date_reads_that_item_again(
    repository: CatalogueRepository,
) -> None:
    service = FakeAudiobookshelf(3)
    first = _scan(service, repository, START)
    service.rename_author("item-0001", "Ada Lovelace")
    second = _scan(service, repository, START + 300)
    assert service.detail_requests() == ["/api/items/item-0001"]
    assert second["item-0001"].authors == ("Ada Lovelace",)
    assert (
        second["item-0001"].source_fingerprint != first["item-0001"].source_fingerprint
    )
    assert second["item-0001"].read_at == START + 300
    assert second["item-0000"].read_at == START


def test_a_tag_only_edit_moves_the_fingerprint_that_prepares_a_work_again(
    repository: CatalogueRepository,
) -> None:
    """Tags are read beside the metadata, so an edit to them alone went
    unnoticed and the work kept its earlier report (#2374)."""
    service = FakeAudiobookshelf(2)
    seen = [_scan(service, repository, START)]
    for number, tags in enumerate(((), ("Owned",), ("Owned", "Read")), start=1):
        service.set_tags("item-0001", *tags)
        seen.append(_scan(service, repository, START + 300 * number))
        assert service.detail_requests() == ["/api/items/item-0001"]
    assert len({scan["item-0001"].source_fingerprint for scan in seen}) == 4
    assert len({scan["item-0000"].source_fingerprint for scan in seen}) == 1
    # Nothing changed since: nothing is read, and the fingerprint stands.
    again = _scan(service, repository, START + 1_200)
    assert service.detail_requests() == []
    assert again["item-0001"].source_fingerprint == (
        seen[-1]["item-0001"].source_fingerprint
    )


def test_a_new_item_is_read(repository: CatalogueRepository) -> None:
    service = FakeAudiobookshelf(2)
    _scan(service, repository, START)
    service.add("item-new")
    second = _scan(service, repository, START + 300)
    assert service.detail_requests() == ["/api/items/item-new"]
    assert set(second) == {"item-0000", "item-0001", "item-new"}


@pytest.mark.parametrize(
    ("elapsed", "read_again"),
    [(FULL_READ_SECONDS - 1, False), (FULL_READ_SECONDS, True)],
    ids=["within_a_day", "a_day_later"],
)
def test_every_entry_is_read_again_once_a_day(
    repository: CatalogueRepository, elapsed: int, read_again: bool
) -> None:
    # A track reorder changes no list row, so only this read catches it.
    service = FakeAudiobookshelf(2)
    _scan(service, repository, START)
    _scan(service, repository, START + elapsed)
    assert len(service.detail_requests()) == (2 if read_again else 0)


def test_entries_read_before_the_stages_were_composed_are_read_again(
    repository: CatalogueRepository,
) -> None:
    # A restart or an upgrade: the new build makes every entry itself.
    service = FakeAudiobookshelf(2)
    _scan(service, repository, START)
    _scan(service, repository, START + 300, valid_from=START + 200)
    assert len(service.detail_requests()) == 2


def test_an_entry_read_in_the_future_is_read_again(
    repository: CatalogueRepository,
) -> None:
    # The clock stepped back: the stored time says nothing about freshness.
    service = FakeAudiobookshelf(2)
    _scan(service, repository, START + 600, valid_from=START)
    _scan(service, repository, START + 300, valid_from=START)
    assert len(service.detail_requests()) == 2


def test_an_item_that_changed_while_it_was_read_is_read_again(
    repository: CatalogueRepository,
) -> None:
    service = FakeAudiobookshelf(1)
    service.details["item-0000"]["updatedAt"] = 2
    first = _scan(service, repository, START)
    assert first["item-0000"].unread == "changed"
    _scan(service, repository, START + 300)
    assert service.detail_requests() == ["/api/items/item-0000"]


def test_a_configuration_change_reads_everything(
    repository: CatalogueRepository,
) -> None:
    service = FakeAudiobookshelf(2)
    _scan(service, repository, START)
    _scan(service, repository, START + 300, configuration=_configuration(timeout=11))
    assert len(service.detail_requests()) == 2


def test_a_refresh_without_a_time_reads_everything(
    repository: CatalogueRepository,
) -> None:
    service = FakeAudiobookshelf(2)
    _scan(service, repository, START)
    service.requests.clear()
    RefreshCurrentCatalogue(service.reader(), repository).refresh_library(
        _configuration(), "primary", "books"
    )
    assert len(service.detail_requests()) == 2
    RefreshCurrentCatalogue(service.reader(), repository).refresh(_configuration())
    assert len(service.detail_requests()) == 4


def test_a_reuse_time_needs_its_window_start(repository: CatalogueRepository) -> None:
    with pytest.raises(CatalogueError):
        RefreshCurrentCatalogue(
            FakeAudiobookshelf(1).reader(), repository
        ).refresh_library(_configuration(), "primary", "books", now=START)


def test_read_bookkeeping_is_stored_but_not_part_of_an_entry_value(
    repository: CatalogueRepository,
) -> None:
    service = FakeAudiobookshelf(1)
    entry = _scan(service, repository, START)["item-0000"]
    assert entry.read_at == START
    assert entry.listing_digest is not None and len(entry.listing_digest) == 64
    assert replace(entry, listing_digest=None, read_at=None) == entry


@pytest.mark.parametrize(
    "fields",
    [
        {"listing_digest": "A" * 64},
        {"listing_digest": "a" * 63},
        {"read_at": -1},
        {"read_at": True},
    ],
    ids=["upper_hex", "short_digest", "negative_time", "boolean_time"],
)
def test_read_bookkeeping_is_validated(fields: dict[str, object]) -> None:
    with pytest.raises(CatalogueError):
        CatalogueEntry(
            "primary",
            "books",
            "library-1",
            "item",
            1,
            "Title",
            (),
            True,
            False,
            "none",
            **fields,  # type: ignore[arg-type]
        )


def test_an_item_named_to_read_again_is_read_again(
    repository: CatalogueRepository,
) -> None:
    service = FakeAudiobookshelf(2)
    _scan(service, repository, START)
    service.requests.clear()
    RefreshCurrentCatalogue(service.reader(), repository).refresh_library(
        _configuration(),
        "primary",
        "books",
        now=START + 300,
        valid_from=START,
        read_again=frozenset({"item-0001"}),
    )
    assert service.detail_requests() == ["/api/items/item-0001"]


def _unreachable(*_arguments: object) -> object:
    raise AssertionError("discovery alone must not reach this")


def _stages(
    service: FakeAudiobookshelf,
    catalogue_path: Path,
    clock: Callable[[], int],
    generate_report: Callable[..., str] | None = None,
) -> ReviewPipelineStages:
    return ReviewPipelineStages(
        configuration=_configuration(),
        catalogue=lambda create: open_catalogue(catalogue_path, create=create),
        catalogue_reader=service.reader(),
        probe_connection=cast("Callable[..., None]", _unreachable),
        connections=frozenset({"primary"}),
        repository_factory=cast("Callable[[], ReviewPipelineRepository]", _unreachable),
        recover_artifacts=lambda: None,
        generate_report=generate_report or cast("Callable[..., str]", _unreachable),
        create_proposal_set=cast("Callable[..., str]", _unreachable),
        admit_review_case=cast("Callable[..., str]", _unreachable),
        cover_considerations=cast(
            "Callable[[ReviewPipelineRepository], CoverConsiderationService]",
            _unreachable,
        ),
        recovery_observer=cast(ProviderFailureObserver, object()),
        drain_outbox=cast("Callable[..., None]", _unreachable),
        discovery_lock=threading.Lock(),
        clock=clock,
    )


def test_discovery_reuses_only_entries_read_since_its_own_first_scan(
    tmp_path: Path,
) -> None:
    service = FakeAudiobookshelf(2)
    catalogue_path = tmp_path / "catalogue.sqlite3"
    times = iter([START, START + 300, START + 400])
    first = _stages(service, catalogue_path, lambda: next(times))
    # composed while the first still scans
    restarted = _stages(service, catalogue_path, lambda: next(times))
    first.discover("primary", "books")  # its first scan, START: reads both
    assert len(service.detail_requests()) == 2
    service.requests.clear()
    first.discover("primary", "books")  # START + 300: reuses both
    assert service.detail_requests() == []
    service.requests.clear()
    restarted.discover("primary", "books")  # its first scan, START + 400
    assert len(service.detail_requests()) == 2  # an earlier generation's reads


def _doubting_stages(
    service: FakeAudiobookshelf, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ReviewPipelineStages, Callable[[], None]]:
    """Stages whose returned call is a work's read finding item-0001 changed."""
    times = iter(range(START, START + 3_000, 300))

    def changed(*_arguments: object) -> str:
        raise CurrentnessError("target file changed")

    stages = _stages(
        service, tmp_path / "catalogue.sqlite3", lambda: next(times), changed
    )
    generation, fingerprint, entries = stages.discover("primary", "books")
    entry = next(value for value in entries if value.item_id == "item-0001")
    action = PipelineAction(
        "work-1",
        "scan-1",
        "extraction",
        1,
        "primary",
        "books",
        "library-1",
        "0" * 64,
        catalogue_generation=generation,
        catalogue_fingerprint=fingerprint,
        item_id="item-0001",
        file_identity=entry.file_identity,
        source_revision=0,
        source_fingerprint=entry.source_fingerprint,
    )
    # The fake library has no mount, so no entry is eligible; that check is
    # not what these tests are about.
    monkeypatch.setattr(stages, "_require_eligible_entry", lambda _action: None)

    def find_change() -> None:
        with pytest.raises(ReviewPipelineError) as raised:
            stages.extract(cast("ReviewPipelineRepository", object()), action, False)
        assert raised.value.code == "stale"

    return stages, find_change


def test_a_file_change_preparation_finds_is_read_at_the_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A track reorder changes no list row, so the reused entry keeps the old
    # file identity; the work's own read finds the change, and the rescan
    # it asks for must not hand the same entry back for a day.
    service = FakeAudiobookshelf(2)
    stages, find_change = _doubting_stages(service, tmp_path, monkeypatch)
    find_change()
    service.requests.clear()
    stages.discover("primary", "books")  # the rescan: only that item
    assert service.detail_requests() == ["/api/items/item-0001"]
    service.requests.clear()
    stages.discover("primary", "books")  # read once, then reused again
    assert service.detail_requests() == []


def test_a_file_change_found_while_the_rescan_reads_it_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The change is found again while the rescan is reading that very item,
    # so what the rescan publishes may already be out of date.
    service = FakeAudiobookshelf(2)
    stages, find_change = _doubting_stages(service, tmp_path, monkeypatch)
    find_change()
    served = service.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/items/item-0001":
            find_change()
        return served(request)

    monkeypatch.setattr(service, "handler", handler)
    stages.discover("primary", "books")
    monkeypatch.setattr(service, "handler", served)
    service.requests.clear()
    stages.discover("primary", "books")
    assert service.detail_requests() == ["/api/items/item-0001"]


def test_a_doubt_outlives_a_rescan_that_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = FakeAudiobookshelf(2)
    stages, find_change = _doubting_stages(service, tmp_path, monkeypatch)
    find_change()
    served = service.handler
    monkeypatch.setattr(
        service, "handler", lambda _request: httpx.Response(503, json={})
    )
    with pytest.raises((TargetConnectionError, ReviewPipelineError)):
        stages.discover("primary", "books")
    monkeypatch.setattr(service, "handler", served)
    service.requests.clear()
    stages.discover("primary", "books")
    assert service.detail_requests() == ["/api/items/item-0001"]


def _web_default() -> object:
    (value,) = (
        item.default
        for item in fields(ReviewWebConfiguration)
        if item.name == "library_polling_interval_seconds"
    )
    return value


def _settings_default() -> object:
    return ServerSettings.model_fields["library_polling_interval_seconds"].default


def _input_default() -> object:
    return ReviewInput.model_fields["library_polling_interval_seconds"].default


@pytest.mark.parametrize(
    "default",
    [_web_default, _settings_default, _input_default],
    ids=["web_configuration", "owner_settings", "file_configuration"],
)
def test_scans_run_every_five_minutes_by_default(
    default: Callable[[], object],
) -> None:
    """Each place that names the interval's default names 300 seconds
    (#2373); a stored document keeps the interval it names."""
    assert default() == 300
