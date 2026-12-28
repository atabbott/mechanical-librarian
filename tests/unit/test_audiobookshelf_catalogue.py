from __future__ import annotations

import hashlib
import json
import socket
import ssl
import tempfile
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mechanical_librarian.adapters.library_services import audiobookshelf_catalogue
from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    AudiobookshelfCatalogueReader,
    _get,
    _item_path,
    included_audio_records,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    _entry as catalogue_entry,
)
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CatalogueLibraryError,
    ItemFile,
    RefreshCurrentCatalogue,
    TargetConnectionError,
    catalogue_fingerprint,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    MediaMountConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.provider_recovery_evidence import (
    ProviderFailureObserver,
)
from mechanical_librarian.application.review_pipeline import (
    ReviewPipelineRepository,
    ReviewPreparationPipeline,
)
from mechanical_librarian.application.review_pipeline_stages import ReviewPipelineStages
from mechanical_librarian.domain.audio_inspection import (
    MAX_AUDIO_FILE_RECORDS,
    MAX_AUDIO_TRACKS,
)
from mechanical_librarian.domain.metadata_report import ProviderStatus, canonical_json
from mechanical_librarian.infrastructure.security.credentials import (
    target_client_token,
)
from tests.support.file_census import MountedLibrary
from tests.support.listed_files import (
    SERVICE,
    answering_reader,
    item_detail,
    recorded_details,
)
from tests.support.loopback import answering
from tests.support.tls import synthetic_tls_identity


def _library(
    name: str = "books", identifier: str = "library-1"
) -> LibraryConfiguration:
    return LibraryConfiguration(name, "primary", identifier, "book", None, ())


def _item(identifier: str = "item-1") -> dict[str, object]:
    return {
        "id": identifier,
        "libraryId": "library-1",
        "updatedAt": 1,
        "media": {
            "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode",
                "metadata": {"relPath": "books/title.epub", "size": 7},
            },
        },
    }


def test_probe_requires_every_configured_book_library() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/libraries"
        return httpx.Response(
            200,
            json={
                "libraries": [
                    {"id": "library-1", "mediaType": "book"},
                    {"id": "audio", "mediaType": "podcast"},
                ]
            },
        )

    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(TargetConnectionError) as raised:
        reader.probe_connection("primary", (_library(), _library("history", "missing")))
    assert raised.value.code == "unavailable"


def test_aggregate_capacity_is_checked_before_any_detail_request() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(200, json={"total": 2, "results": [{"id": "item-1"}]})
        raise AssertionError("details must not be fetched")

    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(CatalogueError):
        reader.read_library("primary", _library(), 1)
    assert requests == ["/api/libraries", "/api/libraries/library-1/items"]


def test_singular_unmounted_book_is_catalogued_but_not_eligible_and_matches_item_identity() -> (
    None
):
    detail = _item()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "results": [
                        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
                    ],
                },
            )
        return httpx.Response(200, json=detail)

    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    entry = reader.read_library("primary", _library(), 10).entries[0]
    expected = hashlib.sha256(
        canonical_json(
            {
                "format": "epub",
                "inode": "inode",
                "relative": "books/title.epub",
                "size": 7,
            }
        ).encode("utf-8")
    ).hexdigest()
    assert (entry.classification, entry.eligible, entry.file_identity) == (
        "singular-supported",
        False,
        expected,
    )


def test_untrimmed_title_is_retained_as_attention_without_hiding_valid_sibling() -> (
    None
):
    valid = _item("valid")
    untrimmed = _item("untrimmed")
    invalid = _item("invalid")
    surrogate = _item("surrogate")
    untrimmed["media"]["metadata"]["title"] = "  Needs attention  "
    invalid["media"]["metadata"]["title"] = "   "
    surrogate["media"]["metadata"]["title"] = "\ud800"
    details = {
        "valid": valid,
        "untrimmed": untrimmed,
        "invalid": invalid,
        "surrogate": surrogate,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(
                200,
                json={
                    "total": 4,
                    "results": [
                        {"id": "valid", "libraryId": "library-1", "updatedAt": 1},
                        {
                            "id": "untrimmed",
                            "libraryId": "library-1",
                            "updatedAt": 1,
                        },
                        {"id": "invalid", "libraryId": "library-1", "updatedAt": 1},
                        {"id": "surrogate", "libraryId": "library-1", "updatedAt": 1},
                    ],
                },
            )
        return httpx.Response(
            200,
            content=json.dumps(
                details[request.url.path.rsplit("/", 1)[1]], ensure_ascii=True
            ).encode("utf-8"),
            headers={"content-type": "application/json"},
        )

    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    configuration = ApplicationConfiguration(
        (TargetConnectionConfiguration("primary", "https://abs.invalid", "/token"),),
        (_library(),),
        (),
        (),
    )
    with tempfile.TemporaryDirectory() as directory:
        repository = open_catalogue(Path(directory) / "catalogue.sqlite", create=True)
        RefreshCurrentCatalogue(reader, repository).refresh(configuration)
        entries = repository.inspect(catalogue_fingerprint(configuration).digest)
        repository.close()

    assert [
        (entry.item_id, entry.title, entry.classification) for entry in entries
    ] == [
        ("invalid", "Untitled work", "needs-attention"),
        ("surrogate", "Untitled work", "needs-attention"),
        ("untrimmed", "Needs attention", "needs-attention"),
        ("valid", "Title", "singular-supported"),
    ]
    corrected = _item("untrimmed")
    corrected["media"]["metadata"]["title"] = "Needs attention"
    assert (
        next(
            entry for entry in entries if entry.item_id == "untrimmed"
        ).source_fingerprint
        != catalogue_entry(
            "primary",
            _library(),
            None,
            {"id": "untrimmed", "libraryId": "library-1", "updatedAt": 1},
            corrected,
        ).source_fingerprint
    )
    different_surrogate = _item("surrogate")
    different_surrogate["media"]["metadata"]["title"] = "\ud801"
    assert (
        next(
            entry for entry in entries if entry.item_id == "surrogate"
        ).source_fingerprint
        != catalogue_entry(
            "primary",
            _library(),
            None,
            {"id": "surrogate", "libraryId": "library-1", "updatedAt": 1},
            different_surrogate,
        ).source_fingerprint
    )


@pytest.mark.parametrize(
    ("status", "code"),
    (
        pytest.param(401, "authentication", id="authentication"),
        pytest.param(403, "authorization", id="authorization"),
        pytest.param(500, "unavailable", id="status"),
    ),
)
def test_status_connection_classifications_are_preserved(
    status: int, code: str
) -> None:
    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(status)),
            base_url="https://abs.invalid",
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(TargetConnectionError) as raised:
        reader.read_library("primary", _library(), 10)
    assert raised.value.code == code


@pytest.mark.parametrize(
    "error",
    (
        pytest.param(httpx.ConnectError("offline"), id="transport"),
        pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
    ),
)
def test_transport_connection_classifications_are_preserved(
    error: httpx.TransportError,
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise error

    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(TargetConnectionError) as raised:
        reader.read_library("primary", _library(), 10)
    assert raised.value.code == "unavailable"


@pytest.mark.parametrize(
    ("answer", "code"),
    (
        # A certificate no authority signed, and a server that speaks no TLS:
        # time fixes neither, so both wait for the owner (ADR-0055).
        ("untrusted", "tls"),
        ("no-tls", "tls"),
        # A connection dropped in the handshake, as a restarting proxy does,
        # is a dropped connection and is checked again by itself.
        ("dropped", "unavailable"),
    ),
)
def test_a_real_handshake_failure_names_its_connection_condition(
    tmp_path: Path, answer: str, code: str
) -> None:
    """The HTTP client re-raises a certificate error without a cause, so a
    declared cause in a test hid that a refused certificate read as no answer
    (#2716)."""

    def untrusted(connection: socket.socket) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(*synthetic_tls_identity(tmp_path))
        context.wrap_socket(connection, server_side=True).close()

    def no_tls(connection: socket.socket) -> None:
        connection.recv(16_384)
        connection.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")

    def dropped(connection: socket.socket) -> None:
        connection.recv(16_384)

    answers = {"untrusted": untrusted, "no-tls": no_tls, "dropped": dropped}
    with answering(answers[answer]) as port:
        reader = AudiobookshelfCatalogueReader(
            client_factory=lambda _: target_client_token(
                f"https://127.0.0.1:{port}", "secret-value", 5
            ),
            mounts={},
            maximum_bytes=65_536,
            timeout_seconds=5,
        )
        with pytest.raises(TargetConnectionError) as probed:
            reader.probe_connection("primary", (_library(),))
        with pytest.raises(TargetConnectionError) as read:
            reader.read_library("primary", _library(), 10)
    assert (probed.value.code, read.value.code) == (code, code)


def test_malformed_top_level_catalogue_remains_a_catalogue_failure() -> None:
    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[])),
            base_url="https://abs.invalid",
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(CatalogueError, match="catalogue response is invalid"):
        reader.read_library("primary", _library(), 10)


@pytest.mark.parametrize("libraries", (None, {}, "books"))
def test_non_list_libraries_is_bounded_at_the_catalogue_boundary(
    libraries: object,
) -> None:
    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"libraries": libraries})
            ),
            base_url="https://abs.invalid",
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(CatalogueError, match="catalogue response is invalid"):
        reader.read_library("primary", _library(), 10)
    with pytest.raises(TargetConnectionError) as raised:
        reader.probe_connection("primary", (_library(),))
    assert raised.value.code == "unavailable"


