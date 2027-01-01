from __future__ import annotations

import gzip
import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import httpx
import pytest
from scripts.qualify_audiobookshelf_field_effect import (
    DESCRIPTION_LANDINGS,
    FORMATTED_DESCRIPTION_LANDINGS,
)

from mechanical_librarian.adapters.cover_artifacts import (
    CoverDecodeRejected,
    decode_cover,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeDependencyCurrentness,
    FakeForwardReevaluation,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_field_effect import (
    AudiobookshelfFieldEffectCapabilities,
    AudiobookshelfFieldEffectTarget,
)
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.private_recovery import PrivateCoverRecoveryStore
from mechanical_librarian.adapters.retained_covers import (
    ContentAddressedOriginals,
    RetainedCoverStore,
)
from mechanical_librarian.application.field_effects import (
    GuardedFieldApplication,
    TargetServiceUnavailable,
)
from mechanical_librarian.domain.field_effect import (
    EffectAuthority,
    EffectConsent,
    FieldEffectError,
    FieldEffectOperation,
    FieldEffectPlan,
    field_value_version,
    project_decision_value,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_DESCRIPTION_CHARACTERS,
    TargetDestination,
)

if TYPE_CHECKING:
    # Imported for the `cast` below only, which is a runtime no-op.
    from collections.abc import Callable

from tests.support.audiobookshelf_targets import SYNTHETIC_COVER_PNG as _PNG
from tests.support.audiobookshelf_targets import FieldEffectTargetCase as _Case
from tests.support.audiobookshelf_targets import _plan, target_snapshot


@pytest.fixture
def case() -> Iterator[_Case]:
    prepared = _Case()
    try:
        yield prepared
    finally:
        prepared.close()


def test_metadata_effect_is_destination_minimal_and_readable(case: _Case) -> None:
    plan = _plan("title", "Before", "After")
    before = case.target.read(plan)
    assert (before.value, before.version) == (
        "Before",
        field_value_version("title", "Before"),
    )
    assert case.target.apply(plan).outcome == "accepted"
    after = case.target.read(plan)
    assert (after.value, after.version) == (
        "After",
        field_value_version("title", "After"),
    )
    patch = next(request for request in case.requests if request.method == "PATCH")
    assert patch.headers["authorization"] == "Bearer test-key"


@pytest.mark.parametrize(
    "destination",
    (
        "subtitle",
        "authors",
        "series",
        "genres",
        "narrators",
        "tags",
        "description",
        "isbn",
        "asin",
        "explicit",
    ),
)
def test_rich_metadata_target_shapes_read_apply_and_read_back(
    case: _Case, destination: str
) -> None:
    metadata = case.detail["media"]["metadata"]
    metadata.update(
        {
            "subtitle": None,
            "authors": [],
            "series": [],
            "genres": [],
            "narrators": [],
            "description": None,
            "isbn": None,
            "asin": None,
            "explicit": None,
        }
    )
    case.detail["media"]["tags"] = []
    values = {
        "subtitle": "Synthetic subtitle",
        "authors": ["Synthetic author", "Another author"],
        "series": [{"name": "Synthetic series", "sequence": "1"}],
        "genres": ["Synthetic genre"],
        "narrators": ["Synthetic narrator"],
        "tags": ["Synthetic tag"],
        "description": "Synthetic description.",
        "isbn": "9780306406157",
        "asin": "B000000001",
        "explicit": True,
    }
    desired = values[destination]
    plan = _plan(destination, None, desired)
    assert case.target.read(plan).value is None
    assert "accepted" == case.target.apply(plan).outcome
    assert desired == case.target.read(plan).value


@pytest.mark.parametrize(
    ("destination", "stored", "desired"),
    (
        ("isbn", "12345", "9780306406157"),
        ("isbn", "1234567890128", "9780306406157"),
        ("asin", "B00-BAD", "B000000001"),
    ),
    ids=("short_isbn", "ean", "asin"),
)
def test_an_identifier_that_is_not_one_is_replaced_from_its_stored_text(
    case: _Case, destination: str, stored: str, desired: str
) -> None:
    """The stored text is the pre-value a replacement is planned over (#2429)."""
    case.detail["media"]["metadata"][destination] = stored
    plan = _plan(
        destination,
        stored,
        desired,
        target_version=field_value_version(destination, stored),
    )
    assert stored == case.target.read(plan).value
    assert "accepted" == case.target.apply(plan).outcome
    patch = next(request for request in case.requests if request.method == "PATCH")
    assert {"metadata": {destination: desired}} == json.loads(patch.content)
    after = case.target.read(plan)
    assert (desired, field_value_version(destination, desired)) == (
        after.value,
        after.version,
    )


def test_a_stored_invalid_isbn_that_changed_refuses_the_patch(case: _Case) -> None:
    case.detail["media"]["metadata"]["isbn"] = "12346"
    plan = _plan(
        "isbn",
        "12345",
        "9780306406157",
        target_version=field_value_version("isbn", "12345"),
    )
    assert "conflict" == case.target.apply(plan).outcome
    assert not any(request.method == "PATCH" for request in case.requests)


def test_series_fill_preserves_null_sequence_through_supported_adapter(
    case: _Case,
) -> None:
    case.detail["media"]["metadata"]["series"] = []
    desired = [{"name": "Synthetic series", "sequence": None}]
    plan = _plan("series", None, desired)
    assert case.target.read(plan).value is None
    assert case.target.apply(plan).outcome == "accepted"
    assert case.target.read(plan).value == desired


_SENT = [
    {"name": "Example Saga", "sequence": "3"},
    {"name": "Wider World", "sequence": None},
    {"name": "Side Tales", "sequence": "1.5"},
]


@pytest.mark.parametrize(
    ("held", "landed"),
    (
        pytest.param(_SENT, True, id="as-sent"),
        pytest.param(_SENT[::-1], True, id="another-order"),
        pytest.param(
            [_SENT[1], {"name": "EXAMPLE saga", "sequence": "3"}, _SENT[2]],
            True,
            id="another-books-capitals",
        ),
        pytest.param(_SENT[:2], False, id="one-missing"),
        pytest.param(
            [*_SENT, {"name": "Extra", "sequence": None}], False, id="one-more"
        ),
        pytest.param(
            [{"name": "Example Saga", "sequence": "3.0"}, *_SENT[1:]],
            False,
            id="another-number",
        ),
        pytest.param(
            [_SENT[0], {"name": "Wider World", "sequence": "1"}, _SENT[2]],
            False,
            id="a-number-where-none-was-sent",
        ),
        pytest.param([], False, id="none"),
    ),
)
def test_a_series_list_landed_only_when_every_series_is_there(
    case: _Case, held: list[dict[str, object]], landed: bool
) -> None:
    """Audiobookshelf keeps its own order and the capitals of a series another
    book already has (ADR-0119, decision 12)."""
    case.detail["media"]["metadata"]["series"] = []
    plan = _plan("series", None, _SENT)
    assert case.target.apply(plan).outcome == "accepted"
    case.detail["media"]["metadata"]["series"] = held
    after = case.target.read(plan)
    assert after.matches(plan, desired=True, check_version=True) is landed


@pytest.mark.parametrize(
    "held",
    (
        pytest.param(
            [{"name": "example SAGA", "sequence": "3"}, *_SENT[1:]], id="case"
        ),
        pytest.param(_SENT[::-1], id="order"),
    ),
)
def test_a_change_of_order_or_capitals_alone_never_landed_by_itself(
    case: _Case, held: list[dict[str, object]]
) -> None:
    """Audiobookshelf ignores such a write, so the old value is no proof."""
    case.detail["media"]["metadata"]["series"] = held
    plan = _plan("series", held, _SENT)
    assert not case.target.read(plan).matches(plan, desired=True, check_version=True)
    case.detail["media"]["metadata"]["series"] = _SENT
    assert case.target.read(plan).matches(plan, desired=True, check_version=True)


@pytest.mark.parametrize(
    ("held", "desired", "kept"),
    (
        pytest.param(_SENT[::-1], _SENT[:1], True, id="order"),
        pytest.param(
            [{"name": "example SAGA", "sequence": "3"}, *_SENT[1:]],
            _SENT[:1],
            True,
            id="capitals",
        ),
        pytest.param(_SENT[1:], _SENT[:1], False, id="one-taken-out"),
        pytest.param(
            [{"name": "Example Saga", "sequence": "9"}, *_SENT[1:]],
            _SENT[:1],
            False,
            id="another-number",
        ),
        pytest.param(_SENT[::-1], _SENT, False, id="nothing-to-change"),
    ),
)
def test_the_next_write_finds_the_list_audiobookshelf_kept(
    case: _Case,
    held: list[dict[str, object]],
    desired: list[dict[str, object]],
    kept: bool,
) -> None:
    """The owner's correction replaces the list just written, in the order and
    capitals it was kept in; a list anybody changed stops it."""
    case.detail["media"]["metadata"]["series"] = held
    plan = _plan("series", _SENT, desired)
    before = case.target.read(plan)
    assert before.matches(plan, desired=False, check_version=True) is kept
    assert not before.matches(plan, desired=True, check_version=True)


def test_as_many_series_as_a_fill_may_hold_write_and_read_back(case: _Case) -> None:
    desired = [
        {"name": f"Series {index}", "sequence": str(index)} for index in range(16)
    ]
    case.detail["media"]["metadata"]["series"] = []
    plan = _plan("series", None, desired)
    assert case.target.apply(plan).outcome == "accepted"
    assert case.target.read(plan).matches(plan, desired=True, check_version=True)


def test_an_unsupported_narrator_shape_disables_only_that_destination(
    case: _Case,
) -> None:
    """The expansion boundary: a rejected shape costs one field, not the library.

    A narrator cast is a plain string list on both media. When the service
    answers with anything else the read refuses and the capability reads
    `field_unavailable`, while every other destination on the same item stays
    allowed (ADR-0071, #968).
    """
    user = {
        "isActive": True,
        "permissions": {"update": True, "upload": True, "accessAllLibraries": False},
        "librariesAccessible": ["library-1"],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=user
            )
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=case.detail
        )

    capabilities = AudiobookshelfFieldEffectCapabilities(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    case.detail["media"]["metadata"]["narrators"] = [{"name": "Synthetic narrator"}]
    plan = _plan("narrators", None, ["Synthetic narrator"])

    with pytest.raises(TargetServiceUnavailable) as raised:
        case.target.read(plan)

    assert ("destination", "field_unavailable") == (
        raised.value.scope,
        raised.value.reason,
    )
    assert capabilities.result(plan).category == "field_unavailable"
    assert capabilities.result(_plan("title", "Before", "After")).category == "allowed"


@pytest.mark.parametrize("answer", ("absent", "null"))
def test_an_item_with_no_narrator_cast_reads_as_no_value(
    case: _Case, answer: str
) -> None:
    """An unnarrated item is an empty field, not an unsupported one.

    Audiobookshelf omits `metadata.narrators` on some responses and answers
    `null` on others, and capability discovery reads both as allowed. The
    pre-read has to agree, or the very case the fifteenth destination exists
    for -- filling an empty cast -- refuses before it plans (#968).
    """
    metadata = case.detail["media"]["metadata"]
    if answer == "absent":
        metadata.pop("narrators", None)
    else:
        metadata["narrators"] = None
    user = {
        "isActive": True,
        "permissions": {"update": True, "upload": True, "accessAllLibraries": False},
        "librariesAccessible": ["library-1"],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=user
            )
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=case.detail
        )

    capabilities = AudiobookshelfFieldEffectCapabilities(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    desired = ["Synthetic narrator"]
    plan = _plan("narrators", None, desired)

    assert case.target.read(plan).value is None
    assert capabilities.result(plan).category == "allowed"
    assert "accepted" == case.target.apply(plan).outcome
    assert desired == case.target.read(plan).value


def test_cover_reads_digest_and_uploads_only_verified_original(case: _Case) -> None:
    plan = _plan("cover", None, case.cover)
    assert case.target.read(plan).value is None
    case.events.clear()
    original = case.artifacts.read_original_digest
    with patch.object(
        case.artifacts,
        "read_original_digest",
        side_effect=lambda digest: case.events.append("artifact") or original(digest),  # type: ignore[func-returns-value]  # reason: deliberate `append(...) or value` idiom - `append` returning `None` is what lets the real call's result be the side effect's result.
    ):
        assert case.target.apply(plan).outcome == "accepted"
    assert case.events[0] == "artifact"
    assert case.events[-1] == "POST"
    assert case.target.read(plan).value == case.cover
    assert len([request for request in case.requests if request.method == "POST"]) == 1


def test_refusal_and_unknown_cover_are_not_retried(case: _Case) -> None:
    plan = _plan("cover", None, "cover_" + "0" * 64)
    assert case.target.apply(plan).outcome == "conflict"
    assert not any(request.method == "POST" for request in case.requests)


def test_tags_are_read_from_current_service_metadata_shape(case: _Case) -> None:
    case.detail["media"]["tags"] = None
    case.detail["media"]["metadata"]["tags"] = ["old"]
    assert case.target.read(_plan("tags", None, ["new"])).value is None
    case.detail["media"].pop("tags")
    assert case.target.read(_plan("tags", ["old"], ["new"])).value == ["old"]
    case.detail["media"]["tags"] = ["top-level"]
    case.detail["media"].pop("metadata")
    assert case.target.read(_plan("tags", ["top-level"], ["new"])).value == [
        "top-level"
    ]


@pytest.mark.parametrize(
    "destination", ("authors", "genres", "narrators", "series", "tags")
)
def test_empty_collections_and_service_series_shape_are_normalized(
    case: _Case, destination: str
) -> None:
    metadata = case.detail["media"]["metadata"]
    metadata["authors"] = []
    metadata["genres"] = []
    metadata["narrators"] = []
    metadata["series"] = []
    case.detail["media"]["tags"] = []
    desired = {
        "authors": ["New"],
        "genres": ["New"],
        "narrators": ["New"],
        "series": [{"name": "New", "sequence": None}],
        "tags": ["New"],
    }
    assert (
        case.target.read(_plan(destination, None, desired[destination])).value is None
    )
    metadata["series"] = [{"id": "service-id", "name": "Old", "sequence": 2.5}]
    assert case.target.read(_plan("series", None, desired["series"])).value == [
        {"name": "Old", "sequence": "2.5"}
    ]


def test_a_plan_admits_an_empty_desired_value_only_for_an_owner_clear() -> None:
    plan = _plan("subtitle", "Old subtitle", None)
    raw = plan.to_data()
    # The empty desired value is present and null, never a missing key.
    assert "desired_value" in raw and raw["desired_value"] is None
    assert FieldEffectPlan.from_data(raw) == plan
    assert project_decision_value("genres", {"kind": "empty", "value": None}) is None
    for destination in ("title", "authors", "isbn", "series"):
        with pytest.raises(FieldEffectError):
            project_decision_value(destination, {"kind": "empty", "value": None})
        with pytest.raises(FieldEffectError, match="invalid_value"):
            _plan(destination, None, None)
    with pytest.raises(FieldEffectError):
        project_decision_value("subtitle", {"kind": "empty", "value": ""})
    automatic = EffectAuthority(
        "automatic_decision_" + "a" * 64,
        "review_case_" + "b" * 64,
        "c" * 64,
        "persisted_review_case",
        "automatic_policy",
        "candidate",
        "policy",
        "f" * 64,
    )
    with pytest.raises(FieldEffectError, match="invalid_value"):
        FieldEffectPlan.create(
            **{
                **{
                    key: getattr(plan, key)
                    for key in (
                        "connection",
                        "library",
                        "work_id",
                        "destination",
                        "pre_value",
                        "desired_value",
                        "target_fingerprint",
                        "target_version",
                        "dependency_digests",
                        "consent",
                        "capability_digest",
                        "created_at",
                    )
                },
                "authority": automatic,
            }
        )


@pytest.mark.parametrize(
    "rebound",
    (
        {"target_fingerprint": "f" * 64},
        {
            "consent": EffectConsent.create(
                connection="primary",
                library="books",
                destination="subtitle",
                envelope_identity="a" * 64,
                granted_at=1,
            )
        },
    ),
    ids=("another_item", "consent_for_another_field"),
)
def test_a_plan_is_bound_to_its_decision_s_item_and_its_consent_s_field(
    rebound: dict[str, object],
) -> None:
    plan = _plan("title", "Before", "After")
    members: dict[str, Any] = {
        key: getattr(plan, key)
        for key in (
            "connection",
            "library",
            "work_id",
            "destination",
            "pre_value",
            "desired_value",
            "target_fingerprint",
            "target_version",
            "dependency_digests",
            "authority",
            "consent",
            "capability_digest",
            "created_at",
        )
    }
    assert FieldEffectPlan.create(**members) == plan
    with pytest.raises(FieldEffectError, match="^invalid_binding$"):
        FieldEffectPlan.create(**{**members, **rebound})


# Probe D2 (#1523): the payload that empties each clearable field on every
# pinned Audiobookshelf, and the form the service reads it back in.
_CLEARS: tuple[tuple[str, object, object, object], ...] = (
    ("subtitle", "Old subtitle", None, None),
    ("publisher", "Old Press", None, None),
    ("genres", ["Old genre"], [], []),
    ("narrators", ["Old Reader"], [], []),
)


@pytest.mark.parametrize(
    ("destination", "held", "payload", "stored"),
    _CLEARS,
    ids=("subtitle", "publisher", "genres", "narrators"),
)
def test_a_clear_sends_the_one_payload_that_empties_its_field(
    case: _Case,
    destination: str,
    held: object,
    payload: object,
    stored: object,
) -> None:
    case.detail["media"]["metadata"][destination] = held
    plan = _plan(destination, held, None)
    assert plan.desired_value is None
    assert case.target.apply(plan).outcome == "accepted"
    patch = next(request for request in case.requests if request.method == "PATCH")
    assert json.loads(patch.content) == {"metadata": {destination: payload}}
    assert case.detail["media"]["metadata"][destination] == stored
    after = case.target.read(plan)
    assert (after.value, after.version) == (
        None,
        field_value_version(destination, None),
    )
    assert after.matches(plan, desired=True, check_version=True)


@pytest.mark.parametrize(
    "form",
    ("null", "empty-string", "absent", "empty-list"),
    ids=("null", "empty-string", "absent", "empty-list"),
)
@pytest.mark.parametrize(
    "destination",
    ("title", "subtitle", "publisher", "authors", "genres", "narrators", "tags"),
    ids=("title", "subtitle", "publisher", "authors", "genres", "narrators", "tags"),
)
def test_every_empty_form_reads_as_no_value(
    case: _Case, destination: str, form: str
) -> None:
    media = cast("dict[str, Any]", case.detail["media"])
    holder = cast(
        "dict[str, object]", media if destination == "tags" else media["metadata"]
    )
    if destination == "tags":
        media["metadata"].pop("tags", None)
    holder.pop(destination, None)
    if form != "absent":
        holder[destination] = {"null": None, "empty-string": "", "empty-list": []}[form]
    observed = case.target.read(
        _plan(
            destination,
            None,
            ["New"]
            if destination in {"authors", "genres", "narrators", "tags"}
            else "New",
        )
    )
    assert (observed.value, observed.version) == (
        None,
        field_value_version(destination, None),
    )


@pytest.mark.parametrize(
    ("destination", "wrong"),
    (
        ("subtitle", []),
        ("publisher", []),
        ("genres", None),
        ("genres", ""),
        ("narrators", None),
        ("narrators", ""),
    ),
    ids=(
        "subtitle-list",
        "publisher-list",
        "genres-null",
        "genres-empty-string",
        "narrators-null",
        "narrators-empty-string",
    ),
)
def test_a_wrong_empty_form_is_ignored_and_only_the_read_back_shows_it(
    case: _Case, destination: str, wrong: object
) -> None:
    held: object = ["Old"] if destination in {"genres", "narrators"} else "Old"
    case.detail["media"]["metadata"][destination] = held
    with patch(
        "mechanical_librarian.adapters.library_services."
        "audiobookshelf_field_effect._media_payload",
        lambda name, value: {"metadata": {name: wrong}},
    ):
        plan = _plan(destination, held, None)
        assert case.target.apply(plan).outcome == "accepted"
    # The service answered 200 and kept the value: the read-back is what
    # tells, so the guarded path never verifies such a write.
    after = case.target.read(plan)
    assert after.value == held
    assert not after.matches(plan, desired=True, check_version=True)


def test_immediate_prewrite_destination_or_version_drift_refuses_patch(
    case: _Case,
) -> None:
    plan = _plan("title", "Before", "After", target_version="6")
    assert case.target.apply(plan).outcome == "conflict"
    assert not any(request.method == "PATCH" for request in case.requests)
    assert not any(request.method == "POST" for request in case.requests)


def test_unrelated_item_revision_does_not_block_the_field_local_effect(
    case: _Case,
) -> None:
    plan = _plan("title", "Before", "After")
    case.detail["updatedAt"] = 99
    case.detail["media"]["metadata"]["genres"] = ["externally changed"]
    assert case.target.apply(plan).outcome == "accepted"


def test_success_without_body_is_accepted_and_write_refusals_are_ambiguous(
    case: _Case,
) -> None:
    case.write_status = 204
    assert case.target.apply(_plan("title", "Before", "After")).outcome == "accepted"
    case.detail["media"]["metadata"]["title"] = "Before"
    case.detail["updatedAt"] = 7
    case.write_status = 403
    refused = case.target.apply(_plan("title", "Before", "After"))
    assert (refused.outcome, refused.suspension_scope, refused.suspension_reason) == (
        "ambiguous",
        "destination",
        "insufficient_permission",
    )
    for status in (500, 502, 503, 504, 408, 429):
        case.detail["media"]["metadata"]["title"] = "Before"
        case.detail["updatedAt"] = 7
        case.write_status = status
        lost = case.target.apply(_plan("title", "Before", "After"))
        # The service not answering for now holds the connection, never the
        # field, and the sent request's outcome stays unknown (#2188).
        assert (lost.outcome, lost.suspension_scope, lost.suspension_reason) == (
            "ambiguous",
            "connection",
            "connection_unavailable",
        ), status
    case.detail["media"]["metadata"]["title"] = "Before"
    case.detail["updatedAt"] = 7
    case.write_status = 413
    too_large = case.target.apply(_plan("title", "Before", "After"))
    # One request refused as too large holds nothing: the read-back decides
    # it, and the field's other changes carry on (#2188).
    assert (
        too_large.outcome,
        too_large.suspension_scope,
        too_large.suspension_reason,
    ) == ("ambiguous", None, None)
    for status in (400, 409, 422):
        case.detail["media"]["metadata"]["title"] = "Before"
        case.detail["updatedAt"] = 7
        case.write_status = status
        failed = case.target.apply(_plan("title", "Before", "After"))
        assert (failed.outcome, failed.suspension_scope, failed.suspension_reason) == (
            "ambiguous",
            "destination",
            "unexpected_effect_behavior",
        ), status

    case.requests.clear()
    changed = _plan("title", "Elsewhere", "After")
    assert case.target.apply(changed).outcome == "conflict"
    assert not any(request.method == "PATCH" for request in case.requests)


def test_capability_constructor_rejects_unbounded_or_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        AudiobookshelfFieldEffectCapabilities(
            client_factory=lambda: httpx.Client(),
            endpoint="invalid",
            library_id="",
            maximum_response_bytes=1,
        )


def test_target_accepts_the_application_owned_artifact_reader_contract() -> None:
    class ArtifactReader:
        def read_original_digest(self, digest: str) -> bytes:
            self.digest = digest
            return _PNG

    reader = ArtifactReader()
    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=reader,
    )

    assert isinstance(target, AudiobookshelfFieldEffectTarget)


