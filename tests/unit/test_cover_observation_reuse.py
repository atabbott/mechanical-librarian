"""A cover observation is kept per picture and asked again only for pictures
the reviewer has not described (#2150, #2277, ADR-0112).

A comparison sends one request holding only its pictures with no kept
observation, and none when every picture has one; the kept and new
observations are joined and admitted as one answer. An answer kept for a
whole set before #2277 is used picture by picture under its own key.

The reviewer here picks each label from the picture's digest, not from its
place in the packet, so a join that put an observation on the wrong picture
would change the report.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.application import cover_observation
from mechanical_librarian.application.contained_reviewer_contract import (
    admit_cover_review_request,
    canonical_json,
)
from mechanical_librarian.application.cover_observation import (
    CURRENT_CONTRACT,
    TAXONOMY,
    KeptCoverObservations,
    ObservationContract,
    cover_envelope,
    cover_observation_answer_key,
    observe_cover_packet,
)
from mechanical_librarian.application.cover_packets import prepare_cover_packet
from mechanical_librarian.application.reviewer_answers import (
    ReviewerAnswerTask,
    reviewer_answer_key,
)
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetFacts,
    default_target_fields,
)
from tests.support.cover_producers import _preview, _source

_PROFILE = b"synthetic-profile"
_ENGINE = "openrouter"
_MODEL = "synthetic/vision"

Images = tuple[tuple[str, str, bytes], ...]


def _packet(title: str, pictures: tuple[int, ...] = (1, 2, 3)) -> tuple[bytes, Images]:
    """One packet over `pictures`, in a report titled `title`."""
    payloads = tuple(_preview(index) for index in pictures)
    sources = tuple(
        _source(index, payload)
        for index, payload in zip(pictures, payloads, strict=True)
    )
    report = MetadataReport.create(
        target=TargetFacts("synthetic", "books", "item", default_target_fields(title)),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(),
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    return packet.document.encode(), tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )


def _digest(picture: int) -> str:
    return _packet("Any title", (picture,))[1][0][1]


def _labels(digest: str, variant: int = 0) -> dict[str, str]:
    """The labels the reviewer gives the picture `digest`."""
    return {
        name: values[(int(digest[index], 16) + variant) % len(values)][0]
        for index, (name, values) in enumerate(TAXONOMY)
    }


class _Reviewer:
    """Answers each picture with labels from its digest; records the
    pictures of each request it is sent."""

    def __init__(self, *, fails: bool = False) -> None:
        self.sent: list[tuple[str, ...]] = []
        self.requests: list[tuple[bytes, bytes, bytes, bytes, Images]] = []
        self.fails = fails

    def __call__(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        images: Images,
    ) -> str:
        self.sent.append(tuple(digest for _reference, digest, _payload in images))
        self.requests.append((profile, instruction, packet, schema, images))
        if self.fails:
            raise RuntimeError("synthetic reviewer failure")
        request = admit_cover_review_request(
            instruction.decode(), packet.decode(), schema.decode(), images
        )
        result = {
            "observations": [
                {
                    "candidate_reference": candidate["reference"],
                    **_labels(candidate["transport_sha256"]),
                }
                for candidate in json.loads(packet)["candidates"]
            ],
            "schema_version": json.loads(schema)["properties"]["schema_version"][
                "const"
            ],
        }
        return cover_envelope(profile, request.digest, packet, images, result)


class _Counting:
    """The store, counting each read of every kept answer."""

    def __init__(self, store: SQLiteReviewerAnswerStore) -> None:
        self.store = store
        self.scans = 0

    def get(self, task: ReviewerAnswerTask, key: str) -> str | None:
        return self.store.get(task, key)

    def put(self, task: ReviewerAnswerTask, key: str, document: str) -> None:
        self.store.put(task, key, document)

    def discard(self, task: ReviewerAnswerTask, key: str, document: str) -> None:
        self.store.discard(task, key, document)

    def kept(self, task: ReviewerAnswerTask) -> Iterator[tuple[int, str, str]]:
        self.scans += 1
        return self.store.kept(task)


def _observe(
    kept: KeptCoverObservations,
    pictures: tuple[int, ...],
    reviewer: _Reviewer,
    *,
    title: str = "A synthetic title",
    model: str = _MODEL,
    engine: str = _ENGINE,
    profile: bytes = _PROFILE,
    contract: ObservationContract = CURRENT_CONTRACT,
) -> dict[str, object]:
    packet, images = _packet(title, pictures)
    return json.loads(
        observe_cover_packet(
            profile,
            packet,
            images,
            reviewer,
            contract=contract,
            kept=(kept, engine, model),
        ).document
    )


def _live(
    pictures: tuple[int, ...], title: str = "A synthetic title"
) -> dict[str, object]:
    packet, images = _packet(title, pictures)
    return json.loads(
        observe_cover_packet(_PROFILE, packet, images, _Reviewer()).document
    )


def _main_set_answer(
    store: SQLiteReviewerAnswerStore,
    pictures: tuple[int, ...],
    *,
    model: str = _MODEL,
    variant: int = 0,
    labels: dict[str, str] | None = None,
) -> str:
    """Keep one answer for the whole set `pictures` as the build before #2277
    wrote it: under the key of all their digests, the reviewer's reply with
    each picture named by its digest, in packet order. Returns its key."""
    _packet_payload, images = _packet("A synthetic title", pictures)
    digests = [digest for _reference, digest, _payload in images]
    key = reviewer_answer_key(
        "cover_observation",
        {
            "instruction_sha256": CURRENT_CONTRACT.instruction_sha256,
            "output_schema_version": CURRENT_CONTRACT.output_schema_version,
            "pictures": sorted(digests),
            "report_schema_version": CURRENT_CONTRACT.report_schema_version,
            "taxonomy_reference": CURRENT_CONTRACT.taxonomy_reference,
        },
        _ENGINE,
        model,
        _PROFILE,
    )
    store.put(
        "cover_observation",
        key,
        canonical_json(
            {
                "observations": [
                    {
                        "candidate_reference": digest,
                        **(labels or _labels(digest, variant)),
                    }
                    for digest in digests
                ],
                "schema_version": CURRENT_CONTRACT.output_schema_version,
            }
        ),
    )
    return key


def _picture_key(picture: int) -> str:
    return cover_observation_answer_key((_digest(picture),), _ENGINE, _MODEL, _PROFILE)


def _rows(store: SQLiteReviewerAnswerStore) -> set[str]:
    return {
        key for (key,) in store._connection.execute("SELECT key FROM reviewer_answers")
    }


def _by_picture(
    report: dict[str, object],
    pictures: tuple[int, ...],
    title: str = "A synthetic title",
) -> dict[str, dict[str, object]]:
    """The report's observations by picture digest."""
    packet, _images = _packet(title, pictures)
    digest_of = {
        candidate["reference"]: candidate["transport_sha256"]
        for candidate in json.loads(packet)["candidates"]
    }
    return {
        digest_of[row["candidate_reference"]]: row for row in report["observations"]
    }


