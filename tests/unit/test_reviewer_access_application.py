from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError

from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
    ReviewerAccessStoreError,
)
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterAccountStatus
from mechanical_librarian.application.review_pipeline import ReviewPipelineError
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
    ReviewerAccessView,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterFailure,
    OpenRouterReviewerError,
)
from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    CodexTaskSelection,
    OpenRouterTaskSelection,
    ReviewerAccessDocument,
)


@dataclass
class _OpenRouter:
    key: str
    model: str
    calls: list[tuple[str, str]]
    fail: bool = False

    def probe(self):
        self.calls.append(("probe", self.model))
        if self.fail:
            raise RuntimeError("typed provider failure")
        return OpenRouterAccountStatus(
            tier="free",
            model=self.model,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
        )

    def run(self, *_args):
        self.calls.append(("run", self.model))
        if self.fail:
            raise RuntimeError("typed provider failure")
        return "{}"

    def probe_description(self):
        from dataclasses import replace

        return replace(
            self.probe(),
            observed_at=1,
            prompt_price="0.000001",
            completion_price="0.000002",
            request_price="0",
        )

    def run_description(self, *args):
        return self.run(*args)

    def run_taste_build(self, *_args):
        self.calls.append(("taste", self.model))
        raise RuntimeError("typed provider failure")

    def run_taste_judge(self, *_args):
        self.calls.append(("judge", self.model))
        raise RuntimeError("typed provider failure")

    def close(self):
        self.calls.append(("close", self.model))


def _operations(
    *, openrouter_fail: bool = False
) -> tuple[ReviewerAccessOperations, list[tuple[str, str]]]:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    from mechanical_librarian.adapters.persistence.schema import _create_schema

    _create_schema(connection)
    openrouter_calls: list[tuple[str, str]] = []
    operations = ReviewerAccessOperations(
        ReviewerAccessStore(connection),
        openrouter_factory=lambda key, model: _OpenRouter(
            key, model, openrouter_calls, openrouter_fail
        ),
    )
    return operations, openrouter_calls


def test_unconfigured_dispatch_constructs_no_engine() -> None:
    operations, openrouter = _operations()
    with pytest.raises(ReviewerAccessApplicationError, match="not_configured"):
        operations.dispatch_cover_observation()
    assert openrouter == []


def test_openrouter_configuration_validates_then_atomically_maps_without_disclosure() -> (
    None
):
    operations, calls = _operations()
    view = operations.configure_openrouter(
        expected_revision=1,
        api_key="secret-key",
        model="dots-studio/dots-3-note-preview:free",
    )
    assert view.mapping is not None
    assert view.openrouter_key_configured is True
    assert "secret-key" not in view.model_dump_json()
    assert calls.count(("probe", "dots-studio/dots-3-note-preview:free")) == 1


@pytest.mark.parametrize(
    "code",
    (
        "rate_limited",
        "response_too_large",
        "timed_out",
        "data_policy_refused",
        "image_limit_exceeded",
    ),
)
def test_ordinary_read_does_not_probe_but_explicit_refresh_maps_typed_failure(
    code: str,
) -> None:
    operations, calls = _operations()
    operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    )
    calls.clear()
    assert operations.read().openrouter.state == "configured"
    assert calls == []

    class _Refused(_OpenRouter):
        def probe(self):
            raise OpenRouterReviewerError(cast("OpenRouterFailure", code))

    operations._openrouter_factory = lambda key, model: _Refused(key, model, calls)
    refreshed = operations.refresh_openrouter()
    assert refreshed.openrouter.state == code
    assert refreshed.openrouter.reason == code


@pytest.mark.parametrize(
    ("provider_code", "public_code"),
    (
        ("invalid_key", "invalid_key"),
        ("quota_exhausted", "quota_exhausted"),
        ("rate_limited", "rate_limited"),
        ("model_unavailable", "model_unavailable"),
        ("model_text_only", "model_text_only"),
        ("malformed_response", "malformed_response"),
        ("unreachable", "unreachable"),
        ("transport", "unreachable"),
        ("response_too_large", "response_too_large"),
        ("timed_out", "timed_out"),
        ("data_policy_refused", "data_policy_refused"),
        ("image_limit_exceeded", "image_limit_exceeded"),
    ),
)
def test_configuration_preserves_closed_value_free_provider_failure(
    provider_code: str, public_code: str
) -> None:
    operations, calls = _operations()

    class _Refused(_OpenRouter):
        def probe(self):
            raise OpenRouterReviewerError(cast("OpenRouterFailure", provider_code))

    operations._openrouter_factory = lambda key, model: _Refused(key, model, calls)
    with pytest.raises(ReviewerAccessApplicationError) as caught:
        operations.configure_openrouter(
            expected_revision=1, api_key="secret-key", model="example/vision"
        )
    assert caught.value.code == public_code
    assert "secret-key" not in str(caught.value)
    # Every probe failure, `unreachable` and `timed_out` included, is refused
    # before the write, so the browser may report it as nothing saved.
    document, key = operations._repository.snapshot()
    assert (document.revision, key) == (1, None)