def test_client_construction_and_deep_json_fail_closed(case: _Case) -> None:
    def unavailable_client() -> httpx.Client:
        raise RuntimeError("synthetic credential unavailable")

    capabilities = AudiobookshelfFieldEffectCapabilities(
        client_factory=unavailable_client,
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    plan = _plan("title", "Before", "After")
    assert capabilities.result(plan).category == "connection_unavailable"
    target = AudiobookshelfFieldEffectTarget(
        client_factory=unavailable_client,
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    with pytest.raises(TargetServiceUnavailable) as raised:
        target.read(plan)
    assert (raised.value.scope, raised.value.reason) == (
        "connection",
        "connection_unavailable",
    )

    nested = b'{"value":' + b"[" * 101 + b"0" + b"]" * 101 + b"}"

    def deep_client() -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, headers={"content-type": "application/json"}, content=nested
                )
            )
        )

    deep_capabilities = AudiobookshelfFieldEffectCapabilities(
        client_factory=deep_client,
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    assert deep_capabilities.result(plan).category == "connection_unavailable"
    deep_target = AudiobookshelfFieldEffectTarget(
        client_factory=deep_client,
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    with pytest.raises(TargetServiceUnavailable) as raised:
        deep_target.read(plan)
    assert (raised.value.scope, raised.value.reason) == (
        "destination",
        "field_unavailable",
    )


def test_capability_is_field_local_and_malformed_or_unavailable_state_fails_closed(
    case: _Case,
) -> None:
    user = {
        "isActive": True,
        "permissions": {"update": True, "upload": False, "accessAllLibraries": False},
        "librariesAccessible": ["library-1"],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=user
            )
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=case.detail
        )

    capabilities = AudiobookshelfFieldEffectCapabilities(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    title_before = capabilities.result(_plan("title", "Before", "After"))
    cover_before = capabilities.result(_plan("cover", None, case.cover))
    assert title_before.category == "allowed"
    assert cover_before.category == "insufficient_permission"
    user["permissions"]["upload"] = True
    title_after = capabilities.result(_plan("title", "Before", "After"))
    cover_after = capabilities.result(_plan("cover", None, case.cover))
    assert title_after == title_before
    assert cover_after.category == "allowed"
    assert cover_after.digest != cover_before.digest
    user["permissions"]["update"] = False
    assert (
        capabilities.result(_plan("title", "Before", "After")).category
        == "insufficient_permission"
    )
    user["permissions"]["update"] = True
    user["librariesAccessible"] = "library-1"
    assert (
        capabilities.result(_plan("title", "Before", "After")).category
        == "connection_unavailable"
    )
    user["permissions"]["accessAllLibraries"] = True
    assert capabilities.result(_plan("title", "Before", "After")).category == "allowed"
    case.detail["media"]["tags"] = ["top-level"]
    case.detail["media"].pop("metadata")
    assert (
        capabilities.result(_plan("tags", ["top-level"], ["new"])).category == "allowed"
    )
    case.detail["media"]["metadata"] = "invalid"
    assert (
        capabilities.result(_plan("title", "Before", "After")).category
        == "field_unavailable"
    )
    case.detail["media"]["metadata"] = {"title": "Before"}
    user["isActive"] = False
    assert (
        capabilities.result(_plan("title", "Before", "After")).category
        == "connection_unavailable"
    )

    unavailable = AudiobookshelfFieldEffectCapabilities(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: (_ for _ in ()).throw(
                    httpx.ReadError("lost", request=request)
                )
            )
        ),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    assert (
        unavailable.result(_plan("title", "Before", "After")).category
        == "connection_unavailable"
    )


def test_streamed_reads_reject_encoded_or_oversized_responses(case: _Case) -> None:
    plan = _plan("title", "Before", "After")
    encoded = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={
                        "content-type": "application/json",
                        "content-encoding": "gzip",
                    },
                    content=b"invalid",
                )
            )
        ),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    with pytest.raises(TargetServiceUnavailable, match="unexpected_effect_behavior"):
        encoded.read(plan)

    oversized = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    content=b"{" + b" " * 1024,
                )
            )
        ),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
        maximum_response_bytes=1024,
    )
    with pytest.raises(TargetServiceUnavailable, match="field_unavailable"):
        oversized.read(plan)


