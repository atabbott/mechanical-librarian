"""An unusable cover declaration must not become evidence of absence."""

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from mechanical_librarian.adapters.cover_evidence_observer import CoverEvidenceObserver
from mechanical_librarian.adapters.library_services.audiobookshelf_item import (
    AudiobookshelfItemReader,
)
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    cover_pre_value,
)
from mechanical_librarian.application.cover_consideration import _cover_incumbent
from mechanical_librarian.application.cover_packets import prepare_cover_packet
from mechanical_librarian.application.cover_policy import _unread_current
from mechanical_librarian.application.metadata_report import TargetSnapshot
from mechanical_librarian.domain.cover_evidence import (
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.cover_rules import CurrentCoverRead
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.cover_images import synthetic_image
from tests.support.cover_producers import _preview, _source
from tests.support.proposal_evidence import _fields, _report, _result


@pytest.mark.parametrize(
    "declarations,field,raw_status,outcome,reads",
    (
        ({}, "missing", 200, "absent", 0),
        ({"coverPath": None}, "null", 200, "absent", 0),
        ({"coverPath": ""}, "empty", 200, "absent", 0),
        ({"coverPath": 1}, "malformed", 200, "invalid_declaration", 0),
        ({"coverPath": "relative"}, "malformed", 200, "invalid_declaration", 0),
        (
            {"coverPath": "/a", "media": {"coverPath": "/b"}},
            "malformed",
            200,
            "invalid_declaration",
            0,
        ),
        ({"coverPath": "/a"}, "value", 404, "absent", 2),
        ({"coverPath": "/a"}, "value", 503, "unavailable", 1),
        ({"coverPath": "/a"}, "value", 200, "retrieved", 2),
    ),
    ids=(
        "missing",
        "null",
        "empty",
        "wrong-type",
        "relative",
        "conflict",
        "twice-404",
        "outage",
        "present",
    ),
)
def test_cover_evidence_from_expanded_item(
    tmp_path: Path,
    declarations: dict[str, object],
    field: str,
    raw_status: int,
    outcome: str,
    reads: int,
) -> None:
    extra = declarations.get("media", {})
    assert isinstance(extra, dict)
    detail = {
        "id": "item-1",
        "mediaType": "book",
        "libraryId": "library",
        "isInvalid": False,
        "isMissing": False,
        "media": {
            "metadata": {"title": "Reed Clock"},
            "ebookFile": {
                "ino": "1",
                "metadata": {"relPath": "reed.epub", "ext": ".epub", "size": 10},
            },
            **extra,
        },
        **{k: v for k, v in declarations.items() if k != "media"},
    }
    image = synthetic_image("PNG")
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/api/items/item-1":
            assert request.url.params["expanded"] == "1"
            return httpx.Response(200, json=detail)
        assert request.url.path == "/api/items/item-1/cover"
        assert request.url.params["raw"] == "1"
        requests.append(request.url.path)
        return httpx.Response(
            raw_status, content=image, headers={"Content-Type": "image/png"}
        )

    client = httpx.Client

    def factory(**kwargs: object) -> httpx.Client:
        return client(transport=httpx.MockTransport(respond))

    reader = AudiobookshelfItemReader(
        client_factory=factory,
        endpoint="https://example.invalid",
        library_id="library",
        service_path="/library",
        maximum_bytes=65536,
    )
    snapshot = reader.read("item-1")
    assert snapshot.media_kind == "ebook" and snapshot.fields[-1].state.value == field
    observer = CoverEvidenceObserver(reader, CoverArtifactStore(tmp_path))
    with patch("httpx.Client", new=factory):
        (source,) = observer.observe_current(snapshot, ())
    assert len(requests) == reads
    preview = _preview(1)
    other = _source(1, preview, embedded=True)
    report = _report(fields=snapshot.fields, covers=(source, other))
    assert MetadataReport.from_json(report.to_json()) == report
    if field == "malformed" or raw_status == 503:
        assert _unread_current(report, snapshot.fields[-1].state) == (
            CurrentCoverRead.UNKNOWN,
            False,
        )
        assert _cover_incumbent(report, [])[0]["state"] == "unavailable"
        with pytest.raises(FieldEffectError, match="authority_binding"):
            cover_pre_value(report)
        if field == "malformed":
            assert _result(
                evaluate_report(report), TargetDestination.COVER
            ).reasons == ("target_state_unusable",)
    elif outcome == "retrieved":
        assert cover_pre_value(report) == "cover_" + hashlib.sha256(image).hexdigest()
    else:
        assert cover_pre_value(report) is None
        if raw_status == 404:
            assert _unread_current(report, snapshot.fields[-1].state) == (
                CurrentCoverRead.UNREADABLE,
                True,
            )
    if outcome != "retrieved":
        packet = prepare_cover_packet(report.to_json(), lambda *_: preview)
        assert [v["reason"] for v in json.loads(packet.document)["omissions"]] == [
            "source_" + outcome
        ]
    assert source.state.value == outcome


@pytest.mark.parametrize(
    "state", (TargetFieldState.UNLOADED, TargetFieldState.OVERSIZED)
)
def test_unknown_target_without_a_handle_is_unavailable(
    tmp_path: Path, state: TargetFieldState
) -> None:
    fields = _fields(cover=TargetField(TargetDestination.COVER, state))
    snapshot = TargetSnapshot("ebook", "Current title", (), fields=fields)
    reader = Mock()
    (source,) = CoverEvidenceObserver(
        reader, CoverArtifactStore(tmp_path)
    ).observe_current(snapshot, ())
    reader.read_cover.assert_not_called()
    assert source.state is CoverSourceState.UNAVAILABLE


def test_earlier_absent_row_does_not_authorise_a_malformed_target() -> None:
    fields = _fields(
        cover=TargetField(TargetDestination.COVER, TargetFieldState.MALFORMED)
    )
    legacy = CoverSource(
        cover_source_id(CoverSourceKind.ABS, "absent"),
        CoverSourceKind.ABS,
        CoverSourceState.ABSENT,
    )
    document = _report(fields=fields, covers=(legacy,)).to_json()
    restored = MetadataReport.from_json(document)
    assert restored.to_json() == document
    with pytest.raises(FieldEffectError, match="authority_binding"):
        cover_pre_value(restored)