def _stored_codex(
    operations: ReviewerAccessOperations,
    tasks: tuple[str, ...] = (
        "cover_observation",
        "description_rewrite",
        "cover_taste_build",
        "cover_taste_judge",
    ),
    key: str | None = "secret-key",
) -> ReviewerAccessDocument:
    """Save a reviewer-access-v6 document, as a build that offered Codex
    wrote it, with Codex selected for each of ``tasks``."""
    store = cast("ReviewerAccessStore", operations._repository)
    current, _key = store.snapshot()
    document = ReviewerAccessDocument.model_validate(
        {
            **current.model_dump(),
            "revision": current.revision + 1,
            **{task: CodexTaskSelection(engine="codex") for task in tasks},
        }
    )
    store.replace(document, current.revision, openrouter_key=key)
    return document


def test_failed_openrouter_dispatch_never_falls_back_to_codex() -> None:
    operations, _openrouter = _operations()
    saved = _stored_codex(operations, ("description_rewrite",))
    operations.configure_openrouter(
        expected_revision=saved.revision,
        api_key="secret-key",
        model="example/vision",
    )
    operations._openrouter_factory = lambda key, model: _OpenRouter(
        key, model, [], True
    )
    dispatch = operations.dispatch_cover_observation()
    with pytest.raises(RuntimeError, match="provider failure"):
        dispatch.runner(b"profile", b"instruction", b"packet", b"schema", ())
    with pytest.raises(ReviewerAccessApplicationError, match="not_configured"):
        operations.dispatch_description_rewrite()


def test_a_stored_codex_selection_is_off_in_every_task_it_is_read() -> None:
    """A Codex choice saved before Codex was removed reads as no reviewer for
    every task, and nothing on the read path rewrites it (#2056 A2)."""
    operations, calls = _operations()
    saved = _stored_codex(operations)
    view = operations.read()
    assert view.revision == saved.revision
    assert view.mapping is None
    assert view.description_mapping is None
    assert view.taste_mapping is None
    assert view.judge_mapping is None
    assert view.openrouter_key_configured is True
    assert view.openrouter.reason == "not_selected"
    for dispatch in (
        operations.dispatch_cover_observation,
        operations.dispatch_description_rewrite,
        operations.open_taste_build,
        operations.open_taste_judge,
    ):
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            dispatch()
        assert refused.value.code == "not_configured"
    assert operations.current_cover_observation_identity() is None
    assert operations.current_description_rewrite_identity() is None
    assert operations.current_taste_build_model() is None
    assert operations.current_taste_judge_model() is None
    assert calls == []
    document, key = operations._repository.snapshot()
    assert document == saved and key == "secret-key"


@pytest.mark.parametrize(
    "task",
    (
        "cover_observation",
        "description_rewrite",
        "cover_taste_build",
        "cover_taste_judge",
    ),
)
def test_one_stored_codex_task_leaves_the_others_on_openrouter(task: str) -> None:
    operations, _calls = _operations()
    revision = 1
    for configured in (
        "cover_observation",
        "description_rewrite",
        "cover_taste_build",
        "cover_taste_judge",
    ):
        if configured == "cover_taste_build":
            operations.test_taste_model("secret-key", "example/taste")
        elif configured == "cover_taste_judge":
            operations.test_taste_model("secret-key", "example/judge")
        revision = operations.configure_openrouter(
            expected_revision=revision,
            api_key="secret-key",
            model={
                "cover_observation": "example/cover",
                "description_rewrite": "example/text",
                "cover_taste_build": "example/taste",
                "cover_taste_judge": "example/judge",
            }[configured],
            task=configured,
        ).revision
    store = cast("ReviewerAccessStore", operations._repository)
    current, _key = store.snapshot()
    metadata = {
        "cover_observation": "cover_metadata",
        "description_rewrite": "description_metadata",
        "cover_taste_build": "taste_metadata",
        "cover_taste_judge": "judge_metadata",
    }[task]
    store.replace(
        ReviewerAccessDocument.model_validate(
            {
                **current.model_dump(),
                "revision": current.revision + 1,
                task: CodexTaskSelection(engine="codex"),
                metadata: None,
            }
        ),
        current.revision,
    )
    view = operations.read()
    mappings = {
        "cover_observation": view.mapping,
        "description_rewrite": view.description_mapping,
        "cover_taste_build": view.taste_mapping,
        "cover_taste_judge": view.judge_mapping,
    }
    assert mappings.pop(task) is None
    assert all(
        isinstance(mapping, OpenRouterTaskSelection) for mapping in mappings.values()
    )
    assert (operations.current_cover_observation_identity() is None) == (
        task == "cover_observation"
    )
    assert (operations.current_description_rewrite_identity() is None) == (
        task == "description_rewrite"
    )
    assert (operations.current_taste_build_model() is None) == (
        task == "cover_taste_build"
    )
    assert (operations.current_taste_judge_model() is None) == (
        task == "cover_taste_judge"
    )