@pytest.mark.parametrize(
    "invalid_title",
    (
        pytest.param("  Needs attention  ", id="untrimmed"),
        pytest.param("\ud800", id="lone_surrogate"),
    ),
)
def test_preparation_discovery_keeps_an_untrimmed_title_out_of_connection_pause(
    invalid_title: str,
) -> None:
    valid = _item("valid")
    untrimmed = _item("untrimmed")
    untrimmed["media"]["metadata"]["title"] = invalid_title
    details = {"valid": valid, "untrimmed": untrimmed}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "results": [
                        {"id": "valid", "libraryId": "library-1", "updatedAt": 1},
                        {"id": "untrimmed", "libraryId": "library-1", "updatedAt": 1},
                    ],
                },
            )
        return httpx.Response(
            200,
            content=json.dumps(
                details[request.url.path.rsplit("/", 1)[1]], ensure_ascii=True
            ).encode("utf-8"),
            headers={"content-type": "application/json"},
        )

    mount = MediaMountConfiguration("media", "/media", "/library", True)
    library = LibraryConfiguration("books", "primary", "library-1", "book", "media", ())
    configuration = ApplicationConfiguration(
        (TargetConnectionConfiguration("primary", "https://abs.invalid", "/token"),),
        (library,),
        (mount,),
        (),
    )
    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={"media": mount},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )

    def unreachable(*_arguments: object) -> object:
        raise AssertionError

    with tempfile.TemporaryDirectory() as directory:
        catalogue_path = Path(directory) / "catalogue.sqlite"
        application_path = Path(directory) / "application.sqlite"
        open_repository(application_path).close()
        stages = ReviewPipelineStages(
            configuration=configuration,
            catalogue=lambda create: open_catalogue(catalogue_path, create=create),
            catalogue_reader=reader,
            probe_connection=cast("Callable[..., None]", unreachable),
            connections=frozenset({"primary"}),
            repository_factory=lambda: open_repository(application_path),
            recover_artifacts=cast("Callable[[], None]", unreachable),
            generate_report=cast("Callable[..., str]", unreachable),
            create_proposal_set=cast("Callable[..., str]", unreachable),
            admit_review_case=cast("Callable[..., str]", unreachable),
            cover_considerations=cast(
                "Callable[[ReviewPipelineRepository], CoverConsiderationService]",
                unreachable,
            ),
            recovery_observer=cast(ProviderFailureObserver, object()),
            drain_outbox=cast("Callable[..., None]", unreachable),
            discovery_lock=threading.Lock(),
            clock=lambda: 1,
        )
        pipeline = ReviewPreparationPipeline(
            repository_factory=lambda: open_repository(application_path),
            libraries=(("primary", "books", "library-1", "f" * 64),),
            discover=stages.discover,
            extract=cast("Callable[..., tuple[str, bool]]", unreachable),
            providers=cast(
                "Callable[[ReviewPipelineRepository, str], tuple[ProviderStatus, ...]]",
                unreachable,
            ),
            propose=cast("Callable[..., str]", unreachable),
            admit=cast("Callable[..., tuple[str, str | None]]", unreachable),
            project=cast("Callable[..., bool]", unreachable),
            clock=lambda: 2,
        )
        pipeline.request("primary", "books")
        assert pipeline.run_next()
        assert pipeline.connection_conditions() == ()
        repository = open_repository(application_path)
        action = repository.claim_review_pipeline_action(3)
        repository.close()
        assert action is not None
        assert (action.stage, action.item_id) == ("extraction", "valid")


def test_preparation_discovery_records_a_missing_item_and_prepares_the_rest() -> None:
    """#2013: one item Audiobookshelf marks missing no longer fails discovery."""
    missing = _item("missing")
    missing["isMissing"] = True
    details = {"valid": _item("valid"), "missing": missing}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "results": [
                        {"id": "valid", "libraryId": "library-1", "updatedAt": 1},
                        {"id": "missing", "libraryId": "library-1", "updatedAt": 1},
                    ],
                },
            )
        return httpx.Response(200, json=details[request.url.path.rsplit("/", 1)[1]])

    mount = MediaMountConfiguration("media", "/media", "/library", True)
    library = LibraryConfiguration("books", "primary", "library-1", "book", "media", ())
    configuration = ApplicationConfiguration(
        (TargetConnectionConfiguration("primary", "https://abs.invalid", "/token"),),
        (library,),
        (mount,),
        (),
    )
    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={"media": mount},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )

    def unreachable(*_arguments: object) -> object:
        raise AssertionError

    with tempfile.TemporaryDirectory() as directory:
        catalogue_path = Path(directory) / "catalogue.sqlite"
        application_path = Path(directory) / "application.sqlite"
        open_repository(application_path).close()
        stages = ReviewPipelineStages(
            configuration=configuration,
            catalogue=lambda create: open_catalogue(catalogue_path, create=create),
            catalogue_reader=reader,
            probe_connection=cast("Callable[..., None]", unreachable),
            connections=frozenset({"primary"}),
            repository_factory=lambda: open_repository(application_path),
            recover_artifacts=cast("Callable[[], None]", unreachable),
            generate_report=cast("Callable[..., str]", unreachable),
            create_proposal_set=cast("Callable[..., str]", unreachable),
            admit_review_case=cast("Callable[..., str]", unreachable),
            cover_considerations=cast(
                "Callable[[ReviewPipelineRepository], CoverConsiderationService]",
                unreachable,
            ),
            recovery_observer=cast(ProviderFailureObserver, object()),
            drain_outbox=cast("Callable[..., None]", unreachable),
            discovery_lock=threading.Lock(),
            clock=lambda: 1,
        )
        pipeline = ReviewPreparationPipeline(
            repository_factory=lambda: open_repository(application_path),
            libraries=(("primary", "books", "library-1", "f" * 64),),
            discover=stages.discover,
            extract=cast("Callable[..., tuple[str, bool]]", unreachable),
            providers=cast(
                "Callable[[ReviewPipelineRepository, str], tuple[ProviderStatus, ...]]",
                unreachable,
            ),
            propose=cast("Callable[..., str]", unreachable),
            admit=cast("Callable[..., tuple[str, str | None]]", unreachable),
            project=cast("Callable[..., bool]", unreachable),
            clock=lambda: 2,
        )
        pipeline.request("primary", "books")
        assert pipeline.run_next()
        repository = open_repository(application_path)
        works = repository._connection.execute(
            "SELECT item_id,state,failure_code FROM review_preparation_work "
            "ORDER BY item_id"
        ).fetchall()
        progress = repository.review_pipeline_progress("primary", "books")
        repository.close()
        assert works == [
            ("missing", "failed", "item_no_media"),
            ("valid", "queued", None),
        ]
        assert progress is not None
        assert (progress.state, progress.total, progress.discovery_failure) == (
            "processing",
            2,
            None,
        )


@pytest.mark.parametrize(
    "body",
    (
        pytest.param(b'{"a":1,"a":2}', id="duplicate_key"),
        pytest.param(b'{"a":NaN}', id="nonfinite"),
        pytest.param(b"[" * 101 + b"]" * 101, id="depth"),
    ),
)
def test_strict_stream_json_rejects_duplicates_nonfinite_and_depth(body: bytes) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, headers={"content-type": "application/json"}, content=body
            )
        ),
        base_url="https://abs.invalid",
    )
    with client, pytest.raises(CatalogueError):
        _get(client, "/api/libraries", 65_536, 1)


@pytest.mark.parametrize(
    ("body", "expected"),
    (
        pytest.param(
            rb'{"title":"A \"[quoted\" part","path":"C:\\"}',
            {"title": 'A "[quoted" part', "path": "C:\\"},
            id="brackets_and_escapes_in_text",
        ),
        pytest.param(
            b'{"a":' + b"[" * 99 + b"]" * 99 + b"}",
            {"a": json.loads("[" * 99 + "]" * 99)},
            id="deepest",
        ),
    ),
)
def test_a_whole_answer_at_the_byte_limit_is_read(
    body: bytes, expected: dict[str, object]
) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, headers={"content-type": "application/json"}, content=body
            )
        ),
        base_url="https://abs.invalid",
    )
    with client:
        assert _get(client, "/api/libraries", len(body), 1) == expected


def _page_reader(
    details: dict[str, object],
    *,
    summaries: list[dict[str, object]] | None = None,
    maximum_bytes: int = 65_536,
) -> AudiobookshelfCatalogueReader:
    """A reader over one library whose item details answer from `details`.

    A detail that is an `httpx.Response` is answered as it stands; any other
    value is answered as JSON. A listed item absent from `details` is a 404.
    """
    rows = summaries or [
        {"id": identifier, "libraryId": "library-1", "updatedAt": 1}
        for identifier in details
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(200, json={"total": len(rows), "results": rows})
        identifier = request.url.path.rsplit("/", 1)[1]
        if identifier not in details:
            return httpx.Response(404)
        value = details[identifier]
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    return AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=maximum_bytes,
        timeout_seconds=1,
    )


def test_every_catalogue_request_is_bounded_and_asks_for_plain_answers() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            row = {"id": "item/1", "libraryId": "library-1", "updatedAt": 1}
            return httpx.Response(200, json={"total": 1, "results": [row]})
        return httpx.Response(200, json=_item("item/1"))

    (entry,) = (
        AudiobookshelfCatalogueReader(
            client_factory=lambda _: httpx.Client(
                transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
            ),
            mounts={},
            maximum_bytes=65_536,
            timeout_seconds=7,
        )
        .read_library("primary", _library(), 10)
        .entries
    )

    assert entry.unread is None
    # The expanded item is the one form that states every file's own record.
    assert requests[-1].url.raw_path == b"/api/items/item%2F1?expanded=1"
    assert [
        (
            request.headers["accept-encoding"],
            set(request.extensions["timeout"].values()),
        )
        for request in requests
    ] == [("identity", {7})] * 3


def test_missing_items_and_one_element_plural_remain_unusable() -> None:
    missing = _item("missing")
    missing["isMissing"] = True
    plural = _item("plural")
    for detail in (missing, plural):
        detail["media"] = {
            "metadata": {"title": "Title", "authors": []},
            "ebookFiles": [{"ebookFormat": "epub"}],
        }
    entries = {
        entry.item_id: entry
        for entry in _page_reader({"missing": missing, "plural": plural})
        .read_library("primary", _library(), 10)
        .entries
    }
    assert (
        entries["missing"].unread,
        entries["missing"].classification,
        entries["missing"].eligible,
    ) == ("no_media", "needs-attention", False)
    assert (entries["plural"].unread, entries["plural"].classification) == (
        None,
        "needs-attention",
    )


def test_one_unreadable_item_in_a_page_leaves_its_siblings_entries() -> None:
    """#2013: one item the service cannot give no longer fails the library."""
    unreadable = _item("unreadable")
    unreadable["media"]["metadata"]["authors"] = "Ada"
    entries = (
        _page_reader(
            {"first": _item("first"), "unreadable": unreadable, "last": _item("last")}
        )
        .read_library("primary", _library(), 10)
        .entries
    )
    assert [(entry.item_id, entry.unread) for entry in entries] == [
        ("first", None),
        ("unreadable", "unreadable"),
        ("last", None),
    ]
    assert (
        entries[0].classification == entries[2].classification == ("singular-supported")
    )
    assert entries[1] == CatalogueEntry(
        "primary",
        "books",
        "library-1",
        "unreadable",
        1,
        "Title",
        (),
        False,
        False,
        "needs-attention",
        unread="unreadable",
    )


def _with(identifier: str, **fields: object) -> dict[str, object]:
    return {**_item(identifier), **fields}


def _ebook_media(**metadata: object) -> dict[str, object]:
    media = cast(dict[str, object], _item()["media"])
    stated = cast(dict[str, object], media["metadata"])
    return {**media, "metadata": {**stated, **metadata}}


