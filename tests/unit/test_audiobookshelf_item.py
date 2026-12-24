"""Audiobookshelf item reading: raw cover admission, opaque file
identity, and the complete target-field projection.
"""

from __future__ import annotations

import hashlib
import json
from typing import cast
from unittest.mock import patch

import httpx
import pytest
from scripts.qualify_audiobookshelf_field_effect import (
    DESCRIPTION_LANDINGS,
    FORMATTED_DESCRIPTION_LANDINGS,
)

from mechanical_librarian.adapters.library_services.audiobookshelf_item import (
    AudiobookshelfItemReader,
    _raw_cover_authority,
    stored_description_reading,
    visible_stored_description,
)
from mechanical_librarian.adapters.providers.visible_text import (
    DESCRIPTION_OVERSIZED,
    _rendering,
)
from mechanical_librarian.application.catalogue import TargetConnectionError
from mechanical_librarian.application.metadata_report import (
    AudioItemInspectionError,
    CoverReadError,
    MetadataReportError,
    TargetCover,
    TargetNotFoundError,
    TargetSnapshot,
)
from mechanical_librarian.domain.audio_inspection import (
    MAX_AUDIO_TRACKS,
    MAX_TRACK_SEQUENCE,
    AudioInspectionOutcome,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_CONTRIBUTIONS,
    MAX_DESCRIPTION_CHARACTERS,
    MAX_SCALAR_CHARACTERS,
    MAX_SERIES,
    MAX_TAGS,
    TargetDestination,
    TargetFacts,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.audiobookshelf_targets import synthetic_audio_file as _audio_file
from tests.support.audiobookshelf_targets import target_snapshot
from tests.support.proposal_evidence import (
    _fields,
    _local_description,
    _report,
    _result,
)


@pytest.mark.parametrize(
    "status",
    (401, 403, 503),
)
def test_item_404_is_typed_separately_from_credential_denial(status: int) -> None:
    def reader(status: int) -> AudiobookshelfItemReader:
        return AudiobookshelfItemReader(
            client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(lambda _request: httpx.Response(status))
            ),
            endpoint="https://example.invalid",
            library_id="library-id",
            service_path="/library",
            maximum_bytes=65_536,
        )

    with pytest.raises(TargetNotFoundError):
        reader(404).read("item-1")
    with pytest.raises(TargetConnectionError) as raised:
        reader(status).read("item-1")
    assert not isinstance(raised.value, TargetNotFoundError)
    assert (
        raised.value.code
        == {401: "authentication", 403: "authorization", 503: "unavailable"}[status]
    )


@pytest.mark.parametrize(
    ("content_type", "body"),
    (
        ("image/jpeg", b"\xff\xd8\xff\xe0synthetic-jpeg"),
        ("image/png", b"\x89PNG\r\n\x1a\nsynthetic-png"),
        ("image/webp", b"RIFF\x04\x00\x00\x00WEBPsynthetic-webp"),
    ),
    ids=("jpeg", "png", "webp"),
)
def test_raw_cover_accepts_matching_supported_image_signatures(
    content_type: str, body: bytes
) -> None:
    client_type = httpx.Client
    detail = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "coverPath": "/covers/item-1",
        "media": {"metadata": {"title": "Current title"}},
    }

    def detail_factory() -> httpx.Client:
        return client_type(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=detail,
                )
            )
        )

    cover = TargetCover(
        hashlib.sha256(b"/covers/item-1").hexdigest(),
        "/api/items/item-1/cover?raw=1",
        "item-1",
    )

    def raw_client() -> httpx.Client:
        return client_type(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": content_type},
                    content=body,
                )
            )
        )

    reader = AudiobookshelfItemReader(
        client_factory=detail_factory,
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )
    with patch(
        "mechanical_librarian.adapters.library_services.audiobookshelf_item.httpx.Client",
        side_effect=lambda **_kwargs: raw_client(),
    ):
        assert body == reader.read_cover(cover)


def test_raw_cover_rejects_declared_type_signature_mismatch() -> None:
    client_type = httpx.Client
    detail = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "coverPath": "/covers/item-1",
        "media": {"metadata": {"title": "Current title"}},
    }

    def detail_factory() -> httpx.Client:
        return client_type(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=detail,
                )
            )
        )

    def raw_client() -> httpx.Client:
        return client_type(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": "image/png"},
                    content=b"\xff\xd8\xff\xe0synthetic-jpeg",
                )
            )
        )

    reader = AudiobookshelfItemReader(
        client_factory=detail_factory,
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )
    cover = TargetCover(
        hashlib.sha256(b"/covers/item-1").hexdigest(),
        "/api/items/item-1/cover?raw=1",
        "item-1",
    )
    with patch(
        "mechanical_librarian.adapters.library_services.audiobookshelf_item.httpx.Client",
        side_effect=lambda **_kwargs: raw_client(),
    ):
        with pytest.raises(CoverReadError):
            reader.read_cover(cover)


def test_raw_cover_rejects_nonidentity_content_encoding() -> None:
    client_type = httpx.Client
    detail = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "coverPath": "/covers/item-1",
        "media": {"metadata": {"title": "Current title"}},
    }

    def detail_factory() -> httpx.Client:
        return client_type(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=detail,
                )
            )
        )

    def raw_client() -> httpx.Client:
        class EncodedStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b"not-a-raw-image"

        def raw_response(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={
                    "content-type": "image/png",
                    "content-encoding": "gzip",
                },
                stream=EncodedStream(),
                request=request,
            )

        return client_type(transport=httpx.MockTransport(raw_response))

    reader = AudiobookshelfItemReader(
        client_factory=detail_factory,
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )
    cover = TargetCover(
        hashlib.sha256(b"/covers/item-1").hexdigest(),
        "/api/items/item-1/cover?raw=1",
        "item-1",
    )
    with patch(
        "mechanical_librarian.adapters.library_services.audiobookshelf_item.httpx.Client",
        side_effect=lambda **_kwargs: raw_client(),
    ):
        with pytest.raises(CoverReadError):
            reader.read_cover(cover)