@pytest.mark.parametrize(
    ("status", "disposition"),
    (
        (401, ("connection", "connection_unavailable")),
        (403, ("destination", "insufficient_permission")),
        (500, ("connection", "connection_unavailable")),
        (502, ("connection", "connection_unavailable")),
        (503, ("connection", "connection_unavailable")),
        (504, ("connection", "connection_unavailable")),
        (408, ("connection", "connection_unavailable")),
        (429, ("connection", "connection_unavailable")),
        (400, ("destination", "unexpected_effect_behavior")),
        (410, ("destination", "unexpected_effect_behavior")),
        # A book that is gone says nothing about the field on the others.
        (404, ("connection", "connection_unavailable")),
    ),
)
def test_target_read_failures_preserve_connection_permission_and_unexpected_scope(
    case: _Case, status: int, disposition: tuple[str, str]
) -> None:
    plan = _plan("title", "Before", "After")
    target = AudiobookshelfFieldEffectTarget(
        client_factory=cast(
            "Callable[[], httpx.Client]",
            lambda status=status: httpx.Client(
                transport=httpx.MockTransport(lambda request: httpx.Response(status))
            ),
        ),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    with pytest.raises(TargetServiceUnavailable) as raised:
        target.read(plan)
    assert (raised.value.scope, raised.value.reason) == disposition
    transport = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: (_ for _ in ()).throw(
                    httpx.ReadError("lost", request=request)
                )
            )
        ),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    with pytest.raises(TargetServiceUnavailable) as raised:
        transport.read(plan)
    # A lost connection is clearable connection unavailability, not a protocol
    # violation that would hold the destination until an owner repairs it.
    assert (raised.value.scope, raised.value.reason) == (
        "connection",
        "connection_unavailable",
    )