def test_the_frozen_ledger_fixture_reads_its_codex_description_as_off(
    tmp_path,
) -> None:
    """The v1 ledger fixture saved Codex for descriptions beside OpenRouter
    for cover review and the taste profile (#2056 A2 dry proof)."""
    import shutil

    from tests.support.ledger_fixture import FIXTURE

    copy = tmp_path / "application.sqlite3"
    shutil.copyfile(FIXTURE, copy)
    connection = sqlite3.connect(copy, isolation_level=None)
    try:
        store = ReviewerAccessStore(connection)
        stored, _key = store.snapshot()
        assert stored.schema_version == REVIEWER_ACCESS_SCHEMA
        assert stored.description_rewrite == CodexTaskSelection(engine="codex")

        def no_transport(*_args: object) -> object:
            raise AssertionError("reading reviewer access opens no transport")

        operations = ReviewerAccessOperations(
            store, openrouter_factory=cast("Any", no_transport)
        )
        view = operations.read()
        assert view.description_mapping is None
        assert view.mapping == OpenRouterTaskSelection(
            engine="openrouter", model="provider/model"
        )
        assert view.taste_mapping == OpenRouterTaskSelection(
            engine="openrouter", model="example/vision"
        )
        assert view.openrouter_key_configured is True
        assert operations.current_description_rewrite_identity() is None
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            operations.dispatch_description_rewrite()
        assert refused.value.code == "not_configured"
        assert store.snapshot() == (stored, _key)
    finally:
        connection.close()


def test_writes_carry_stored_codex_verbatim_and_never_create_it() -> None:
    """Every write keeps another task's stored Codex choice as it is; no write
    makes a task Codex (#2056 A3). Turning it off is unit 3's v7."""
    operations, _calls = _operations()
    codex = CodexTaskSelection(engine="codex")
    saved = _stored_codex(
        operations, ("description_rewrite", "cover_taste_build", "cover_taste_judge")
    )

    def stored() -> ReviewerAccessDocument:
        return operations._repository.snapshot()[0]

    cover = operations.configure_openrouter(
        expected_revision=saved.revision, api_key="secret-key", model="example/a"
    )
    assert stored().cover_observation == OpenRouterTaskSelection(
        engine="openrouter", model="example/a"
    )
    revision = operations.refresh_openrouter().revision
    revision = operations.select_none(expected_revision=revision).revision
    assert stored().cover_observation is None
    revision = operations.configure_openrouter(
        expected_revision=revision, api_key="secret-key", model="example/b"
    ).revision
    revision = operations.clear_openrouter(expected_revision=revision).revision
    after = stored()
    assert after.cover_observation is None
    assert (
        after.description_rewrite,
        after.cover_taste_build,
        after.cover_taste_judge,
    ) == (codex, codex, codex)
    described = operations.configure_openrouter(
        expected_revision=revision,
        api_key="secret-key",
        model="example/text",
        task="description_rewrite",
    )
    assert stored().description_rewrite == OpenRouterTaskSelection(
        engine="openrouter", model="example/text"
    )
    revision = operations.select_none(
        expected_revision=described.revision, task="cover_taste_build"
    ).revision
    assert stored().cover_taste_build is None
    assert stored().cover_taste_judge == codex
    assert cover.revision < revision
    final = stored()
    assert not any(
        isinstance(selection, CodexTaskSelection)
        for selection in (
            final.cover_observation,
            final.description_rewrite,
            final.cover_taste_build,
        )
    )


def test_clearing_openrouter_is_immediate_and_removes_its_mapping() -> None:
    operations, _openrouter = _operations()
    operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    )
    view = operations.clear_openrouter(expected_revision=2)
    assert view.mapping is None
    assert view.openrouter_key_configured is False
    with pytest.raises(ReviewerAccessApplicationError):
        operations.dispatch_cover_observation()


def test_a_b_a_replacement_cannot_make_captured_dispatch_current_again() -> None:
    operations, _openrouter = _operations()
    operations.configure_openrouter(
        expected_revision=1, api_key="key-a", model="example/model-a"
    )
    captured = operations.dispatch_cover_observation()
    assert captured.access_revision == 2
    operations.configure_openrouter(
        expected_revision=2, api_key="key-b", model="example/model-b"
    )
    operations.configure_openrouter(
        expected_revision=3, api_key="key-a-new", model="example/model-a"
    )
    assert captured.model == "example/model-a"
    assert operations.revision_is_current(captured.access_revision) is False
    assert operations.current_cover_observation_identity()[:3] == (
        4,
        "openrouter",
        "example/model-a",
    )


