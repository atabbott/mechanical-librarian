"""A library read again downloads no cover it already has.

Synthetic audiobooks go through the real composed report seam with fake
providers offering cover addresses. The real cover transport runs over fake
hosts at socket level, which count every request. The real
`regenerate-derived` then empties the derived state, and the next read finds
each cover in the kept store (#2151, ADR-0113). Without the store
(`cover_downloads=None`, as before this change) the same read downloads every
cover again: that is the count without the change.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import cover_downloads, schema
from mechanical_librarian.adapters.persistence.cover_downloads import (
    SQLiteCoverDownloadStore,
    cover_download_key,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.metadata_report import CoverRedirects
from mechanical_librarian.application.regenerate_derived import regenerate_derived
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.cover_evidence import (
    CoverSourceKind,
    CoverSourceState,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.integration.test_audiobook_provider_activation import (
    _FILE_IDENTITY,
    _PRODUCER,
    _art,
    _AudioInspector,
    _catalogue_entry,
    _configuration,
    _design,
    _FakeAudiobookProvider,
    _TargetReader,
)
from tests.support.ledger_partition import rewrite


def _addresses(item: str) -> tuple[str, str]:
    """The two covers one work's providers offer: Audible's and the store's."""
    return (
        f"https://m.media-amazon.com/images/I/{item}._SL500_.jpg",
        f"https://is1-ssl.mzstatic.com/image/thumb/{item}/100x100bb.jpg",
    )


class _Hosts:
    """Fake DNS, sockets and TLS for every cover host; counts each request."""

    def __init__(self, items: tuple[str, ...]) -> None:
        self.pictures = {
            address: _art(_design(seed))
            for seed, address in enumerate(
                address for item in items for address in _addresses(item)
            )
        }
        self.requests: Counter[str] = Counter()
        self.bytes = 0

    def taken(self) -> tuple[Counter[str], int]:
        counted = (self.requests.copy(), self.bytes)
        self.requests.clear()
        self.bytes = 0
        return counted

    @contextmanager
    def serving(self) -> Iterator[None]:
        hosts = self

        class _Socket:
            host = ""
            answer = bytearray()

            def __enter__(self) -> _Socket:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def close(self) -> None:
                return None

            def getpeername(self) -> tuple[str, int]:
                return ("8.8.8.8", 443)

            def settimeout(self, _value: float) -> None:
                return None

            def sendall(self, value: bytes) -> None:
                path = value.split(b"\r\n", 1)[0].decode("ascii").split(" ")[1]
                address = f"https://{self.host}{path}"
                hosts.requests[address] += 1
                body = hosts.pictures[address]
                hosts.bytes += len(body)
                self.answer = bytearray(
                    b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )

            def recv(self, maximum: int) -> bytes:
                value = bytes(self.answer[:maximum])
                del self.answer[:maximum]
                return value

        class _Context:
            def wrap_socket(self, raw: _Socket, *, server_hostname: str) -> _Socket:
                raw.host = server_hostname
                return raw

        with (
            patch(
                "socket.getaddrinfo",
                side_effect=lambda *_args, **_kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
            ),
            patch(
                "socket.create_connection",
                side_effect=lambda *_args, **_kwargs: _Socket(),
            ),
            patch("ssl.create_default_context", return_value=_Context()),
        ):
            yield


def _providers(item: str) -> dict[str, _FakeAudiobookProvider]:
    audible, store = _addresses(item)
    return {
        "audible_catalog": _FakeAudiobookProvider(
            "audible",
            "audible_catalog",
            [],
            cover_kind=CoverSourceKind.AUDIBLE_CATALOG,
            cover_url=audible,
        ),
        "audnexus": _FakeAudiobookProvider("enrichment", "audnexus", []),
        "audiosilo": _FakeAudiobookProvider("silo", "audiosilo", []),
        "itunes_search": _FakeAudiobookProvider(
            "store",
            "itunes_search",
            [],
            cover_kind=CoverSourceKind.ITUNES_SEARCH,
            cover_url=store,
        ),
    }