def _events(captured: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in captured.splitlines() if line]


_REFUSED = {
    "event": "reviewer_answer_store",
    "level": "warning",
    "reviewer_task": "cover_observation",
    "store_fault": "answer_refused",
}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SQLiteReviewerAnswerStore]:
    value = SQLiteReviewerAnswerStore.open(tmp_path / "reviewer-answers.sqlite")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def kept(store: SQLiteReviewerAnswerStore) -> KeptCoverObservations:
    return KeptCoverObservations(store)


def test_a_comparison_gaining_a_picture_sends_only_that_picture(
    store: SQLiteReviewerAnswerStore, kept: KeptCoverObservations
) -> None:
    first = _Reviewer()
    _observe(kept, (1, 2, 3), first)
    assert [len(sent) for sent in first.sent] == [3]
    assert _rows(store) == {_picture_key(1), _picture_key(2), _picture_key(3)}

    again = _Reviewer()
    _observe(kept, (1, 2, 3, 4), again, title="Another synthetic title")
    assert again.sent == [(_digest(4),)]
    assert _picture_key(4) in _rows(store)


def test_a_comparison_losing_a_picture_sends_nothing(
    kept: KeptCoverObservations,
) -> None:
    _observe(kept, (1, 2, 3), _Reviewer())
    silent = _Reviewer()
    report = _observe(kept, (1, 3), silent)
    assert silent.sent == []
    assert report == _live((1, 3))