@pytest.mark.parametrize(
    ("detail", "code"),
    (
        pytest.param(None, "changed", id="not_found"),
        pytest.param(
            httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=b'{"pad":"' + b"x" * 70_000 + b'"}',
            ),
            "oversized",
            id="oversized",
        ),
        pytest.param(
            httpx.Response(
                200, headers={"content-type": "application/json"}, content=b"{"
            ),
            "unreadable",
            id="json",
        ),
        pytest.param(
            httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=b"[" * 101 + b"]" * 101,
            ),
            "unreadable",
            id="depth",
        ),
        pytest.param([], "unreadable", id="not_an_object"),
        pytest.param(_with("item-1", id="other"), "changed", id="identity"),
        pytest.param(_with("item-1", libraryId="other"), "changed", id="library"),
        pytest.param(_with("item-1", updatedAt=2), "changed", id="updated"),
        pytest.param(_with("item-1", isMissing=True), "no_media", id="missing"),
        pytest.param(_with("item-1", isInvalid=True), "no_media", id="invalid"),
        pytest.param(_with("item-1", media=[]), "unreadable", id="media"),
        pytest.param(_with("item-1", media={"metadata": []}), "unreadable", id="meta"),
        pytest.param(
            _with("item-1", media={"metadata": {"authors": [{"name": ""}]}}),
            "unreadable",
            id="author_name",
        ),
        pytest.param(
            _with("item-1", media={"metadata": {"authors": ["Ada"] * 33}}),
            "unreadable",
            id="author_count",
        ),
        pytest.param(
            _with("item-1", media={"metadata": {"authors": [7]}}),
            "unreadable",
            id="author_shape",
        ),
    ),
)
def test_each_item_condition_is_recorded_with_its_code(
    detail: object, code: str
) -> None:
    details: dict[str, object] = {} if detail is None else {"item-1": detail}
    (entry,) = (
        _page_reader(
            details,
            summaries=[{"id": "item-1", "libraryId": "library-1", "updatedAt": 1}],
        )
        .read_library("primary", _library(), 10)
        .entries
    )
    assert (entry.unread, entry.classification, entry.file_identity, entry.mount) == (
        code,
        "needs-attention",
        None,
        None,
    )
    assert (entry.has_audio, entry.has_ebook, entry.eligible) == (False, False, False)


@pytest.mark.parametrize(
    ("detail", "code"),
    (
        # A 404 outranks a listing that says the item is missing.
        pytest.param(None, "changed", id="not_found_beats_missing"),
        # A changed item outranks the missing flag it now carries.
        pytest.param(
            _with("item-1", updatedAt=2, isMissing=True),
            "changed",
            id="mismatch_beats_missing",
        ),
        # The missing flag outranks a shape that could not be read.
        pytest.param(
            _with("item-1", isMissing=True, media=[]),
            "no_media",
            id="missing_beats_shape",
        ),
    ),
)
def test_item_conditions_keep_their_precedence(detail: object, code: str) -> None:
    details: dict[str, object] = {} if detail is None else {"item-1": detail}
    (entry,) = (
        _page_reader(
            details,
            summaries=[
                {
                    "id": "item-1",
                    "libraryId": "library-1",
                    "updatedAt": 1,
                    "isMissing": True,
                }
            ],
        )
        .read_library("primary", _library(), 10)
        .entries
    )
    assert entry.unread == code


def test_an_item_only_the_listing_marks_invalid_has_no_media() -> None:
    listed = {
        "id": "item-1",
        "libraryId": "library-1",
        "updatedAt": 1,
        "isInvalid": True,
    }
    (entry,) = (
        _page_reader({"item-1": _item()}, summaries=[listed])
        .read_library("primary", _library(), 10)
        .entries
    )
    assert entry.unread == "no_media"


@pytest.mark.parametrize(
    ("author", "name"),
    (
        pytest.param({"name": "Q"}, "Q", id="one_character"),
        pytest.param({"name": "a" * 256}, "a" * 256, id="longest"),
        pytest.param("Ada", "Ada", id="plain_text"),
    ),
)
def test_a_usable_author_name_is_kept(author: object, name: str) -> None:
    detail = _with("item-1", media=_ebook_media(authors=[author]))
    (entry,) = (
        _page_reader({"item-1": detail}).read_library("primary", _library(), 10).entries
    )
    assert (entry.authors, entry.unread) == ((name,), None)


def test_an_unread_item_is_named_from_the_detail_then_the_listing() -> None:
    from_detail = _with("detail", isMissing=True, updatedAt=4)
    from_detail["media"] = {
        "metadata": {"title": "  Detail title  ", "authors": [{"name": "Ada"}]}
    }
    entries = (
        _page_reader(
            {"detail": from_detail},
            summaries=[
                {"id": "detail", "libraryId": "library-1", "updatedAt": 4},
                {
                    "id": "listing",
                    "libraryId": "library-1",
                    "updatedAt": "4",
                    "media": {"metadata": {"title": "Listing title"}},
                },
                {"id": "unnamed", "libraryId": "library-1", "updatedAt": 1},
            ],
        )
        .read_library("primary", _library(), 10)
        .entries
    )
    assert [
        (entry.item_id, entry.title, entry.authors, entry.updated_at, entry.unread)
        for entry in entries
    ] == [
        ("detail", "Detail title", ("Ada",), 4, "no_media"),
        ("listing", "Listing title", (), 0, "changed"),
        ("unnamed", "Untitled work", (), 1, "changed"),
    ]


@pytest.mark.parametrize(
    "identity",
    (
        pytest.param({"id": "other-item"}, id="another_item"),
        pytest.param({"libraryId": "library-2"}, id="another_library"),
    ),
)
def test_a_detail_for_another_item_never_names_the_listed_one(
    identity: dict[str, object],
) -> None:
    other = _with("item-1", **identity)
    other["media"] = {
        "metadata": {"title": "Another book", "authors": [{"name": "Someone Else"}]}
    }
    (entry,) = (
        _page_reader(
            {"item-1": other},
            summaries=[
                {
                    "id": "item-1",
                    "libraryId": "library-1",
                    "updatedAt": 1,
                    "media": {"metadata": {"title": "Listed book"}},
                }
            ],
        )
        .read_library("primary", _library(), 10)
        .entries
    )
    assert (entry.item_id, entry.title, entry.authors, entry.unread) == (
        "item-1",
        "Listed book",
        (),
        "changed",
    )


@pytest.mark.parametrize("status", (401, 403, 500))
def test_connection_conditions_on_an_item_still_stop_the_library(status: int) -> None:
    reader = _page_reader(
        {"item-1": httpx.Response(status)},
        summaries=[{"id": "item-1", "libraryId": "library-1", "updatedAt": 1}],
    )
    with pytest.raises(TargetConnectionError) as raised:
        reader.read_library("primary", _library(), 10)
    assert (
        raised.value.code
        == {
            401: "authentication",
            403: "authorization",
            500: "unavailable",
        }[status]
    )


def test_a_non_json_item_answer_still_stops_the_library() -> None:
    reader = _page_reader(
        {"item-1": httpx.Response(200, content=b"{}")},
        summaries=[{"id": "item-1", "libraryId": "library-1", "updatedAt": 1}],
    )
    with pytest.raises(TargetConnectionError) as raised:
        reader.read_library("primary", _library(), 10)
    assert raised.value.code == "unavailable"


def test_a_404_for_the_library_list_is_still_connection_wide() -> None:
    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(404)),
            base_url="https://abs.invalid",
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(TargetConnectionError) as raised:
        reader.read_library("primary", _library(), 10)
    assert type(raised.value) is TargetConnectionError
    assert raised.value.code == "unavailable"


@pytest.mark.parametrize(
    ("listing", "code"),
    (
        pytest.param({"libraries": []}, "library_unavailable", id="unavailable"),
        pytest.param({"libraries": "books"}, "response_unreadable", id="libraries"),
        pytest.param(
            {"libraries": [{"id": "library-1", "mediaType": "podcast"}]},
            "library_unavailable",
            id="podcasts",
        ),
        pytest.param({"total": 11, "results": []}, "library_too_large", id="cap"),
        pytest.param({"total": 1, "results": "x"}, "response_unreadable", id="rows"),
        pytest.param({"total": "1", "results": []}, "response_unreadable", id="total"),
        pytest.param(
            {"total": 1, "results": [{"libraryId": "library-1"}]},
            "response_unreadable",
            id="no_identity",
        ),
        pytest.param({"total": 1, "results": [[]]}, "response_unreadable", id="row"),
        pytest.param(
            {"total": 1, "results": [{"id": "x" * 70_000}]},
            "response_too_large",
            id="oversized",
        ),
    ),
)
def test_library_conditions_are_named_for_the_whole_library(
    listing: dict[str, object], code: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            if "libraries" in listing:
                return httpx.Response(200, json=listing)
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        return httpx.Response(200, json=listing)

    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=65_536,
        timeout_seconds=1,
    )
    with pytest.raises(CatalogueLibraryError) as raised:
        reader.read_library("primary", _library(), 10)
    assert raised.value.code == code


def _paged_reader(
    listed: list[str], total: int
) -> tuple[AudiobookshelfCatalogueReader, list[int]]:
    """A reader over a library that lists `listed` and counts `total`."""
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            return httpx.Response(
                200, json={"libraries": [{"id": "library-1", "mediaType": "book"}]}
            )
        if request.url.path.endswith("/items"):
            page = int(request.url.params["page"])
            limit = int(request.url.params["limit"])
            pages.append(page)
            return httpx.Response(
                200,
                json={
                    "total": total,
                    "results": [
                        {"id": value, "libraryId": "library-1", "updatedAt": 1}
                        for value in listed[page * limit : (page + 1) * limit]
                    ],
                },
            )
        return httpx.Response(200, json=_item(request.url.path.rsplit("/", 1)[1]))

    return (
        AudiobookshelfCatalogueReader(
            client_factory=lambda _: httpx.Client(
                transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
            ),
            mounts={},
            maximum_bytes=65_536,
            timeout_seconds=1,
        ),
        pages,
    )


@pytest.mark.parametrize(
    ("listed", "total", "pages"),
    (
        (18, 17, [0]),
        (18, 0, [0]),
        (100, 99, [0, 1]),
        (101, 100, [0, 1]),
        (205, 100, [0, 1, 2]),
        (100, 100, [0, 1]),
        (0, 0, [0]),
    ),
)
def test_a_count_at_or_below_the_list_reads_every_listed_book(
    listed: int, total: int, pages: list[int]
) -> None:
    names = [f"item-{value}" for value in range(listed)]
    reader, asked = _paged_reader(names, total)

    entries = reader.read_library("primary", _library(), 10_000).entries

    assert names == [entry.item_id for entry in entries]
    assert pages == asked