def test_runner_construction_failure_preserves_selected_identity() -> None:
    operations, _openrouter = _operations()
    operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/model"
    )
    operations._openrouter_factory = lambda _key, _model: (_ for _ in ()).throw(
        RuntimeError("private provider detail")
    )

    with pytest.raises(ReviewerAccessApplicationError) as caught:
        operations.dispatch_cover_observation()

    assert caught.value.code == "unreachable"
    assert caught.value.identity is not None
    assert caught.value.identity[:3] == (2, "openrouter", "example/model")
    assert "private provider detail" not in str(caught.value)


def test_description_and_cover_models_preserve_siblings_and_reject_old_shared_snapshot():
    operations, calls = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="first-secret", model="example/cover-a"
    )
    disclosed = operations.test_description_model("first-secret", "example/text-b")
    assert disclosed.model == "example/text-b"
    assert operations.read().revision == cover.revision
    both = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="first-secret",
        model="example/text-b",
        task="description_rewrite",
    )
    assert isinstance(both.mapping, OpenRouterTaskSelection)
    assert both.mapping.model == "example/cover-a"
    assert isinstance(both.description_mapping, OpenRouterTaskSelection)
    assert both.description_mapping.model == "example/text-b"
    original = operations.current_description_rewrite_identity()
    assert original is not None
    dispatch = operations.dispatch_description_rewrite()
    assert dispatch.model == "example/text-b"
    dispatch.close()
    changed = operations.configure_openrouter(
        expected_revision=both.revision,
        api_key="replacement-secret",
        model="example/cover-c",
    )
    assert changed.description_mapping == both.description_mapping
    assert changed.description_metadata == both.description_metadata
    assert operations.current_description_rewrite_identity() != original
    assert not operations._repository.revision_is_current(original[0])
    restored = operations.configure_openrouter(
        expected_revision=changed.revision,
        api_key="first-secret",
        model="example/cover-a",
    )
    assert restored.description_mapping == both.description_mapping
    assert operations.current_description_rewrite_identity() != original
    cleared = operations.clear_openrouter(expected_revision=restored.revision)
    assert cleared.mapping is None
    assert cleared.description_mapping is None
    assert cleared.description_metadata is None
    assert not any(kind == "run" for kind, _ in calls)


def test_description_deselection_discards_prices_but_preserves_cover():
    operations, _ = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="secret", model="example/a"
    )
    both = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="secret",
        model="example/b",
        task="description_rewrite",
    )
    saved = operations.select_none(
        expected_revision=both.revision, task="description_rewrite"
    )
    assert saved.mapping == cover.mapping
    assert saved.description_metadata is None
    cleared = operations.clear_openrouter(expected_revision=saved.revision)
    assert cleared.mapping is None
    assert cleared.description_mapping == saved.description_mapping
    assert cleared.description_metadata is None


@pytest.mark.parametrize("missing_price", ["prompt_price", "completion_price"])
def test_missing_description_prices_do_not_disable_cover_and_refresh_recovers(
    missing_price,
):
    from dataclasses import replace

    operations, calls = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="secret", model="example/a"
    )
    both = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="secret",
        model="example/b",
        task="description_rewrite",
    )
    factory = operations._openrouter_factory

    class MissingPrices(_OpenRouter):
        def probe_description(self):
            return replace(super().probe_description(), **{missing_price: None})

    operations._openrouter_factory = lambda key, model: MissingPrices(key, model, calls)
    with pytest.raises(ReviewerAccessApplicationError, match="model_unavailable"):
        operations.configure_openrouter(
            expected_revision=both.revision,
            api_key="replacement-secret",
            model="example/b",
            task="description_rewrite",
        )
    assert operations.read().revision == both.revision
    assert operations.read().description_metadata == both.description_metadata
    assert operations._repository.openrouter_key() == "secret"
    unavailable = operations.refresh_openrouter("description_rewrite")
    assert unavailable.mapping == both.mapping
    assert unavailable.description_mapping == both.description_mapping
    assert unavailable.description_metadata is None
    assert unavailable.description is not None
    assert unavailable.description.state == "model_unavailable"
    assert unavailable.model_dump()["description"]["reason"] == "model_unavailable"
    current = operations.read()
    assert current.description is not None
    assert current.description.state == "model_unavailable"
    assert current.model_dump()["description"]["reason"] == "model_unavailable"
    with pytest.raises(ReviewerAccessApplicationError, match="model_unavailable"):
        operations.dispatch_description_rewrite()
    cover_dispatch = operations.dispatch_cover_observation()
    assert cover_dispatch.model == "example/a"
    cover_dispatch.close()
    operations._openrouter_factory = factory
    recovered = operations.refresh_openrouter("description_rewrite")
    assert recovered.description is not None
    assert recovered.description.state == "usable"
    assert recovered.description_metadata is not None
    assert recovered.description_metadata.model == "example/b"
    assert recovered.mapping == both.mapping
    assert not any(kind == "run" for kind, _ in calls)