@pytest.mark.parametrize(
    ("member", "answer"),
    (
        ("id", "item-2"),
        ("libraryId", "library-2"),
        ("mediaType", "podcast"),
        ("media", None),
    ),
    ids=("another_item", "another_library", "not_a_book", "no_media"),
)
def test_a_read_answered_with_another_item_waits_for_the_connection(
    case: _Case, member: str, answer: object
) -> None:
    case.detail[member] = answer
    with pytest.raises(TargetServiceUnavailable) as raised:
        case.target.read(_plan("title", "Before", "After"))
    assert (raised.value.scope, raised.value.reason) == (
        "connection",
        "connection_unavailable",
    )
    assert [request.method for request in case.requests] == ["GET"]


@pytest.mark.parametrize(
    ("failure", "disposition"),
    (
        (httpx.WriteTimeout, ("connection", "connection_unavailable")),
        (httpx.ConnectError, ("connection", "connection_unavailable")),
        (httpx.DecodingError, ("destination", "unexpected_effect_behavior")),
        (httpx.TooManyRedirects, ("destination", "unexpected_effect_behavior")),
    ),
)
def test_only_transport_loss_is_connection_unavailability_on_every_target_request(
    case: _Case,
    failure: type[httpx.RequestError],
    disposition: tuple[str, str],
) -> None:
    """Each request a guarded write makes maps a lost connection alike (#1382)."""
    detail = {
        "id": "item-1",
        "libraryId": "library-1",
        "mediaType": "book",
        "updatedAt": 7,
        "media": {"metadata": {"title": "Before"}, "tags": []},
    }
    failing: set[tuple[str, str]] = set()

    def handle(request: httpx.Request) -> httpx.Response:
        if (request.method, request.url.path) in failing:
            raise failure("synthetic failure", request=request)
        if request.url.path.endswith("/cover"):
            return httpx.Response(404)
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=detail
        )

    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    failing.add(("PATCH", "/api/items/item-1/media"))
    written = target.apply(_plan("title", "Before", "After"))
    assert (written.outcome, written.suspension_scope, written.suspension_reason) == (
        "ambiguous",
        *disposition,
    )
    for request, plan in (
        (("GET", "/api/items/item-1"), _plan("title", "Before", "After")),
        (("GET", "/api/items/item-1/cover"), _plan("cover", None, case.cover)),
    ):
        failing.clear()
        failing.add(request)
        with pytest.raises(TargetServiceUnavailable) as raised:
            target.read(plan)
        assert (raised.value.scope, raised.value.reason) == disposition


@pytest.mark.parametrize("phase", ("preclaim", "verification"))
def test_oversized_cover_reads_suspend_the_destination_before_and_after_write(
    case: _Case, phase: str
) -> None:
    oversized = b"x" * (8 * 1024 * 1024 + 1)
    wrote = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal wrote
        if request.method == "POST":
            wrote = True
            return httpx.Response(200)
        if request.url.path.endswith("/cover"):
            if phase == "preclaim" or wrote:
                return httpx.Response(
                    200,
                    headers={"content-type": "image/jpeg"},
                    content=oversized,
                )
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=case.detail,
        )

    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    root = Path(case.directory.name) / ("cover-" + phase)
    root.mkdir()
    os.chmod(root, 0o700)
    repository = open_repository(root / "effects.sqlite")
    plan = _plan(
        "cover",
        None,
        case.cover,
        envelope_identity=repository.field_effect_consent_envelope_identity("books"),
    )
    repository.record_field_effect(FieldEffectOperation(plan, updated_at=1))
    current = type("Current", (), {"current": lambda self, value: True})()
    ticks = iter(range(100, 200))
    service = GuardedFieldApplication(
        repository,
        target,
        FakeBackupReadiness(),
        FakeCapabilityObserver("e" * 64),
        current,
        FakeDependencyCurrentness(),
        current,
        PrivateCoverRecoveryStore(root / "recovery", lambda _: b""),
        FakeForwardReevaluation(),
        lambda: next(ticks),
    )
    result = service.apply(plan.plan_id)
    assert result.state == ("stale" if phase == "preclaim" else "reconciling")
    assert (
        repository.field_effect_capability_suspension(plan.connection, "cover")
        == "field_unavailable"
    )
    repository.close()