@pytest.mark.parametrize(
    ("listed", "total", "remaining", "code"),
    (
        ([f"item-{value}" for value in range(17)], 18, 10_000, "response_unreadable"),
        ([f"item-{value}" for value in range(100)], 101, 10_000, "response_unreadable"),
        ([f"item-{value}" for value in range(18)], 17, 17, "library_too_large"),
        (
            [*(f"item-{value}" for value in range(100)), "item-99"],
            101,
            10_000,
            "response_unreadable",
        ),
    ),
    ids=("short_list", "short_second_page", "over_capacity", "repeated_book"),
)
def test_an_incomplete_or_repeated_list_is_refused_whole(
    listed: list[str], total: int, remaining: int, code: str
) -> None:
    reader, _ = _paged_reader(listed, total)

    with pytest.raises(CatalogueLibraryError) as raised:
        reader.read_library("primary", _library(), remaining)
    assert code == raised.value.code


def test_path_only_mapping_matches_item_identity_and_enforces_relative_bounds() -> None:
    mount = MediaMountConfiguration("books", "/library", "/media", True)
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}

    def detail(path: str) -> dict[str, object]:
        return {
            **_item(),
            "media": {
                "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
                "ebookFile": {
                    "ebookFormat": "epub",
                    "ino": "inode",
                    "metadata": {"path": path, "size": 7},
                },
            },
        }

    entry = catalogue_entry(
        "primary", _library(), mount, summary, detail("/media/books/title.epub")
    )
    expected = hashlib.sha256(
        canonical_json(
            {
                "format": "epub",
                "inode": "inode",
                "relative": "books/title.epub",
                "size": 7,
            }
        ).encode("utf-8")
    ).hexdigest()
    assert (entry.eligible, entry.file_identity, entry.service_path) == (
        True,
        expected,
        "books/title.epub",
    )
    for relative, classification in (
        ("a" * 1024, "singular-supported"),
        ("a" * 1025, "needs-attention"),
    ):
        value = catalogue_entry(
            "primary", _library(), mount, summary, detail("/media/" + relative)
        )
        assert (value.classification, value.eligible) == (
            classification,
            classification == "singular-supported",
        )
    assert not catalogue_entry(
        "primary", _library(), mount, summary, detail("/outside/book.epub")
    ).eligible


@pytest.mark.parametrize(
    ("plural", "expected"),
    (
        pytest.param([], (False, "none"), id="empty"),
        pytest.param([{}], (True, "needs-attention"), id="one_element"),
        pytest.param([{}, {}], (True, "needs-attention"), id="two_elements"),
    ),
)
def test_empty_plural_is_none_and_plural_values_need_attention(
    plural: object, expected: tuple[bool, str]
) -> None:
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    detail = {
        **_item(),
        "media": {"metadata": {"title": "Title", "authors": []}, "ebookFiles": plural},
    }
    entry = catalogue_entry("primary", _library(), None, summary, detail)
    assert (entry.has_ebook, entry.classification) == expected


def test_volatile_activity_fields_do_not_change_catalogue_identity() -> None:
    baseline = _item()
    baseline["media"]["ebookFile"]["metadata"]["mtimeMs"] = 1
    active = {
        **baseline,
        "updatedAt": 2,
        "progress": 0.75,
        "currentTime": 1234,
        "bookmarks": [{"title": "Later", "time": 1200}],
        "mediaProgress": {"isFinished": False, "progress": 0.75},
    }
    first = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        baseline,
    )
    second = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 2},
        active,
    )
    assert first.source_fingerprint == second.source_fingerprint


def test_item_revision_is_fallback_when_material_revision_is_unavailable() -> None:
    baseline = _item()
    changed = _item()
    changed["updatedAt"] = 2
    first = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        baseline,
    )
    second = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 2},
        changed,
    )
    assert first.source_fingerprint != second.source_fingerprint


@pytest.mark.parametrize(
    "invalid_revision",
    (
        pytest.param(None, id="none"),
        pytest.param(-1, id="negative"),
        pytest.param("", id="empty_text"),
        pytest.param([], id="list"),
        pytest.param({}, id="mapping"),
    ),
)
def test_invalid_material_revision_retains_item_revision_fallback(
    invalid_revision: object,
) -> None:
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    baseline = _item()
    baseline["media"]["ebookFile"]["metadata"]["mtimeMs"] = invalid_revision
    changed = _item()
    changed["updatedAt"] = 2
    changed["media"]["ebookFile"]["metadata"]["mtimeMs"] = invalid_revision
    first = catalogue_entry("primary", _library(), None, summary, baseline)
    second = catalogue_entry(
        "primary",
        _library(),
        None,
        {**summary, "updatedAt": 2},
        changed,
    )
    assert first.source_fingerprint != second.source_fingerprint


@pytest.mark.parametrize(
    "revision",
    (
        pytest.param({"mtimeMs": 0}, id="earliest_time"),
        pytest.param({"modifiedAt": 5}, id="modified_at"),
        pytest.param({"mtime": "5"}, id="one_character"),
        pytest.param({"lastModified": "5" * 128}, id="longest_text"),
    ),
)
def test_a_usable_file_revision_outranks_the_item_timestamp(
    revision: dict[str, object],
) -> None:
    def fingerprint(updated_at: int) -> str | None:
        record = _audio_record()
        cast(dict[str, object], record["metadata"]).update(revision)
        return _audio_fingerprint({**_audio_item([record]), "updatedAt": updated_at})

    assert fingerprint(1) == fingerprint(2)


def test_reviewed_field_presence_changes_source_fingerprint() -> None:
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    absent = _item()
    absent["media"]["ebookFile"]["metadata"]["mtimeMs"] = 1
    explicit_null = _item()
    explicit_null["media"]["ebookFile"]["metadata"]["mtimeMs"] = 1
    explicit_null["media"]["metadata"]["subtitle"] = None
    first = catalogue_entry("primary", _library(), None, summary, absent)
    second = catalogue_entry("primary", _library(), None, summary, explicit_null)
    assert first.source_fingerprint != second.source_fingerprint


def test_cover_field_presence_and_raw_state_change_source_fingerprint() -> None:
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    absent = object()
    fingerprints = []
    for cover in (absent, None, "", 7, "/cover/item-1"):
        detail = _item()
        detail["media"]["ebookFile"]["metadata"]["mtimeMs"] = 1
        if cover is not absent:
            detail["coverPath"] = cover
        fingerprints.append(
            catalogue_entry(
                "primary", _library(), None, summary, detail
            ).source_fingerprint
        )
    assert len(set(fingerprints)) == len(fingerprints)


def test_item_revision_protects_cover_bytes_without_a_cover_revision() -> None:
    baseline = _item()
    baseline["coverPath"] = "/cover/item-1"
    baseline["media"]["ebookFile"]["metadata"]["mtimeMs"] = 1
    changed = _item()
    changed["coverPath"] = "/cover/item-1"
    changed["updatedAt"] = 2
    changed["media"]["ebookFile"]["metadata"]["mtimeMs"] = 1
    first = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        baseline,
    )
    second = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 2},
        changed,
    )
    assert first.source_fingerprint != second.source_fingerprint


def _apply_subtitle(detail: dict[str, object]) -> None:
    detail["media"]["metadata"].update({"subtitle": "A subtitle"})


def _apply_isbn(detail: dict[str, object]) -> None:
    detail["media"]["metadata"].update({"isbn": "9780000000002"})


def _apply_tags(detail: dict[str, object]) -> None:
    # Audiobookshelf states an item's tags beside its metadata, not inside it.
    detail["media"].update({"tags": ["Favourites"]})


def _apply_cover_path(detail: dict[str, object]) -> None:
    detail.update({"coverPath": "/cover/item-1"})


def _apply_material_revision(detail: dict[str, object]) -> None:
    detail["media"]["ebookFile"]["metadata"]["mtimeMs"] = 2


@pytest.mark.parametrize(
    "mutate",
    (
        pytest.param(_apply_subtitle, id="subtitle"),
        pytest.param(_apply_isbn, id="isbn"),
        pytest.param(_apply_tags, id="tags"),
        pytest.param(_apply_cover_path, id="cover_path"),
        pytest.param(_apply_material_revision, id="material_revision"),
    ),
)
def test_each_material_review_source_dimension_changes_fingerprint(
    mutate: Callable[[dict[str, object]], None],
) -> None:
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    baseline = _item()
    original = catalogue_entry("primary", _library(), None, summary, baseline)
    detail = _item()
    mutate(detail)
    assert (
        original.source_fingerprint
        != catalogue_entry(
            "primary", _library(), None, summary, detail
        ).source_fingerprint
    )


def test_tags_are_fingerprinted_where_preparation_reads_them() -> None:
    """`media.tags` whenever it is stated, else the metadata's (#2374)."""

    def fingerprint(beside: object = None, inside: object = None) -> str | None:
        detail = _item()
        detail["media"]["ebookFile"]["metadata"]["mtimeMs"] = 1
        if beside is not None:
            detail["media"]["tags"] = beside
        if inside is not None:
            detail["media"]["metadata"]["tags"] = inside
        return catalogue_entry(
            "primary",
            _library(),
            None,
            {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
            detail,
        ).source_fingerprint

    stated = fingerprint(["Owned"])
    assert fingerprint(["Owned"], ["Other"]) == stated
    assert fingerprint(None, ["Owned"]) == stated
    assert len({fingerprint(), fingerprint([]), stated, fingerprint("Owned")}) == 4


def _audio_item(files: object) -> dict[str, object]:
    return {
        "id": "item-1",
        "libraryId": "library-1",
        "updatedAt": 1,
        "media": {
            "metadata": {"title": "Recorded title", "authors": [{"name": "Ada"}]},
            "audioFiles": files,
        },
    }


def _audio_record(name: str = "book.m4b", extension: str = ".m4b") -> dict[str, object]:
    return {
        "ino": "inode",
        "metadata": {"relPath": name, "size": 7, "ext": extension},
    }


def test_a_mounted_multi_file_audiobook_is_one_preparable_item() -> None:
    """An item is the preparable unit however many files it holds.

    The identity is the ordered set's, so adding, removing, or reordering a
    track moves it exactly once, and the service path is the first track's.
    """
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        MediaMountConfiguration("audiobooks", "/media", "/library", True),
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _audio_item(
            [
                _audio_record("part-1.m4b"),
                _audio_record("part-2.m4b"),
                _audio_record("part-3.m4b"),
            ]
        ),
    )

    assert (entry.classification, entry.eligible) == ("singular-supported", True)
    assert (entry.format, entry.service_path) == ("m4b", "part-1.m4b")
    reordered = catalogue_entry(
        "primary",
        _library("audio"),
        MediaMountConfiguration("audiobooks", "/media", "/library", True),
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _audio_item(
            [
                _audio_record("part-2.m4b"),
                _audio_record("part-1.m4b"),
                _audio_record("part-3.m4b"),
            ]
        ),
    )
    assert reordered.file_identity != entry.file_identity
    assert reordered.source_fingerprint != entry.source_fingerprint