def test_raw_cover_authority_preserves_nondefault_port() -> None:
    assert "example.invalid:13378" == _raw_cover_authority(
        "http://example.invalid:13378"
    )
    assert "example.invalid" == _raw_cover_authority("https://example.invalid")


def test_raw_cover_request_uses_endpoint_authority() -> None:
    seen: dict[str, str] = {}

    class Response:
        status_code = 404
        headers: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *_: object):
            return None

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_: object):
            return None

        def stream(
            self, _method: str, _url: str, *, headers: dict[str, str], timeout: object
        ):
            del timeout
            seen.update(headers)
            return Response()

    reader = AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(),
        endpoint="http://example.invalid:13378",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=1,
    )
    with patch(
        "mechanical_librarian.adapters.library_services.audiobookshelf_item.httpx.Client",
        return_value=Client(),
    ):
        assert (
            reader._read_raw_cover(TargetCover("identity", "/cover", "item-1"), None)
            is None
        )
    assert "example.invalid:13378" == seen["Host"]


def test_scoped_reader_derives_stable_opaque_file_identity() -> None:
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {
            "metadata": {"title": "Current title"},
            "ebookFiles": [
                {
                    "ebookFormat": "epub",
                    "ino": "inode-2",
                    "metadata": {
                        "relPath": "two.epub",
                        "path": "/library/two.epub",
                        "size": 2,
                    },
                },
                {
                    "ebookFormat": "epub",
                    "ino": "inode-1",
                    "metadata": {
                        "relPath": "one.epub",
                        "path": "/library/one.epub",
                        "size": 1,
                    },
                },
            ],
        },
    }
    requests: list[httpx.Request] = []

    def factory() -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=json.dumps(payload).encode(),
            )

        return httpx.Client(transport=httpx.MockTransport(handler))

    reader = AudiobookshelfItemReader(
        client_factory=factory,
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )
    first = reader.read("item-1")
    payload["media"]["ebookFiles"].reverse()
    second = reader.read("item-1")
    assert first.title == "Current title"
    assert first.files[0].identity == second.files[1].identity
    assert len(requests) == 2


def test_complete_target_projection_preserves_all_destination_states() -> None:
    metadata = {
        "title": "Current title",
        "subtitle": None,
        "authors": [{"name": "Ada Example"}, {"name": "Bea Example"}],
        "narrators": [],
        "series": [{"name": "Clockwork Archive", "sequence": "2.5"}],
        "genres": ["Fantasy"],
        "publishedYear": 2024,
        "publishedDate": "2024-03-04",
        "description": "",
        "isbn": "9780306406157",
        "asin": "B012345678",
        "language": "en",
        "explicit": False,
        "tags": ["Measured"],
    }
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "coverPath": "/metadata/items/item-1/cover.jpg",
        "media": {
            "metadata": metadata,
            "tags": ["Actual tag", "Second tag"],
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode-1",
                "metadata": {
                    "relPath": "book.epub",
                    "path": "/library/book.epub",
                    "size": 1,
                },
            },
        },
    }
    reader = AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )

    snapshot = reader.read("item-1")
    by_destination = {field.destination: field for field in snapshot.fields}
    assert tuple(field.destination for field in snapshot.fields) == tuple(
        TargetDestination
    )
    assert by_destination[TargetDestination.AUTHORS].value == (
        "Ada Example",
        "Bea Example",
    )
    assert by_destination[TargetDestination.SUBTITLE].state == TargetFieldState.NULL
    assert by_destination[TargetDestination.NARRATORS].state == TargetFieldState.EMPTY
    assert by_destination[TargetDestination.PUBLISHER].state == TargetFieldState.MISSING
    assert by_destination[TargetDestination.DESCRIPTION].state == TargetFieldState.EMPTY
    assert by_destination[TargetDestination.EXPLICIT].value is False
    assert by_destination[TargetDestination.TAGS].value == ("Actual tag", "Second tag")
    assert (
        by_destination[TargetDestination.COVER].value
        == cast(TargetCover, snapshot.cover).identity
    )
    assert "/metadata/" not in json.dumps(
        [field.to_data() for field in snapshot.fields]
    )

    payload["media"]["tags"] = None
    explicit_null = reader.read("item-1")
    explicit_null_tags = next(
        field
        for field in explicit_null.fields
        if field.destination is TargetDestination.TAGS
    )
    assert TargetFieldState.NULL is explicit_null_tags.state
    assert explicit_null_tags.value is None

    payload["media"].pop("tags")
    fallback = reader.read("item-1")
    assert ("Measured",) == next(
        field.value
        for field in fallback.fields
        if field.destination is TargetDestination.TAGS
    )
    payload["media"]["tags"] = ["Actual tag", "Second tag"]
    payload["media"].pop("metadata")
    unloaded = reader.read("item-1")
    assert all(
        field.state is TargetFieldState.UNLOADED
        for field in unloaded.fields[:-1]
        if field.destination is not TargetDestination.TAGS
    )
    assert ("Actual tag", "Second tag") == next(
        field.value
        for field in unloaded.fields
        if field.destination is TargetDestination.TAGS
    )