def test_description_setup_can_reuse_saved_shared_key_without_resubmitting_it():
    operations, _ = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="saved-secret", model="example/a"
    )
    assert operations.test_description_model("", "example/b").model == "example/b"
    both = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="",
        model="example/b",
        task="description_rewrite",
    )
    assert both.mapping == cover.mapping
    assert isinstance(both.description_mapping, OpenRouterTaskSelection)
    assert both.description_mapping.model == "example/b"
    assert operations._repository.openrouter_key() == "saved-secret"


def test_description_pending_cancellation_preserves_configured_cover_task(tmp_path):
    from tests.support.description_advice import DESCRIPTION_KEY, _prepared

    captured = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, _report, _decision, access, calls: (
            captured.append((access, calls))
        ),
    )
    access, calls = captured[0]
    cover = access.configure_openrouter(
        expected_revision=2, api_key=DESCRIPTION_KEY, model="example/cover"
    )
    disabled = access.select_none(
        expected_revision=cover.revision, task="description_rewrite"
    )
    assert disabled.mapping == cover.mapping
    store.consume_pending_if_unconfigured(binding.review_case_id)
    assert repository._connection.execute(
        "SELECT count(*) FROM description_preparation_pending"
    ).fetchone() == (0,)
    assert access.read().mapping == cover.mapping
    assert len(calls) == 1
    repository.close()


@pytest.mark.parametrize("task", ("cover_observation", "description_rewrite"))
def test_held_reviewer_observation_allows_foreground_and_refuses_obsolete_result(
    tmp_path, task
):
    import threading

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.adapters.persistence.reviewer_access import (
        ReviewerAccessStoreError,
    )
    from mechanical_librarian.application.operation_admission import OperationAdmission

    admission = OperationAdmission()
    repository = open_repository(
        tmp_path / "review.sqlite", cross_thread=True, admission=admission
    )
    operations, calls = _operations()
    operations._repository._connection.close()
    operations._repository = repository.reviewer_access_store()

    def local(call):
        with admission.enter(), repository.operation_lock:
            return call()

    operations.attach_serialization(local)
    entered = threading.Event()
    release = threading.Event()
    failures = []
    results = []
    thread = None
    try:
        original = operations._openrouter_factory
        assert (
            operations.configure_openrouter(
                expected_revision=1,
                api_key="synthetic-old",
                model="example/old",
                task=task,
            ).revision
            == 2
        )

        class Held(_OpenRouter):
            def probe(self):
                assert not admission.held
                assert not repository._connection.in_transaction
                entered.set()
                assert release.wait(5)
                return super().probe()

        operations._openrouter_factory = lambda key, model: (
            Held(key, model, calls) if model == "example/old" else original(key, model)
        )

        def refresh():
            try:
                with admission.classify("background"):
                    results.append(operations.refresh_openrouter(task))
            except BaseException as error:
                failures.append(error)

        thread = threading.Thread(target=refresh)
        thread.start()
        assert entered.wait(5)
        changed = operations.configure_openrouter(
            expected_revision=2, api_key="synthetic-new", model="example/new", task=task
        )
        assert changed.revision == 3
        repository.set_review_pipeline_paused(True, 100)
        assert repository.review_pipeline_paused()
        assert not release.is_set()
        release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert results == [] and len(failures) == 1
        if task == "description_rewrite":
            assert isinstance(failures[0], ReviewerAccessStoreError)
            assert str(failures[0]) == "reviewer access is stale"
        else:
            assert isinstance(failures[0], ReviewerAccessApplicationError)
            assert failures[0].code == "access_changed"
        document, key = repository.reviewer_access_store().snapshot()
        assert document.revision == 3 and key == "synthetic-new"
        assert getattr(document, task).model == "example/new"
    finally:
        release.set()
        if thread is not None:
            thread.join(5)
        repository.close()


@pytest.mark.parametrize("next_engine", [None, "clear"])
def test_cover_prices_persist_refresh_and_clear_without_changing_description(
    next_engine,
):
    from dataclasses import replace

    operations, calls = _operations()

    class Priced(_OpenRouter):
        def probe(self):
            return replace(
                super().probe(),
                prompt_price="0.000001",
                image_price="0",
                observed_at=123,
            )

    operations._openrouter_factory = lambda key, model: Priced(key, model, calls)
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="secret", model="example/cover"
    )
    assert cover.cover_metadata is not None
    assert cover.cover_metadata.model == "example/cover"
    assert operations.read().cover_metadata == cover.cover_metadata
    both = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="secret",
        model="example/text",
        task="description_rewrite",
    )
    refreshed = operations.refresh_openrouter()
    assert refreshed.revision == both.revision + 1
    assert refreshed.cover_metadata is not None
    assert refreshed.cover_metadata.observed_at == 123
    assert refreshed.cover_metadata.prompt_price == "0.000001"
    assert refreshed.cover_metadata.image_price == "0"
    assert refreshed.description_metadata == both.description_metadata

    class Refused(_OpenRouter):
        def probe(self):
            raise OpenRouterReviewerError("unreachable")

    operations._openrouter_factory = lambda key, model: Refused(key, model, calls)
    failed = operations.refresh_openrouter()
    assert failed.openrouter.state == "unreachable"
    assert failed.cover_metadata == refreshed.cover_metadata
    assert failed.revision == refreshed.revision
    result = (
        operations.clear_openrouter(expected_revision=failed.revision)
        if next_engine == "clear"
        else operations.select_none(expected_revision=failed.revision)
    )
    assert result.cover_metadata is None
    if next_engine != "clear":
        assert result.description_metadata == both.description_metadata
        assert result.description_mapping == both.description_mapping