@pytest.mark.parametrize(
    "outcome", (401, 403, 400, 413, 500, 502, 429, "transport_loss")
)
def test_post_dispatch_status_and_transport_loss_reconcile_through_application(
    case: _Case, outcome: object
) -> None:
    detail = {
        "id": "item-1",
        "libraryId": "library-1",
        "mediaType": "book",
        "updatedAt": 7,
        "media": {"metadata": {"title": "Before"}, "tags": []},
    }
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=detail
            )
        detail["media"]["metadata"]["title"] = "After"
        detail["updatedAt"] = 8
        if outcome == "transport_loss":
            raise httpx.ReadError("response lost", request=request)
        return httpx.Response(outcome)

    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    root = Path(case.directory.name) / ("case-" + str(outcome))
    root.mkdir()
    os.chmod(root, 0o700)
    repository = open_repository(root / "effects.sqlite")
    plan = _plan(
        "title",
        "Before",
        "After",
        envelope_identity=repository.field_effect_consent_envelope_identity("books"),
    )
    repository.record_field_effect(FieldEffectOperation(plan, updated_at=1))
    current = type("Current", (), {"current": lambda self, value: True})()
    ticks = iter(range(10, 100))
    service = GuardedFieldApplication(
        repository,
        target,
        FakeBackupReadiness(),
        FakeCapabilityObserver("e" * 64),
        current,
        FakeDependencyCurrentness(),
        current,
        PrivateCoverRecoveryStore(root / "recovery", lambda _: b""),
        FakeForwardReevaluation(),
        lambda: next(ticks),
    )
    assert service.apply(plan.plan_id).state == "verified"
    assert requests.count("PATCH") == 1
    assert requests.count("GET") >= 4
    assert repository.field_effect_capability_suspension(plan.connection, "title") == (
        "connection_unavailable"
        if outcome in {401, 500, 502, 429, "transport_loss"}
        else "insufficient_permission"
        if outcome == 403
        else None
        if outcome == 413
        else "unexpected_effect_behavior"
    )
    repository.close()


def test_a_request_refused_as_too_large_takes_its_own_retries_and_holds_nothing(
    case: _Case,
) -> None:
    """A 413 that never lands is sent at most three times, read back each
    time, and ends that one change without holding its field (#2188)."""
    detail = {
        "id": "item-1",
        "libraryId": "library-1",
        "mediaType": "book",
        "updatedAt": 7,
        "media": {"metadata": {"title": "Before"}, "tags": []},
    }
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=detail
            )
        return httpx.Response(413)

    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    root = Path(case.directory.name) / "too-large"
    root.mkdir()
    os.chmod(root, 0o700)
    repository = open_repository(root / "effects.sqlite")
    plan = _plan(
        "title",
        "Before",
        "After",
        envelope_identity=repository.field_effect_consent_envelope_identity("books"),
    )
    repository.record_field_effect(FieldEffectOperation(plan, updated_at=1))
    current = type("Current", (), {"current": lambda self, value: True})()
    ticks = iter(range(10, 200))
    service = GuardedFieldApplication(
        repository,
        target,
        FakeBackupReadiness(),
        FakeCapabilityObserver("e" * 64),
        current,
        FakeDependencyCurrentness(),
        current,
        PrivateCoverRecoveryStore(root / "recovery", lambda _: b""),
        FakeForwardReevaluation(),
        lambda: next(ticks),
    )
    states = [service.apply(plan.plan_id) for _ in range(3)]
    assert [(state.state, state.failure) for state in states] == [
        ("retryable", "not_applied"),
        ("retryable", "not_applied"),
        ("stale", "retry_exhausted"),
    ]
    assert requests.count("PATCH") == 3
    assert (
        repository.field_effect_capability_suspension(plan.connection, "title") is None
    )
    assert not repository.field_effect_deferred(plan.plan_id)
    repository.close()


@pytest.mark.parametrize(
    "value,readable", (("2025-02-03", True), ("2025", True), ("2025-02", True))
)
def test_publication_date_transport_and_report_reader_define_the_supported_shape(
    case, value, readable
):
    from mechanical_librarian.adapters.library_services.audiobookshelf_item import (
        _target_field,
    )
    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetFieldState,
    )

    plan = _plan("publishedDate", None, value)
    assert case.target.read(plan).value is None
    assert case.target.apply(plan).outcome == "accepted"
    assert case.target.read(plan).value == value
    request = next(item for item in case.requests if item.method == "PATCH")
    assert json.loads(request.content) == {"metadata": {"publishedDate": value}}
    observed = _target_field(
        case.detail["media"]["metadata"], TargetDestination.PUBLISHED_DATE
    )
    assert observed.state is (
        TargetFieldState.VALUE if readable else TargetFieldState.MALFORMED
    )
    assert observed.value == (value if readable else None)


@pytest.mark.parametrize("current", ("First\n\nSecond", " \tFirst\r\n\r\nSecond\t "))
def test_multiline_description_effect_keeps_exact_currentness_and_readback(
    case: _Case, current: str
) -> None:
    case.detail["media"]["metadata"]["description"] = current
    desired = "Selected description."
    plan = _plan(
        "description", current, desired, field_value_version("description", current)
    )
    observed = case.target.read(plan)
    assert observed.value == current
    assert observed.version == field_value_version("description", current)
    assert case.target.apply(plan).outcome == "accepted"
    assert case.target.read(plan).value == desired
    patches = [request for request in case.requests if request.method == "PATCH"]
    assert len(patches) == 1
    assert json.loads(patches[0].content) == {"metadata": {"description": desired}}


def test_description_formatting_drift_is_not_an_effect_precondition_match(
    case: _Case,
) -> None:
    current = "First\r\nSecond"
    case.detail["media"]["metadata"]["description"] = current.replace("\r\n", "\n")
    plan = _plan(
        "description",
        current,
        "Selected description.",
        field_value_version("description", current),
    )
    observed = case.target.read(plan)
    assert observed.version != plan.target_version
    assert observed.value != plan.pre_value
    assert case.target.apply(plan).outcome == "conflict"
    assert not any(request.method == "PATCH" for request in case.requests)


def test_qualification_pre_plan_reads_reach_the_real_target(case: _Case) -> None:
    # The canary waits for a stable cover through the adapter's own
    # observation, which also asks the plan for a subtitle companion (#1183).
    from scripts.qualify_audiobookshelf_field_effect import _stable_cover_observation

    _stable_cover_observation(case.target, "item-1")
    assert sum(request.method == "GET" for request in case.requests) >= 2


