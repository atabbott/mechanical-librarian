"""A short seeded campaign of damaged answers for the labs and Audiobookshelf.

Every client call either returns or raises the failure its caller handles, and
a write is never sent once the read before it is damaged. A failing case is
repeated from its id: the call, and the seed it names.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from functools import partial
from typing import Any

import httpx
import pytest

from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    AudiobookshelfCatalogueReader,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_field_effect import (
    AudiobookshelfFieldEffectCapabilities,
    AudiobookshelfFieldEffectTarget,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_item import (
    AudiobookshelfItemReader,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_setup import (
    AudiobookshelfSetupProbe,
    AudiobookshelfSetupProbeError,
)
from mechanical_librarian.adapters.reviewers.openrouter import (
    OpenRouterReviewer,
    openrouter_cover_profile,
    openrouter_profile,
    openrouter_taste_profile,
)
from mechanical_librarian.application.catalogue import (
    CatalogueError,
    CatalogueLibraryError,
    TargetConnectionError,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
)
from mechanical_librarian.application.cover_observation import observe_cover_packet
from mechanical_librarian.application.cover_taste_contract import (
    TasteChargeUnknownError,
)
from mechanical_librarian.application.field_effects import TargetServiceUnavailable
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
    lab_profile,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
)
from tests.support.anthropic_answers import ANTHROPIC
from tests.support.audiobookshelf_targets import SYNTHETIC_COVER_PNG, _plan
from tests.support.cover_packet_cases import _packet_case
from tests.support.damaged_answers import (
    FAILED_ANSWERS,
    UNUSABLE_REDIRECTS,
    Handler,
    failing,
    json_answer,
    mutated,
    mutating,
    redirect,
)
from tests.support.lab_reviewers import KEY, LabCase, description_packet
from tests.support.openai_answers import OPENAI
from tests.support.openrouter_answers import (
    _TASTE_OUTPUT,
    _key,
    _models,
    _taste_request,
)
from tests.support.question_charges import RecordingCharge

_SEEDS = range(12)
_CASES_PER_SEED = 10
_ENDPOINT = "https://service.invalid"
_HALF = "Half \ud83d"

_LABS = {"anthropic": ANTHROPIC, "openai": OPENAI, "openrouter": None}
_LAB_FAILURES = (OpenRouterReviewerError, TasteChargeUnknownError)
_DESCRIPTION = '{"description":"Rewritten text.","disposition":"ready"}'


def _lab_reply(lab: LabCase | None, text: str) -> dict[str, Any]:
    if lab is not None:
        return lab.reply(text, lab.model, "valid", True)
    return {
        "model": "example/vision",
        "choices": [{"message": {"content": text}}],
        "usage": {"total_tokens": 5},
    }


def _lab_answer(lab: LabCase | None, text: str) -> Callable[[httpx.Request], object]:
    def answer(request: httpx.Request) -> object:
        if request.method == "POST":
            return _lab_reply(lab, text)
        if lab is not None:
            return lab.model_object(lab.model)
        if request.url.path.endswith("/key"):
            return _key()
        models: Any = _models()
        models["data"][0]["pricing"] = {"prompt": "0.1", "completion": "0.2"}
        return models

    return answer


def _ask(lab: LabCase | None, task: str, handler: Handler) -> Any:
    transport = httpx.MockTransport(handler)
    reviewer: Any = (
        OpenRouterReviewer("secret", "example/vision", transport=transport)
        if lab is None
        else lab.reviewer(KEY, lab.model, transport=transport)
    )
    try:
        if task == "check":
            return reviewer.probe() if lab is None else reviewer.check()
        if task == "description":
            return reviewer.run_description(
                openrouter_profile("example/vision")
                if lab is None
                else lab_profile(reviewer.engine, lab.model, "description_rewrite"),
                DESCRIPTION_INSTRUCTION.encode(),
                description_packet().encode(),
                DESCRIPTION_OUTPUT_SCHEMA.encode(),
                charge=RecordingCharge(),
            )
        return reviewer.run_taste_build(
            openrouter_taste_profile("example/vision")
            if lab is None
            else lab_profile(reviewer.engine, lab.model, "cover_taste_build"),
            _taste_request(),
            charge=RecordingCharge(),
        )
    finally:
        reviewer.close()


_TASKS = {
    "check": "",
    "description": _DESCRIPTION,
    "taste": json.dumps(_TASTE_OUTPUT),
}


@pytest.mark.parametrize("kind", FAILED_ANSWERS)
@pytest.mark.parametrize("task", _TASKS)
@pytest.mark.parametrize("name", _LABS)
def test_a_failed_lab_is_a_named_failure(name: str, task: str, kind: str) -> None:
    clean = _lab_answer(_LABS[name], _TASKS[task])
    with pytest.raises(_LAB_FAILURES):
        _ask(_LABS[name], task, failing(clean, kind))


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("task", _TASKS)
@pytest.mark.parametrize("name", _LABS)
def test_a_damaged_lab_reply_is_used_or_refused(
    name: str, task: str, seed: int
) -> None:
    clean = _lab_answer(_LABS[name], _TASKS[task])
    _ask(_LABS[name], task, lambda request: json_answer(clean(request)))
    for case in range(_CASES_PER_SEED):
        rng = random.Random(f"{name}:{task}:{seed}:{case}")
        try:
            _ask(_LABS[name], task, mutating(clean, rng))
        except _LAB_FAILURES:
            continue


@pytest.mark.parametrize("name", _LABS)
def test_half_of_an_emoji_in_a_reply_is_an_unusable_reply(name: str) -> None:
    lab = _LABS[name]
    answer = _lab_answer(lab, _DESCRIPTION.replace("text", "\ud83d"))
    with pytest.raises(OpenRouterReviewerError, match="^malformed_response$"):
        _ask(lab, "description", lambda request: json_answer(answer(request)))


@pytest.mark.parametrize("name", _LABS)
def test_half_of_an_emoji_in_a_cover_reply_is_an_unusable_reply(name: str) -> None:
    lab = _LABS[name]
    packet, images = _packet_case(2)
    # The reply is ASCII, and only its decoded value holds the broken text.
    answer = _lab_answer(lab, json.dumps({"observations": _HALF}))
    transport = httpx.MockTransport(lambda request: json_answer(answer(request)))
    reviewer: Any = (
        OpenRouterReviewer("secret", "example/vision", transport=transport)
        if lab is None
        else lab.reviewer(KEY, lab.model, transport=transport)
    )
    profile = (
        openrouter_cover_profile("example/vision")
        if lab is None
        else lab_profile(reviewer.engine, lab.model, "cover_observation")
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="^malformed_response$"):
            observe_cover_packet(
                profile,
                packet.document.encode(),
                images,
                partial(reviewer.run, charge=RecordingCharge()),
            )
    finally:
        reviewer.close()


@pytest.mark.parametrize("name", ("anthropic", "openai"))
@pytest.mark.parametrize("kind", ([], {}), ids=("list", "object"))
def test_a_reply_part_of_no_named_type_is_an_unusable_reply(
    name: str, kind: object
) -> None:
    lab = _LABS[name]
    reply = _lab_reply(lab, _DESCRIPTION)
    parts = reply["content" if name == "anthropic" else "output"]
    parts.append({"type": kind})
    with pytest.raises(OpenRouterReviewerError, match="^malformed_response$"):
        _ask(lab, "description", lambda _request: json_answer(reply))


@pytest.mark.parametrize("name", _LABS)
def test_a_reply_nested_past_reading_is_an_unusable_reply(name: str) -> None:
    clean = _lab_answer(_LABS[name], _DESCRIPTION)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return FAILED_ANSWERS["deep"](b"")
        return json_answer(clean(request))

    with pytest.raises(OpenRouterReviewerError, match="^malformed_response$"):
        _ask(_LABS[name], "description", handler)


@pytest.mark.parametrize(
    "location", UNUSABLE_REDIRECTS.values(), ids=UNUSABLE_REDIRECTS
)
@pytest.mark.parametrize("name", _LABS)
def test_a_lab_redirect_to_no_address_is_any_other_redirect(
    name: str, location: str
) -> None:
    with pytest.raises(OpenRouterReviewerError, match="^transport$"):
        _ask(_LABS[name], "check", lambda _request: redirect(location))


_COVER = "cover_" + hashlib.sha256(SYNTHETIC_COVER_PNG).hexdigest()
_FAILURES = (
    AudiobookshelfSetupProbeError,
    CatalogueError,
    MetadataReportError,
    TargetServiceUnavailable,
)


class _Artifacts:
    def read_original_digest(self, digest: str) -> bytes:
        assert digest == _COVER.removeprefix("cover_")
        return SYNTHETIC_COVER_PNG


def _item(identifier: str) -> dict[str, Any]:
    return {
        "id": identifier,
        "libraryId": "library-1",
        "path": "/library/A/B",
        "relPath": "A/B",
        "mediaType": "book",
        "isFile": False,
        "isMissing": False,
        "isInvalid": False,
        "addedAt": 1,
        "updatedAt": 7,
        "media": {
            "metadata": {
                "title": "The Tide Engines",
                "subtitle": "A Novel",
                "authors": [{"id": "a1", "name": "Ada North"}],
                "narrators": ["Bea South"],
                "series": [{"id": "s1", "name": "Moon", "sequence": "1"}],
                "genres": ["Fiction"],
                "publishedDate": "2019-04-02",
                "description": "<p>One night &amp; one moon.</p>",
                "language": "English",
            },
            "tags": ["Owned"],
            "audioFiles": [],
            "coverPath": None,
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode-1",
                "metadata": {
                    "filename": "b.epub",
                    "ext": ".epub",
                    "path": "/library/A/B/b.epub",
                    "relPath": "b.epub",
                    "size": 7,
                    "mtimeMs": 5,
                },
            },
        },
    }


def _audiobookshelf(request: httpx.Request) -> object:
    path = request.url.path
    if request.method != "GET":
        return {"updated": True}
    if path == "/api/me":
        permissions = {"update": True, "upload": True, "accessAllLibraries": True}
        return {"id": "user", "isActive": True, "permissions": permissions}
    if path == "/api/libraries":
        folders = [{"id": "folder", "fullPath": "/library"}]
        book = {"id": "library-1", "name": "Books", "mediaType": "book"}
        return {"libraries": [book | {"folders": folders}]}
    if path.endswith("/items"):
        return {"total": 2, "results": [_item("item-1"), _item("item-2")]}
    return _item(path.rsplit("/", 1)[1])


_Factory = Callable[[], httpx.Client]


def _scan(factory: _Factory) -> Any:
    entries = (
        AudiobookshelfCatalogueReader(
            client_factory=lambda _connection: factory(),
            mounts={
                "media": MediaMountConfiguration("media", "/media", "/library", True)
            },
            maximum_bytes=1_048_576,
            timeout_seconds=1,
        )
        .read_library(
            "primary",
            LibraryConfiguration("books", "primary", "library-1", "book", "media", ()),
            10,
        )
        .entries
    )
    # A store keeps every text of an entry, so each one has to encode.
    for entry in entries:
        for value in (entry.title, *entry.authors, entry.service_path or ""):
            value.encode("utf-8")
    return entries


def _setup(factory: _Factory) -> Any:
    return AudiobookshelfSetupProbe(lambda _endpoint, _key: factory()).discover(
        _ENDPOINT, "key"
    )


def _read_item(factory: _Factory) -> Any:
    return AudiobookshelfItemReader(
        client_factory=factory,
        endpoint=_ENDPOINT,
        library_id="library-1",
        service_path="/library",
        maximum_bytes=1_048_576,
    ).read("item-1")


def _target(factory: _Factory) -> AudiobookshelfFieldEffectTarget:
    return AudiobookshelfFieldEffectTarget(
        client_factory=factory,
        endpoint=_ENDPOINT,
        library_id="library-1",
        artifacts=_Artifacts(),
    )


_WRITES: dict[str, tuple[object, object]] = {
    "title": ("The Tide Engines", "New Title"),
    "authors": (["Ada North"], ["Ada East"]),
    "series": (
        [{"name": "Moon", "sequence": "1"}],
        [{"name": "Moon", "sequence": "2"}],
    ),
    "tags": (["Owned"], ["New"]),
    "description": ("One night & one moon.", "New text."),
}


def _capability(factory: _Factory) -> Any:
    return AudiobookshelfFieldEffectCapabilities(
        client_factory=factory, endpoint=_ENDPOINT, library_id="library-1"
    ).observe(_plan("title", *_WRITES["title"]))


def _read_field(field: str) -> Callable[[_Factory], Any]:
    plan = _plan(field, *_WRITES[field])
    return lambda factory: _target(factory).read(plan)


_READS: dict[str, Callable[[_Factory], Any]] = {
    "scan": _scan,
    "setup": _setup,
    "item": _read_item,
    "capability": _capability,
    **{f"read_{field}": _read_field(field) for field in _WRITES},
}


def _call(call: Callable[[_Factory], Any], handler: Handler) -> Any:
    return call(
        lambda: httpx.Client(transport=httpx.MockTransport(handler), base_url=_ENDPOINT)
    )


@pytest.mark.parametrize("kind", FAILED_ANSWERS)
@pytest.mark.parametrize("name", _READS)
def test_a_failed_audiobookshelf_is_a_named_failure(name: str, kind: str) -> None:
    handler = failing(_audiobookshelf, kind)
    if name == "capability":
        assert _call(_READS[name], handler).category == "connection_unavailable"
        return
    with pytest.raises(_FAILURES):
        _call(_READS[name], handler)


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("name", _READS)
def test_a_damaged_audiobookshelf_answer_is_read_or_refused(
    name: str, seed: int
) -> None:
    _call(_READS[name], lambda request: json_answer(_audiobookshelf(request)))
    for case in range(_CASES_PER_SEED):
        rng = random.Random(f"{name}:{seed}:{case}")
        try:
            _call(_READS[name], mutating(_audiobookshelf, rng))
        except _FAILURES:
            continue


@pytest.mark.parametrize("kind", FAILED_ANSWERS)
@pytest.mark.parametrize("field", _WRITES)
def test_a_write_whose_answer_fails_keeps_an_unknown_outcome(
    field: str, kind: str
) -> None:
    writes = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal writes
        if request.method == "GET":
            return json_answer(_audiobookshelf(request))
        writes += 1
        return FAILED_ANSWERS[kind](b'{"updated":true}')

    result = _call(
        lambda factory: _target(factory).apply(_plan(field, *_WRITES[field])), handler
    )
    # The body of an accepted write is never read, so only its status counts.
    unread = {"cut_short", "half", "empty", "page", "deep"}
    assert result.outcome == ("accepted" if kind in unread else "ambiguous")
    assert writes == 1


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("field", _WRITES)
def test_a_write_is_sent_only_over_the_value_the_plan_read(
    field: str, seed: int
) -> None:
    before, after = _WRITES[field]
    plan = _plan(field, before, after)
    # Half of the seeds damage the planned field itself, the rest any of the item.
    item = _item("item-1")
    held = item["media"] if field == "tags" else item["media"]["metadata"]
    damaged = held if seed % 2 else item
    changed = mutated(
        random.Random(f"write:{field}:{seed}"),
        {field: held[field]} if seed % 2 else item,
    )
    damaged.clear()
    damaged.update(changed)
    read: list[bytes] = []
    writes: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            writes.append(request)
            return httpx.Response(200)
        answer = json_answer(item)
        read.append(answer.content)
        return answer

    try:
        result = _call(lambda factory: _target(factory).apply(plan), handler)
    except TargetServiceUnavailable:
        assert not writes
        return
    assert bool(writes) == (result.outcome == "accepted")
    if writes:
        [body] = read
        shown = _call(
            _read_field(field), lambda _request: json_answer(json.loads(body))
        )
        assert shown.value == before


@pytest.mark.parametrize(
    "field", ("subtitle", "tags", "genres", "description", "coverPath")
)
def test_half_of_an_emoji_in_one_item_leaves_the_library_read(field: str) -> None:
    broken = _item("item-1")
    outer = field in {"tags", "coverPath"}
    held = broken["media"] if outer else broken["media"]["metadata"]
    held[field] = [_HALF] if field in {"tags", "genres"} else f"/{_HALF}"

    def scan(first: object) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            asked = request.url.path == "/api/items/item-1"
            return json_answer(first if asked else _audiobookshelf(request))

        return _call(_scan, handler)

    entries = scan(broken)
    whole = scan(_item("item-1"))
    assert [entry.eligible for entry in entries] == [True, True]
    assert entries[1] == whole[1]
    _call(_read_item, lambda _request: json_answer(broken))
    # A change to such a value still prepares the book again. No change to tags
    # alone does yet (#2374).
    if field != "tags":
        assert entries[0].source_fingerprint != whole[0].source_fingerprint


@pytest.mark.parametrize(
    "field", ("title", "subtitle", "tags", "genres", "description", "coverPath")
)
def test_half_of_an_emoji_in_a_list_row_leaves_the_library_read(field: str) -> None:
    # Audiobookshelf's list row carries the same values as the detail, so the
    # damage reaches the row's digest too (#2373).
    broken = _item("item-1")
    outer = field in {"tags", "coverPath"}
    held = broken["media"] if outer else broken["media"]["metadata"]
    held[field] = [_HALF] if field in {"tags", "genres"} else f"/{_HALF}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/items"):
            return json_answer({"total": 2, "results": [broken, _item("item-2")]})
        asked = request.url.path == "/api/items/item-1"
        return json_answer(broken if asked else _audiobookshelf(request))

    entries = _call(_scan, handler)
    assert [entry.item_id for entry in entries] == ["item-1", "item-2"]
    assert entries[0].listing_digest != entries[1].listing_digest


def test_half_of_an_emoji_in_an_author_leaves_only_that_item_unread() -> None:
    broken = _item("item-1")
    broken["media"]["metadata"]["authors"] = [{"name": _HALF}]

    def handler(request: httpx.Request) -> httpx.Response:
        asked = request.url.path == "/api/items/item-1"
        return json_answer(broken if asked else _audiobookshelf(request))

    first, second = _call(_scan, handler)
    assert (first.unread, second.unread) == ("unreadable", None)


def test_an_item_id_no_store_can_keep_is_an_unreadable_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/items"):
            return json_answer({"total": 1, "results": [_item(_HALF)]})
        return json_answer(_audiobookshelf(request))

    with pytest.raises(CatalogueLibraryError) as caught:
        _call(_scan, handler)
    assert caught.value.code == "response_unreadable"


@pytest.mark.parametrize("place", ("id", "name", "folder"))
def test_setup_names_a_library_text_it_cannot_keep(place: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        answer: Any = _audiobookshelf(request)
        [library] = answer["libraries"]
        if place == "folder":
            library["folders"][0]["fullPath"] = _HALF
        else:
            library[place] = _HALF
        return json_answer(answer)

    with pytest.raises(AudiobookshelfSetupProbeError) as caught:
        _call(_setup, handler)
    assert caught.value.code == "malformed"


@pytest.mark.parametrize(
    "held", (_HALF, "x" * 40_000), ids=("half_an_emoji", "past_the_write_bound")
)
def test_a_held_value_no_plan_can_carry_reads_as_changed(held: str) -> None:
    item = _item("item-1")
    item["media"]["metadata"]["title"] = held
    writes = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            writes.append(request)
        return json_answer(item)

    plan = _plan("title", *_WRITES["title"])
    shown = _call(lambda factory: _target(factory).read(plan), handler)
    for desired in (False, True):
        assert not shown.matches(plan, desired=desired, check_version=True)
    result = _call(lambda factory: _target(factory).apply(plan), handler)
    assert (result.outcome, writes) == ("conflict", [])


@pytest.mark.parametrize(
    "location", UNUSABLE_REDIRECTS.values(), ids=UNUSABLE_REDIRECTS
)
def test_a_library_redirect_to_no_address_is_a_lost_connection(location: str) -> None:
    for call in (_scan, _read_item):
        with pytest.raises(TargetConnectionError) as caught:
            _call(call, lambda _request: redirect(location))
        assert caught.value.code == "unavailable"


@pytest.mark.parametrize(
    "location", UNUSABLE_REDIRECTS.values(), ids=UNUSABLE_REDIRECTS
)
@pytest.mark.parametrize("read", ("item", "cover", "cover_to_restore"))
def test_a_redirect_to_no_address_holds_a_write_as_any_redirect_does(
    read: str, location: str
) -> None:
    def disposition(address: str) -> tuple[str, str]:
        def handler(request: httpx.Request) -> httpx.Response:
            if read == "cover" and not request.url.path.endswith("/cover"):
                return json_answer(_audiobookshelf(request))
            return redirect(address)

        plan = _plan("title", *_WRITES["title"])
        if read != "item":
            plan = _plan("cover", None, _COVER)
        with pytest.raises(TargetServiceUnavailable) as caught:
            _call(
                lambda factory: (
                    _target(factory).read_cover_bytes(plan)
                    if read == "cover_to_restore"
                    else _target(factory).read(plan)
                ),
                handler,
            )
        return caught.value.scope, caught.value.reason

    expected = ("destination", "unexpected_effect_behavior")
    assert disposition("https://other.invalid/") == expected
    assert disposition(location) == expected