def test_the_joined_report_is_the_live_report(kept: KeptCoverObservations) -> None:
    """Kept and new observations, each on its own picture, make the report a
    live answer to the whole comparison makes."""
    _observe(kept, (2, 4), _Reviewer())
    asked = _Reviewer()
    joined = _observe(kept, (1, 2, 3, 4), asked, title="Another synthetic title")
    assert asked.sent and set(asked.sent[0]) == {_digest(1), _digest(3)}
    assert joined == _live((1, 2, 3, 4), "Another synthetic title")
    for digest, row in _by_picture(
        joined, (1, 2, 3, 4), "Another synthetic title"
    ).items():
        assert {name: row[name] for name, _values in TAXONOMY} == _labels(digest)


def test_a_reused_comparison_under_another_report_needs_no_request(
    kept: KeptCoverObservations,
) -> None:
    live = _observe(kept, (1, 2, 3), _Reviewer())
    silent = _Reviewer()
    reused = _observe(kept, (1, 2, 3), silent, title="Another synthetic title")
    assert silent.sent == []
    assert reused["cover_packet_reference"] != live["cover_packet_reference"]
    assert reused == _live((1, 2, 3), "Another synthetic title")


@pytest.mark.parametrize(
    "change", ("instruction", "schema", "engine", "model", "profile")
)
def test_a_changed_observer_or_reviewer_asks_every_picture(
    kept: KeptCoverObservations, change: str
) -> None:
    _observe(kept, (1, 2, 3), _Reviewer())
    options: dict[str, object] = {}
    if change == "instruction":
        options["contract"] = replace(
            CURRENT_CONTRACT, instruction=CURRENT_CONTRACT.instruction + " "
        )
    elif change == "schema":
        options["contract"] = replace(
            CURRENT_CONTRACT, output_schema_version="cover-observer-output-v9"
        )
    elif change == "engine":
        options["engine"] = "anthropic"
    elif change == "model":
        options["model"] = "synthetic/other-vision"
    else:
        options["profile"] = b"another-synthetic-profile"
    asked = _Reviewer()
    _observe(kept, (1, 2, 3), asked, **options)  # type: ignore[arg-type]  # reason: each option is one keyword of its own type
    assert [len(sent) for sent in asked.sent] == [3]