@pytest.mark.parametrize(
    ("answer", "category", "reached"),
    (
        ("transport", "connection_unavailable", False),
        ("key_rejected", "connection_unavailable", False),
        ("item_transport", "connection_unavailable", False),
        ("inactive", "connection_unavailable", False),
        ("unselected", "connection_unavailable", False),
        ("item_500", "connection_unavailable", False),
        ("item_503", "connection_unavailable", False),
        ("item_429", "connection_unavailable", False),
        ("item_408", "connection_unavailable", False),
        ("item_malformed", "connection_unavailable", False),
        ("item_gone", "connection_unavailable", True),
        ("item_403", "connection_unavailable", True),
        ("allowed", "allowed", True),
    ),
)
def test_only_an_answered_identity_check_reaches_the_connection(
    case: _Case, answer: str, category: str, reached: bool
) -> None:
    """A refused item is an answer; a lost transport on either request, a
    refused key, an account that cannot write this library, a server error,
    a throttle, a timeout answer, or an unreadable body is not.

    Category and digest stay what they were: the fact rides beside the
    capability evidence and never changes it (#1402).
    """
    user = {
        "isActive": answer != "inactive",
        "permissions": {
            "update": True,
            "upload": True,
            "accessAllLibraries": answer != "unselected",
        },
        "librariesAccessible": [],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if answer == "transport" or (
            answer == "item_transport" and request.url.path != "/api/me"
        ):
            raise httpx.ConnectError("synthetic outage", request=request)
        if request.url.path == "/api/me":
            if answer == "key_rejected":
                return httpx.Response(401)
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=user
            )
        if answer == "item_gone":
            return httpx.Response(404)
        if answer.removeprefix("item_").isdigit():
            return httpx.Response(int(answer.removeprefix("item_")))
        if answer == "item_malformed":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, content=b"{"
            )
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=case.detail
        )

    capabilities = AudiobookshelfFieldEffectCapabilities(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    observed = capabilities.result(_plan("title", "Before", "After"))
    assert (observed.category, observed.connection_reached) == (category, reached)
    if answer != "allowed":
        # Every unanswered or refused observation keeps the digest it had.
        update = answer in {"inactive", "unselected"}
        assert (
            observed.digest
            == capabilities._result(
                "title", "connection_unavailable", update, update
            ).digest
        )


# Each value sent, and the form every pinned Audiobookshelf stores it in (#1424).
_STORED = {sent: stored for _, sent, stored, _ in DESCRIPTION_LANDINGS}


def _guarded(case: _Case, name: str):
    root = Path(case.directory.name) / name
    root.mkdir()
    os.chmod(root, 0o700)
    repository = open_repository(root / "effects.sqlite")
    current = type("Current", (), {"current": lambda self, value: True})()
    ticks = iter(range(10, 100))
    service = GuardedFieldApplication(
        repository,
        case.target,
        FakeBackupReadiness(),
        FakeCapabilityObserver("e" * 64),
        current,
        FakeDependencyCurrentness(),
        current,
        PrivateCoverRecoveryStore(root / "recovery", lambda _: b""),
        FakeForwardReevaluation(),
        lambda: next(ticks),
    )
    return service, repository


def _description_plan(
    case: _Case, repository, desired: str, form: str | None = None
) -> FieldEffectPlan:
    case.detail["media"]["metadata"]["description"] = "Earlier description."
    plan = _plan(
        "description",
        "Earlier description.",
        desired,
        envelope_identity=repository.field_effect_consent_envelope_identity("books"),
        desired_form=form,
    )
    repository.record_field_effect(FieldEffectOperation(plan, updated_at=1))
    return plan


@pytest.mark.parametrize("readback", ("verification", "reconciliation"))
@pytest.mark.parametrize(
    ("name", "sent", "stored", "outcome"),
    DESCRIPTION_LANDINGS,
    ids=[row[0] for row in DESCRIPTION_LANDINGS],
)
def test_a_description_resolves_as_the_service_stored_it(
    case: _Case, name: str, sent: str, stored: str, outcome: str, readback: str
) -> None:
    def keep(value: str) -> str:
        # A lost read-back sends the landing through reconciliation instead.
        case.fail_read_once = readback == "reconciliation"
        return _STORED[value]

    case.stored_description = keep
    service, repository = _guarded(case, name + "-" + readback)
    plan = _description_plan(case, repository, sent)
    applied = service.apply(plan.plan_id)
    if outcome == "verified" and readback == "verification":
        # The landing is confirmed by its own read-back, not by reconciling it.
        assert applied.state == "verified"
    else:
        assert applied.state == "reconciling"
        applied = service.reconcile(plan.plan_id)
    assert case.detail["media"]["metadata"]["description"] == stored
    assert (applied.state, applied.failure) == (
        ("verified", None) if outcome == "verified" else ("stale", "third_value")
    )
    assert [request.method for request in case.requests].count("PATCH") == 1
    repository.close()


@pytest.mark.parametrize(
    ("name", "visible", "copy", "stored", "outcome"),
    FORMATTED_DESCRIPTION_LANDINGS,
    ids=[row[0] for row in FORMATTED_DESCRIPTION_LANDINGS],
)
def test_a_formatted_landing_resolves_as_the_service_stored_it(
    case: _Case, name: str, visible: str, copy: str, stored: str, outcome: str
) -> None:
    # Each formatted copy the qualifier writes, against the form every pinned
    # service keeps for it: the copy is sent, and the visible text is compared.
    sent: list[str] = []

    def keep(value: str) -> str:
        sent.append(value)
        return stored

    case.stored_description = keep
    service, repository = _guarded(case, name)
    plan = _description_plan(case, repository, visible, copy)
    applied = service.apply(plan.plan_id)
    if applied.state == "reconciling":
        applied = service.reconcile(plan.plan_id)
    assert sent == [copy]
    assert case.detail["media"]["metadata"]["description"] == stored
    assert (applied.state, applied.failure) == (
        ("verified", None) if outcome == "verified" else ("stale", "third_value")
    )
    assert [request.method for request in case.requests].count("PATCH") == 1
    repository.close()


_FORMATTED = (
    "<p>A <b>bold</b> one.</p><p>Two &amp; three</p><ul><li>a</li><li>b</li></ul>"
)
_PLAIN = "A bold one. • Two & three • a • b"


@pytest.mark.parametrize(
    ("stored", "outcome"),
    (
        (_FORMATTED, ("verified", None)),
        # The service may store a break or a paragraph boundary its own way.
        (_FORMATTED.replace("</p><p>", "<br />"), ("verified", None)),
        # A copy that lost its list shows other words: a third value.
        ("<p>A <b>bold</b> one.</p><p>Two &amp; three</p>", ("stale", "third_value")),
    ),
    ids=("as_sent", "break", "list_dropped"),
)
def test_a_formatted_description_is_written_as_its_copy(
    case: _Case, stored: str, outcome: tuple[str, str | None]
) -> None:
    # The body is the copy; every comparison reads the visible text (#1995).
    case.stored_description = lambda _sent: stored
    service, repository = _guarded(case, "formatted-" + str(len(stored)))
    plan = _description_plan(case, repository, _PLAIN, _FORMATTED)
    applied = service.apply(plan.plan_id)
    if applied.state == "reconciling":
        applied = service.reconcile(plan.plan_id)
    assert [
        json.loads(request.content)
        for request in case.requests
        if request.method == "PATCH"
    ] == [{"metadata": {"description": _FORMATTED}}]
    assert (applied.state, applied.failure) == outcome
    repository.close()


def test_a_description_plan_carries_its_form_in_its_identity() -> None:
    # The copy a description writes is part of the plan it was consented as
    # (#1995); the visible text stays the plan's value.
    plain = _plan("description", "Earlier description.", _PLAIN)
    formatted = _plan(
        "description", "Earlier description.", _PLAIN, desired_form=_FORMATTED
    )
    assert plain.to_data()["desired_form"] is None
    assert formatted.to_data()["desired_form"] == _FORMATTED
    assert formatted.desired_value == _PLAIN
    assert formatted.plan_id != plain.plan_id
    assert FieldEffectPlan.from_data(formatted.to_data()) == formatted
    assert FieldEffectPlan.from_data(plain.to_data()) == plain
    assert "desired_form" not in _plan("title", "Before", "After").to_data()
    missing = formatted.to_data()
    missing.pop("desired_form")
    for invalid in (
        lambda: _plan("title", "Before", "After", desired_form="<p>After</p>"),
        lambda: _plan(
            "description", "Earlier.", _PLAIN, desired_form='<p class="x">A</p>'
        ),
        lambda: _plan("description", "Earlier.", _PLAIN, desired_form="no tags"),
        # Another description's copy, or a badly nested one, is refused when
        # the plan is built or read.
        lambda: _plan(
            "description", "Earlier.", _PLAIN, desired_form="<p>Other <b>words</b>.</p>"
        ),
        lambda: _plan(
            "description",
            "Earlier.",
            _PLAIN,
            desired_form="<p>A <strong>bold</strong> one.<p>Two &amp; three</p></p>"
            "<ul><li>a</li><li>b</li></ul>",
        ),
        # Nor is a copy with a reference Python cannot decode (#2495).
        lambda: _plan(
            "description",
            "Earlier.",
            _PLAIN,
            desired_form=f"{_FORMATTED}&#{'1' * 5_000};",
        ),
        lambda: FieldEffectPlan.from_data(missing),
    ):
        with pytest.raises(FieldEffectError):
            invalid()


def test_a_formatted_copy_counts_toward_the_plan_bound() -> None:
    # A plan holds three description values (ADR-0107): a long non-ASCII
    # description fits as text alone, and with its copy reaches the bound.
    long = "\u20ac" * 10_000
    _plan("description", "Earlier description.", long)
    with pytest.raises(FieldEffectError) as refused:
        _plan(
            "description",
            "Earlier description.",
            long,
            desired_form="<p>" + long + "</p>",
        )
    assert refused.value.code == "plan_too_large"


@pytest.mark.parametrize(
    "form",
    (
        # The right words, nested as a copy nests, but not Mechanical
        # Librarian's own serialisation. (A plan never holds another
        # description's copy or a badly nested one: either is refused when the
        # plan is built.)
        "<p>A  <b>bold</b> one.</p><p>Two &amp; three</p><ul><li>a</li><li>b</li></ul>",
        "<p>A <b>bold</b> one.</p><p>Two &#38; three</p><ul><li>a</li><li>b</li></ul>",
    ),
    ids=("not_canonical", "reference"),
)
def test_a_form_that_is_not_its_text_s_copy_is_never_sent(
    case: _Case, form: str
) -> None:
    # The write seam checks the copy again: a failure sends nothing, suspends
    # nothing, and says the change was not sent (#1995, A5).
    from mechanical_librarian.domain.readable_activity import failure_reason

    service, repository = _guarded(case, "tampered-" + str(len(form)))
    plan = _description_plan(case, repository, _PLAIN, form)
    refused = service.apply(plan.plan_id)
    assert (refused.state, refused.failure) == ("stale", "not_sent")
    assert [request.method for request in case.requests].count("PATCH") == 0
    assert case.detail["media"]["metadata"]["description"] == "Earlier description."
    assert (
        repository.field_effect_capability_suspension(plan.connection, "description")
        is None
    )
    assert failure_reason("not_sent") == "This change was not sent to Audiobookshelf"
    repository.close()


def test_another_description_the_service_holds_is_still_a_third_value(
    case: _Case,
) -> None:
    case.stored_description = lambda _value: "Fish &amp; chips, and peas."
    service, repository = _guarded(case, "drift")
    plan = _description_plan(case, repository, "Fish & chips.")
    assert service.apply(plan.plan_id).state == "reconciling"
    result = service.reconcile(plan.plan_id)
    assert (result.state, result.failure) == ("stale", "third_value")
    repository.close()


@pytest.mark.parametrize(
    "desired",
    (
        "A &amp;lt;b&amp;gt;bold&amp;lt;/b&amp;gt; claim.",
        "A &lt;b&gt;bold&lt;/b&gt; claim.",
    ),
    ids=("double_escaped", "escaped"),
)
def test_escaped_markup_text_does_not_verify_against_displayed_markup(
    case: _Case, desired: str
) -> None:
    # The desired text is rendered once; text that still names a tag, or that
    # would decode again, is not what a displayed bold element shows (#1424).
    case.stored_description = lambda _value: "A <b>bold</b> claim."
    service, repository = _guarded(case, "escaped-markup")
    plan = _description_plan(case, repository, desired)
    assert service.apply(plan.plan_id).state == "reconciling"
    result = service.reconcile(plan.plan_id)
    assert (result.state, result.failure) == ("stale", "third_value")
    repository.close()


@pytest.mark.parametrize(
    ("name", "sent"),
    [
        (name, sent)
        for name, sent, stored, outcome in DESCRIPTION_LANDINGS
        if outcome == "verified" and stored != sent
    ],
)
def test_an_escaped_landing_whose_confirmation_was_lost_is_verified_unsent(
    case: _Case, name: str, sent: str
) -> None:
    def keep(value: str) -> str:
        case.fail_read_once = True
        return _STORED[value]

    case.stored_description = keep
    service, repository = _guarded(case, name)
    plan = _description_plan(case, repository, sent)
    assert service.apply(plan.plan_id).state == "reconciling"
    case.fail_read_once = True
    unknown = service.reconcile(plan.plan_id)
    assert (unknown.state, unknown.failure) == ("retryable", "target_failure")
    # The next pre-read shows the stored form of the desired value, so the
    # retry records the landing instead of a change it did not make (#1402).
    verified = service.apply(plan.plan_id)
    assert (verified.state, verified.failure) == ("verified", None)
    assert [request.method for request in case.requests].count("PATCH") == 1
    repository.close()


def test_an_escaped_incumbent_pre_read_matches_its_admitted_text_exactly(
    case: _Case,
) -> None:
    stored = "Fish &amp; chips for the qualification."
    admitted = next(
        field
        for field in target_snapshot(
            {"title": "Current title", "description": stored}
        ).fields
        if field.destination is TargetDestination.DESCRIPTION
    ).value
    assert admitted == "Fish & chips for the qualification."
    case.detail["media"]["metadata"]["description"] = stored
    plan = _plan("description", admitted, "Selected description.")
    assert plan.target_version == field_value_version("description", admitted)
    assert case.target.apply(plan).outcome == "accepted"
    # Another actor's edit between the catalogue read and the claim is still a
    # conflict once both sides are read as text: no request is sent.
    case.requests.clear()
    case.detail["media"]["metadata"]["description"] = stored.replace(".", "!")
    assert case.target.apply(plan).outcome == "conflict"
    assert not any(request.method == "PATCH" for request in case.requests)


@pytest.mark.parametrize(
    ("stored", "read"),
    (
        ("<b>" + "x" * (MAX_DESCRIPTION_CHARACTERS - 7) + "</b>", None),
        ("<b>" + "x" * (MAX_DESCRIPTION_CHARACTERS - 6) + "</b>", "stored"),
        ("<p>Unclosed", "stored"),
    ),
    ids=("bounded", "oversized", "refused"),
)
def test_a_description_read_is_bounded_before_it_is_rendered(
    case: _Case, stored: str, read: str | None
) -> None:
    # A bounded value reads as its text; one the catalogue would call
    # oversized or malformed stays as stored, so it can match no plan.
    case.detail["media"]["metadata"]["description"] = stored
    observed = case.target.read(_plan("description", None, "Selected."))
    assert observed.value == (
        stored if read == "stored" else "x" * (MAX_DESCRIPTION_CHARACTERS - 7)
    )
    assert observed.version == field_value_version("description", observed.value)


def test_an_original_the_decoder_refuses_is_put_back_from_the_retained_store(
    case: _Case,
) -> None:
    """Only signature-valid bytes reach the decoder, so the upload sniff
    accepts an original the decoder refused (#1362, S11)."""
    with pytest.raises(CoverDecodeRejected):
        decode_cover(_PNG)
    digest = hashlib.sha256(_PNG).hexdigest()
    root = Path(case.directory.name) / "retained"
    RetainedCoverStore(root).keep(digest, _PNG)
    # The artifact store holds no copy: the original is in the retained store.
    case.target._artifacts = ContentAddressedOriginals(
        CoverArtifactStore(Path(case.directory.name) / "empty"), root
    )
    plan = _plan("cover", None, "cover_" + digest)

    assert case.target.apply(plan).outcome == "accepted"
    assert case.cover_bytes == _PNG
    assert case.target.read(plan).value == "cover_" + digest


@pytest.mark.parametrize(
    ("status", "disposition"),
    (
        (502, ("connection", "connection_unavailable")),
        (429, ("connection", "connection_unavailable")),
        (401, ("connection", "connection_unavailable")),
        (403, ("destination", "insufficient_permission")),
        (400, ("destination", "unexpected_effect_behavior")),
    ),
)
def test_cover_read_status_holds_the_connection_for_a_service_not_answering(
    case: _Case, status: int, disposition: tuple[str, str]
) -> None:
    # The cover read before a write and the recovery read classify a server
    # error, timeout answer or throttle as a lost connection (#2188).
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cover"):
            return httpx.Response(status)
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=case.detail
        )

    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    plan = _plan("cover", None, case.cover)
    with pytest.raises(TargetServiceUnavailable) as raised:
        target.read(plan)
    assert (raised.value.scope, raised.value.reason) == disposition
    with pytest.raises(TargetServiceUnavailable) as raised:
        target.read_cover_bytes(plan)
    assert (raised.value.scope, raised.value.reason) == disposition