@pytest.mark.parametrize(
    "unsafe_prefix",
    ("/Users/private/", "Authorization: Bearer abcdefghijklmnopqrstuvwxyz"),
    ids=("private_path", "credential"),
)
@pytest.mark.parametrize(
    "destination",
    (
        TargetDestination.SUBTITLE,
        TargetDestination.AUTHORS,
        TargetDestination.SERIES,
        TargetDestination.DESCRIPTION,
    ),
)
def test_target_text_bounds_preserve_oversized_and_malformed_states(
    destination: TargetDestination, unsafe_prefix: str
) -> None:
    exact = target_snapshot(
        {
            "title": "Current title",
            "subtitle": "s" * MAX_SCALAR_CHARACTERS,
            "authors": [{"name": "a" * MAX_SCALAR_CHARACTERS}],
            "series": [{"name": "r" * MAX_SCALAR_CHARACTERS}],
            "description": "d" * MAX_DESCRIPTION_CHARACTERS,
        }
    )
    exact_states = {field.destination: field.state for field in exact.fields}
    assert TargetFieldState.VALUE is exact_states[destination]

    oversized = target_snapshot(
        {
            "title": "Current title",
            "subtitle": "s" * (MAX_SCALAR_CHARACTERS + 1),
            "authors": [{"name": "a" * (MAX_SCALAR_CHARACTERS + 1)}],
            "series": [{"name": "r" * (MAX_SCALAR_CHARACTERS + 1)}],
            "publisher": "Publisher",
            "description": "d" * (MAX_DESCRIPTION_CHARACTERS + 1),
        }
    )
    oversized_destinations = {
        TargetDestination.SUBTITLE,
        TargetDestination.AUTHORS,
        TargetDestination.SERIES,
        TargetDestination.DESCRIPTION,
    }
    assert oversized_destinations == {
        field.destination
        for field in oversized.fields
        if field.state is TargetFieldState.OVERSIZED
    }
    aggregate = TargetFacts("primary", "ebooks", "item-1", oversized.fields)
    serialized_fields = cast(list[dict[str, object]], aggregate.to_data()["fields"])
    assert {
        entry["destination"]
        for entry in serialized_fields
        if entry["state"] == TargetFieldState.OVERSIZED.value
    } == {destination.value for destination in oversized_destinations}
    assert TargetFieldState.VALUE is next(
        field.state
        for field in oversized.fields
        if field.destination is TargetDestination.PUBLISHER
    )

    unsafe_scalar = unsafe_prefix + "x" * (
        MAX_SCALAR_CHARACTERS - len(unsafe_prefix) + 1
    )
    unsafe_description = unsafe_prefix + "x" * (
        MAX_DESCRIPTION_CHARACTERS - len(unsafe_prefix) + 1
    )
    malformed = target_snapshot(
        {
            "title": "Current title",
            "subtitle": unsafe_scalar,
            "authors": [{"name": unsafe_scalar}],
            "series": [{"name": unsafe_scalar}],
            "description": unsafe_description,
        }
    )
    malformed_states = {field.destination: field.state for field in malformed.fields}
    assert TargetFieldState.MALFORMED is malformed_states[destination]


def test_partial_publication_date_target_preserves_exact_source_precision() -> None:
    snapshot = target_snapshot(
        {
            "title": "Current title",
            "publishedDate": "2024-03",
        }
    )
    published_date = next(
        field
        for field in snapshot.fields
        if field.destination is TargetDestination.PUBLISHED_DATE
    )

    assert TargetFieldState.VALUE is published_date.state
    assert published_date.value == "2024-03"


@pytest.mark.parametrize(
    "destination",
    (
        TargetDestination.ISBN,
        TargetDestination.ASIN,
        TargetDestination.PUBLISHED_DATE,
        TargetDestination.PUBLISHED_YEAR,
    ),
)
def test_typed_target_syntax_precedes_oversized_classification(
    destination: TargetDestination,
) -> None:
    snapshot = target_snapshot(
        {
            "title": "Current title",
            "isbn": "x" * (MAX_SCALAR_CHARACTERS + 1),
            "asin": "x" * (MAX_SCALAR_CHARACTERS + 1),
            "publishedDate": "x" * (MAX_SCALAR_CHARACTERS + 1),
            "publishedYear": "2" * (MAX_SCALAR_CHARACTERS + 1),
        }
    )
    states = {field.destination: field.state for field in snapshot.fields}
    assert TargetFieldState.MALFORMED is states[destination]


_UNSAFE_SCALAR = "/Users/private/" + "x" * MAX_SCALAR_CHARACTERS


def _collection_safety_cases() -> tuple[tuple[object, ...], ...]:
    """Every payload whose collection state the projection must classify."""

    cases: list[tuple[object, ...]] = []
    for destination, key, maximum, item in (
        (
            TargetDestination.AUTHORS,
            "authors",
            MAX_CONTRIBUTIONS,
            lambda value: {"name": value},
        ),
        (
            TargetDestination.NARRATORS,
            "narrators",
            MAX_CONTRIBUTIONS,
            lambda value: value,
        ),
        (TargetDestination.GENRES, "genres", MAX_TAGS, lambda value: value),
        (TargetDestination.TAGS, "tags", MAX_TAGS, lambda value: value),
    ):
        filled = [item(f"Value {index}") for index in range(maximum)]
        cases += [
            (
                {
                    "title": "Current title",
                    key: [item(f"Value {index}") for index in range(maximum + 1)],
                },
                destination,
                TargetFieldState.OVERSIZED,
                f"{key}_oversized",
            ),
            (
                {"title": "Current title", key: [*filled, item(_UNSAFE_SCALAR)]},
                destination,
                TargetFieldState.MALFORMED,
                f"{key}_unsafe",
            ),
            (
                {"title": "Current title", key: [*filled, {"unexpected": "value"}]},
                destination,
                TargetFieldState.MALFORMED,
                f"{key}_malformed",
            ),
        ]
    safe_series = [{"name": f"Series {index}"} for index in range(MAX_SERIES + 1)]
    oversized_sequence = "s" * (MAX_SCALAR_CHARACTERS + 1)
    cases += [
        (
            {"title": "Current title", "series": safe_series},
            TargetDestination.SERIES,
            TargetFieldState.OVERSIZED,
            "series_oversized",
        ),
        (
            {
                "title": "Current title",
                "series": [*safe_series[:MAX_SERIES], {"name": _UNSAFE_SCALAR}],
            },
            TargetDestination.SERIES,
            TargetFieldState.MALFORMED,
            "series_unsafe",
        ),
        (
            {
                "title": "Current title",
                "series": [*safe_series[:MAX_SERIES], "not-a-series"],
            },
            TargetDestination.SERIES,
            TargetFieldState.MALFORMED,
            "series_malformed",
        ),
        (
            {
                "title": "Current title",
                "series": [{"name": "Series", "sequence": oversized_sequence}],
            },
            TargetDestination.SERIES,
            TargetFieldState.OVERSIZED,
            "series_sequence_oversized",
        ),
        (
            {
                "title": "Current title",
                "series": [{"name": "Series", "sequence": _UNSAFE_SCALAR}],
            },
            TargetDestination.SERIES,
            TargetFieldState.MALFORMED,
            "series_sequence_unsafe",
        ),
        (
            {"title": "t" * (MAX_SCALAR_CHARACTERS + 1)},
            TargetDestination.TITLE,
            TargetFieldState.OVERSIZED,
            "title_oversized",
        ),
    ]
    return tuple(cases)