def test_description_missing_required_price_precedes_stale_revision(monkeypatch):
    from dataclasses import replace

    operations, calls = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="secret", model="example/a"
    )

    class MissingPrice(_OpenRouter):
        def probe_description(self):
            return replace(super().probe_description(), prompt_price=None)

    class MissingFee(_OpenRouter):
        def probe_description(self):
            return replace(super().probe_description(), request_price=None)

    operations._openrouter_factory = lambda key, model: MissingPrice(key, model, calls)
    with monkeypatch.context() as stale:
        stale.setattr(
            operations._repository, "revision_is_current", lambda _revision: False
        )
        with pytest.raises(ReviewerAccessApplicationError, match="model_unavailable"):
            operations.test_description_model("", "example/b")
        operations._openrouter_factory = lambda key, model: MissingFee(
            key, model, calls
        )
        with pytest.raises(ReviewerAccessApplicationError, match="access_changed"):
            operations.test_description_model("", "example/b")
    assert operations.read().mapping == cover.mapping
    assert operations.read().description_mapping is None
    assert operations._repository.openrouter_key() == "secret"
    assert not any(kind == "run" for kind, _ in calls)


def test_description_model_without_request_fee_validates_saves_refreshes_and_dispatches():
    from dataclasses import replace

    operations, calls = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="secret", model="example/a"
    )

    class MissingFee(_OpenRouter):
        def probe_description(self):
            return replace(super().probe_description(), request_price=None)

    operations._openrouter_factory = lambda key, model: MissingFee(key, model, calls)
    disclosed = operations.test_description_model("", "example/b")
    assert disclosed.model == "example/b"
    assert disclosed.prompt_price == "0.000001"
    assert disclosed.completion_price == "0.000002"
    assert disclosed.request_price is None
    assert operations.read().revision == cover.revision
    saved = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="",
        model="example/b",
        task="description_rewrite",
    )
    assert saved.description_metadata == disclosed
    assert saved.description is not None
    assert saved.description.state == "usable"
    assert saved.mapping == cover.mapping
    assert saved.cover_metadata == cover.cover_metadata
    refreshed = operations.refresh_openrouter("description_rewrite")
    assert refreshed.description is not None
    assert refreshed.description.state == "usable"
    assert refreshed.description_metadata == disclosed
    assert refreshed.mapping == cover.mapping
    assert refreshed.cover_metadata == cover.cover_metadata
    dispatch = operations.dispatch_description_rewrite()
    assert dispatch.engine == "openrouter"
    assert dispatch.model == "example/b"
    dispatch.close()
    assert not any(kind == "run" for kind, _ in calls)


@pytest.mark.parametrize(
    "request_price",
    ["-1", "abc", "1000001", ""],
    ids=["negative", "malformed", "over_bound", "empty"],
)
def test_present_invalid_description_request_fee_is_refused_without_mutation(
    request_price,
):
    from dataclasses import replace

    operations, calls = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="secret", model="example/a"
    )
    before = operations.read()

    class InvalidFee(_OpenRouter):
        def probe_description(self):
            return replace(super().probe_description(), request_price=request_price)

    operations._openrouter_factory = lambda key, model: InvalidFee(key, model, calls)
    with pytest.raises(ValueError):
        operations.test_description_model("", "example/b")
    with pytest.raises(ValueError):
        operations.configure_openrouter(
            expected_revision=cover.revision,
            api_key="replacement-secret",
            model="example/b",
            task="description_rewrite",
        )
    after = operations.read()
    assert after.revision == before.revision
    assert after.description_metadata == before.description_metadata
    assert after.description_mapping is None
    assert operations._repository.openrouter_key() == "secret"
    assert not any(kind == "run" for kind, _ in calls)