@pytest.mark.parametrize(
    "headers",
    (
        {"content-type": "text/html", "content-encoding": "gzip"},
        {"content-type": "text/html"},
    ),
)
def test_a_refusal_is_classified_by_its_status_before_its_body_is_read(
    case: _Case, headers: dict[str, str]
) -> None:
    # A proxy's encoded or oversized error page never hides the status that
    # says the service is not answering for now (#2188).
    def handle(request: httpx.Request) -> httpx.Response:
        body = b"x" * 4096
        if "content-encoding" in headers:
            body = gzip.compress(body)
        return httpx.Response(503, headers=headers, content=body)

    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
        maximum_response_bytes=1024,
    )
    for plan, read in (
        (_plan("title", "Before", "After"), target.read),
        (_plan("cover", None, case.cover), target.read_cover_bytes),
    ):
        with pytest.raises(TargetServiceUnavailable) as raised:
            read(plan)
        assert (raised.value.scope, raised.value.reason) == (
            "connection",
            "connection_unavailable",
        )


def test_a_lost_connection_during_the_recovery_cover_read_is_connection_loss(
    case: _Case,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("lost", request=request)

    target = AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        artifacts=case.artifacts,
    )
    with pytest.raises(TargetServiceUnavailable) as raised:
        target.read_cover_bytes(_plan("cover", None, case.cover))
    assert (raised.value.scope, raised.value.reason) == (
        "connection",
        "connection_unavailable",
    )