def test_media_size_and_added_time_are_captured_for_comparing_copies() -> None:
    """The ebook's own size, the sum of the included tracks, and `addedAt`."""
    mount = MediaMountConfiguration("audiobooks", "/media", "/library", True)
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    ebook = catalogue_entry(
        "primary", _library(), mount, summary, {**_item(), "addedAt": 1_700_000}
    )
    tracks = [_audio_record("part-1.m4b"), _audio_record("part-2.m4b")]
    cast("dict[str, object]", tracks[1]["metadata"])["size"] = 30
    audio = catalogue_entry(
        "primary", _library("audio"), mount, summary, _audio_item(tracks)
    )

    assert (ebook.size, ebook.added_at) == (7, 1_700_000)
    assert (audio.size, audio.added_at) == (37, None)


@pytest.mark.parametrize(
    "added_at",
    (
        pytest.param(-1, id="negative"),
        pytest.param("1700000", id="text"),
        pytest.param(True, id="boolean"),
    ),
)
def test_an_added_time_of_another_shape_is_not_stated(added_at: object) -> None:
    entry = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        {**_item(), "addedAt": added_at},
    )
    assert entry.added_at is None


def test_added_time_never_moves_the_source_fingerprint() -> None:
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    first = catalogue_entry(
        "primary", _library(), None, summary, {**_item(), "addedAt": 1}
    )
    second = catalogue_entry(
        "primary", _library(), None, summary, {**_item(), "addedAt": 2}
    )
    assert first.added_at != second.added_at
    assert first.source_fingerprint == second.source_fingerprint
    assert first.file_identity == second.file_identity


def test_an_ebook_not_prepared_keeps_its_format_size_and_folder() -> None:
    """A PDF is never prepared, but the Duplicates view compares it (#1342)."""
    mount = MediaMountConfiguration("books", "/library", "/media", True)
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    detail = {
        **_item(),
        "path": "/media/books/Title",
        "isFile": False,
        "media": {
            "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
            "ebookFile": {
                "ebookFormat": "pdf",
                "ino": "inode",
                "metadata": {"relPath": "title.pdf", "size": 7},
            },
        },
    }
    entry = catalogue_entry("primary", _library(), mount, summary, detail)
    assert (entry.classification, entry.eligible, entry.file_identity) == (
        "needs-attention",
        False,
        None,
    )
    assert (entry.format, entry.size, entry.mount, entry.item_path) == (
        "pdf",
        7,
        "books",
        "books/Title",
    )
    # Neither the mount nor the folder is preparation input.
    unmounted = catalogue_entry("primary", _library(), None, summary, detail)
    assert (unmounted.mount, unmounted.item_path) == (None, None)
    assert unmounted.source_fingerprint == entry.source_fingerprint


def test_an_item_with_several_ebooks_states_no_size_or_format() -> None:
    mount = MediaMountConfiguration("books", "/library", "/media", True)
    detail = {
        **_item(),
        "path": "/media/books/Title",
        "isFile": False,
        "media": {
            "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
            "ebookFiles": [{"ino": "a"}, {"ino": "b"}],
        },
    }
    entry = catalogue_entry(
        "primary",
        _library(),
        mount,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        detail,
    )
    assert (entry.classification, entry.size, entry.format) == (
        "needs-attention",
        None,
        None,
    )
    assert (entry.mount, entry.item_path) == ("books", "books/Title")


def test_a_track_edit_alone_moves_a_multi_file_audiobook_fingerprint() -> None:
    """Every track's revision is fingerprinted, not just the first one's.

    A set whose second file was rewritten and whose first was not is a
    different recording, and a fingerprint reading one member would not have
    noticed.
    """

    def item(second_revision: int) -> dict[str, object]:
        first = _audio_record("part-1.m4b")
        second = _audio_record("part-2.m4b")
        cast(dict[str, object], first["metadata"])["mtimeMs"] = 1
        cast(dict[str, object], second["metadata"])["mtimeMs"] = second_revision
        return _audio_item([first, second])

    def fingerprint(detail: dict[str, object]) -> str | None:
        return catalogue_entry(
            "primary",
            _library("audio"),
            MediaMountConfiguration("audiobooks", "/media", "/library", True),
            {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
            detail,
        ).source_fingerprint

    assert fingerprint(item(1)) != fingerprint(item(2))


def test_a_part_number_alone_moves_a_multi_file_audiobook_fingerprint() -> None:
    """A renumbered set is a set whose report no longer states its order.

    The parsed track and disc numbers become each track's `sequence` and
    `disc`, and with them the track manifest and the gap and disorder
    observations composed from them.  Nothing else moves when only a number
    does, so a fingerprint reading revisions alone would leave the published
    order stale.  The play position (`index`) always runs 1..n and decides
    nothing, so it no longer moves the fingerprint (#1343).  One file declares
    no order at all, so its shape is the v34 one and carries no numbers.
    """

    def fingerprint(detail: dict[str, object]) -> str | None:
        return catalogue_entry(
            "primary",
            _library("audio"),
            MediaMountConfiguration("audiobooks", "/media", "/library", True),
            {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
            detail,
        ).source_fingerprint

    def numbered(name: str, index: int, track: int, disc: int) -> dict[str, object]:
        record = _audio_record(name)
        record.update(index=index, trackNumFromMeta=track, discNumFromMeta=disc)
        return record

    def three(
        *, second_index: int = 2, second_track: int = 2, second_disc: int = 1
    ) -> dict[str, object]:
        return _audio_item(
            [
                numbered("part-1.m4b", 1, 1, 1),
                numbered("part-2.m4b", second_index, second_track, second_disc),
                numbered("part-3.m4b", 3, 3, 2),
            ]
        )

    def one(index: int, track: int, disc: int) -> dict[str, object]:
        return _audio_item([numbered("book.m4b", index, track, disc)])

    assert fingerprint(three()) != fingerprint(three(second_track=9))
    assert fingerprint(three()) != fingerprint(three(second_disc=2))
    assert fingerprint(three()) == fingerprint(three(second_index=9))
    assert fingerprint(one(1, 1, 1)) == fingerprint(one(9, 9, 9))


def test_an_excluded_track_is_not_part_of_the_admitted_item() -> None:
    excluded = _audio_record("part-x.m4b")
    excluded["exclude"] = True
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        MediaMountConfiguration("audiobooks", "/media", "/library", True),
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _audio_item([_audio_record("part-1.m4b"), excluded]),
    )
    plain = catalogue_entry(
        "primary",
        _library("audio"),
        MediaMountConfiguration("audiobooks", "/media", "/library", True),
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _audio_item([_audio_record("part-1.m4b")]),
    )

    assert entry.file_identity == plain.file_identity


def _audio_entry(files: list[object]) -> CatalogueEntry:
    return catalogue_entry(
        "primary",
        _library("audio"),
        MediaMountConfiguration("audiobooks", "/media", "/library", True),
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _audio_item(files),
    )


@pytest.mark.parametrize(
    ("count", "classification", "eligible", "excluded"),
    (
        pytest.param(
            MAX_AUDIO_TRACKS, "singular-supported", True, None, id="widest-set"
        ),
        pytest.param(
            MAX_AUDIO_TRACKS + 1,
            "needs-attention",
            False,
            "too_many_audio_files",
            id="one-too-wide",
        ),
    ),
)
def test_a_set_wider_than_composition_admits_is_attended_to_not_hidden(
    count: int, classification: str, eligible: bool, excluded: str | None
) -> None:
    """An item this build cannot compose is a state the owner can act on.

    Classified `none` it left the library entirely, so the only way to learn
    the item existed was a scan racing the item reader's typed terminal. It
    still carries no `file_identity`: discovery records it as a work that
    could not finish, for the reason stated here (#2430).
    """
    entry = _audio_entry(
        [_audio_record(f"part-{index}.m4b") for index in range(1, count + 1)]
    )

    assert (entry.classification, entry.eligible) == (classification, eligible)
    assert (entry.file_identity is None) is not eligible
    assert entry.excluded == excluded


@pytest.mark.parametrize(
    ("count", "stated"),
    (
        # Counted over every included file, not the 513 the width scan reads.
        pytest.param(MAX_AUDIO_TRACKS + 40, True, id="past-the-width-scan"),
        pytest.param(MAX_AUDIO_FILE_RECORDS + 1, False, id="past-the-record-bound"),
    ),
)
def test_a_set_too_wide_to_prepare_still_states_its_format_and_size(
    count: int, stated: bool
) -> None:
    """The Duplicates view compares it by both (#1342)."""
    dropped = {**_audio_record("extra.m4b"), "exclude": True}
    records: list[object] = [
        _audio_record(f"part-{index}.m4b") for index in range(1, count + 1)
    ]
    if stated:
        records.insert(0, dropped)
    entry = _audio_entry(records)

    assert (entry.format, entry.size) == (
        ("m4b", 7 * count) if stated else (None, None)
    )
    assert entry.excluded == "too_many_audio_files"


def test_the_excluded_records_are_dropped_before_the_set_is_counted() -> None:
    """The set this build composes is the set the service plays.

    Counting the payload's records instead refused a five-hundred-and-ten
    track item because ten files beside it were excluded from the recording.
    """
    excluded = [_audio_record(f"extra-{index}.m4b") for index in range(10)]
    for record in excluded:
        record["exclude"] = True
    entry = _audio_entry(
        [
            *(
                _audio_record(f"part-{index}.m4b")
                for index in range(1, MAX_AUDIO_TRACKS - 1)
            ),
            *excluded,
        ]
    )

    assert (entry.classification, entry.eligible) == ("singular-supported", True)
    assert (
        entry.file_identity
        == _audio_entry(
            [
                _audio_record(f"part-{index}.m4b")
                for index in range(1, MAX_AUDIO_TRACKS - 1)
            ]
        ).file_identity
    )


def test_a_list_past_the_record_bound_answers_as_any_set_too_wide() -> None:
    records = [_audio_record()] * (MAX_AUDIO_FILE_RECORDS + 1)
    assert included_audio_records(records) == included_audio_records(records[1:])


def test_a_mounted_single_file_audiobook_is_singular_supported() -> None:
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        MediaMountConfiguration("audiobooks", "/media", "/library", True),
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _audio_item([_audio_record()]),
    )

    assert (entry.classification, entry.eligible, entry.has_ebook) == (
        "singular-supported",
        True,
        False,
    )
    assert (entry.format, entry.mount, entry.service_path) == (
        "m4b",
        "audiobooks",
        "book.m4b",
    )


@pytest.mark.parametrize(
    ("mount", "files"),
    (
        pytest.param(None, [_audio_record()], id="unmounted"),
        pytest.param(
            MediaMountConfiguration("audiobooks", "/media", "/library", True),
            [],
            id="no-audio-file",
        ),
        pytest.param(
            MediaMountConfiguration("audiobooks", "/media", "/library", True),
            "not-a-list",
            id="not-a-list",
        ),
    ),
)
def test_an_item_with_no_mounted_audio_file_needs_no_attention(
    mount: MediaMountConfiguration | None, files: object
) -> None:
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        mount,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _audio_item(files),
    )

    assert (entry.classification, entry.eligible, entry.has_ebook) == (
        "none",
        False,
        False,
    )
    assert entry.excluded is None