_COLLECTION_SAFETY_CASES = _collection_safety_cases()


@pytest.mark.parametrize(
    ("payload", "destination", "expected"),
    tuple(case[:3] for case in _COLLECTION_SAFETY_CASES),
    ids=tuple(str(case[3]) for case in _COLLECTION_SAFETY_CASES),
)
def test_collection_safety_precedes_cardinality_oversized_state(
    payload: dict[str, object],
    destination: TargetDestination,
    expected: TargetFieldState,
) -> None:
    states = {
        field.destination: field.state for field in target_snapshot(payload).fields
    }
    assert expected is states[destination]


def test_safe_noncanonical_title_is_preserved_exactly() -> None:
    title = "Cafe\u0301  Story"
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {
            "metadata": {"title": title},
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode-1",
                "metadata": {
                    "relPath": "book.epub",
                    "path": "/library/book.epub",
                    "size": 1,
                },
            },
        },
    }
    reader = AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )
    assert reader.read("item-1").title == title


@pytest.mark.parametrize(
    ("payload", "maximum"),
    ((b'{"id":"item-1","id":"item-1"}', 65_536), (b"x" * 1025, 1024)),
    ids=("duplicate_key", "oversized_body"),
)
def test_duplicate_and_oversized_target_responses_fail_closed(
    payload: bytes, maximum: int
) -> None:
    def client_factory(value: bytes = payload) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda request, body=value: httpx.Response(
                    200, headers={"content-type": "application/json"}, content=body
                )
            )
        )

    reader = AudiobookshelfItemReader(
        client_factory=client_factory,
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=maximum,
    )
    with pytest.raises(MetadataReportError):
        reader.read("item-1")


def test_ambiguous_singular_and_plural_file_shapes_are_rejected() -> None:
    file_value = {
        "ebookFormat": "epub",
        "ino": "inode-1",
        "metadata": {"relPath": "book.epub", "path": "/library/book.epub", "size": 1},
    }
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {
            "metadata": {"title": "Current title"},
            "ebookFile": file_value,
            "ebookFiles": [file_value],
        },
    }
    reader = AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, headers={"content-type": "application/json"}, json=payload
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )
    with pytest.raises(MetadataReportError):
        reader.read("item-1")


def test_root_service_path_fallback_and_dual_path_agreement_are_closed() -> None:
    base_file = {
        "ebookFormat": "epub",
        "ino": "inode-1",
        "metadata": {"path": "/book.epub", "size": 1},
    }
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {
            "metadata": {"title": "Current title"},
            "ebookFile": base_file,
        },
    }

    def reader() -> AudiobookshelfItemReader:
        return AudiobookshelfItemReader(
            client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json=payload,
                    )
                )
            ),
            endpoint="https://example.invalid",
            library_id="library-id",
            service_path="/",
            maximum_bytes=65_536,
        )

    assert reader().read("item-1").files[0].relative_path == "book.epub"
    base_file["metadata"]["relPath"] = "book.epub"
    assert reader().read("item-1").files[0].relative_path == "book.epub"
    base_file["metadata"]["relPath"] = "other.epub"
    with pytest.raises(MetadataReportError):
        reader().read("item-1")


def test_item_relative_ebook_path_is_resolved_against_the_item_directory() -> None:
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "relPath": "Author/Book",
        "isFile": False,
        "media": {
            "metadata": {"title": "Current title"},
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode-1",
                "metadata": {
                    "relPath": "book.epub",
                    "path": "/library/Author/Book/book.epub",
                    "size": 1,
                },
            },
        },
    }
    reader = AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )

    assert "Author/Book/book.epub" == reader.read("item-1").files[0].relative_path


def test_item_relative_ebook_path_disagreement_and_traversal_fail_closed() -> None:
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "relPath": "Author/Book",
        "isFile": False,
        "media": {
            "metadata": {"title": "Current title"},
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode-1",
                "metadata": {
                    "relPath": "book.epub",
                    "path": "/library/Other/book.epub",
                    "size": 1,
                },
            },
        },
    }
    reader = AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )

    with pytest.raises(MetadataReportError):
        reader.read("item-1")
    payload["relPath"] = "Author/../Other"
    payload["media"]["ebookFile"]["metadata"]["path"] = "/library/Other/book.epub"
    with pytest.raises(MetadataReportError):
        reader.read("item-1")