def test_committed_openrouter_key_is_answered_when_the_later_revision_check_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operations, _calls = _operations()
    store = cast("ReviewerAccessStore", operations._repository)
    real_replace = store.replace

    def locked(_revision: int) -> bool:
        raise ReviewerAccessStoreError("reviewer access is unavailable")

    def replace_then_lock(*args, **kwargs):
        result = real_replace(*args, **kwargs)
        monkeypatch.setattr(store, "revision_is_current", locked)
        return result

    monkeypatch.setattr(store, "replace", replace_then_lock)

    view = operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    )

    document, key = store.snapshot()
    assert (document.revision, key) == (2, "secret-key")
    assert view.revision == 2
    assert view.openrouter_key_configured is True
    assert view.openrouter.state == "usable"


def _refusing_hook(operations: ReviewerAccessOperations) -> list[str]:
    calls: list[str] = []

    def changed() -> None:
        calls.append("changed")
        raise ReviewPipelineError("preparation_restart_required")

    operations.attach_changes(changed)
    return calls


def test_committed_openrouter_key_is_answered_when_the_change_hook_refuses() -> None:
    operations, _calls = _operations()
    hook = _refusing_hook(operations)

    view = operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    )

    document, key = operations._repository.snapshot()
    assert (document.revision, key) == (2, "secret-key")
    assert view.revision == 2
    assert hook == ["changed"]


@pytest.mark.parametrize("command", ("select_none", "clear_openrouter"))
def test_committed_reviewer_change_is_answered_when_the_change_hook_refuses(
    command: Literal["select_none", "clear_openrouter"],
) -> None:
    operations, _calls = _operations()
    operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    )
    hook = _refusing_hook(operations)

    view = getattr(operations, command)(expected_revision=2)

    document, key = operations._repository.snapshot()
    assert document.revision == view.revision == 3
    assert document.cover_observation is None
    assert view.mapping is None
    assert (key is None) is (command == "clear_openrouter")
    assert hook == ["changed"]


def _configured(operations: ReviewerAccessOperations) -> int:
    return operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    ).revision


def _description_configured(operations: ReviewerAccessOperations) -> int:
    return operations.configure_openrouter(
        expected_revision=_configured(operations),
        api_key="",
        model="example/description",
        task="description_rewrite",
    ).revision


_COMMITTED_COMMANDS: dict[
    str,
    tuple[
        Callable[[ReviewerAccessOperations], int],
        Callable[[ReviewerAccessOperations, int], ReviewerAccessView],
    ],
] = {
    "select_none": (
        _configured,
        lambda access, revision: access.select_none(expected_revision=revision),
    ),
    "clear_openrouter": (
        _configured,
        lambda access, revision: access.clear_openrouter(expected_revision=revision),
    ),
    "refresh_openrouter": (
        _configured,
        lambda access, _revision: access.refresh_openrouter(),
    ),
    "refresh_description": (
        _description_configured,
        lambda access, _revision: access.refresh_openrouter("description_rewrite"),
    ),
}


@pytest.mark.parametrize("command", tuple(_COMMITTED_COMMANDS))
def test_committed_reviewer_change_is_answered_when_the_later_revision_check_locks(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations, _calls = _operations()
    prepare, run = _COMMITTED_COMMANDS[command]
    revision = prepare(operations)
    store = cast("ReviewerAccessStore", operations._repository)
    real_replace = store.replace

    def locked(_revision: int) -> bool:
        raise ReviewerAccessStoreError("reviewer access is unavailable")

    def replace_then_lock(*args, **kwargs):
        result = real_replace(*args, **kwargs)
        monkeypatch.setattr(store, "revision_is_current", locked)
        return result

    monkeypatch.setattr(store, "replace", replace_then_lock)

    view = run(operations, revision)

    document, _key = store.snapshot()
    assert document.revision == view.revision == revision + 1


def test_refresh_keeps_saved_description_metadata_when_the_committed_status_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from mechanical_librarian.application import reviewer_access as module

    operations, calls = _operations()
    revision = _description_configured(operations)
    before = operations.read().description_metadata
    assert before is not None

    class LaterObservation(_OpenRouter):
        def probe_description(self):
            return replace(super().probe_description(), observed_at=2)

    operations._openrouter_factory = lambda key, model: LaterObservation(
        key, model, calls
    )
    real_status = module.ReviewerEngineStatus

    def status_failing_when_usable(**fields: object) -> object:
        if fields.get("state") == "usable":
            # A real pydantic refusal, raised only by the post-commit status.
            return real_status.model_validate({**fields, "engine": "unknown"})
        return real_status.model_validate(fields)

    monkeypatch.setattr(module, "ReviewerEngineStatus", status_failing_when_usable)

    with pytest.raises(ValidationError):
        operations.refresh_openrouter("description_rewrite")

    document, key = operations._repository.snapshot()
    assert key == "secret-key"
    assert document.revision == revision + 1
    assert document.description_metadata is not None
    assert document.description_metadata.observed_at == 2
    assert document.description_metadata.model == before.model


def test_taste_model_is_tested_selected_and_cleared_beside_cover_review():
    """The taste profile builder is a separate OpenRouter task (#1372 A1)."""
    operations, calls = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="saved-secret", model="example/a"
    )
    assert operations.current_taste_build_model() is None
    with pytest.raises(ReviewerAccessApplicationError) as missing:
        operations.open_taste_build()
    assert missing.value.code == "not_configured"
    tested = operations.test_taste_model("", "example/vision")
    assert tested.model == "example/vision"
    view = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="",
        model="example/vision",
        task="cover_taste_build",
    )
    assert view.mapping == cover.mapping
    assert view.taste_mapping == OpenRouterTaskSelection(
        engine="openrouter", model="example/vision"
    )
    assert view.taste_metadata is not None
    assert view.taste_metadata.model == "example/vision"
    assert view.taste_daily_requests == 8
    assert operations.current_taste_build_model() == "example/vision"
    model, profile, client = operations.open_taste_build()
    assert model == "example/vision"
    assert b"openrouter-taste-builder-profile-v1" in profile
    client.close()
    assert ("probe", "example/vision") in calls

    class DescriptionOnly(_OpenRouter):
        run_taste_build = None  # type: ignore[assignment]

    operations._openrouter_factory = lambda key, model: DescriptionOnly(
        key, model, calls
    )
    # A client that cannot run a taste build is closed and never returned.
    with pytest.raises(ReviewerAccessApplicationError) as unable:
        operations.open_taste_build()
    assert unable.value.code == "unreachable"
    assert calls[-1] == ("close", "example/vision")
    cleared = operations.clear_openrouter(expected_revision=view.revision)
    assert cleared.taste_mapping is None and cleared.taste_metadata is None
    assert operations.current_taste_build_model() is None