@dataclass
class _Volume:
    root: Path
    hosts: _Hosts
    items: tuple[str, ...]
    reports: dict[str, MetadataReport] = field(default_factory=dict)

    @property
    def database(self) -> Path:
        return self.root / "reports.sqlite"

    @property
    def private(self) -> Path:
        return self.root / "private"

    def read(self, *, kept: bool, research: tuple[str, ...] = ()) -> None:
        """Scan the library and prepare each work's report through the real
        composer, with the kept store or without it."""
        composition.CoverArtifactStore(self.root / "artifacts", create=True)
        store = (
            SQLiteCoverDownloadStore.open(self.private / "cover-downloads.sqlite")
            if kept
            else None
        )
        repository = open_repository(self.database)
        providers: dict[str, _FakeAudiobookProvider] = {}
        self.reports = {}

        def adapter(authority: str) -> Any:
            return lambda *_args, **_kwargs: providers[authority]

        try:
            repository.request_review_scan("primary", "fiction", "lib-1", _PRODUCER, 10)
            discovery = repository.claim_review_pipeline_action(11)
            assert discovery is not None
            repository.complete_review_discovery(
                discovery,
                1,
                "a" * 64,
                tuple(replace(_catalogue_entry(), item_id=item) for item in self.items),
                12,
            )
            with ExitStack() as stack:
                for name, value in (
                    ("AudiobookshelfItemReader", _TargetReader),
                    ("IsolatedAudioInspector", _AudioInspector),
                ):
                    stack.enter_context(patch.object(composition, name, value))
                for name in (
                    "audible_catalog",
                    "audnexus",
                    "audiosilo",
                    "itunes_search",
                ):
                    stack.enter_context(
                        patch.object(
                            composition, f"{name}_client", return_value=object()
                        )
                    )
                for name, cls in (
                    ("audible_catalog", "AudibleCatalogMetadataProvider"),
                    ("audnexus", "AudnexusMetadataProvider"),
                    ("audiosilo", "AudioSiloMetadataProvider"),
                    ("itunes_search", "ITunesSearchMetadataProvider"),
                ):
                    stack.enter_context(
                        patch.object(composition, cls, side_effect=adapter(name))
                    )
                stack.enter_context(self.hosts.serving())
                for now in range(13, 13 + 4 * len(self.items)):
                    action = repository.claim_review_pipeline_action(now)
                    if action is None:
                        break
                    if action.stage != "extraction":
                        # Only the report is under test: settle the rest so
                        # the next work is claimed.
                        repository.fail_review_pipeline_action(
                            action, "failed", False, now
                        )
                        continue
                    item = action.item_id
                    assert item is not None
                    providers.update(_providers(item))
                    if item in research:
                        action = replace(action, research=True)
                    self.reports[item] = MetadataReport.from_json(
                        composition.run_metadata_report_loaded(
                            _configuration(True, True),
                            self.database,
                            self.root / "artifacts",
                            "primary",
                            "fiction",
                            item,
                            0,
                            expected_file_identity=_FILE_IDENTITY,
                            review_action=action,
                            pipeline_repository=repository,
                            recover_artifacts=False,
                            cover_downloads=store,
                        )
                    )
        finally:
            repository.close()
            if store is not None:
                store.close()
        # Every work was prepared and published in this read.
        assert set(self.reports) == set(self.items)

    def regenerate(self) -> None:
        """Run `regenerate-derived` as an upgrade leaves it: the ledger names
        another derived version."""
        assert (
            rewrite(
                self.database,
                f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}",
            )
            == 1
        )
        lines: list[str] = []

        def not_configured() -> Any:
            raise FileNotFoundError

        status = cli.render(
            regenerate_derived(
                SQLiteRegenerationStore(self.database, lambda: 1_700_000_000),
                retire_pending=False,
                configuration=not_configured,
            ),
            lines.append,
        )
        assert status == 0, lines

    def kept_rows(self) -> list[tuple[object, ...]]:
        path = self.private / "cover-downloads.sqlite"
        if not path.exists():
            return []
        with sqlite3.connect(path) as connection:
            return connection.execute(
                "SELECT address_digest,content_digest,fetched_at_us "
                "FROM cover_downloads ORDER BY address_digest"
            ).fetchall()

    def retrieved(self) -> dict[str, set[str]]:
        return {
            item: {
                source.artifact.artifact_id
                for source in report.cover_sources
                if source.state is CoverSourceState.RETRIEVED
                and source.artifact is not None
            }
            for item, report in self.reports.items()
        }