@pytest.mark.parametrize(
    "hostile",
    (
        "Authorization: Bearer abcd1234",
        "Authorization: Bearer abcd1234" + "x" * MAX_SCALAR_CHARACTERS,
        "/Users/private/library/book.epub",
        "/Users/private/library/book.epub" + "x" * MAX_SCALAR_CHARACTERS,
    ),
    ids=(
        "credential",
        "oversized_credential",
        "private_path",
        "oversized_private_path",
    ),
)
def test_credential_and_private_path_target_titles_fail_without_raw_values(
    hostile: str,
) -> None:
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {
            "metadata": {"title": hostile},
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode-1",
                "metadata": {
                    "relPath": "book.epub",
                    "path": "/library/book.epub",
                    "size": 1,
                },
            },
        },
    }
    reader = AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    )
    with pytest.raises(MetadataReportError) as raised:
        reader.read("item-1")
    assert hostile not in str(raised.value)


def _audiobook_snapshot(
    media: dict[str, object], root: dict[str, object] | None = None
) -> TargetSnapshot:
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {"metadata": {"title": "Recorded title"}, **media},
        **(root or {}),
    }
    return AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=262_144,
    ).read("item-1")


def test_an_item_with_only_audio_files_reads_as_an_audiobook() -> None:
    snapshot = _audiobook_snapshot({"audioFiles": [_audio_file("book.m4b")]})

    assert snapshot.media_kind == "audiobook"
    assert [(value.relative_path, value.format) for value in snapshot.files] == [
        ("book.m4b", "m4b")
    ]


def test_every_audio_track_is_surfaced_so_a_multi_file_item_can_be_refused() -> None:
    snapshot = _audiobook_snapshot(
        {
            "audioFiles": [
                _audio_file("part-1.m4b", inode="inode-1"),
                _audio_file("part-2.m4b", inode="inode-2"),
            ]
        }
    )

    assert snapshot.media_kind == "audiobook"
    assert len(snapshot.files) == 2


@pytest.mark.parametrize(
    "audio_files",
    (
        [_audio_file("book.wav", ".wav")],
        [_audio_file("book.m4b"), _audio_file("book.wav", ".wav", "inode-2")],
        [{"ino": "inode-1", "metadata": {"size": 1}}],
        ["not-a-record"],
    ),
    ids=("unsupported", "mixed", "unresolvable", "not-a-mapping"),
)
def test_an_audio_set_with_any_unusable_track_surfaces_no_file(
    audio_files: list[object],
) -> None:
    snapshot = _audiobook_snapshot({"audioFiles": audio_files})

    assert snapshot.media_kind == "audiobook"
    assert snapshot.files == ()


def _epub_record(name: str = "book.epub", inode: str = "inode-9") -> dict[str, object]:
    return {
        "ebookFormat": "epub",
        "ino": inode,
        "metadata": {"relPath": name, "path": f"/library/{name}", "size": 1},
    }


def test_included_audio_beside_an_epub_is_an_audiobook_with_a_companion() -> None:
    """The recording is the item; its EPUB is kept only as evidence (#1319)."""
    snapshot = _audiobook_snapshot(
        {"ebookFile": _epub_record(), "audioFiles": [_audio_file("book.m4b")]}
    )

    assert snapshot.media_kind == "audiobook"
    assert [value.format for value in snapshot.files] == ["m4b"]
    assert snapshot.companion is not None
    assert (snapshot.companion.format, snapshot.companion.relative_path) == (
        "epub",
        "book.epub",
    )


def test_an_ebook_beside_only_excluded_audio_stays_an_ebook() -> None:
    excluded = {**_audio_file("book.m4b"), "exclude": True}
    snapshot = _audiobook_snapshot(
        {"ebookFile": _epub_record(), "audioFiles": [excluded]}
    )

    assert snapshot.media_kind == "ebook"
    assert [value.format for value in snapshot.files] == ["epub"]
    assert snapshot.companion is None


@pytest.mark.parametrize(
    "ebooks",
    (
        pytest.param(
            {
                "ebookFiles": [
                    _epub_record("one.epub", "inode-8"),
                    _epub_record("two.epub", "inode-9"),
                ]
            },
            id="two-ebooks",
        ),
        pytest.param(
            {"ebookFile": {**_epub_record("book.pdf"), "ebookFormat": "pdf"}},
            id="not-epub",
        ),
        pytest.param(
            {"ebookFile": {"ebookFormat": "epub", "metadata": {}}},
            id="unlocatable",
        ),
    ),
)
def test_an_unusable_ebook_beside_audio_is_no_evidence_and_no_gate(
    ebooks: dict[str, object],
) -> None:
    snapshot = _audiobook_snapshot({**ebooks, "audioFiles": [_audio_file("book.m4b")]})

    assert snapshot.media_kind == "audiobook"
    assert [value.format for value in snapshot.files] == ["m4b"]
    assert snapshot.companion is None


def test_an_item_with_neither_ebook_nor_audio_files_stays_unsupported() -> None:
    assert _audiobook_snapshot({}).media_kind == "unsupported"


def test_an_audio_set_beyond_the_bound_is_its_own_typed_terminal() -> None:
    """A set this build cannot compose is a bound, not a bad target response.

    Reporting it as an invalid response would blame the library server for a
    ceiling this build chose, and would reach the owner under a code that says
    nothing about how to act on it.
    """
    with pytest.raises(AudioItemInspectionError) as raised:
        _audiobook_snapshot(
            {
                "audioFiles": [
                    _audio_file(f"part-{index}.m4b", inode=f"inode-{index}")
                    for index in range(MAX_AUDIO_TRACKS + 1)
                ]
            }
        )

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED


def test_the_widest_admitted_set_still_reads_as_one_item() -> None:
    snapshot = _audiobook_snapshot(
        {
            "audioFiles": [
                _audio_file(f"part-{index}.m4b", inode=f"inode-{index}")
                for index in range(MAX_AUDIO_TRACKS)
            ]
        }
    )

    assert len(snapshot.files) == MAX_AUDIO_TRACKS


def test_excluded_files_are_dropped_before_the_set_is_measured() -> None:
    """The width that matters is the recording's, not the payload's.

    Counting the listed records refused an item of five hundred and ten
    tracks because ten files beside them were excluded from the recording the
    service plays -- a set this build composes without difficulty.
    """
    admitted = MAX_AUDIO_TRACKS - 2
    snapshot = _audiobook_snapshot(
        {
            "audioFiles": [
                *(
                    _audio_file(f"part-{index}.m4b", inode=f"inode-{index}")
                    for index in range(admitted)
                ),
                *(
                    {
                        **_audio_file(f"extra-{index}.m4b", inode=f"extra-{index}"),
                        "exclude": True,
                    }
                    for index in range(10)
                ),
            ]
        }
    )

    assert len(snapshot.files) == admitted


def test_the_parsed_numbers_are_read_and_an_excluded_file_is_not_in_the_order() -> None:
    """The order is the service's own list order; the parsed numbers are evidence.

    `index` is the play position the service assigns after sorting, so it is
    not read (#1343). An excluded file is not part of the recording
    Audiobookshelf plays, so it is not part of the item this build reads
    either, and it chooses no key.
    """
    snapshot = _audiobook_snapshot(
        {
            "audioFiles": [
                {
                    **_audio_file("part-1.m4b", inode="inode-1"),
                    "index": 1,
                    "trackNumFromMeta": 1,
                },
                {
                    **_audio_file("part-x.m4b", inode="inode-x"),
                    "index": 2,
                    "trackNumFromFilename": 7,
                    "exclude": True,
                },
                {
                    **_audio_file("part-2.m4b", inode="inode-2"),
                    "index": 3,
                    "trackNumFromMeta": 3,
                },
                {**_audio_file("part-3.m4b", inode="inode-3"), "index": 4},
            ]
        }
    )

    assert [
        (value.relative_path, value.disc, value.sequence) for value in snapshot.files
    ] == [
        ("part-1.m4b", None, 1),
        ("part-2.m4b", None, 3),
        ("part-3.m4b", None, None),
    ]


# A key the record leaves out, where `None` is the JSON null the service sends.
_ABSENT = object()


def _numbered_parts(
    parts: tuple[tuple[object, object, object, object], ...],
) -> list[tuple[int | None, int | None]]:
    """Read files stating (track tag, disc tag, track name, disc name) numbers."""
    snapshot = _audiobook_snapshot(
        {
            "audioFiles": [
                {
                    **_audio_file(f"part-{index}.m4b", inode=f"inode-{index}"),
                    "index": index,
                    **{
                        name: value
                        for name, value in zip(
                            (
                                "trackNumFromMeta",
                                "discNumFromMeta",
                                "trackNumFromFilename",
                                "discNumFromFilename",
                            ),
                            part,
                            strict=True,
                        )
                        if value is not _ABSENT
                    },
                }
                for index, part in enumerate(parts, 1)
            ]
        }
    )
    return [(value.disc, value.sequence) for value in snapshot.files]


@pytest.mark.parametrize(
    ("parts", "expected"),
    (
        (
            ((1, None, 1, None), (2, None, 1, None), (3, None, 1, None)),
            [(None, 1), (None, 2), (None, 3)],
        ),
        (
            ((1, None, 1, None), (1, None, 2, None), (1, None, 3, None)),
            [(None, 1), (None, 2), (None, 3)],
        ),
        # Equally many distinct values is a tie, and a tie goes to the tags.
        (
            ((1, None, 3, None), (2, None, 2, None), (3, None, 1, None)),
            [(None, 1), (None, 2), (None, 3)],
        ),
        (
            ((1, 1, None, 2), (1, 2, None, 2)),
            [(1, 1), (2, 1)],
        ),
        # One file without a disc tag refuses the tags; the names state all.
        (
            ((1, 1, None, 1), (1, None, None, 2)),
            [(1, 1), (2, 1)],
        ),
        # A disc that steps by two is no disc key, and nothing else states one.
        (
            ((1, 1, None, None), (1, 3, None, None)),
            [(None, 1), (None, 1)],
        ),
        (
            ((1, 1, None, None), (1, None, None, None)),
            [(None, 1), (None, 1)],
        ),
    ),
    ids=(
        "track-from-tags",
        "track-from-names",
        "track-tie-goes-to-tags",
        "disc-from-tags",
        "disc-from-names",
        "disc-steps-by-two",
        "disc-missing-from-one-file",
    ),
)
def test_the_part_number_keys_are_chosen_per_set_as_the_service_chooses_them(
    parts: tuple[tuple[object, object, object, object], ...],
    expected: list[tuple[int | None, int | None]],
) -> None:
    assert _numbered_parts(parts) == expected


@pytest.mark.parametrize(
    "value",
    (True, -1, MAX_TRACK_SEQUENCE + 1, 2.5, "3", _ABSENT),
    ids=("boolean", "negative", "over-bound", "float", "text", "missing"),
)
def test_a_malformed_part_number_is_read_as_absent_and_the_item_still_reads(
    value: object,
) -> None:
    """Nothing is ever refused for a number: it is absent before keys are chosen."""
    assert _numbered_parts(
        ((value, value, _ABSENT, _ABSENT), (2, value, _ABSENT, _ABSENT))
    ) == [(None, None), (None, 2)]
    assert _numbered_parts(((1, 1, value, value), (2, 1, value, value))) == [
        (1, 1),
        (1, 2),
    ]