_AUDIO_MOUNT = MediaMountConfiguration("audiobooks", "/media", "/library", True)


def _wide(title: str = "Recorded title") -> dict[str, object]:
    records = [_audio_record(f"{index}.m4b") for index in range(MAX_AUDIO_TRACKS + 1)]
    return _titled(_audio_item(records), title)


def _titled(detail: dict[str, object], title: str) -> dict[str, object]:
    media = cast("dict[str, object]", detail["media"])
    return {
        **detail,
        "media": {**media, "metadata": {"title": title, "authors": [{"name": "Ada"}]}},
    }


def _ebook(extension: str, relative: str = "books/title") -> dict[str, object]:
    return {
        **_item(),
        "media": {
            "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
            "ebookFile": {
                "ebookFormat": extension,
                "ino": "inode",
                "metadata": {"relPath": f"{relative}.{extension}", "size": 7},
            },
        },
    }


def _several_ebooks() -> dict[str, object]:
    return {
        **_item(),
        "media": {
            "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
            "ebookFiles": [{}],
        },
    }


@pytest.mark.parametrize(
    ("detail", "excluded", "media_format", "digest"),
    (
        pytest.param(
            _item(),
            None,
            "epub",
            "0858270f838bc1d9b966c92b43514293ff531a310ccd41cac9f26537c67253d2",
            id="prepared",
        ),
        pytest.param(
            _wide(),
            "too_many_audio_files",
            "m4b",
            "bc742cdfe5333137ce2b75c3efce31f774196d24598eb006caf6d15cc323b73c",
            id="over-512",
        ),
        pytest.param(
            _ebook("pdf"),
            "format_not_prepared",
            "pdf",
            "f7a6379f21dbd656941364988af0548117eca409efd98364095d77304f751484",
            id="pdf",
        ),
        pytest.param(
            _audio_item([_audio_record("1.m4b"), _audio_record("2.wav", ".wav")]),
            "format_not_prepared",
            "wav",
            "bdca62f895c7ddeab0cc01295e61d39e11698f9110d64c03bfe265cad149492c",
            id="one-unsupported-track",
        ),
        pytest.param(
            _ebook("epub", "../outside"),
            "files_not_located",
            None,
            "f7a6379f21dbd656941364988af0548117eca409efd98364095d77304f751484",
            id="ebook-not-located",
        ),
        pytest.param(
            _audio_item([_audio_record("1.m4b"), "not-a-record"]),
            "files_not_located",
            None,
            "bdca62f895c7ddeab0cc01295e61d39e11698f9110d64c03bfe265cad149492c",
            id="track-not-located",
        ),
        pytest.param(
            _audio_item([_audio_record("1.m4b"), _audio_record("1.m4b")]),
            "files_not_located",
            None,
            "bdca62f895c7ddeab0cc01295e61d39e11698f9110d64c03bfe265cad149492c",
            id="repeated-track",
        ),
        pytest.param(
            _several_ebooks(),
            "ebook_shape_not_prepared",
            None,
            "f7a6379f21dbd656941364988af0548117eca409efd98364095d77304f751484",
            id="several-ebooks",
        ),
        pytest.param(
            _titled(_item(), " Padded "),
            "title_unreadable",
            None,
            "b5c07f6b1a98ea1ce95742b51c3f71d89af0df83babbd68b582b70bc30e854b3",
            id="title",
        ),
        pytest.param(
            _wide(" Padded "),
            "title_unreadable",
            None,
            "eec84b8cfb3c39d8199bab5629d0a2e8a5de71dbcca506850577bd82a63407ac",
            id="title-over-too-many",
        ),
        pytest.param(
            _titled(_ebook("pdf"), " Padded "),
            "title_unreadable",
            None,
            "b5c07f6b1a98ea1ce95742b51c3f71d89af0df83babbd68b582b70bc30e854b3",
            id="title-over-format",
        ),
        pytest.param(
            _titled(_ebook("epub", "../outside"), " Padded "),
            "title_unreadable",
            None,
            "b5c07f6b1a98ea1ce95742b51c3f71d89af0df83babbd68b582b70bc30e854b3",
            id="title-over-location",
        ),
        pytest.param(
            _titled(_several_ebooks(), " Padded "),
            "title_unreadable",
            None,
            "b5c07f6b1a98ea1ce95742b51c3f71d89af0df83babbd68b582b70bc30e854b3",
            id="title-over-shape",
        ),
    ),
)
def test_an_item_not_prepared_states_its_one_reason_and_keeps_its_fingerprint(
    detail: dict[str, object],
    excluded: str | None,
    media_format: str | None,
    digest: str,
) -> None:
    """The reason is new; the source fingerprint is the one main gave (#1343)."""
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        _AUDIO_MOUNT,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        detail,
    )

    assert (entry.excluded, entry.format) == (excluded, media_format)
    assert (entry.classification == "needs-attention") is (excluded is not None)
    assert entry.unread is None
    assert entry.source_fingerprint == digest


@pytest.mark.parametrize(
    "detail",
    (_ebook("epub", "../outside"), _wide()),
    ids=("ebook-not-located", "over-512"),
)
def test_an_item_with_no_media_folder_blames_no_file(detail: dict[str, object]) -> None:
    """Its library has no mount, so nothing about its own files was judged."""
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        detail,
    )

    assert (entry.excluded, entry.file_identity) == (None, None)


def test_an_item_the_service_could_not_give_has_no_other_reason() -> None:
    """Missing outranks a title and a shape that are also unusable (#2013)."""
    with pytest.raises(CatalogueError) as raised:
        catalogue_entry(
            "primary",
            _library("audio"),
            _AUDIO_MOUNT,
            {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
            {**_wide(" Padded "), "isMissing": True},
        )
    assert getattr(raised.value, "code", None) == "no_media"


def _recorded_audio_item(revision: int, updated_at: int) -> dict[str, object]:
    record = _audio_record()
    cast(dict[str, object], record["metadata"])["mtimeMs"] = revision
    detail = _audio_item([record])
    detail["updatedAt"] = updated_at
    return detail


def _audio_fingerprint(detail: dict[str, object]) -> str | None:
    return catalogue_entry(
        "primary",
        _library("audio"),
        _AUDIO_MOUNT,
        {
            "id": "item-1",
            "libraryId": "library-1",
            "updatedAt": detail["updatedAt"],
        },
        detail,
    ).source_fingerprint


def test_playback_alone_does_not_re_prepare_an_audiobook() -> None:
    """An audiobook's fingerprint follows its file, not its item timestamp.

    Audiobookshelf advances `updatedAt` on playback, and the audio branch
    populated no file revision, so every audiobook someone listened to came
    back changed and was prepared again -- re-hashing gigabytes for a file
    nobody wrote.  A cover path is no reason to keep that fallback here: an
    audiobook's art is recorded as presence and never acquired.
    """
    baseline = _recorded_audio_item(1, 1)
    played = _recorded_audio_item(1, 2)
    covered = _recorded_audio_item(1, 3)
    covered["coverPath"] = "/cover/item-1"

    assert _audio_fingerprint(baseline) == _audio_fingerprint(played)
    # The cover path itself is still material; the timestamp behind it is not.
    assert _audio_fingerprint(covered) != _audio_fingerprint(played)
    assert _audio_fingerprint(covered) == _audio_fingerprint(
        {**_recorded_audio_item(1, 9), "coverPath": "/cover/item-1"}
    )
    # And a file that actually moved still re-prepares.
    assert _audio_fingerprint(_recorded_audio_item(2, 1)) != _audio_fingerprint(
        baseline
    )


def test_an_ebook_with_a_cover_reference_still_follows_the_item_timestamp() -> None:
    """The fallback the audio branch drops is the one the ebook branch needs.

    This build acquires an ebook item's cover bytes, and the supported payload
    gives a cover path no revision of its own, so the item timestamp stays the
    only signal that those bytes may have been replaced.
    """
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    fingerprints = []
    for updated_at in (1, 2):
        detail = _item()
        cast(
            dict[str, object],
            cast(dict[str, object], detail["media"])["ebookFile"],
        )["metadata"]["mtimeMs"] = 1
        detail["coverPath"] = "/cover/item-1"
        detail["updatedAt"] = updated_at
        fingerprints.append(
            catalogue_entry(
                "primary",
                _library(),
                None,
                {**summary, "updatedAt": updated_at},
                detail,
            ).source_fingerprint
        )

    assert fingerprints[0] != fingerprints[1]


def test_nested_cover_declarations_are_bound_into_catalogue_fingerprint():
    declarations: tuple[tuple[tuple[str, object], ...], ...] = (
        (),
        (("media", None),),
        (("media", ""),),
        (("media", "/a"),),
        (("media", True),),
        (("media", 1),),
        (("media", {}),),
        (("media", []),),
        (("media", "/a"), ("metadata", None)),
        (("media", "/a"), ("metadata", "/a")),
        (("media", "/a"), ("metadata", "/b")),
    )
    fingerprints = set()
    for declaration in declarations:
        detail = _item()
        for location, value in declaration:
            mapping = (
                detail["media"] if location == "media" else detail["media"]["metadata"]
            )
            mapping["coverPath"] = value
        entry = catalogue_entry(
            "primary",
            _library(),
            None,
            {
                "id": "item-1",
                "libraryId": "library-1",
                "updatedAt": detail["updatedAt"],
            },
            detail,
        )
        fingerprints.add(entry.source_fingerprint)
    assert len(fingerprints) == len(declarations)


def _mixed_item(
    *, epub_revision: int = 1, updated_at: int = 1, audio: object = None
) -> dict[str, object]:
    detail = _audio_item(
        [_audio_record()] if audio is None else audio,
    )
    detail["updatedAt"] = updated_at
    record = cast(list[dict[str, object]], cast(dict, detail["media"])["audioFiles"])
    for value in record:
        cast(dict[str, object], value["metadata"])["mtimeMs"] = 1
    cast(dict[str, object], detail["media"])["ebookFile"] = {
        "ebookFormat": "epub",
        "ino": "inode-epub",
        "metadata": {"relPath": "book.epub", "size": 7, "mtimeMs": epub_revision},
    }
    return detail


def test_an_item_holding_audio_and_an_epub_is_prepared_as_its_audiobook() -> None:
    """The recording is the preparable unit; the EPUB is evidence (#1319)."""
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        _AUDIO_MOUNT,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        _mixed_item(),
    )

    assert (entry.classification, entry.eligible) == ("singular-supported", True)
    assert (entry.format, entry.service_path) == ("m4b", "book.m4b")
    assert (entry.has_audio, entry.has_ebook) == (True, True)