def _target_answering(
    case: _Case, handle: Callable[[httpx.Request], httpx.Response], **options: Any
) -> AudiobookshelfFieldEffectTarget:
    return AudiobookshelfFieldEffectTarget(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
        **{"artifacts": case.artifacts, **options},
    )


@pytest.mark.parametrize(
    ("headers", "size", "readable"),
    (
        ({"content-type": "application/json; charset=utf-8"}, None, True),
        ({"content-encoding": "Identity"}, None, True),
        ({"content-encoding": "gzip"}, None, False),
        ({}, 1024, True),
        ({}, 1025, False),
        ({}, "not_utf8", False),
    ),
    ids=("charset", "identity", "compressed", "at_bound", "over_bound", "not_utf8"),
)
def test_an_item_answer_is_read_only_plain_within_its_bound_and_as_utf_8(
    case: _Case, headers: dict[str, str], size: int | str | None, readable: bool
) -> None:
    body = json.dumps(case.detail).encode()
    if size == "not_utf8":
        body = body.replace(b"Before", b"Bef\xffre")
    elif isinstance(size, int):
        body = body.ljust(size)
    if headers.get("content-encoding") == "gzip":
        body = gzip.compress(body)
    target = _target_answering(
        case,
        lambda request: httpx.Response(
            200, headers={"content-type": "application/json"} | headers, content=body
        ),
        maximum_response_bytes=1024,
    )
    plan = _plan("title", "Before", "After")
    if readable:
        assert target.read(plan).value == "Before"
        return
    with pytest.raises(TargetServiceUnavailable) as raised:
        target.read(plan)
    assert (raised.value.scope, raised.value.reason) == (
        "destination",
        "field_unavailable",
    )


@pytest.mark.parametrize(
    "title",
    ('The "[" Key', "Salt &amp; <b>Stone</b>"),
    ids=("quoted_bracket", "markup"),
)
def test_a_title_is_read_exactly_as_the_service_holds_it(
    case: _Case, title: str
) -> None:
    # Only a description is stored as HTML; the catalogue admits a title as it is.
    case.detail["media"]["metadata"]["title"] = title
    assert case.target.read(_plan("title", title, "After")).value == title


def test_reads_ask_for_the_whole_item_and_the_stored_cover(case: _Case) -> None:
    # Without these the service answers a shortened item and a converted image.
    case.cover_bytes = _PNG
    plan = _plan("cover", None, case.cover)
    case.target.read(plan)
    assert case.target.read_cover_bytes(plan) == _PNG
    cover = ("/api/items/item-1/cover", {"raw": "1"})
    assert [
        (request.url.path, dict(request.url.params)) for request in case.requests
    ] == [("/api/items/item-1", {"expanded": "1"}), cover, cover]


def test_an_item_id_stays_one_part_of_every_address(case: _Case) -> None:
    detail = {**case.detail, "id": "shelf/1"}
    paths: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path)
        return httpx.Response(200, json=detail)

    plan = _plan("title", "Before", "After", work_id="shelf/1")
    assert _target_answering(case, handle).apply(plan).outcome == "accepted"
    assert paths == [
        b"/api/items/shelf%2F1?expanded=1",
        b"/api/items/shelf%2F1/media",
    ]


@pytest.mark.parametrize(
    ("body", "media_type", "name"),
    (
        (b"\xff\xd8\xff\xe0synthetic-cover", "image/jpeg", "cover.jpg"),
        (b"RIFF\x13\x00\x00\x00WEBPsynthetic-cover", "image/webp", "cover.webp"),
        (b"RIFF\x04\x00\x00\x00WEBP", "image/webp", "cover.webp"),
    ),
    ids=("jpeg", "webp", "webp_header"),
)
def test_a_jpeg_or_webp_cover_is_sent_and_read_back_as_its_own_type(
    case: _Case, body: bytes, media_type: str, name: str
) -> None:
    class Artifacts:
        def read_original_digest(self, digest: str) -> bytes:
            return body

    sent: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            sent.append(request.content)
            return httpx.Response(200)
        if request.url.path.endswith("/cover"):
            if not sent:
                return httpx.Response(404)
            return httpx.Response(
                200, headers={"content-type": media_type}, content=body
            )
        return httpx.Response(200, json=case.detail)

    target = _target_answering(case, handle, artifacts=Artifacts())
    cover = "cover_" + hashlib.sha256(body).hexdigest()
    plan = _plan("cover", None, cover)
    assert target.apply(plan).outcome == "accepted"
    [upload] = sent
    assert f'name="cover"; filename="{name}"'.encode() in upload
    assert f"Content-Type: {media_type}\r\n\r\n".encode() + body in upload
    assert target.read(plan).value == cover
    assert target.read_cover_bytes(plan) == body


_COVER_LIMIT = 8 * 1024 * 1024


@pytest.mark.parametrize(
    ("body", "content_type", "readable"),
    (
        (_PNG, "image/png; charset=binary", True),
        (_PNG, None, False),
        (_PNG, "image/jpeg", False),
        (b"RIFF\x13\x00\x00\x00WAVEsynthetic-sound", "image/webp", False),
        (b"FORM\x13\x00\x00\x00WEBPsynthetic-cover", "image/webp", False),
        (_PNG.ljust(_COVER_LIMIT), "image/png", True),
        (_PNG.ljust(_COVER_LIMIT + 1), "image/png", False),
    ),
    ids=(
        "parameter",
        "no_type",
        "other_type",
        "sound",
        "not_riff",
        "at_bound",
        "over_bound",
    ),
)
def test_a_cover_is_read_only_within_its_bound_and_as_the_image_it_names(
    case: _Case, body: bytes, content_type: str | None, readable: bool
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cover"):
            headers = {} if content_type is None else {"content-type": content_type}
            return httpx.Response(200, headers=headers, content=body)
        return httpx.Response(200, json=case.detail)

    target = _target_answering(case, handle)
    plan = _plan("cover", None, case.cover)
    if readable:
        digest = hashlib.sha256(body).hexdigest()
        assert target.read(plan).value == "cover_" + digest
        # The recovery copy is what puts this cover back.
        assert target.read_cover_bytes(plan) == body
        return
    with pytest.raises(TargetServiceUnavailable) as raised:
        target.read(plan)
    assert (raised.value.scope, raised.value.reason) == (
        "destination",
        "field_unavailable",
    )
    # No recovery copy is taken of it either, so no cover is written over it.
    with pytest.raises((TargetServiceUnavailable, ValueError)):
        target.read_cover_bytes(plan)


@pytest.mark.parametrize(
    ("destination", "desired", "media", "category"),
    (
        ("explicit", True, {"metadata": {"explicit": False}}, "allowed"),
        ("explicit", True, {"metadata": {"explicit": None}}, "allowed"),
        ("explicit", True, {"metadata": {"explicit": "no"}}, "field_unavailable"),
        ("title", "After", {"metadata": {"explicit": "no"}}, "allowed"),
        ("tags", ["New"], {"metadata": {"tags": ["Old"]}}, "allowed"),
        ("tags", ["New"], {"tags": [1], "metadata": {}}, "field_unavailable"),
    ),
    ids=(
        "explicit",
        "explicit_null",
        "explicit_text",
        "title_beside_explicit_text",
        "tags_in_metadata",
        "tags_not_text",
    ),
)
def test_a_field_can_be_written_only_where_its_stored_shape_is_supported(
    case: _Case, destination: str, desired: object, media: object, category: str
) -> None:
    # An unsupported shape refuses its own field and no other (ADR-0071).
    user = {
        "isActive": True,
        "permissions": {"update": True, "upload": True, "accessAllLibraries": True},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me":
            return httpx.Response(200, json=user)
        return httpx.Response(200, json={**case.detail, "media": media})

    capabilities = AudiobookshelfFieldEffectCapabilities(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )
    observed = capabilities.observe(_plan(destination, None, desired))
    assert observed.category == category