def test_continuing_without_a_taste_profile_clears_only_that_task():
    """The taste profile is a separate opt-in (#1372 S11): withdrawing it keeps
    cover review, description advice and the shared key."""
    operations, _ = _operations()
    revision = _description_configured(operations)
    before = operations.read()
    _, key = operations._repository.snapshot()
    taste = operations.configure_openrouter(
        expected_revision=revision,
        api_key="",
        model="example/vision",
        task="cover_taste_build",
    )
    assert taste.taste_mapping is not None
    without = operations.select_none(
        expected_revision=taste.revision, task="cover_taste_build"
    )
    assert without.taste_mapping is None and without.taste_metadata is None
    assert without.mapping == before.mapping
    assert without.description_mapping == before.description_mapping
    assert without.description_metadata == before.description_metadata
    assert without.openrouter_key_configured is True
    assert operations._repository.snapshot()[1] == key
    assert operations.current_taste_build_model() is None


def test_judge_model_is_tested_selected_opened_and_cleared_on_openrouter():
    """The taste judge is its own OpenRouter task beside the build (#1372 PR 4)."""
    operations, calls = _operations()
    cover = operations.configure_openrouter(
        expected_revision=1, api_key="saved-secret", model="example/a"
    )
    assert operations.current_taste_judge_model() is None
    with pytest.raises(ReviewerAccessApplicationError) as missing:
        operations.open_taste_judge()
    assert missing.value.code == "not_configured"
    tested = operations.test_taste_model("", "example/vision", "cover_taste_judge")
    assert tested.model == "example/vision"
    view = operations.configure_openrouter(
        expected_revision=cover.revision,
        api_key="",
        model="example/vision",
        task="cover_taste_judge",
    )
    assert view.taste_mapping is None
    assert view.judge_mapping == OpenRouterTaskSelection(
        engine="openrouter", model="example/vision"
    )
    assert view.judge_metadata is not None
    assert view.judge_recommendations == ("openai/gpt-6-luna",)
    assert operations.current_taste_judge_model() == "example/vision"
    assert operations.current_taste_build_model() is None
    engine, model, profile, client = operations.open_taste_judge()
    assert (engine, model) == ("openrouter", "example/vision")
    assert b"openrouter-taste-judge-profile-v1" in profile
    client.close()

    class BuildOnly(_OpenRouter):
        run_taste_judge = None  # type: ignore[assignment]

    operations._openrouter_factory = lambda key, model: BuildOnly(key, model, calls)
    with pytest.raises(ReviewerAccessApplicationError) as unable:
        operations.open_taste_judge()
    assert unable.value.code == "unreachable"
    assert calls[-1] == ("close", "example/vision")
    without = operations.select_none(
        expected_revision=view.revision, task="cover_taste_judge"
    )
    assert without.judge_mapping is None and without.judge_metadata is None
    assert without.mapping == view.mapping
    again = operations.configure_openrouter(
        expected_revision=without.revision,
        api_key="",
        model="example/vision",
        task="cover_taste_judge",
    )
    cleared = operations.clear_openrouter(expected_revision=again.revision)
    assert cleared.judge_mapping is None and cleared.judge_metadata is None
    assert operations.current_taste_judge_model() is None