def test_a_mixed_item_moves_with_its_epub_but_not_with_playback() -> None:
    baseline = _audio_fingerprint(_mixed_item())

    assert baseline == _audio_fingerprint(_mixed_item(updated_at=9))
    assert baseline != _audio_fingerprint(_mixed_item(epub_revision=2))
    # The same tracks alone are a different item from the tracks with an EPUB.
    assert baseline != _audio_fingerprint(_recorded_audio_item(1, 1))


def _in_folder(detail: dict[str, object], folder: str) -> dict[str, object]:
    """The item as Audiobookshelf states one that has a folder of its own.

    Each file's `path` is absolute, and its `relPath` is within that folder.
    """
    media = cast(dict[str, list[dict[str, dict[str, object]]]], detail["media"])
    for record in (*media["audioFiles"], media["ebookFile"]):
        metadata = cast(dict[str, dict[str, object]], record)["metadata"]
        metadata["path"] = f"/library/{folder}/{metadata['relPath']}"
    return {**detail, "path": f"/library/{folder}", "relPath": folder, "isFile": False}


def test_an_unmounted_item_holding_audio_and_an_epub_is_still_catalogued() -> None:
    detail = _in_folder(_mixed_item(), "Ada/Recorded title")
    entry = catalogue_entry(
        "primary",
        _library("audio"),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        detail,
    )

    assert (entry.classification, entry.has_audio, entry.has_ebook) == (
        "none",
        True,
        True,
    )


def test_files_within_an_items_folder_are_located_from_the_library() -> None:
    def item(epub_size: int) -> dict[str, object]:
        detail = _mixed_item()
        epub = cast(dict[str, dict[str, object]], detail["media"])["ebookFile"]
        cast(dict[str, object], epub["metadata"])["size"] = epub_size
        return _in_folder(detail, "Ada/Recorded title")

    entry = catalogue_entry(
        "primary",
        _library("audio"),
        _AUDIO_MOUNT,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        item(7),
    )

    assert (entry.eligible, entry.service_path) == (True, "Ada/Recorded title/book.m4b")
    # The EPUB beside the recording is known by its own size and place too.
    assert entry.source_fingerprint != _audio_fingerprint(item(8))


def test_each_ebook_beside_the_audio_moves_a_mixed_item() -> None:
    def item(second_revision: int, updated_at: int = 1) -> dict[str, object]:
        detail = _mixed_item(updated_at=updated_at)
        media = cast(dict[str, object], detail["media"])
        first = cast(dict[str, object], media.pop("ebookFile"))
        second = {"relPath": "two.epub", "size": 7, "mtimeMs": second_revision}
        media["ebookFiles"] = [
            first,
            {"ebookFormat": "epub", "ino": "inode-two", "metadata": second},
        ]
        return detail

    assert _audio_fingerprint(item(1)) != _audio_fingerprint(item(2))
    assert _audio_fingerprint(item(1)) == _audio_fingerprint(item(1, updated_at=9))


def test_single_medium_fingerprints_keep_their_exact_earlier_values() -> None:
    """Fingerprints of items that hold one medium are unchanged by #1319.

    The digests are the ones main produced for these fixtures before the
    change, so no audio-only or ebook-only item is prepared again for it.
    """
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}

    assert _audio_fingerprint(_recorded_audio_item(1, 1)) == (
        "8323b3c382777d3b5df96fa5584bd08bacaad9abb3741d1c511c70935e4768d6"
    )
    assert catalogue_entry(
        "primary", _library("audio"), None, summary, _item()
    ).source_fingerprint == (
        "0858270f838bc1d9b966c92b43514293ff531a310ccd41cac9f26537c67253d2"
    )


@pytest.mark.parametrize(
    ("detail", "digest"),
    (
        pytest.param(
            _audio_item(
                [
                    {**_audio_record("part-1.m4b"), "index": 1},
                    {**_audio_record("part-2.m4b"), "index": 2},
                ]
            ),
            # Restated once: each entry is {"disc", "metadata", "track"}, no
            # longer `index`, so every multi-file fingerprint moved (#1343).
            "6d30fda6427d87434c389ca6c0e441a053b47ffc1be2a0b1c3daeae894302f7d",
            id="several_tracks",
        ),
        pytest.param(
            _mixed_item(),
            "c80ea89017070ab1aa4548914caf09faf37cdeda7591607d33238740b10bb604",
            id="audio_and_epub",
        ),
        pytest.param(
            _with("item-1", media=_ebook_media(title="Half \ud83d")),
            "41c2120d599a5c99dc62ade2a67ff43dac5c1255949d96c9c9a8e3956092ea1a",
            id="half_character_title",
        ),
        pytest.param(
            _with("item-1", coverPath="C:/covers/1.jpg"),
            "fe4c5c1d5f90ba3a7ef416be29a866df9df1d7bb94ef50fd418589a6265fc72d",
            id="windows_cover",
        ),
        pytest.param(
            _with("item-1", media=_ebook_media() | {"coverPath": "C:/covers/1.jpg"}),
            "551dc4d8ffa531356613c2d6dff02091bb9b6a07f36543a02ca53bf4b014c231",
            id="nested_windows_cover",
        ),
        pytest.param(
            _with("item-1", media=_ebook_media() | {"tags": ["Owned"]}),
            "f05da000a51a76aefee8aef6561cc5279e154d674cce70e376c96d6416e46396",
            id="tags_beside_the_metadata",
        ),
    ),
)
def test_a_fingerprint_keeps_its_exact_value_between_builds(
    detail: dict[str, object], digest: str
) -> None:
    """An unchanged item is not prepared again because the build changed."""
    assert _audio_fingerprint(detail) == digest


@pytest.mark.parametrize(
    "audio_files",
    (
        pytest.param([], id="empty"),
        pytest.param([{**_audio_record(), "exclude": True}], id="all-excluded"),
        pytest.param("not-a-list", id="not-a-list"),
    ),
)
def test_an_ebook_with_no_included_audio_has_no_audio(audio_files: object) -> None:
    """An empty or wholly excluded `audioFiles` list is not audio (#1319).

    Audiobookshelf answers an empty list for every ebook-only item, which
    once set `has_audio` and put every ebook under the catalogue's audio
    filter.
    """
    detail = _item()
    cast(dict[str, object], detail["media"])["audioFiles"] = audio_files
    entry = catalogue_entry(
        "primary",
        _library(),
        None,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        detail,
    )

    assert (entry.has_ebook, entry.has_audio, entry.format) == (True, False, "epub")


def test_a_preparable_item_keeps_its_own_path_within_the_library() -> None:
    """Identifiers file path rows match the item's folder, not its media file."""
    audio_mount = MediaMountConfiguration("audiobooks", "/media", "/library", True)
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    audio = {
        **_audio_item([_audio_record("part-1.m4b")]),
        "relPath": "Ada/Recorded title",
        "path": "/library/Ada/Recorded title",
        "isFile": False,
    }
    entry = catalogue_entry("primary", _library("audio"), audio_mount, summary, audio)
    assert (entry.eligible, entry.item_path) == (True, "Ada/Recorded title")
    # An item that states no folder keeps none.
    plain = catalogue_entry(
        "primary",
        _library("audio"),
        audio_mount,
        summary,
        _audio_item([_audio_record()]),
    )
    assert (plain.eligible, plain.item_path) == (True, None)
    ebook_mount = MediaMountConfiguration("books", "/library", "/media", True)
    ebook = {**_item(), "relPath": "books", "isFile": False}
    ebook["media"] = {
        "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
        "ebookFile": {
            "ebookFormat": "epub",
            "ino": "inode",
            "metadata": {"relPath": "title.epub", "size": 7},
        },
    }
    entry = catalogue_entry("primary", _library(), ebook_mount, summary, ebook)
    assert (entry.eligible, entry.service_path, entry.item_path) == (
        True,
        "books/title.epub",
        "books",
    )
    # Not preparable: no path is kept.
    unmounted = catalogue_entry("primary", _library(), None, summary, ebook)
    assert unmounted.item_path is None
    moved = catalogue_entry(
        "primary",
        _library("audio"),
        audio_mount,
        summary,
        {**audio, "relPath": "Moved", "path": "/library/Moved"},
    )
    assert moved.item_path == "Moved"


def test_an_item_at_the_mount_root_keeps_no_path_and_the_catalogue_publishes(
    tmp_path: Path,
) -> None:
    """An item whose folder is the mount root has no path of its own: it keeps
    `None`, not "", so one such item cannot fail the whole publish (#1478)."""
    audio_mount = MediaMountConfiguration("audiobooks", "/media", "/library", True)
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    rooted = {
        **_audio_item([_audio_record("part-1.m4b")]),
        "path": "/library/",
        "isFile": False,
    }
    entry = catalogue_entry("primary", _library("audio"), audio_mount, summary, rooted)
    assert entry.item_path is None
    repository = open_catalogue(tmp_path / "catalogue.sqlite", create=True)
    try:
        repository.acquire_refresh()
        repository.publish("a" * 64, (entry,))
        assert repository.inspect("a" * 64) == (entry,)
    finally:
        repository.close()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/library/Author/Book", "Author/Book"),
        ("/library", None),
        ("/library/Author/Book\n/library/Other", None),
        ("/library/Author/\u202eBook", None),
    ],
    ids=["ordinary", "mount-root", "line-break", "direction-override"],
)
def test_an_item_path_that_does_not_read_plainly_is_unknown(
    path: str, expected: str | None
) -> None:
    # An unknown path leaves the copy out of Duplicates, counted, and out of
    # identifiers-file matching; it never changes how the item is classified.
    mount = MediaMountConfiguration("media", "/media", "/library", True)
    assert _item_path({"path": path, "isFile": False}, mount) == expected


_MOUNTED = LibraryConfiguration("books", "primary", "library-1", "book", "books", ())


def _listed(
    files: list[tuple[str, int]], **detail: Any
) -> tuple[CatalogueEntry, tuple[ItemFile, ...] | None]:
    """One item holding `files`, as a scan reads it."""
    read = answering_reader(
        {"item-1": item_detail("item-1", "/books/One", files, **detail)}
    ).read_library("primary", _MOUNTED, 10)
    (entry,) = read.entries
    return entry, read.files["item-1"]


def _epubs(count: int) -> list[tuple[str, int]]:
    return [(f"/books/One/Book {number}.epub", number) for number in range(count)]