@pytest.mark.parametrize("location", ("root", "media", "metadata"))
@pytest.mark.parametrize(
    "value,state",
    (
        (None, "null"),
        ("", "empty"),
        ("/cover.jpg", "value"),
        ("relative.jpg", "malformed"),
        (23, "malformed"),
        (True, "malformed"),
        ({}, "malformed"),
        ([], "malformed"),
        ("/" + "a" * 1024, "malformed"),
    ),
)
def test_declared_cover_locations_share_exact_reader_contract(location, value, state):
    from tests.support.audiobookshelf_targets import FieldEffectTargetCase

    target = FieldEffectTargetCase()
    try:
        payload = target.detail
        payload.update(isInvalid=False, isMissing=False)
        locations = {
            "root": payload,
            "media": payload["media"],
            "metadata": payload["media"]["metadata"],
        }
        for mapping in locations.values():
            mapping.pop("coverPath", None)
        locations[location]["coverPath"] = value
        payload["media"]["audioFiles"] = [_audio_file("synthetic.m4b")]
        reader = AudiobookshelfItemReader(
            client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=payload)
                )
            ),
            endpoint="https://abs.example.invalid",
            library_id="library-1",
            service_path="/library",
            maximum_bytes=65_536,
        )
        snapshot = reader.read("item-1")
        cover = next(
            field
            for field in snapshot.fields
            if field.destination is TargetDestination.COVER
        )
        assert cover.state.value == state
        assert (snapshot.cover is not None) == (state == "value")
        if snapshot.cover is not None:
            assert snapshot.cover.path.endswith("/cover?raw=1")
            assert value not in snapshot.cover.path
    finally:
        target.close()


@pytest.mark.parametrize(
    ("description", "visible"),
    (
        ("First paragraph.\n\nSecond paragraph.",) * 2,
        (" \tFirst paragraph.\r\n\r\nSecond paragraph.\t ",) * 2,
        (
            "<p>First paragraph.</p><p>Second<br />paragraph.</p>",
            "First paragraph. • Second • paragraph.",
        ),
        ("First paragraph.\u2028Second paragraph.",) * 2,
    ),
)
def test_audiobook_incumbent_description_retains_paragraphs(
    description: str, visible: str
) -> None:
    snapshot = _audiobook_snapshot(
        {
            "metadata": {"title": "Recorded title", "description": description},
            "audioFiles": [_audio_file("book.m4b")],
        }
    )
    field = next(
        field
        for field in snapshot.fields
        if field.destination is TargetDestination.DESCRIPTION
    )
    assert snapshot.media_kind == "audiobook"
    assert field.state is TargetFieldState.VALUE
    assert field.value == visible
    facts = TargetFacts("primary", "audiobooks", "item-1", snapshot.fields)
    assert TargetFacts.from_data(facts.to_data()) == facts


@pytest.mark.parametrize(
    "description",
    (
        "<p>Read /srv/media/book.m4b</p>",
        "It\x92s a synopsis.",
        "Text\u2029",
        "</p> api_key=synthetic",
    ),
)
def test_audiobook_incumbent_description_still_refuses_unsafe_text(
    description: str,
) -> None:
    snapshot = _audiobook_snapshot(
        {
            "metadata": {"title": "Recorded title", "description": description},
            "audioFiles": [_audio_file("book.m4b")],
        }
    )
    field = next(
        field
        for field in snapshot.fields
        if field.destination is TargetDestination.DESCRIPTION
    )
    assert snapshot.media_kind == "audiobook"
    assert (field.state, field.value) == (TargetFieldState.MALFORMED, None)


@pytest.mark.parametrize(
    ("stored", "visible"),
    (
        ("Fish &amp; chips.", "Fish & chips."),
        ("One &lt; two and three &gt; two.", "One < two and three > two."),
        ("A <b>bold</b> claim.", "A bold claim."),
        # A reading that would decode again is refused, not read twice.
        ("Already &amp;amp; escaped.", None),
        ("First &amp; one.\n\nSecond.", "First & one.\n\nSecond."),
        ("Before  after.", "Before  after."),
        ("Before <script>x</script> after.", None),
    ),
    ids=("ampersand", "angles", "bold", "escaped", "paragraphs", "dropped", "script"),
)
def test_a_stored_description_reads_as_the_text_it_shows(
    stored: str, visible: str | None
) -> None:
    """Character references decode, markup renders, paragraphs stay (#1424)."""
    assert visible_stored_description(stored) == visible


@pytest.mark.parametrize(
    ("case", "sent", "stored", "outcome"),
    DESCRIPTION_LANDINGS,
    ids=[row[0] for row in DESCRIPTION_LANDINGS],
)
def test_each_observed_landing_reads_as_the_value_sent_unless_the_service_dropped_it(
    case: str, sent: str, stored: str, outcome: str
) -> None:
    # Every pinned service's stored form, against the same reading of the value
    # sent: equal exactly when the write is a landing (#1424).
    assert (visible_stored_description(stored) == visible_stored_description(sent)) is (
        outcome == "verified"
    )


@pytest.mark.parametrize(
    ("case", "visible", "copy", "stored", "outcome"),
    FORMATTED_DESCRIPTION_LANDINGS,
    ids=[row[0] for row in FORMATTED_DESCRIPTION_LANDINGS],
)
def test_each_formatted_landing_is_our_own_copy_and_reads_back_as_its_text(
    case: str, visible: str, copy: str, stored: str, outcome: str
) -> None:
    # The form sent is the copy its own visible text reads as, so the write
    # seam sends it, and every pinned service's stored form reads as that same
    # visible text exactly when the write verifies (#1995).
    assert stored_description_reading(copy) == (visible, copy, True)
    assert (stored_description_reading(stored)[0] == visible) is (outcome == "verified")