def _volume(root: Path, items: tuple[str, ...]) -> _Volume:
    root.mkdir(mode=0o700)
    (root / "private").mkdir(mode=0o700)
    return _Volume(root, _Hosts(items), items)


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "store_absent"])
def test_a_regeneration_downloads_no_cover_again(
    tmp_path: Path, kept: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    volume = _volume(tmp_path / "data", ("item-1", "item-2"))
    volume.read(kept=kept)
    first, first_bytes = volume.hosts.taken()
    addresses = {address for item in volume.items for address in _addresses(item)}
    # Every work's two covers, downloaded once each.
    assert first == Counter(dict.fromkeys(addresses, 1))
    published = volume.retrieved()
    assert all(len(value) == 2 for value in published.values())
    rows = volume.kept_rows()
    assert len(rows) == (4 if kept else 0)

    volume.regenerate()
    # The command never touches the private store.
    assert volume.kept_rows() == rows
    volume.read(kept=kept)
    again, again_bytes = volume.hosts.taken()
    if kept:
        assert (again, again_bytes) == (Counter(), 0)
    else:
        # Without the store: the count without this change.
        assert (again, again_bytes) == (first, first_bytes)
    # The same bytes give the same evidence.
    assert volume.retrieved() == published
    assert volume.kept_rows() == rows
    assert "cover_download_store" not in capsys.readouterr().err


def test_a_searched_book_fetches_its_own_covers_and_no_other_books(
    tmp_path: Path,
) -> None:
    volume = _volume(tmp_path / "data", ("item-1", "item-2"))
    named = {
        cover_download_key(address, CoverRedirects.NONE): address
        for item in volume.items
        for address in _addresses(item)
    }

    def fetched_at() -> dict[str, object]:
        return {named[str(row[0])]: row[2] for row in volume.kept_rows()}

    volume.read(kept=True)
    volume.hosts.taken()
    first = fetched_at()
    volume.regenerate()
    volume.read(kept=True, research=("item-1",))
    again, _ = volume.hosts.taken()
    # The searched book's covers are fetched and replace what was kept; the
    # other book's are reused untouched.
    assert again == Counter(dict.fromkeys(_addresses("item-1"), 1))
    after = fetched_at()
    assert set(after) == set(first)
    for address in _addresses("item-1"):
        assert after[address] > first[address]  # type: ignore[operator]  # reason: fetched_at_us is an INTEGER column
    for address in _addresses("item-2"):
        assert after[address] == first[address]


def test_a_library_over_the_bound_stays_within_it_and_publishes_every_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = tuple(f"item-{index}" for index in range(6))
    volume = _volume(tmp_path / "data", items)
    largest = max(len(picture) for picture in volume.hosts.pictures.values())
    monkeypatch.setattr(cover_downloads, "MAX_STORE_BYTES", 2 * largest)
    volume.read(kept=True)
    first, _ = volume.hosts.taken()
    assert sum(first.values()) == 12
    assert all(len(value) == 2 for value in volume.retrieved().values())
    with sqlite3.connect(volume.private / "cover-downloads.sqlite") as connection:
        ((total,),) = connection.execute(
            "SELECT coalesce(sum(content_bytes),0) FROM cover_download_contents"
        ).fetchall()
    assert 0 < total <= 2 * largest


def test_the_store_carried_across_a_clean_rebuild_serves_the_next_read(
    tmp_path: Path,
) -> None:
    items = ("item-1", "item-2")
    volume = _volume(tmp_path / "old", items)
    volume.read(kept=True)
    volume.hosts.taken()
    rows = volume.kept_rows()

    # A clean rebuild that keeps only `private/cover-downloads.sqlite`.
    fresh = _volume(tmp_path / "new", items)
    fresh.hosts = volume.hosts
    kept = fresh.private / "cover-downloads.sqlite"
    shutil.copy2(volume.private / "cover-downloads.sqlite", kept)
    os.chmod(kept, 0o600)
    fresh.read(kept=True)
    assert fresh.hosts.taken() == (Counter(), 0)
    assert fresh.retrieved() == volume.retrieved()
    assert fresh.kept_rows() == rows