def test_the_recorded_listing_withholds_only_items_holding_several_books() -> None:
    """Read from what Audiobookshelf 2.39.0 and 3.0.1 answer (#1344): one book
    in four formats and one file listed twice are one book each, and an
    audiobook's ebooks are not other books."""
    read = answering_reader(recorded_details()).read_library("primary", _MOUNTED, 100)
    withheld = {
        entry.item_path: sum(file.extra for file in read.files[entry.item_id] or ())
        for entry in read.entries
        if entry.excluded == "several_ebook_files"
    }
    assert withheld == {"Author B": 2, "Author C": 2, "Flat Folder": 4}
    assert all(entry.files_known for entry in read.entries)
    by_path = {entry.item_path: entry for entry in read.entries}
    # Repeated, one book in several formats, and audio beside two EPUBs.
    for path in (
        "Author D/Series/Deep/Deeper",
        "Author A/Formats",
        "Audio B/With Ebook",
    ):
        entry = by_path[path]
        assert entry.eligible, path
        assert not any(file.extra for file in read.files[entry.item_id] or ())
    repeated = read.files[by_path["Author D/Series/Deep/Deeper"].item_id]
    assert repeated is not None and len(repeated) == 1
    assert (read.folders, read.audiobooks_only) == (("/books",), False)


def test_an_item_of_several_books_is_withheld_with_its_format_and_size() -> None:
    entry, files = _listed(_epubs(13), ebook="/books/One/Book 3.epub")
    assert entry.excluded == "several_ebook_files"
    assert (entry.classification, entry.file_identity, entry.eligible) == (
        "needs-attention",
        None,
        False,
    )
    # Duplicates still compares it.
    assert (entry.format, entry.size) == ("epub", 3)
    assert files is not None
    assert [file.path for file in files if not file.extra] == ["One/Book 3.epub"]
    single, _ = _listed(_epubs(1), ebook="/books/One/Book 0.epub")
    assert single.eligible
    assert single.source_fingerprint != entry.source_fingerprint


@pytest.mark.parametrize(
    ("files", "detail", "excluded"),
    [
        pytest.param(
            [("/books/One/A.epub", 1), ("/books/One/A.mobi", 1)],
            {"ebook": "/books/One/A.epub"},
            None,
            id="two_formats",
        ),
        pytest.param(
            [("/books/One/A.epub", 1), ("/books/One/B.EPUB", 1)],
            {"ebook": "/books/One/A.epub"},
            "several_ebook_files",
            id="upper_case_extension",
        ),
        pytest.param(
            [("/books/One/A.epub", 1), ("/books/One/._B.epub", 1)],
            {"ebook": "/books/One/A.epub"},
            None,
            id="litter",
        ),
        pytest.param(
            [("/books/One/A.pdf", 1), ("/books/One/B.pdf", 1)],
            {"ebook": "/books/One/A.pdf"},
            "format_not_prepared",
            id="earlier_reason_stays",
        ),
        pytest.param(
            [("/books/One/A.epub", 1), ("/books/One/B.epub", 1)],
            {"ebook": "/books/One/A.epub", "title": " Spaced"},
            "title_unreadable",
            id="unreadable_title_stays",
        ),
    ],
)
def test_only_another_file_of_the_main_format_withholds_an_item(
    files: list[tuple[str, int]], detail: dict[str, Any], excluded: str | None
) -> None:
    assert _listed(files, **detail)[0].excluded == excluded


def test_a_title_or_format_reason_still_records_the_extra_files() -> None:
    _, files = _listed(
        [("/books/One/A.pdf", 1), ("/books/One/B.pdf", 2)], ebook="/books/One/A.pdf"
    )
    assert files == (
        ItemFile("One/A.pdf", 1, False),
        ItemFile("One/B.pdf", 2, True),
    )


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(None, id="absent"),
        pytest.param({"not": "a list"}, id="another_shape"),
        pytest.param([{"metadata": {"size": 1}}], id="record_without_a_path"),
        pytest.param([{"metadata": {"path": "B.epub"}}], id="relative_path"),
        pytest.param(
            [{"metadata": {"path": "/books/One/\ud83d.epub"}}], id="half_an_emoji"
        ),
        pytest.param(
            [{"metadata": {"path": "/books/One/A.jpg"}}] * 1_153, id="past_the_bound"
        ),
    ],
)
def test_a_file_list_that_does_not_read_whole_is_unknown_and_withholds_nothing(
    change: object,
) -> None:
    """A missing file would then mean nothing, so the item stays prepared."""
    detail = item_detail(
        "item-1", "/books/One", _epubs(2), ebook="/books/One/Book 0.epub"
    )
    detail["libraryFiles"] = change
    read = answering_reader({"item-1": detail}).read_library("primary", _MOUNTED, 10)
    assert read.files == {"item-1": None}
    assert (read.entries[0].files_known, read.entries[0].eligible) == (False, True)


def test_only_book_files_under_the_mount_are_kept() -> None:
    _, files = _listed(
        [
            ("/books/One/A.epub", 1),
            ("/books/One/cover.jpg", 1),
            ("/books/One/A.fb2", 5),
            ("/elsewhere/One/B.epub", 1),
        ],
        ebook="/books/One/A.epub",
    )
    assert files == (ItemFile("One/A.epub", 1, False), ItemFile("One/A.fb2", 5, False))


def test_an_unmounted_library_keeps_no_file_list() -> None:
    detail = item_detail("item-1", "/books/One", _epubs(2))
    read = answering_reader({"item-1": detail}).read_library("primary", _library(), 10)
    assert read.files == {"item-1": None}


def test_an_unread_item_keeps_its_folder_and_an_unknown_list() -> None:
    """Files under it are unknown rather than missing."""
    detail = item_detail("item-1", "/books/One", _epubs(1))
    read = answering_reader(
        {"item-1": {**detail, "isMissing": True}},
        library={"settings": {"audiobooksOnly": True}},
    ).read_library("primary", _MOUNTED, 10)
    (entry,) = read.entries
    assert (entry.unread, entry.item_path, entry.files_known) == (
        "no_media",
        "One",
        False,
    )
    assert read.files == {"item-1": None}
    assert read.audiobooks_only is True


def test_the_service_s_other_libraries_give_their_folders() -> None:
    """Any of them can lie inside this one, or share its folder (#1344)."""
    read = answering_reader(
        {},
        others=(
            {
                "id": "podcasts",
                "mediaType": "podcast",
                "folders": [{"fullPath": "/books/Podcasts"}, {"fullPath": "/pods"}],
            },
            {"id": "shared", "mediaType": "book", "folders": [{"fullPath": "/books"}]},
            {"id": "none", "mediaType": "book", "folders": []},
        ),
    ).read_library("primary", _MOUNTED, 10)
    assert read.others == (
        ("podcasts", "/books/Podcasts"),
        ("podcasts", "/pods"),
        ("shared", "/books"),
    )


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        ({"id": "odd"}, (("odd", "/"),)),
        ({"id": "odd", "folders": {"fullPath": "/books/Odd"}}, (("odd", "/"),)),
        (
            {"id": "odd", "folders": [{"fullPath": "/pods"}, {"path": "/books/Odd"}]},
            (("odd", "/pods"), ("odd", "/")),
        ),
        ({"id": "odd", "folders": [{"fullPath": "/books/\ud800"}]}, (("odd", "/"),)),
        ({"id": 7, "folders": [{"fullPath": "/books/Odd"}]}, (("", "/books/Odd"),)),
        ("odd", (("", "/"),)),
    ],
    ids=[
        "no-folders",
        "folders-not-a-list",
        "one-folder-without-a-path",
        "path-not-encodable",
        "library-id-unreadable",
        "library-unreadable",
    ],
)
def test_another_library_s_unreadable_folder_could_be_any(
    other: object, expected: tuple[tuple[str, str], ...]
) -> None:
    """Dropping it would call the files in it missing (#1344)."""
    read = answering_reader({}, others=(other,)).read_library("primary", _MOUNTED, 10)
    assert read.others == expected


def test_a_path_longer_than_any_file_s_makes_the_list_unknown() -> None:
    def named(length: int) -> str:
        # Two bytes each, so characters are not what is counted.
        return "/books/One/" + "\u00e9" * ((length - 16) // 2) + ".epub"

    assert len(named(4_096).encode()) == 4_096
    _, files = _listed([(named(4_096), 1)])
    assert files is not None and len(files) == 1
    entry, files = _listed([(named(4_098), 1)])
    assert (files, entry.files_known) == (None, False)


def test_a_library_s_paths_past_their_total_make_the_later_lists_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audiobookshelf_catalogue, "MAX_LIBRARY_PATH_BYTES", 20)
    read = answering_reader(
        {
            item: item_detail(
                item,
                f"/books/{item}",
                [(f"/books/{item}/{name}.epub", 1) for name in names],
                ebook=f"/books/{item}/{names[0]}.epub",
            )
            # Eight bytes a path, inside the mount.
            for item, names in (("1", "a"), ("2", "ab"), ("3", "a"), ("4", "a"))
        }
    ).read_library("primary", _MOUNTED, 10)

    assert {entry.item_id: entry.files_known for entry in read.entries} == {
        "1": True,
        "2": False,
        "3": True,
        "4": False,
    }
    # Nothing is decided from a list that is not kept.
    assert all(entry.eligible for entry in read.entries)


def test_paths_kept_from_earlier_scans_count_towards_the_library_s_total(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each scan reads another item again and reuses the rest."""
    monkeypatch.setattr(audiobookshelf_catalogue, "MAX_LIBRARY_PATH_BYTES", 40)
    library = MountedLibrary(tmp_path)

    def holds(item: str, *names: str) -> None:
        # Nine bytes a path in the mount: two for the accent.
        library.details[item] = item_detail(
            item,
            f"{SERVICE}/{item}",
            [(f"{SERVICE}/{item}/{name}.epub", 1) for name in names],
            ebook=f"{SERVICE}/{item}/{names[0]}.epub",
        )

    def scanned(later: int) -> dict[str, bool]:
        library.now += later
        library.scan()
        with closing(open_catalogue(library.catalogue)) as catalogue:
            return {
                entry.item_id: entry.files_known
                for entry in catalogue.inspect(
                    catalogue_fingerprint(library.configuration).digest
                )
            }

    for item in "123":
        holds(item, "\u00e9")
    assert scanned(0) == {"1": True, "2": True, "3": True}
    # Its own earlier nine bytes are replaced, so 36 are kept now.
    holds("1", "\u00e9", "\u00e8")
    assert scanned(300) == {"1": True, "2": True, "3": True}
    holds("2", "\u00e9", "\u00e8")
    assert scanned(300) == {"1": True, "2": False, "3": True}
    # A day later every item is read again.
    holds("1", "\u00e9")
    assert scanned(86_400) == {"1": True, "2": True, "3": True}


@pytest.mark.parametrize(
    ("size", "kept"),
    [(2**63 - 1, 2**63 - 1), (2**63, None), (-1, None)],
    ids=["largest", "too_large", "negative"],
)
def test_a_size_no_file_has_is_unknown(size: int, kept: int | None) -> None:
    _, files = _listed([("/books/One/A.epub", size)])
    assert files == (ItemFile("One/A.epub", kept, False),)