@pytest.mark.parametrize("answered", ("picture", "set"))
def test_a_family_on_a_newer_model_asks_only_about_new_pictures(
    store: SQLiteReviewerAnswerStore, answered: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the family's earlier model answered, for a picture or a whole
    set, is used and stays kept under that model (#2973)."""
    monkeypatch.setattr(
        cover_observation,
        "earlier_reviewers",
        lambda task, engine, model: (
            ((_MODEL, _PROFILE),)
            if (task, engine, model) == ("cover_observation", _ENGINE, "newer/vision")
            else ()
        ),
    )
    if answered == "picture":
        _observe(KeptCoverObservations(store), (1, 2), _Reviewer())
    else:
        _main_set_answer(store, (1, 2))
    before = _rows(store)
    asked = _Reviewer()
    newer = {"model": "newer/vision", "profile": b"newer-profile"}
    kept = KeptCoverObservations(store)
    _observe(kept, (1, 2, 3), asked, **newer)  # type: ignore[arg-type]  # reason: each option is one keyword of its own type
    assert [len(sent) for sent in asked.sent] == [1]
    # Only the new picture's answer is kept, under the newer model's key.
    assert _rows(store) - before == {
        cover_observation_answer_key(
            (_digest(3),), _ENGINE, "newer/vision", b"newer-profile"
        )
    }
    silent = _Reviewer()
    _observe(kept, (1, 2, 3), silent, **newer)  # type: ignore[arg-type]  # reason: each option is one keyword of its own type
    assert silent.sent == []


def test_with_every_picture_new_the_request_is_the_full_packets(
    kept: KeptCoverObservations,
) -> None:
    packet, images = _packet("A synthetic title")
    with_store = _Reviewer()
    observe_cover_packet(
        _PROFILE, packet, images, with_store, kept=(kept, _ENGINE, _MODEL)
    )
    without = _Reviewer()
    observe_cover_packet(_PROFILE, packet, images, without)
    assert with_store.requests == without.requests
    assert without.requests[0][2] == packet
    assert without.requests[0][4] == images


def test_without_a_store_every_observation_is_asked() -> None:
    packet, images = _packet("A synthetic title")
    asked = _Reviewer()
    for _ in range(2):
        observe_cover_packet(_PROFILE, packet, images, asked)
    assert [len(sent) for sent in asked.sent] == [3, 3]


def test_an_answer_kept_for_a_set_is_used_picture_by_picture(
    store: SQLiteReviewerAnswerStore,
    kept: KeptCoverObservations,
    capsys: pytest.CaptureFixture[str],
) -> None:
    set_key = _main_set_answer(store, (1, 2, 3))
    capsys.readouterr()
    asked = _Reviewer()
    report = _observe(kept, (1, 2, 3, 4), asked, title="Another synthetic title")
    assert asked.sent == [(_digest(4),)]
    assert report == _live((1, 2, 3, 4), "Another synthetic title")
    # Each picture now has its own answer; the set's is left as it was.
    assert _rows(store) == {
        set_key,
        *(_picture_key(picture) for picture in (1, 2, 3, 4)),
    }
    assert capsys.readouterr().err == ""
    silent = _Reviewer()
    _observe(kept, (2, 3), silent)
    assert silent.sent == []


def test_an_answer_kept_under_another_key_is_left_alone(
    store: SQLiteReviewerAnswerStore,
    kept: KeptCoverObservations,
    capsys: pytest.CaptureFixture[str],
) -> None:
    other = _main_set_answer(store, (1, 2, 3), model="synthetic/other-vision")
    capsys.readouterr()
    asked = _Reviewer()
    _observe(kept, (1, 2, 3), asked)
    assert [len(sent) for sent in asked.sent] == [3]
    assert other in _rows(store)
    assert capsys.readouterr().err == ""


def test_the_set_answer_kept_last_is_used_and_a_tie_takes_the_larger_key(
    store: SQLiteReviewerAnswerStore,
) -> None:
    older = _main_set_answer(store, (1, 2), variant=1)
    newer = _main_set_answer(store, (1, 3), variant=2)
    store._connection.execute(
        "UPDATE reviewer_answers SET stored_at_us=? WHERE key=?", (1, older)
    )
    store._connection.execute(
        "UPDATE reviewer_answers SET stored_at_us=? WHERE key=?", (2, newer)
    )
    digest = _digest(1)
    report = _observe(KeptCoverObservations(store), (1,), _Reviewer())
    row = _by_picture(report, (1,))[digest]
    assert {name: row[name] for name, _values in TAXONOMY} == _labels(digest, 2)

    store._connection.execute(
        "DELETE FROM reviewer_answers WHERE key=?", (_picture_key(1),)
    )
    store._connection.execute("UPDATE reviewer_answers SET stored_at_us=3")
    report = _observe(KeptCoverObservations(store), (1,), _Reviewer())
    row = _by_picture(report, (1,))[digest]
    assert {name: row[name] for name, _values in TAXONOMY} == _labels(
        digest, 1 if older > newer else 2
    )


def _plant(store: SQLiteReviewerAnswerStore, picture: int, change: str) -> str:
    """Rewrite one picture's kept answer as `change` says; returns its key."""
    key = _picture_key(picture)
    value = json.loads(store.get("cover_observation", key) or "")
    observations = value["observations"]
    if change == "absent_picture":
        observations[0]["candidate_reference"] = "f" * 64
    elif change == "missing_picture":
        observations.pop()
    elif change == "extra_picture":
        observations.append({**observations[0], "candidate_reference": "f" * 64})
    elif change == "unhashable_reference":
        observations[0]["candidate_reference"] = ["f" * 64]
    elif change == "wrong_label":
        observations[0]["placeholder"] = "planted label"
    else:
        value = {"planted": True}
    store.put("cover_observation", key, canonical_json(value))
    return key


@pytest.mark.parametrize(
    "change",
    (
        "absent_picture",
        "missing_picture",
        "extra_picture",
        "unhashable_reference",
        "wrong_label",
        "shape",
    ),
)
def test_one_refused_observation_asks_for_its_picture_only(
    store: SQLiteReviewerAnswerStore,
    kept: KeptCoverObservations,
    change: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _observe(kept, (1, 2, 3), _Reviewer())
    key = _plant(store, 2, change)
    capsys.readouterr()
    asked = _Reviewer()
    _observe(kept, (1, 2, 3), asked, title="Another synthetic title")
    assert asked.sent == [(_digest(2),)]
    captured = capsys.readouterr().err
    assert "planted" not in captured
    assert _events(captured) == [_REFUSED]
    # The live answer was kept in its place, and is used next time.
    assert "planted" not in (store.get("cover_observation", key) or "planted")
    silent = _Reviewer()
    _observe(kept, (1, 2, 3), silent, title="A third synthetic title")
    assert silent.sent == []


def test_a_refused_observation_is_asked_again_though_a_set_answer_names_it(
    store: SQLiteReviewerAnswerStore, kept: KeptCoverObservations
) -> None:
    _main_set_answer(store, (1, 2))
    _observe(kept, (1, 2), _Reviewer())
    _plant(store, 2, "wrong_label")
    asked = _Reviewer()
    _observe(KeptCoverObservations(store), (1, 2), asked)
    assert asked.sent == [(_digest(2),)]


def test_a_refused_set_answer_is_deleted_and_no_older_one_is_tried(
    store: SQLiteReviewerAnswerStore,
    kept: KeptCoverObservations,
    capsys: pytest.CaptureFixture[str],
) -> None:
    older = _main_set_answer(store, (1, 2))
    refused = _main_set_answer(
        store, (1, 2, 3), labels={**_labels("0" * 64), "placeholder": "planted"}
    )
    store._connection.execute(
        "UPDATE reviewer_answers SET stored_at_us=1 WHERE key=?", (older,)
    )
    capsys.readouterr()
    asked = _Reviewer()
    _observe(kept, (1, 2, 3), asked)
    assert [len(sent) for sent in asked.sent] == [3]
    captured = capsys.readouterr().err
    assert "planted" not in captured
    assert _events(captured) == [_REFUSED]
    assert refused not in _rows(store)
    assert older in _rows(store)


@pytest.mark.parametrize("failure", ("raises", "unreadable"))
def test_a_failed_request_keeps_nothing(
    store: SQLiteReviewerAnswerStore, kept: KeptCoverObservations, failure: str
) -> None:
    # One picture has its own answer and one is described only for a set.
    _main_set_answer(store, (2, 4))
    _observe(kept, (1,), _Reviewer())
    rows = store._connection.execute(
        "SELECT key,payload_digest,stored_at_us FROM reviewer_answers ORDER BY key"
    ).fetchall()
    failing = _Reviewer(fails=failure == "raises")
    if failure == "unreadable":
        failing.__class__ = type(
            "_Unreadable", (_Reviewer,), {"__call__": lambda *_args: "{}"}
        )
    with pytest.raises(Exception):  # noqa: B017  # reason: a raising reviewer and an unreadable reply fail differently
        _observe(kept, (1, 2, 3), failing)
    assert (
        store._connection.execute(
            "SELECT key,payload_digest,stored_at_us FROM reviewer_answers ORDER BY key"
        ).fetchall()
        == rows
    )


def test_set_answers_are_read_once_per_reviewer(
    store: SQLiteReviewerAnswerStore,
) -> None:
    counting = _Counting(store)
    kept = KeptCoverObservations(counting)
    _observe(kept, (1, 2), _Reviewer())
    # An empty read is remembered, and pictures with answers read nothing.
    assert counting.scans == 1
    _observe(kept, (3, 4), _Reviewer())
    _observe(kept, (1, 2), _Reviewer())
    assert counting.scans == 1
    _observe(kept, (1, 2), _Reviewer(), model="synthetic/other-vision")
    assert counting.scans == 2
    _observe(kept, (5,), _Reviewer())
    assert counting.scans == 2

    fresh = _Counting(store)
    _observe(KeptCoverObservations(fresh), (1, 2), _Reviewer())
    assert fresh.scans == 0


# Two works prepared at once (#3016).


class _Turns(threading.Condition):
    """The store's turns, saying when a caller starts to wait for one."""

    def __init__(self) -> None:
        super().__init__()
        self.waited = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        self.waited.set()
        return super().wait(timeout)


@pytest.fixture
def turns(kept: KeptCoverObservations) -> _Turns:
    kept._asked = _Turns()
    return kept._asked


class _Held(_Reviewer):
    """A reviewer whose first request is answered only when `release` is set."""

    def __init__(self, *, fails: bool = False) -> None:
        super().__init__(fails=fails)
        self.asked = threading.Event()
        self.release = threading.Event()

    def __call__(self, *request: Any) -> str:
        self.asked.set()
        assert self.release.wait(10)
        return super().__call__(*request)


@pytest.mark.parametrize("reviewer", ["same", "other_model"])
def test_a_picture_being_asked_about_is_not_asked_again(
    kept: KeptCoverObservations, turns: _Turns, reviewer: str
) -> None:
    first, second = _Held(), _Reviewer()
    model = _MODEL if reviewer == "same" else "synthetic/other-vision"
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(_observe, kept, (1, 2), first)
        assert first.asked.wait(10)
        two = pool.submit(_observe, kept, (2, 3), second, title="Other", model=model)
        if reviewer == "same":
            assert turns.waited.wait(10)
            assert second.sent == []
        else:
            # Another reviewer's answer would not serve, so it asks at once.
            two.result(10)
        first.release.set()
        assert one.result(10) == _live((1, 2))
        assert two.result(10)["observations"] == _live((2, 3), "Other")["observations"]
    assert [set(sent) for sent in first.sent] == [{_digest(1), _digest(2)}]
    assert [set(sent) for sent in second.sent] == [
        {_digest(3)} if reviewer == "same" else {_digest(2), _digest(3)}
    ]
    assert not kept._asking


def test_works_with_other_pictures_are_asked_about_together(
    store: SQLiteReviewerAnswerStore,
) -> None:
    """A work whose pictures are kept waits for nobody either, also where the
    answer is a whole set's and not yet kept for its picture."""
    set_key = _main_set_answer(store, (6, 7))
    kept = KeptCoverObservations(store)
    _observe(kept, (5,), _Reviewer())
    first, second, third = _Held(), _Reviewer(), _Reviewer()
    with ThreadPoolExecutor(1) as pool:
        # 5 and 6 are kept, so this request holds the turn for 1 and 2 only.
        one = pool.submit(_observe, kept, (1, 2, 5, 6), first)
        assert first.asked.wait(10)
        _observe(kept, (3, 4), second)
        assert set_key in _rows(store)
        assert _picture_key(6) not in _rows(store)
        _observe(kept, (5,), third)
        _observe(kept, (6,), third)
        first.release.set()
        one.result(10)
    assert [len(sent) for sent in first.sent] == [2]
    assert [len(sent) for sent in second.sent] == [2]
    assert third.sent == []


@pytest.mark.parametrize("ending", [RuntimeError, SystemExit], ids=["fails", "stops"])
def test_the_next_work_asks_when_the_first_request_ends_without_an_answer(
    kept: KeptCoverObservations, turns: _Turns, ending: type[BaseException]
) -> None:
    class _Ending(_Held):
        def __call__(self, *request: Any) -> str:
            super().__call__(*request)
            raise ending

    first, second = _Ending(), _Reviewer()
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(_observe, kept, (1, 2), first)
        assert first.asked.wait(10)
        two = pool.submit(_observe, kept, (1, 2), second)
        assert turns.waited.wait(10)
        first.release.set()
        with pytest.raises(ending):
            one.result(10)
        assert two.result(10) == _live((1, 2))
    assert [len(sent) for sent in second.sent] == [2]
    assert not kept._asking


def test_a_retry_asks_about_every_picture_without_waiting(
    kept: KeptCoverObservations,
) -> None:
    """Retry visual review keeps nothing, so it takes no turn."""
    first, retry = _Held(), _Reviewer()
    packet, images = _packet("A synthetic title", (1, 2))
    with ThreadPoolExecutor(1) as pool:
        one = pool.submit(_observe, kept, (1, 2), first)
        assert first.asked.wait(10)
        observe_cover_packet(_PROFILE, packet, images, retry)
        first.release.set()
        one.result(10)
    assert [len(sent) for sent in retry.sent] == [2]