def test_a_stored_description_is_bounded_before_the_renderer_reads_it() -> None:
    bounded = "<b>" + "x" * (MAX_DESCRIPTION_CHARACTERS - 7) + "</b>"
    oversized = "<b>" + "x" * (MAX_DESCRIPTION_CHARACTERS - 6) + "</b>"
    with patch(
        "mechanical_librarian.adapters.providers.visible_text._rendering",
        wraps=_rendering,
    ) as renderer:
        assert visible_stored_description(bounded) == "x" * (
            MAX_DESCRIPTION_CHARACTERS - 7
        )
        assert visible_stored_description(oversized) is DESCRIPTION_OVERSIZED
    # Only the bounded value, and its formatted copy read back (#1995), reach
    # the renderer; the oversized one never does.
    assert [call.args[0] for call in renderer.call_args_list] == [bounded, bounded]
    states = {
        value: next(
            (field.state, field.value)
            for field in target_snapshot(
                {"title": "Current title", "description": value}
            ).fields
            if field.destination is TargetDestination.DESCRIPTION
        )
        for value in (bounded, oversized, "<p>Unclosed", "<p><br /></p>")
    }
    # Markup the renderer refuses, or that shows no text, is admitted as stored
    # under the incumbent grammar, so a markup-only placeholder stays one.
    assert states == {
        bounded: (TargetFieldState.VALUE, "x" * (MAX_DESCRIPTION_CHARACTERS - 7)),
        oversized: (TargetFieldState.OVERSIZED, None),
        "<p>Unclosed": (TargetFieldState.VALUE, "<p>Unclosed"),
        "<p><br /></p>": (TargetFieldState.VALUE, "<p><br /></p>"),
    }


def test_an_attribute_the_service_stores_never_enters_the_report() -> None:
    # Only rendered text is admitted, so a path inside an attribute is dropped
    # with its markup, while one the text shows is still refused (#1424).
    states = [
        next(
            (field.state, field.value)
            for field in target_snapshot(
                {"title": "Current title", "description": value}
            ).fields
            if field.destination is TargetDestination.DESCRIPTION
        )
        for value in (
            '<a href="/srv/media/book.m4b">Read</a>',
            "<p>Read /srv/media/book.m4b</p>",
        )
    ]
    assert states == [
        (TargetFieldState.VALUE, "Read"),
        (TargetFieldState.MALFORMED, None),
    ]


@pytest.mark.parametrize(
    ("stored", "assessment", "outcome"),
    (
        ("Fish &amp; chips for the qualification.", "preserves_target", "keep"),
        (
            "Fish and chips for the qualification.",
            "replaces_target",
            "unresolved_choice",
        ),
    ),
)
def test_an_escaped_incumbent_is_not_proposed_again_as_its_own_text(
    stored: str, assessment: str, outcome: str
) -> None:
    # The service stored `&` as `&amp;`; admitted as the text it shows, the
    # same candidate preserves it instead of returning as a replacement, while
    # a genuinely different incumbent still does (#1424).
    field = next(
        field
        for field in target_snapshot(
            {"title": "Current title", "description": stored}
        ).fields
        if field.destination is TargetDestination.DESCRIPTION
    )
    report = _report(
        fields=_fields(description=field),
        local_claims=(_local_description("Fish & chips for the qualification."),),
    )
    result = _result(evaluate_report(report), TargetDestination.DESCRIPTION)
    assert [value.assessment.value for value in result.alternatives] == [assessment]
    assert result.outcome.value == outcome


def _library_file(name: str) -> dict[str, object]:
    return {"ino": f"ino-{name}", "metadata": {"filename": name, "relPath": name}}


def test_the_items_own_file_names_come_from_its_library_files() -> None:
    """T6b: every file of the item, a second ebook or PDF included (#1481)."""
    names = ("book.m4b", "excluded.mp3", "companion.epub", "supplement.pdf")
    snapshot = _audiobook_snapshot(
        {"audioFiles": [_audio_file("book.m4b")]},
        {"libraryFiles": [_library_file(name) for name in names]},
    )
    assert snapshot.own_file_names == names


def test_without_library_files_every_ebook_and_audio_record_is_read() -> None:
    """T6c: the fallback reads the ebook and every audio record, excluded too."""
    excluded = {**_audio_file("excluded.mp3", ".mp3", "inode-2"), "exclude": True}
    snapshot = _audiobook_snapshot(
        {
            "ebookFile": {
                **_epub_record(),
                "metadata": {"filename": "book.epub", "relPath": "book.epub"},
            },
            "audioFiles": [_audio_file("book.m4b"), excluded],
        }
    )
    assert snapshot.own_file_names == ("book.epub", "book.m4b", "excluded.mp3")


@pytest.mark.parametrize(
    "library_files",
    (
        "book.m4b",
        [{"ino": "1", "metadata": {"relPath": "book.m4b"}}],
        [_library_file("CD1/book.m4b")],
        [_library_file(" book.m4b")],
        [_library_file("book.m4b")] * 1_153,
    ),
    ids=("not_a_list", "no_filename", "path_not_name", "untrimmed", "past_bound"),
)
def test_a_malformed_file_list_is_unknown_and_fails_closed(
    library_files: object,
) -> None:
    """T6c: a malformed list makes every folder-level sidecar `shared_folder`."""
    snapshot = _audiobook_snapshot(
        {"audioFiles": [_audio_file("book.m4b")]}, {"libraryFiles": library_files}
    )
    assert snapshot.own_file_names is None


def test_an_ebook_item_states_no_own_file_names() -> None:
    snapshot = _audiobook_snapshot(
        {"ebookFile": _epub_record()},
        {"libraryFiles": [_library_file("book.epub")]},
    )
    assert snapshot.media_kind != "audiobook"
    assert snapshot.own_file_names is None
