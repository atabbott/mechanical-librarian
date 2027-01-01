from __future__ import annotations

import sqlite3
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError

from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
    ReviewerAccessStoreError,
)
from mechanical_librarian.application.review_pipeline import ReviewPipelineError
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
    ReviewerAccessView,
    _profile_estimate,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterFailure,
    OpenRouterReviewerError,
    QuestionCharge,
)
from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    AnthropicTaskSelection,
    DescriptionModelMetadata,
    OpenAITaskSelection,
    OpenRouterTaskSelection,
    ReviewerAccessDocument,
)
from tests.support.cover_taste import judge_request
from tests.support.openrouter_answers import _taste_request
from tests.support.question_charges import charged
from tests.support.reviewer_access_doubles import _Lab, _OpenRouter

# OpenAI's key mark, split so that no fixture reads as a real key.
OPENAI_MARK = "T3Blbk" + "FJ"


def _openrouter_snapshot(repository: Any) -> tuple[ReviewerAccessDocument, str | None]:
    """The document and the OpenRouter key, from one snapshot."""
    document, keys = repository.snapshot()
    return document, keys.get("openrouter")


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
        "spend_limit_reached",
        "request_refused",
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
        ("spend_limit_reached", "spend_limit_reached"),
        ("request_refused", "request_refused"),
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
    document, key = _openrouter_snapshot(operations._repository)
    assert (document.revision, key) == (1, None)


def _lab_operations(
    fail: OpenRouterFailure | None = None,
) -> tuple[ReviewerAccessOperations, list[tuple[str, str, str]], list[str]]:
    """Operations over the real store with both factories faked; the third
    list holds each key a lab adapter was built with."""
    from mechanical_librarian.adapters.persistence.schema import _create_schema

    connection = sqlite3.connect(":memory:", isolation_level=None)
    _create_schema(connection)
    calls: list[tuple[str, str, str]] = []
    keys: list[str] = []

    def lab(engine: str, key: str, model: str) -> _Lab:
        keys.append(key)
        return _Lab(engine, key, model, calls, fail)

    operations = ReviewerAccessOperations(
        ReviewerAccessStore(connection),
        openrouter_factory=lambda key, model: _OpenRouter(key, model, []),
        lab_factory=cast("Any", lab),
    )
    return operations, calls, keys


def test_configuring_a_lab_checks_the_family_model_then_saves_key_and_choice() -> None:
    """One model lookup for the family's pinned model, then the task's
    selection and the key in one write; the key never appears in a view
    (ADR-0109 s2, s5)."""
    operations, calls, keys = _lab_operations()
    view = operations.configure_lab(
        "openai", 1, "lab-key", "gpt_luna", "description_rewrite"
    )
    assert calls == [
        ("check", "openai", "gpt-6-luna"),
        ("close", "openai", "gpt-6-luna"),
    ]
    assert keys == ["lab-key"]
    assert view.revision == 2
    assert view.keys_configured.model_dump() == {
        "anthropic": False,
        "openai": True,
        "openrouter": False,
    }
    assert view.mappings.description_rewrite == OpenAITaskSelection(
        engine="openai", family="gpt_luna"
    )
    assert "lab-key" not in view.model_dump_json()
    assert [family.model for family in view.families] == [
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5-5",
        "gpt-6-luna",
        "gpt-6.1-terra",
        "gpt-6.2-sol",
    ]
    document, stored = operations._repository.snapshot()
    assert stored == {"openai": "lab-key"}
    assert document.description_metadata is None
    # The OpenRouter view reads a lab task as no OpenRouter selection.
    assert operations.read().description_mapping is None
    # A second task on the same lab reuses the saved key when none is sent.
    view = operations.configure_lab("openai", 2, "", "gpt_sol", "cover_taste_build")
    assert keys == ["lab-key", "lab-key"]
    assert view.mappings.cover_taste_build == OpenAITaskSelection(
        engine="openai", family="gpt_sol"
    )


def test_a_lab_choice_replaces_an_openrouter_one_and_its_prices() -> None:
    operations, _calls, _keys = _lab_operations()
    revision = operations.configure_openrouter(
        expected_revision=1,
        api_key="secret-key",
        model="example/text",
        task="description_rewrite",
    ).revision
    view = operations.configure_lab(
        "anthropic", revision, "lab-key", "claude_haiku", "description_rewrite"
    )
    document, stored = operations._repository.snapshot()
    assert document.description_rewrite == AnthropicTaskSelection(
        engine="anthropic", family="claude_haiku"
    )
    assert document.description_metadata is None
    assert stored == {"anthropic": "lab-key", "openrouter": "secret-key"}
    assert view.keys_configured.openrouter is True


def test_lab_rejection_precedence_is_body_credential_revision_check_then_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid body or credential builds no adapter; a stale revision is
    refused before the key is checked, so a stale tab sends no key, even a
    bad one; a failed key check writes nothing; and a revision that changes
    during the check is the store's refusal at write (ADR-0109 s5, #2056)."""
    operations, calls, _keys = _lab_operations()
    for engine, family, task in (
        ("anthropic", "gpt_luna", "cover_observation"),
        ("openai", "claude_opus", "cover_observation"),
        ("openai", "gpt_luna", "cover_taste_suggest"),
    ):
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            operations.configure_lab(
                cast("Any", engine),
                7,
                "lab-key",
                cast("Any", family),
                cast("Any", task),
            )
        assert refused.value.code == "reviewer_access_invalid"
    for key in ("", " lab-key", "lab\nkey"):
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            operations.configure_lab("openai", 7, key, "gpt_luna", "cover_observation")
        assert refused.value.code == "reviewer_access_invalid"
    assert calls == []
    failing, failing_calls, failing_keys = _lab_operations("invalid_key")
    # Stale and a bad key: the stale refusal, with no adapter built.
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        failing.configure_lab("openai", 7, "lab-key", "gpt_luna", "cover_observation")
    assert refused.value.code == "access_changed"
    assert failing_calls == []
    assert failing_keys == []
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        failing.configure_lab("openai", 1, "lab-key", "gpt_luna", "cover_observation")
    assert refused.value.code == "invalid_key"
    assert [call[0] for call in failing_calls] == ["check", "close"]
    assert failing._repository.snapshot() == (
        ReviewerAccessDocument(schema_version=REVIEWER_ACCESS_SCHEMA, revision=1),
        {},
    )
    for code, public in (
        ("transport", "unreachable"),
        ("model_unavailable", "model_unavailable"),
        ("rate_limited", "rate_limited"),
        ("quota_exhausted", "quota_exhausted"),
        ("spend_limit_reached", "spend_limit_reached"),
        ("request_refused", "request_refused"),
    ):
        mapped, _, _ = _lab_operations(cast("OpenRouterFailure", code))
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            mapped.configure_lab(
                "anthropic", 1, "lab-key", "claude_opus", "cover_observation"
            )
        assert refused.value.code == public
    # A stale tab's key-only write is refused before any check too.
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.configure_lab("openai", 7, "lab-key")
    assert refused.value.code == "access_changed"
    assert calls == []
    _race_during_check(monkeypatch, operations)
    with pytest.raises(ReviewerAccessStoreError, match="stale"):
        operations.configure_lab(
            "openai", 1, "lab-key", "gpt_luna", "cover_observation"
        )
    assert [call[0] for call in calls] == ["check", "close"]
    assert operations._repository.snapshot()[1] == {}


def _race_during_check(
    monkeypatch: pytest.MonkeyPatch, operations: ReviewerAccessOperations
) -> None:
    """Another tab clears a lab while the key check runs, so the revision
    changes between the snapshot and the write."""
    check = operations._check_lab

    def check_then_change(*args: Any) -> None:
        check(*args)
        operations.clear_lab("anthropic", operations.read_labs().revision)

    monkeypatch.setattr(operations, "_check_lab", check_then_change)


def test_clearing_a_lab_forgets_its_key_and_turns_off_only_its_tasks() -> None:
    operations, _calls, _keys = _lab_operations()
    revision = operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    ).revision
    revision = operations.configure_lab(
        "openai", revision, "openai-key", "gpt_luna", "description_rewrite"
    ).revision
    revision = operations.configure_lab(
        "openai", revision, "", "gpt_sol", "cover_taste_judge"
    ).revision
    revision = operations.configure_lab(
        "anthropic", revision, "anthropic-key", "claude_sonnet", "cover_taste_build"
    ).revision
    view = operations.clear_lab("openai", revision)
    assert view.keys_configured.model_dump() == {
        "anthropic": True,
        "openai": False,
        "openrouter": True,
    }
    document, stored = operations._repository.snapshot()
    assert stored == {"anthropic": "anthropic-key", "openrouter": "secret-key"}
    assert document.description_rewrite is None
    assert document.cover_taste_judge is None
    assert document.cover_taste_build == AnthropicTaskSelection(
        engine="anthropic", family="claude_sonnet"
    )
    assert document.cover_observation == OpenRouterTaskSelection(
        engine="openrouter", model="example/vision"
    )
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.clear_lab(cast("Any", "openrouter"), view.revision)
    assert refused.value.code == "reviewer_access_invalid"
    with pytest.raises(ReviewerAccessStoreError, match="stale"):
        operations.clear_lab("anthropic", revision)


@pytest.mark.parametrize(
    ("engine", "family", "model"),
    (
        ("anthropic", "claude_haiku", "claude-haiku-5-5"),
        ("openai", "gpt_terra", "gpt-6.1-terra"),
    ),
)
def test_a_lab_task_dispatches_its_pinned_model_with_its_profile(
    engine: str, family: str, model: str
) -> None:
    """Dispatch, identity and taste open all resolve the family to the exact
    model ID provenance records, from one snapshot of mapping and key."""
    from mechanical_librarian.application.reviewer_contracts import lab_profile

    operations, calls, keys = _lab_operations()
    revision = 1
    for task in (
        "cover_observation",
        "description_rewrite",
        "cover_taste_build",
        "cover_taste_judge",
    ):
        revision = operations.configure_lab(
            cast("Any", engine),
            revision,
            "lab-key",
            cast("Any", family),
            cast("Any", task),
        ).revision
    calls.clear()
    cover = operations.dispatch_cover_observation()
    assert (cover.access_revision, cover.engine, cover.model) == (
        revision,
        engine,
        model,
    )
    assert cover.profile == lab_profile(cast("Any", engine), model, "cover_observation")
    assert cover.runner(cover.profile, b"i", b"p", b"s", ()) == "{}"
    described = operations.dispatch_description_rewrite()
    assert described.profile == lab_profile(
        cast("Any", engine), model, "description_rewrite"
    )
    assert described.runner(described.profile, b"i", b"p", b"s", ()) == "{}"
    assert [call[0] for call in calls] == ["run", "close", "describe", "close"]
    assert operations.current_cover_observation_identity() == (
        revision,
        engine,
        model,
        cover.profile,
    )
    assert operations.current_description_rewrite_identity() == (
        revision,
        engine,
        model,
        described.profile,
    )
    assert operations.current_taste_build_model() == model
    assert operations.current_taste_judge_model() == model
    built_model, built_profile, built = operations.open_taste_build()
    assert (built_model, built_profile) == (
        model,
        lab_profile(cast("Any", engine), model, "cover_taste_build"),
    )
    built.close()
    judged = operations.open_taste_judge()
    assert judged[:3] == (
        engine,
        model,
        lab_profile(cast("Any", engine), model, "cover_taste_judge"),
    )
    judged[3].close()
    assert set(keys) == {"lab-key"}


def test_a_lab_task_without_its_key_or_after_a_change_is_refused() -> None:
    operations, calls, _keys = _lab_operations()
    store = cast("ReviewerAccessStore", operations._repository)
    revision = operations.configure_lab(
        "anthropic", 1, "lab-key", "claude_opus", "cover_observation"
    ).revision
    revision = operations.configure_lab(
        "anthropic", revision, "", "claude_opus", "cover_taste_build"
    ).revision
    # A key row missing beside a lab mapping: the identity is answered with
    # the refusal, and no adapter is built.
    store._connection.execute("DELETE FROM reviewer_access_secrets")
    calls.clear()
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.dispatch_cover_observation()
    assert refused.value.code == "credential_unavailable"
    assert refused.value.identity is not None
    assert refused.value.identity[1:3] == ("anthropic", "claude-opus-5-5")
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.open_taste_build()
    assert refused.value.code == "credential_unavailable"
    assert operations.current_taste_build_model() is None
    assert calls == []
    store._connection.execute(
        "INSERT INTO reviewer_access_secrets VALUES('anthropic.api_key','lab-key')"
    )
    # A revision that moves while the adapter is built is refused and the
    # adapter closed.
    real = store.revision_is_current
    setattr(store, "revision_is_current", lambda _revision: False)  # noqa: B010
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.dispatch_cover_observation()
    assert refused.value.code == "access_changed"
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.open_taste_build()
    assert refused.value.code == "access_changed"
    assert [call[0] for call in calls] == ["close", "close"]
    setattr(store, "revision_is_current", real)  # noqa: B010
    assert operations.dispatch_cover_observation().access_revision == revision


def test_reading_labs_makes_no_network_call() -> None:
    def no_transport(*_args: object) -> object:
        raise AssertionError("reading reviewer access opens no transport")

    from mechanical_librarian.adapters.persistence.schema import _create_schema

    connection = sqlite3.connect(":memory:", isolation_level=None)
    _create_schema(connection)
    operations = ReviewerAccessOperations(
        ReviewerAccessStore(connection),
        openrouter_factory=cast("Any", no_transport),
        lab_factory=cast("Any", no_transport),
    )
    view = operations.read_labs()
    assert view.revision == 1
    assert view.mappings.model_dump() == {
        "cover_observation": None,
        "description_rewrite": None,
        "cover_taste_build": None,
        "cover_taste_judge": None,
    }
    assert len(view.families) == 6


def test_the_current_ledger_fixture_reads_its_lab_choices_without_transport(
    tmp_path,
) -> None:
    """The v2 ledger fixture holds a lab selection on each lab beside
    OpenRouter, and reads without any transport."""
    import shutil

    from tests.support.ledger_fixture import FIXTURE

    copy = tmp_path / "application.sqlite3"
    shutil.copyfile(FIXTURE, copy)
    connection = sqlite3.connect(copy, isolation_level=None)
    try:
        store = ReviewerAccessStore(connection)
        stored, keys = store.snapshot()
        assert stored.schema_version == REVIEWER_ACCESS_SCHEMA
        assert set(keys) == {"anthropic", "openai", "openrouter"}

        def no_transport(*_args: object) -> object:
            raise AssertionError("reading reviewer access opens no transport")

        operations = ReviewerAccessOperations(
            store,
            openrouter_factory=cast("Any", no_transport),
            lab_factory=cast("Any", no_transport),
        )
        labs = operations.read_labs()
        assert labs.mappings.description_rewrite == OpenAITaskSelection(
            engine="openai", family="gpt_luna"
        )
        assert labs.mappings.cover_taste_judge == AnthropicTaskSelection(
            engine="anthropic", family="claude_sonnet"
        )
        view = operations.read()
        assert view.mapping == OpenRouterTaskSelection(
            engine="openrouter", model="provider/model"
        )
        assert view.description_mapping is None
        assert store.snapshot() == (stored, keys)
    finally:
        connection.close()


def test_cover_observation_ready_names_the_revision_only_with_a_keyed_observer() -> (
    None
):
    """The cover reviewer is ready, at the access revision and on its
    service, only while a cover observer is selected and its engine's key is
    kept (#2289)."""
    operations, _calls, _keys = _lab_operations()
    assert operations.cover_observation_ready() is None
    revision = operations.configure_lab(
        "openai", 1, "openai-key", "gpt_luna", "description_rewrite"
    ).revision
    # A key for another task alone leaves no cover observer.
    assert operations.cover_observation_ready() is None
    revision = operations.configure_openrouter(
        expected_revision=revision, api_key="secret-key", model="example/vision"
    ).revision
    assert operations.cover_observation_ready() == (revision, "openrouter")
    revision = operations.configure_lab(
        "anthropic", revision, "anthropic-key", "claude_sonnet", "cover_observation"
    ).revision
    assert operations.cover_observation_ready() == (revision, "anthropic")
    revision = operations.clear_lab("anthropic", revision).revision
    assert operations.cover_observation_ready() is None
    revision = operations.configure_openrouter(
        expected_revision=revision, api_key="", model="example/vision"
    ).revision
    assert operations.cover_observation_ready() == (revision, "openrouter")
    operations.clear_openrouter(expected_revision=revision)
    assert operations.cover_observation_ready() is None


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
    assert _openrouter_snapshot(operations._repository)[1] == "secret"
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
    assert _openrouter_snapshot(operations._repository)[1] == "saved-secret"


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
        document, key = _openrouter_snapshot(repository.reviewer_access_store())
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
    assert _openrouter_snapshot(operations._repository)[1] == "secret"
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
    kept = DescriptionModelMetadata.model_validate(
        disclosed.model_dump(exclude={"estimate"})
    )
    assert saved.description_metadata == kept
    assert saved.description is not None
    assert saved.description.state == "usable"
    assert saved.mapping == cover.mapping
    assert saved.cover_metadata == cover.cover_metadata
    refreshed = operations.refresh_openrouter("description_rewrite")
    assert refreshed.description is not None
    assert refreshed.description.state == "usable"
    assert refreshed.description_metadata == kept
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
    assert _openrouter_snapshot(operations._repository)[1] == "secret"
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

    document, key = _openrouter_snapshot(store)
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

    document, key = _openrouter_snapshot(operations._repository)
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

    document, key = _openrouter_snapshot(operations._repository)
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

    document, key = _openrouter_snapshot(operations._repository)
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


@pytest.mark.parametrize(
    ("key", "engine"),
    (
        ("sk-ant-api03-synthetic", "anthropic"),
        ("sk-or-v1-synthetic", "openrouter"),
        (f"sk-proj-{OPENAI_MARK}synthetic", "openai"),
        (f"sk-svcacct-{OPENAI_MARK}synthetic", "openai"),
        (f"sk-{OPENAI_MARK}synthetic", "openai"),
        (f"sk-an-{OPENAI_MARK}synthetic", "openai"),
        # Other services issue sk- keys too; without OpenAI's mark none is
        # sent to OpenAI.
        ("sk-synthetic", None),
        ("sk-proj-synthetic", None),
        ("sk-an-synthetic", None),
        ("pk-synthetic", None),
        ("SK-ant-synthetic", None),
        (" sk-ant-synthetic", None),
        ("", None),
    ),
)
def test_setup_recognises_a_key_by_its_prefix_alone(
    key: str, engine: str | None
) -> None:
    """Anthropic before OpenRouter before an `sk-` key with OpenAI's mark;
    anything else is refused before an adapter is built (unit 4)."""
    from mechanical_librarian.application.reviewer_access import recognised_engine

    assert recognised_engine(key) == engine
    if engine is not None:
        return

    def never(*_args: object) -> object:
        raise AssertionError("an unrecognised key reaches no adapter")

    from mechanical_librarian.adapters.persistence.schema import _create_schema

    connection = sqlite3.connect(":memory:", isolation_level=None)
    _create_schema(connection)
    operations = ReviewerAccessOperations(
        ReviewerAccessStore(connection),
        openrouter_factory=cast("Any", never),
        lab_factory=cast("Any", never),
    )
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.configure_setup(expected_revision=1, api_key=key)
    assert refused.value.code == "key_unrecognised"
    assert operations._repository.snapshot() == (
        ReviewerAccessDocument(schema_version=REVIEWER_ACCESS_SCHEMA, revision=1),
        {},
    )


@pytest.mark.parametrize(
    ("key", "engine", "family", "model"),
    (
        ("sk-ant-synthetic", "anthropic", "claude_sonnet", "claude-sonnet-5-5"),
        (f"sk-proj-{OPENAI_MARK}synthetic", "openai", "gpt_luna", "gpt-6-luna"),
    ),
)
def test_setup_points_all_four_tasks_at_a_labs_preset_in_one_write(
    key: str, engine: str, family: str, model: str
) -> None:
    operations, calls, keys = _lab_operations()
    revision = operations.configure_openrouter(
        expected_revision=1, api_key="router-key", model="example/vision"
    ).revision
    view = operations.configure_setup(expected_revision=revision, api_key=key)
    assert calls == [("check", engine, model), ("close", engine, model)]
    assert keys == [key]
    assert view.revision == revision + 1
    selection = {"engine": engine, "family": family}
    assert view.mappings.model_dump() == dict.fromkeys(
        (
            "cover_observation",
            "description_rewrite",
            "cover_taste_build",
            "cover_taste_judge",
        ),
        selection,
    )
    document, stored = operations._repository.snapshot()
    assert document.cover_metadata is None
    assert stored == {engine: key, "openrouter": "router-key"}
    assert operations.setup_reviewer_state() == (revision + 1, True)


def test_setup_with_an_openrouter_key_probes_three_presets_then_writes_once() -> None:
    operations, calls = _operations()
    view = operations.configure_setup(expected_revision=1, api_key="sk-or-synthetic")
    assert [call for call in calls if call[0] == "probe"] == [
        ("probe", "openai/gpt-6-luna"),
        ("probe", "openai/gpt-6-luna"),
        ("probe", "anthropic/claude-sonnet-5.5"),
    ]
    assert view.revision == 2
    assert view.keys_configured.openrouter is True
    access = operations.read()
    luna = OpenRouterTaskSelection(engine="openrouter", model="openai/gpt-6-luna")
    assert access.mapping == access.description_mapping == access.judge_mapping == luna
    assert access.taste_mapping == OpenRouterTaskSelection(
        engine="openrouter", model="anthropic/claude-sonnet-5.5"
    )
    assert access.cover_metadata is not None
    assert access.description_metadata is not None
    assert access.taste_metadata is not None
    assert access.judge_metadata is not None


def test_setup_refusals_write_nothing_and_a_stale_tab_sends_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusal order: body, key_unrecognised, credential, a stale revision
    before any key check or probe, the check or probe, then a revision that
    changed during the check at write (#2056). Nothing is written."""
    failing, calls, keys = _lab_operations("invalid_key")
    # Stale and a bad key: the stale refusal, with no adapter built.
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        failing.configure_setup(expected_revision=9, api_key="sk-ant-synthetic")
    assert refused.value.code == "access_changed"
    assert calls == []
    assert keys == []
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        failing.configure_setup(expected_revision=1, api_key="sk-ant-synthetic")
    assert refused.value.code == "invalid_key"
    assert [call[0] for call in calls] == ["check", "close"]
    assert failing._repository.snapshot()[0].revision == 1
    for key in ("sk-ant-a b", "sk-or-\n"):
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            failing.configure_setup(expected_revision=1, api_key=key)
        assert refused.value.code == "reviewer_access_invalid"
    stale_router, stale_router_calls = _operations(openrouter_fail=True)
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        stale_router.configure_setup(expected_revision=9, api_key="sk-or-synthetic")
    assert refused.value.code == "access_changed"
    assert stale_router_calls == []
    operations, lab_calls, _keys = _lab_operations()
    _race_during_check(monkeypatch, operations)
    with pytest.raises(ReviewerAccessStoreError, match="stale"):
        operations.configure_setup(expected_revision=1, api_key="sk-ant-synthetic")
    assert [call[0] for call in lab_calls] == ["check", "close"]
    assert operations._repository.snapshot()[1] == {}
    router, router_calls = _operations(openrouter_fail=False)

    class _Refused(_OpenRouter):
        def probe(self):
            if self.model == "anthropic/claude-sonnet-5.5":
                raise OpenRouterReviewerError("model_unavailable")
            return super().probe()

    router._openrouter_factory = lambda key, model: _Refused(key, model, router_calls)
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        router.configure_setup(expected_revision=1, api_key="sk-or-synthetic")
    assert refused.value.code == "model_unavailable"
    assert router._repository.snapshot()[0].revision == 1


def test_setup_state_counts_any_task_on_any_engine() -> None:
    operations, _calls, _keys = _lab_operations()
    assert operations.setup_reviewer_state() == (1, False)
    operations.configure_lab("openai", 1, "lab-key", "gpt_terra", "cover_taste_judge")
    assert operations.setup_reviewer_state() == (2, True)


def test_a_lab_key_only_write_keeps_every_choice() -> None:
    operations, calls, keys = _lab_operations()
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.configure_lab("openai", 1, "lab-key", "gpt_luna")
    assert refused.value.code == "reviewer_access_invalid"
    with pytest.raises(ReviewerAccessApplicationError) as refused:
        operations.configure_lab("openai", 1, "lab-key", None, "cover_observation")
    assert refused.value.code == "reviewer_access_invalid"
    assert calls == []
    view = operations.configure_lab("anthropic", 1, "first-key")
    assert calls[0] == ("check", "anthropic", "claude-sonnet-5-5")
    assert view.keys_configured.anthropic is True
    assert view.mappings.model_dump() == dict.fromkeys(
        (
            "cover_observation",
            "description_rewrite",
            "cover_taste_build",
            "cover_taste_judge",
        )
    )
    revision = operations.configure_lab(
        "anthropic", 2, "", "claude_opus", "description_rewrite"
    ).revision
    calls.clear()
    view = operations.configure_lab("anthropic", revision, "second-key")
    assert calls[0] == ("check", "anthropic", "claude-opus-5-5")
    assert keys[-1] == "second-key"
    assert view.mappings.description_rewrite == AnthropicTaskSelection(
        engine="anthropic", family="claude_opus"
    )
    assert operations._repository.snapshot()[1] == {"anthropic": "second-key"}


def test_an_openrouter_cover_choice_reuses_the_saved_key() -> None:
    operations, calls = _operations()
    revision = operations.configure_openrouter(
        expected_revision=1, api_key="router-key", model=None
    ).revision
    assert calls == [("probe", "openai/gpt-6-luna"), ("close", "openai/gpt-6-luna")]
    view = operations.configure_openrouter(
        expected_revision=revision, api_key="", model="example/vision"
    )
    assert view.mapping == OpenRouterTaskSelection(
        engine="openrouter", model="example/vision"
    )
    assert _openrouter_snapshot(operations._repository)[1] == "router-key"
    calls.clear()
    # A key-only replacement probes the model a task already uses.
    operations.configure_openrouter(
        expected_revision=view.revision, api_key="new-key", model=None
    )
    assert calls[0] == ("probe", "example/vision")
    document, key = _openrouter_snapshot(operations._repository)
    assert key == "new-key"
    assert document.cover_observation == view.mapping
    assert document.cover_metadata is not None


def test_a_stale_openrouter_key_replace_probes_nothing() -> None:
    """A stale tab's key-only OpenRouter write is refused before the probe,
    so no key is sent, even a bad one; nothing is written (#2056)."""
    for fail in (False, True):
        operations, calls = _operations(openrouter_fail=fail)
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            operations.configure_openrouter(
                expected_revision=9, api_key="router-key", model=None
            )
        assert refused.value.code == "access_changed"
        assert calls == []
        assert _openrouter_snapshot(operations._repository) == (
            ReviewerAccessDocument(schema_version=REVIEWER_ACCESS_SCHEMA, revision=1),
            None,
        )


def test_the_labs_view_recommends_only_measured_families() -> None:
    operations, _calls, _keys = _lab_operations()
    assert operations.read_labs().recommendations.model_dump() == {
        "cover_observation": "gpt_luna",
        "description_rewrite": "gpt_luna",
        "cover_taste_build": "claude_sonnet",
        "cover_taste_judge": "gpt_luna",
    }


def _notice_requests(operations: ReviewerAccessOperations) -> list[tuple[str, int]]:
    return (
        cast(Any, operations._repository)
        ._connection.execute(
            "SELECT task,requests FROM reviewer_requests ORDER BY task"
        )
        .fetchall()
    )


@pytest.mark.parametrize("route", ("openrouter", "lab"), ids=("openrouter", "lab"))
@pytest.mark.parametrize(
    "task",
    ("cover_observation", "description_rewrite"),
    ids=("cover_observation", "description_rewrite"),
)
def test_a_dispatch_forwards_sent_to_its_question_and_counts_it(
    route: str, task: Literal["cover_observation", "description_rewrite"]
) -> None:
    """A dispatch hands the runner's `sent` to the question call alone, and
    its `count` is the upgrade notice's count for the task (#2189)."""
    calls: list[tuple[str, ...]]
    if route == "openrouter":
        operations, openrouter_calls = _operations()
        operations.configure_openrouter(
            expected_revision=1, api_key="secret-key", model="example/vision", task=task
        )
        calls = cast("list[tuple[str, ...]]", openrouter_calls)
        # The fake answers a description through its cover call.
        asked = "run"
    else:
        operations, lab_calls, _keys = _lab_operations()
        operations.configure_lab("openai", 1, "lab-key", "gpt_luna", task)
        calls = cast("list[tuple[str, ...]]", lab_calls)
        asked = "describe" if task == "description_rewrite" else "run"
    calls.clear()
    dispatch = (
        operations.dispatch_cover_observation()
        if task == "cover_observation"
        else operations.dispatch_description_rewrite()
    )
    # Building the dispatch asks nothing.
    assert calls == []
    sent: list[int] = []
    dispatch.runner(dispatch.profile, b"i", b"p", b"s", (), sent=lambda: sent.append(1))
    assert sent == [1]
    assert [call[0] for call in calls] == [asked, "close"]
    assert _notice_requests(operations) == []
    dispatch.count()
    assert _notice_requests(operations) == [(task, 1)]


def test_counting_a_taste_judgement_is_the_same_count() -> None:
    operations, _calls = _operations()
    count = operations.counting("cover_taste_judge")
    assert _notice_requests(operations) == []
    count()
    count()
    assert _notice_requests(operations) == [("cover_taste_judge", 2)]


def test_a_count_the_store_cannot_make_never_fails_the_answer() -> None:
    """The count is advisory: a store that cannot write it leaves the
    question's answer as it was."""
    operations, _calls = _operations()
    operations.configure_openrouter(
        expected_revision=1, api_key="secret-key", model="example/vision"
    )
    cast(Any, operations._repository)._connection.execute(
        "DROP TABLE reviewer_requests"
    )
    dispatch = operations.dispatch_cover_observation()
    assert (
        dispatch.runner(dispatch.profile, b"i", b"p", b"s", (), sent=dispatch.count)
        == "{}"
    )
    operations.counting("cover_taste_judge")()


class _Refusing(_Lab):
    """A lab whose questions are refused with ``refusal[0]`` while it is set."""

    refusal: list[OpenRouterFailure | None]

    def _ask(
        self,
        kind: str,
        profile: bytes,
        charge: QuestionCharge,
        sent: Callable[[], object] | None,
    ) -> str:
        def ask() -> str:
            self.calls.append((kind, self.engine, profile.decode()))
            # A refused question was still sent (#2189).
            if sent is not None:
                sent()
            if self.refusal[0] is not None:
                raise OpenRouterReviewerError(self.refusal[0])
            return "{}"

        return charged(charge, ask)

    def run(
        self,
        profile: bytes,
        *_args: object,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str:
        return self._ask("run", profile, charge, sent)

    def run_description(
        self,
        profile: bytes,
        *_args: object,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str:
        return self._ask("describe", profile, charge, sent)

    def run_taste_build(self, *args: object, charge: QuestionCharge) -> object:
        return self._ask("taste", cast(bytes, args[0]), charge, None)

    def run_taste_judge(
        self, *args: object, charge: QuestionCharge, sent: Any = None
    ) -> object:
        return self._ask("judge", cast(bytes, args[0]), charge, sent)


class _CoverChecks(ReviewerAccessStore):
    """The store, with whether a failed cover answer waits on the cover
    service set by the test: preparation's own reading of it is proved in
    `test_cover_comparison_due` and `test_cover_reviewer_change`."""

    checked = True
    asked: tuple[int, object] | None = None

    def cover_check_at(
        self, revision: int, engine: Any, now: int, libraries: Any
    ) -> int | None:
        self.asked = (now, libraries)
        if not self.checked:
            return None
        return next(
            hold.next_check_at for hold in self.holds() if hold.engine == engine
        )


def _paused_operations() -> tuple[
    ReviewerAccessOperations,
    list[tuple[str, str, str]],
    list[OpenRouterFailure | None],
    list[int],
]:
    """Covers and descriptions on Anthropic, descriptions' taste on OpenAI;
    the refusal and the clock are the test's to move."""
    from mechanical_librarian.adapters.persistence.schema import _create_schema

    connection = sqlite3.connect(":memory:", isolation_level=None)
    _create_schema(connection)
    calls: list[tuple[str, str, str]] = []
    refusal: list[OpenRouterFailure | None] = [None]
    now = [1_000]

    def lab(engine: str, key: str, model: str) -> _Refusing:
        client = _Refusing(engine, key, model, calls)
        client.refusal = refusal
        return client

    operations = ReviewerAccessOperations(
        _CoverChecks(connection),
        openrouter_factory=lambda key, model: _OpenRouter(key, model, []),
        lab_factory=cast("Any", lab),
        clock=lambda: now[0],
    )
    revision = 1
    for engine, family, task in (
        ("anthropic", "claude_sonnet", "cover_observation"),
        ("anthropic", "claude_sonnet", "description_rewrite"),
        ("anthropic", "claude_sonnet", "cover_taste_build"),
        ("openai", "gpt_luna", "cover_taste_judge"),
    ):
        revision = operations.configure_lab(
            cast("Any", engine),
            revision,
            f"{engine}-key",
            cast("Any", family),
            cast("Any", task),
        ).revision
    calls.clear()
    return operations, calls, refusal, now


def _ask(operations: ReviewerAccessOperations, task: str = "cover") -> str:
    dispatch = (
        operations.dispatch_cover_observation()
        if task == "cover"
        else operations.dispatch_description_rewrite()
    )
    return dispatch.runner(dispatch.profile, b"i", b"{}", b"{}", ())


def test_a_credit_refusal_pauses_its_service_for_every_task_until_it_answers() -> None:
    """S4: one refusal stops every question to that service; one check is let
    through when due, at most one at a time; a refusal of a question already
    in flight changes nothing; opening taste work or a dispatch leaves the
    check untaken until its question is about to be sent; any answer ends
    the pause (#2279, ADR-0120)."""
    operations, calls, refusal, now = _paused_operations()
    # Two questions are in flight when the service runs out; a third,
    # handed out before the pause, is refused unsent once it asks.
    first = operations.dispatch_cover_observation()
    second = operations.dispatch_description_rewrite()
    late = operations.dispatch_cover_observation()
    refusal[0] = "quota_exhausted"

    def first_refused() -> None:
        with pytest.raises(OpenRouterReviewerError, match="^quota_exhausted$"):
            first.runner(first.profile, b"i", b"{}", b"{}", ())

    with pytest.raises(OpenRouterReviewerError, match="^quota_exhausted$"):
        second.runner(second.profile, b"i", b"{}", b"{}", (), sent=first_refused)
    with pytest.raises(ReviewerAccessApplicationError, match="^quota_exhausted$"):
        late.runner(late.profile, b"i", b"{}", b"{}", ())
    pause = {
        "service": "anthropic",
        "reason": "quota_exhausted",
        "next_check_at": 4_600,
    }
    assert operations.paused_services() == (pause,)
    # Nothing is sent while the pause lasts, whichever task asks.
    for task in ("cover", "description"):
        with pytest.raises(ReviewerAccessApplicationError) as refused:
            _ask(operations, task)
        assert refused.value.code == "quota_exhausted"
        assert refused.value.identity is not None
        assert refused.value.identity[1] == "anthropic"
    with pytest.raises(ReviewerAccessApplicationError, match="^quota_exhausted$"):
        operations.open_taste_build()
    # Another service is not paused.
    operations.open_taste_judge()[3].close()
    sent_questions = [call for call in calls if call[0] in {"run", "describe"}]
    assert len(sent_questions) == 2
    # When the check is due, taste work that is only opened, and a dispatch,
    # leave it to the first question sent.
    now[0] = 4_600
    _model, profile, opened = operations.open_taste_build()
    check = operations.dispatch_cover_observation()
    beside = operations.dispatch_description_rewrite()

    def meanwhile() -> None:
        # One question at a time: another asked while the check is out is
        # refused unsent.
        for asking in (
            lambda: beside.runner(beside.profile, b"i", b"{}", b"{}", ()),
            lambda: opened.run_taste_build(profile, _taste_request()),
        ):
            with pytest.raises(
                ReviewerAccessApplicationError, match="^quota_exhausted$"
            ):
                asking()

    refusal[0] = "spend_limit_reached"
    with pytest.raises(OpenRouterReviewerError, match="^spend_limit_reached$"):
        check.runner(check.profile, b"i", b"{}", b"{}", (), sent=meanwhile)
    opened.close()
    assert len([call for call in calls if call[0] in {"run", "describe"}]) == 3
    assert operations.paused_services() == (
        {
            "service": "anthropic",
            "reason": "spend_limit_reached",
            "next_check_at": 11_800,
        },
    )
    # A non-credit failure of the check keeps the pause at its pace.
    now[0] = 11_800
    refusal[0] = "timed_out"
    with pytest.raises(OpenRouterReviewerError, match="^timed_out$"):
        _ask(operations, "description")
    with pytest.raises(ReviewerAccessApplicationError, match="^spend_limit_reached$"):
        _ask(operations)
    now[0] = 11_800 + 7_200
    refusal[0] = None
    assert _ask(operations) == "{}"
    assert operations.paused_services() == ()
    assert _ask(operations, "description") == "{}"
    operations.open_taste_build()[2].close()


def test_a_check_that_times_out_paces_a_pause_for_unconfirmed_charges() -> None:
    """The checked question of a pause for unconfirmed charges that times
    out, fails on the server or answers unreadably settles unconfirmed and
    paces the pause on, check after check; a confirmed answer ends it
    (ADR-0120 decision 10)."""
    operations, calls, refusal, now = _paused_operations()
    store = cast("ReviewerAccessStore", operations._repository)
    store._connection.execute(
        "INSERT INTO reviewer_service_holds(engine,reason,access_revision,"
        "refusals,next_check_at,held_at) SELECT 'anthropic','unconfirmed_charges',"
        "revision,1,4_600,1_000 FROM reviewer_access"
    )
    with pytest.raises(ReviewerAccessApplicationError, match="^unconfirmed_charges$"):
        _ask(operations)
    paces = []
    for at, failure in (
        (4_600, "timed_out"),
        (11_800, "transport"),
        (26_200, "malformed_response"),
    ):
        now[0] = at
        refusal[0] = cast("OpenRouterFailure", failure)
        with pytest.raises(OpenRouterReviewerError, match=f"^{failure}$"):
            _ask(operations, "description")
        with pytest.raises(
            ReviewerAccessApplicationError, match="^unconfirmed_charges$"
        ):
            _ask(operations)
        paces.append([(hold.refusals, hold.next_check_at) for hold in store.holds()])
    assert paces == [[(2, 11_800)], [(3, 26_200)], [(4, 55_000)]]
    assert len([call for call in calls if call[0] == "describe"]) == 3
    now[0] = 55_000
    refusal[0] = None
    assert _ask(operations) == "{}"
    assert store.holds() == ()


def _taste(operations: ReviewerAccessOperations, task: str) -> object:
    """One taste question, as its service asks it."""
    if task == "build":
        _model, profile, question = operations.open_taste_build()
    else:
        _engine, _name, profile, question = operations.open_taste_judge()
    return (
        question.run_taste_build(profile, _taste_request())
        if task == "build"
        else question.run_taste_judge(profile, judge_request())
    )


@pytest.mark.parametrize("task", ("build", "judge"))
def test_a_taste_credit_refusal_pauses_its_service_and_its_check_ends_it(
    task: str,
) -> None:
    """A taste question refused for credit pauses its service, is asked again
    at the pace, one at a time, and its answer ends the pause, also on a
    service that only taste uses (#2817)."""
    operations, calls, refusal, now = _paused_operations()
    engine = "anthropic" if task == "build" else "openai"

    def holds() -> list[tuple[str, str, int, int]]:
        return [
            (hold.engine, hold.reason, hold.refusals, hold.next_check_at)
            for hold in operations._repository.holds()
        ]

    def sent() -> int:
        return len([call for call in calls if call[0] in {"taste", "judge"}])

    # Any other failure is no pause.
    refusal[0] = "timed_out"
    with pytest.raises(OpenRouterReviewerError, match="^timed_out$"):
        _taste(operations, task)
    assert holds() == []
    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError, match="^quota_exhausted$"):
        _taste(operations, task)
    assert holds() == [(engine, "quota_exhausted", 1, 4_600)]
    now[0] = 4_599
    with pytest.raises(ReviewerAccessApplicationError, match="^quota_exhausted$"):
        _taste(operations, task)
    assert sent() == 2
    # The due check is this question, once: a second one opened beside it is
    # refused unsent. Its refusal paces the pause on.
    now[0] = 4_600
    if task == "build":
        _model, profile, opened = operations.open_taste_build()
    else:
        _engine, _name, profile, opened = operations.open_taste_judge()
    refusal[0] = "spend_limit_reached"
    with pytest.raises(OpenRouterReviewerError, match="^spend_limit_reached$"):
        _taste(operations, task)
    assert holds() == [(engine, "spend_limit_reached", 2, 11_800)]
    with pytest.raises(ReviewerAccessApplicationError):
        if task == "build":
            opened.run_taste_build(profile, _taste_request())
        else:
            opened.run_taste_judge(profile, judge_request())
    assert sent() == 3
    # Opened and never sent, it leaves the check for the next question.
    now[0] = 11_800
    beside = (
        operations.open_taste_build()[2]
        if task == "build"
        else operations.open_taste_judge()[3]
    )
    beside.close()
    assert holds() == [(engine, "spend_limit_reached", 2, 11_800)]
    refusal[0] = None
    assert _taste(operations, task) == "{}"
    assert holds() == []
    assert _taste(operations, task) == "{}"


def test_an_owners_taste_build_goes_early_and_leaves_the_pace_alone() -> None:
    """The owner's Try again is sent at once during a pause. Refused, however
    often, it does not put off the next check of every other question;
    answered, it ends the pause (#2817)."""
    operations, _calls, refusal, now = _paused_operations()

    def build() -> object:
        _model, profile, question = operations.open_taste_build(owner=True)
        return question.run_taste_build(profile, _taste_request())

    def holds() -> list[tuple[int, int]]:
        return [
            (hold.refusals, hold.next_check_at)
            for hold in operations._repository.holds()
        ]

    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError):
        _ask(operations)
    for minute in range(1, 6):
        now[0] = 1_000 + 60 * minute
        with pytest.raises(OpenRouterReviewerError, match="^quota_exhausted$"):
            build()
    assert holds() == [(1, 4_600)]
    # Once the check is due, it is the check, as any question is.
    now[0] = 4_600
    with pytest.raises(OpenRouterReviewerError):
        build()
    assert holds() == [(2, 11_800)]
    refusal[0] = None
    now[0] = 4_660
    assert build() == "{}"
    assert holds() == []


def test_a_taste_question_reads_the_pause_when_it_asks() -> None:
    """A pause that began after a taste question was opened stops it, and one
    that ended since no longer does (#2817)."""
    operations, calls, refusal, now = _paused_operations()
    _model, profile, opened = operations.open_taste_build()
    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError):
        _ask(operations)
    with pytest.raises(ReviewerAccessApplicationError, match="^quota_exhausted$"):
        opened.run_taste_build(profile, _taste_request())
    # Only the cover question was sent.
    assert [call[0] for call in calls if call[0] != "close"] == ["run"]
    now[0] = 4_600
    _model, profile, opened = operations.open_taste_build()
    refusal[0] = None
    assert _ask(operations) == "{}"
    assert cast("object", opened.run_taste_build(profile, _taste_request())) == "{}"


def test_a_taste_refusal_pauses_covers_and_descriptions_on_the_same_service() -> None:
    """The pause is the service's, whichever question found it out of credit,
    and a taste answer ends it for them too (#2817)."""
    operations, _calls, refusal, now = _paused_operations()
    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError):
        _taste(operations, "build")
    for task in ("cover", "description"):
        with pytest.raises(ReviewerAccessApplicationError, match="^quota_exhausted$"):
            _ask(operations, task)
    now[0] = 4_600
    refusal[0] = None
    assert _taste(operations, "build") == "{}"
    assert _ask(operations) == "{}"
    assert _ask(operations, "description") == "{}"


def test_a_pause_shows_its_check_only_for_the_cover_service_and_a_key_check_ends_it() -> (
    None
):
    """S9: a paused service that asks about no cover, or whose failed cover
    answers no projection will reach, has no next check; an empty-key check
    of the saved key, the Settings "Check again", is a save and so ends the
    pause, on a lab and on OpenRouter (#2279).

    Negative control: showing the cover service's next check without
    reading `cover_check_at`, the pause with no cover to drive it shows
    one."""
    operations, _calls, refusal, now = _paused_operations()
    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError):
        _ask(operations)
    revision = operations.read_labs().revision
    operations._repository.record_refusal(
        "openai", "spend_limit_reached", revision, now[0], checked=False
    )
    assert operations.paused_services() == (
        {"service": "anthropic", "reason": "quota_exhausted", "next_check_at": 4_600},
        {"service": "openai", "reason": "spend_limit_reached", "next_check_at": None},
    )
    checks = cast("_CoverChecks", operations._repository)
    checks.checked = False
    listed = (("primary", "ebooks"),)
    assert [pause["next_check_at"] for pause in operations.paused_services(listed)] == [
        None,
        None,
    ]
    assert checks.asked == (now[0], listed)
    operations.configure_lab("anthropic", revision, "")
    assert operations.paused_services() == ()
    assert operations._repository.snapshot()[1]["anthropic"] == "anthropic-key"
    revision = operations.configure_openrouter(
        expected_revision=operations.read_labs().revision,
        api_key="openrouter-key",
        model="example/vision",
        task="description_rewrite",
    ).revision
    operations._repository.record_refusal(
        "openrouter", "quota_exhausted", revision, now[0], checked=False
    )
    assert [pause["service"] for pause in operations.paused_services()] == [
        "openrouter"
    ]
    operations.configure_openrouter(expected_revision=revision, api_key="", model=None)
    assert operations.paused_services() == ()
    assert operations._repository.snapshot()[1]["openrouter"] == "openrouter-key"


def test_a_question_that_fails_before_it_is_sent_leaves_the_check_untaken() -> None:
    """A due check is taken only when its question is handed out built and
    checked: a client that cannot be made, a change of access, or a
    description question no longer the one its request expected is refused
    and leaves the check for the next question, on a lab and on OpenRouter
    (#2279).

    A question whose lookup fails before its charge opens leaves it too
    (ADR-0120).

    Negative control: taking the check in `_admit`, before the question is
    built, the first refused question spends it and the next is refused."""
    operations, calls, refusal, now = _paused_operations()
    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError):
        _ask(operations)
    refusal[0] = None
    now[0] = 4_600
    lab_factory = operations._lab_factory

    def unbuildable(*_args: object) -> object:
        raise RuntimeError("synthetic client fault")

    operations._lab_factory = cast("Any", unbuildable)
    with pytest.raises(ReviewerAccessApplicationError, match="^unreachable$"):
        operations.dispatch_cover_observation()

    class _LookupFails(_Refusing):
        def run(self, profile: bytes, *_args: object, **_keywords: object) -> str:
            self.calls.append(("lookup", self.engine, profile.decode()))
            raise OpenRouterReviewerError("unreachable")

    def lookup_fails(engine: str, key: str, model: str) -> _Refusing:
        client = _LookupFails(engine, key, model, calls)
        client.refusal = refusal
        return client

    operations._lab_factory = cast("Any", lookup_fails)
    with pytest.raises(OpenRouterReviewerError, match="^unreachable$"):
        _ask(operations)
    operations._lab_factory = lab_factory
    store = operations._repository
    current = store.revision_is_current
    cast("Any", store).revision_is_current = lambda _revision: False
    with pytest.raises(ReviewerAccessApplicationError, match="^access_changed$"):
        operations.dispatch_cover_observation()
    cast("Any", store).revision_is_current = current
    identity = operations.current_description_rewrite_identity()
    assert identity is not None
    with pytest.raises(ReviewerAccessApplicationError, match="^access_changed$"):
        operations.dispatch_description_rewrite((*identity[:3], b"other profile"))
    assert operations.paused_services()[0]["next_check_at"] == 4_600
    # The check is still there for the next question, and taken by it alone.
    check = operations.dispatch_description_rewrite(identity)
    beside = operations.dispatch_cover_observation()

    def meanwhile() -> None:
        with pytest.raises(ReviewerAccessApplicationError, match="^quota_exhausted$"):
            beside.runner(beside.profile, b"i", b"{}", b"{}", ())

    assert check.runner(check.profile, b"i", b"{}", b"{}", (), sent=meanwhile) == "{}"
    assert operations.paused_services() == ()

    # The same on OpenRouter, here asked for descriptions.
    revision = operations.configure_openrouter(
        expected_revision=operations.read_labs().revision,
        api_key="openrouter-key",
        model="example/vision",
        task="description_rewrite",
    ).revision
    store.record_refusal(
        "openrouter", "quota_exhausted", revision, 1_000, checked=False
    )
    operations._openrouter_factory = cast("Any", unbuildable)
    with pytest.raises(ReviewerAccessApplicationError, match="^unreachable$"):
        operations.dispatch_description_rewrite()
    assert [pause["service"] for pause in operations.paused_services()] == [
        "openrouter"
    ]
    operations._openrouter_factory = lambda key, model: _OpenRouter(key, model, [])
    operations.dispatch_description_rewrite().close()
    check = operations.dispatch_description_rewrite()
    beside = operations.dispatch_description_rewrite()
    assert check.runner(check.profile, b"i", b"{}", b"{}", (), sent=meanwhile) == "{}"


def test_a_question_whose_store_fails_as_it_is_handed_out_is_closed() -> None:
    """A built client is closed when the store fails while the question is
    handed out, reading the access revision, and the store's failure is
    what the caller sees (#2279).

    Negative control: without closing on the store's failure, no close is
    recorded."""
    operations, calls, refusal, now = _paused_operations()
    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError):
        _ask(operations)
    refusal[0] = None
    now[0] = 4_600
    calls.clear()

    def fault(*_args: object) -> bool:
        raise ReviewerAccessStoreError("reviewer access is unavailable")

    cast("Any", operations._repository).revision_is_current = fault
    with pytest.raises(ReviewerAccessStoreError):
        operations.dispatch_cover_observation()
    assert [call[:2] for call in calls] == [("close", "anthropic")]


# --- Daily limits (#2773) -----------------------------------------------------

_DAY = 86_400


def _let_ask(connection: sqlite3.Connection) -> None:
    """A read the owner let ask, so a monthly limit limits and holds nothing
    (ADR-0120 S8); a wake while preparation is idle closes it again."""
    connection.execute(
        "INSERT INTO reviewer_spending_state(singleton,asking,asking_since) "
        "VALUES(1,1,0) ON CONFLICT(singleton) DO UPDATE SET asking=1,asking_since=0"
    )


def _limited_operations(
    path: Any, *, cover: int = 2, description: int = 1
) -> tuple[
    ReviewerAccessOperations,
    list[tuple[str, str, str]],
    list[int],
    list[tuple[str, int]],
]:
    """Covers and descriptions on Anthropic over a store file, each daily
    limit the test's; the clock is the test's to move. Each lab question
    records the count a fresh connection reads as it is sent."""
    from mechanical_librarian.adapters.persistence.schema import _create_schema

    database = path / "access.sqlite"
    connection = sqlite3.connect(database, isolation_level=None)
    _create_schema(connection)
    _let_ask(connection)
    calls: list[tuple[str, str, str]] = []
    seen: list[tuple[str, int]] = []
    now = [3 * _DAY + 100]

    class _Counting(_Lab):
        def _seen(self, task: str) -> None:
            fresh = sqlite3.connect(database)
            try:
                (count,) = fresh.execute(
                    "SELECT coalesce(sum(requests),0) FROM reviewer_task_requests "
                    "WHERE task=?",
                    (task,),
                ).fetchone()
            finally:
                fresh.close()
            seen.append((task, count))

        def run(
            self,
            profile: bytes,
            *args: object,
            charge: QuestionCharge,
            sent: Callable[[], object] | None = None,
        ) -> str:
            # As it is sent, after its charge opened.
            return super().run(
                profile,
                *args,
                charge=charge,
                sent=lambda: self._seen("cover_observation"),
            )

        def run_description(
            self,
            profile: bytes,
            *args: object,
            charge: QuestionCharge,
            sent: Callable[[], object] | None = None,
        ) -> str:
            return super().run_description(
                profile,
                *args,
                charge=charge,
                sent=lambda: self._seen("description_rewrite"),
            )

    operations = ReviewerAccessOperations(
        ReviewerAccessStore(connection),
        openrouter_factory=lambda key, model: _OpenRouter(key, model, []),
        lab_factory=cast(
            "Any", lambda engine, key, model: _Counting(engine, key, model, calls)
        ),
        cover_daily_requests=cover,
        description_daily_requests=description,
        clock=lambda: now[0],
    )
    revision = 1
    for task in ("cover_observation", "description_rewrite"):
        revision = operations.configure_lab(
            "anthropic", revision, "anthropic-key", "claude_sonnet", cast("Any", task)
        ).revision
    calls.clear()
    return operations, calls, now, seen


def _requests(operations: ReviewerAccessOperations) -> list[tuple[Any, ...]]:
    store = cast("ReviewerAccessStore", operations._repository)
    return store._connection.execute(
        "SELECT task,day,requests,reached_at,resumed_at FROM reviewer_task_requests "
        "ORDER BY task,day"
    ).fetchall()


def test_each_request_is_counted_and_committed_before_it_is_sent(
    tmp_path: Any,
) -> None:
    """DP2, criterion 1: the count is committed before the question is sent,
    so a fresh connection inside the request reads it, per task and UTC day;
    the view says each limit."""
    operations, calls, now, seen = _limited_operations(tmp_path)
    assert (_ask(operations), _ask(operations), _ask(operations, "description")) == (
        "{}",
        "{}",
        "{}",
    )
    assert seen == [
        ("cover_observation", 1),
        ("cover_observation", 2),
        ("description_rewrite", 1),
    ]
    assert _requests(operations) == [
        ("cover_observation", 3, 2, None, None),
        ("description_rewrite", 3, 1, None, None),
    ]
    view = operations.read()
    assert (view.cover_daily_requests, view.description_daily_requests) == (2, 1)
    assert operations.daily_limits() == ()
    assert [call[0] for call in calls].count("run") == 2


def test_at_the_limit_nothing_is_sent_until_the_next_utc_midnight(
    tmp_path: Any,
) -> None:
    """Criterion 2: at its limit a task's question is refused unsent and its
    client closed, whichever service it is on; the other task still asks;
    the refusal is recorded once, and the next UTC day asks again.

    Negative control: below the limit the same question is sent."""
    operations, calls, now, _seen = _limited_operations(tmp_path)
    _ask(operations)
    _ask(operations)
    calls.clear()
    with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$") as error:
        _ask(operations)
    assert error.value.identity is not None
    assert error.value.identity[1] == "anthropic"
    assert [call[:2] for call in calls] == [("close", "anthropic")]
    reached = now[0]
    resumes = 4 * _DAY
    assert operations.daily_limits() == (
        {
            "task": "cover_observation",
            "limit": 2,
            "reached_at": reached,
            "resumes_at": resumes,
        },
    )
    now[0] += 60
    with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$"):
        _ask(operations)
    assert _requests(operations)[0] == ("cover_observation", 3, 2, reached, None)
    # One limit per task, across services.
    operations.configure_openrouter(
        expected_revision=operations.read().revision,
        api_key="openrouter-key",
        model="example/vision",
    )
    with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$"):
        _ask(operations)
    assert _ask(operations, "description") == "{}"
    now[0] = resumes
    assert operations.daily_limits() == ()
    assert _ask(operations) == "{}"
    assert _requests(operations)[1] == ("cover_observation", 4, 1, None, None)


def test_a_raised_limit_lets_questions_through_the_same_day(tmp_path: Any) -> None:
    """A limit the owner raises after a refusal is no longer shown, and the
    next question is sent; a lowered one refuses at once."""
    operations, _calls, now, _seen = _limited_operations(tmp_path)
    _ask(operations)
    _ask(operations)
    with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$"):
        _ask(operations)
    raised = ReviewerAccessOperations(
        operations._repository,
        openrouter_factory=operations._openrouter_factory,
        lab_factory=operations._lab_factory,
        cover_daily_requests=3,
        clock=lambda: now[0],
    )
    assert raised.daily_limits() == ()
    assert _ask(raised) == "{}"
    lowered = ReviewerAccessOperations(
        operations._repository,
        openrouter_factory=operations._openrouter_factory,
        lab_factory=operations._lab_factory,
        cover_daily_requests=1,
        clock=lambda: now[0],
    )
    with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$"):
        _ask(lowered)
    assert [value["limit"] for value in lowered.daily_limits()] == [1]


def test_a_task_with_no_reviewer_shows_no_daily_limit(tmp_path: Any) -> None:
    """A task turned off asks nothing after midnight, so its limit is not
    shown; the other task's still is, and a reviewer chosen again the same
    day brings it back."""
    operations, _calls, _now, _seen = _limited_operations(
        tmp_path, cover=1, description=1
    )
    for task in ("cover", "description"):
        _ask(operations, task)
        with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$"):
            _ask(operations, task)
    revision = operations.read().revision
    revision = operations.select_none(expected_revision=revision).revision
    assert [value["task"] for value in operations.daily_limits()] == [
        "description_rewrite"
    ]
    operations.configure_lab(
        "anthropic",
        revision,
        "anthropic-key",
        "claude_sonnet",
        cast("Any", "cover_observation"),
    )
    assert [value["task"] for value in operations.daily_limits()] == [
        "cover_observation",
        "description_rewrite",
    ]


def test_a_count_the_store_cannot_keep_refuses_the_question_unsent(
    tmp_path: Any,
) -> None:
    """A store fault while counting refuses the question as reviewer access
    unavailable, nothing sent and its client closed."""
    operations, calls, _now, _seen = _limited_operations(tmp_path)

    def fault(*_args: object, **_keywords: object) -> bool:
        raise ReviewerAccessStoreError("reviewer access is unavailable")

    cast("Any", operations._repository).open_question = fault
    with pytest.raises(
        ReviewerAccessApplicationError, match="^reviewer_access_invalid$"
    ):
        _ask(operations)
    assert [call[:2] for call in calls] == [("close", "anthropic")]


def test_a_count_inside_a_callers_transaction_is_refused(tmp_path: Any) -> None:
    """A count that would be lost with a caller's transaction is not kept:
    the question is refused unsent."""
    operations, calls, _now, _seen = _limited_operations(tmp_path)
    store = cast("ReviewerAccessStore", operations._repository)
    store._connection.execute("BEGIN")
    with pytest.raises(
        ReviewerAccessApplicationError, match="^reviewer_access_invalid$"
    ):
        _ask(operations)
    store._connection.execute("ROLLBACK")
    assert [call[:2] for call in calls] == [("close", "anthropic")]


def test_a_paused_services_check_at_the_limit_is_refused_without_taking_it() -> None:
    """While the cover limit holds, the paused service's due check is
    refused unsent and stays due; once the limit lifts the check goes
    through (#2279, #2773).

    Negative control: without the limit the same check is taken."""
    operations, calls, refusal, now = _paused_operations()
    refusal[0] = "quota_exhausted"
    with pytest.raises(OpenRouterReviewerError):
        _ask(operations)
    refusal[0] = None
    now[0] = 4_600
    store = cast("ReviewerAccessStore", operations._repository)
    # The refused question was sent, so it was counted.
    assert _requests(operations) == [("cover_observation", 0, 1, None, None)]
    store._connection.execute("UPDATE reviewer_task_requests SET requests=5000")
    calls.clear()
    with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$"):
        _ask(operations)
    assert [call[:2] for call in calls] == [("close", "anthropic")]
    # No failed cover is due before the next UTC midnight, so that is the
    # earliest the check can go out, and the pause says so; negative control
    # below: with the limit lifted it says the check's own time again.
    assert operations.paused_services()[0]["next_check_at"] == 86_400
    assert [value["task"] for value in operations.daily_limits()] == [
        "cover_observation"
    ]
    # A limit raised the same day is no longer shown, but the due rule still
    # asks no failed cover until midnight, so the check still waits for it.
    raised = ReviewerAccessOperations(
        store,
        openrouter_factory=operations._openrouter_factory,
        lab_factory=operations._lab_factory,
        cover_daily_requests=6_000,
        clock=lambda: now[0],
    )
    assert raised.daily_limits() == ()
    assert raised.paused_services()[0]["next_check_at"] == 86_400
    store._connection.execute("DELETE FROM reviewer_task_requests")
    assert operations.paused_services()[0]["next_check_at"] == 4_600
    assert _ask(operations) == "{}"
    assert operations.paused_services() == ()


def test_the_background_wake_resumes_limited_descriptions_first(
    tmp_path: Any,
) -> None:
    """The wrapped wake says a resume changed something, and a resume that
    fails never holds up the work after it; it is retried next wake."""
    from mechanical_librarian.application.reviewer_access import (
        resuming_after_reviewer_limits,
    )

    operations, _calls, now, _seen = _limited_operations(tmp_path, description=1)
    _ask(operations, "description")
    with pytest.raises(ReviewerAccessApplicationError, match="^daily_limit$"):
        _ask(operations, "description")
    woken: list[int] = []
    changed: list[str] = []
    told: list[bool] = []

    def wake(at: int, _changed: Callable[[], object], preparing: bool) -> bool:
        woken.append(at)
        told.append(preparing)
        return False

    resuming = resuming_after_reviewer_limits(operations, wake)
    store = cast("Any", operations._repository)
    real = store.resume_limited_descriptions

    def fault(_now: int) -> bool:
        raise ReviewerAccessStoreError("reviewer access is unavailable")

    now[0] = 4 * _DAY
    store.resume_limited_descriptions = fault
    assert resuming(7, lambda: changed.append("library"), False) is False
    assert (woken, changed) == ([7], [])
    store.resume_limited_descriptions = real
    assert resuming(8, lambda: changed.append("library"), False) is False
    assert (woken, changed) == ([7, 8], ["library"])
    assert resuming(9, lambda: changed.append("library"), True) is False
    assert (woken, changed) == ([7, 8, 9], ["library"])
    # Whether books are waiting reaches the work after it (#2979).
    assert told == [False, False, True]


# --- The monthly limit (ADR-0120, #2278) --------------------------------------


_DOLLAR = 1_000_000_000


def _spend(operations: ReviewerAccessOperations, now: int, amount: int) -> None:
    """A question the month already paid for, settled at ``amount``."""
    store = cast("ReviewerAccessStore", operations._repository)
    opened = store.open_question(
        "description_rewrite",
        "anthropic",
        "claude_sonnet",
        store.read()[0].revision,
        now,
        100,
        amount,
        early=True,
        exempt=True,
    )
    assert not isinstance(opened, str)
    store.settle_question(opened.charge_id, amount)


def _rows(operations: ReviewerAccessOperations, sql: str) -> list[tuple[Any, ...]]:
    store = cast("ReviewerAccessStore", operations._repository)
    return store._connection.execute(sql).fetchall()


def test_a_used_up_monthly_limit_refuses_before_any_lookup(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 2: once the month used the whole limit, a question is
    refused with `spending_limit` before its client looks anything up and
    before a charge exists; nothing is counted; a new month asks again.

    Negative control: the same question below the limit is sent."""
    operations, calls, now, _seen = _limited_operations(tmp_path, cover=9)
    run = _Lab.run

    def looked_up(self: _Lab, *args: Any, **kwargs: Any) -> str:
        # Where a real client's price and capability lookups begin.
        calls.append(("lookup", self.engine, ""))
        return run(self, *args, **kwargs)

    monkeypatch.setattr(_Lab, "run", looked_up)
    assert _ask(operations) == "{}"
    operations.set_monthly_limit(1, 0)
    _let_ask(cast("Any", operations._repository)._connection)
    _spend(operations, now[0], _DOLLAR)
    calls.clear()
    before = (_requests(operations), _rows(operations, _OPEN_CHARGES))
    with pytest.raises(
        ReviewerAccessApplicationError, match="^spending_limit$"
    ) as error:
        _ask(operations)
    assert error.value.identity is not None and error.value.identity[1] == "anthropic"
    # The client is closed unused: no lookup and no charge.
    assert [call[:2] for call in calls] == [("close", "anthropic")]
    assert (_requests(operations), _rows(operations, _OPEN_CHARGES)) == before
    # A new month reaches the client again; this fake lists no price, so it
    # is refused only as its charge opens.
    now[0] = 31 * _DAY
    calls.clear()
    with pytest.raises(ReviewerAccessApplicationError, match="^spending_limit$"):
        _ask(operations)
    assert [call[:2] for call in calls] == [
        ("lookup", "anthropic"),
        ("close", "anthropic"),
    ]


_OPEN_CHARGES = "SELECT * FROM reviewer_open_charges"


def test_saving_the_monthly_limit_changes_no_pause_answer_or_work(
    tmp_path: Any,
) -> None:
    """Decision 1: a save moves only the limit's own revision: the access
    revision every kept answer is bound to, a pause and the preparation
    work stay as they were; a stale save is refused as stale."""
    operations, _calls, now, _seen = _limited_operations(tmp_path)
    store = cast("ReviewerAccessStore", operations._repository)
    revision = store.read()[0].revision
    store.record_refusal(
        "anthropic", "quota_exhausted", revision, now[0], checked=False
    )
    watched = (
        "SELECT * FROM reviewer_service_holds",
        "SELECT * FROM review_preparation_work",
        "SELECT * FROM review_preparation_scans",
        "SELECT revision FROM reviewer_access",
    )
    before = [_rows(operations, sql) for sql in watched]
    view = operations.set_monthly_limit(30, 0)
    assert (view.revision, view.limit, view.left) == (1, 30, 30 * _DOLLAR)
    with pytest.raises(ReviewerAccessStoreError, match="stale"):
        operations.set_monthly_limit(40, 0)
    assert operations.set_monthly_limit(None, 1).limit is None
    assert [_rows(operations, sql) for sql in watched] == before


@pytest.mark.parametrize("missing", ["prompt_price", "completion_price"])
def test_settings_says_a_model_lists_no_price_as_it_is_chosen(
    tmp_path: Any, missing: str
) -> None:
    """A cover selection whose saved catalogue prices list no usable price is
    said to before any question is asked; once priced, it is not (decision
    8)."""
    from dataclasses import replace

    operations, calls, _now, _seen = _limited_operations(tmp_path)

    class Unpriced(_OpenRouter):
        def probe(self):
            prices = {"prompt_price": "0.000001", "completion_price": "0.000002"}
            return replace(super().probe(), **{**prices, missing: None})

    class Priced(_OpenRouter):
        def probe(self):
            return replace(
                super().probe(),
                prompt_price="0.000001",
                completion_price="0.000002",
            )

    operations._openrouter_factory = lambda key, model: Unpriced(key, model, [])
    operations.configure_openrouter(
        expected_revision=operations.read().revision,
        api_key="openrouter-key",
        model="example/vision",
    )
    assert operations.spending().unpriced_tasks == ["cover_observation"]
    assert operations.set_monthly_limit(30, 0).unpriced_tasks == ["cover_observation"]
    operations._openrouter_factory = lambda key, model: Priced(key, model, [])
    operations.refresh_openrouter()
    assert operations.spending().unpriced_tasks == []


def test_a_saved_limit_answers_saved_when_the_reads_after_it_fail(
    tmp_path: Any,
) -> None:
    """Once the limit commits, a failing release or read after it never
    answers that it was not saved: the answer is the month as it committed
    (decision 15)."""
    operations, _calls, _now, _seen = _limited_operations(tmp_path)
    store = cast("ReviewerAccessStore", operations._repository)

    def failing(*_args: object) -> object:
        raise ReviewerAccessStoreError("reviewer access is unavailable")

    for name in ("resume_after_spending", "spending_month"):
        setattr(store, name, failing)
    view = operations.set_monthly_limit(30, 0)
    assert (view.revision, view.limit, view.left) == (1, 30, 30 * _DOLLAR)
    assert store.spending_limit().limit == 30


def test_the_spending_view_says_the_month_and_where_the_limit_stands(
    tmp_path: Any,
) -> None:
    """The view in nanodollars: used and left; the unconfirmed and unpriced
    questions; the tasks whose selected model lists no usable price; the
    limit reached with its time, the questions left out and the next UTC
    month; the largest question dearer than the whole limit; and the read's
    count and cost only while preparation is busy (decisions 6, 8, 11, 14)."""
    operations, _calls, now, _seen = _limited_operations(tmp_path)
    store = cast("ReviewerAccessStore", operations._repository)
    view = operations.spending()
    assert (view.limit, view.left, view.used, view.reached, view.read) == (
        None,
        None,
        0,
        None,
        None,
    )
    assert view.month == "1970-01" and view.unpriced_tasks == []
    operations.configure_openrouter(
        expected_revision=operations.read().revision,
        api_key="openrouter-key",
        model="example/vision",
    )
    revision = store.read()[0].revision
    # Asked without a limit at no usable price, and one left unconfirmed.
    unpriced = store.open_question(
        "cover_observation",
        "openrouter",
        "example/vision",
        revision,
        now[0],
        9,
        None,
        early=False,
    )
    assert not isinstance(unpriced, str)
    store.settle_question(unpriced.charge_id, None)
    _spend(operations, now[0], 300_000_000)
    left = store.open_question(
        "description_rewrite",
        "anthropic",
        "claude_sonnet",
        revision,
        now[0],
        9,
        330_000_000,
        early=False,
    )
    assert not isinstance(left, str)
    store.settle_question(left.charge_id, None)
    view = operations.set_monthly_limit(1, 0)
    _let_ask(store._connection)
    assert (view.used, view.left) == (630_000_000, 370_000_000)
    assert (view.unconfirmed.questions, view.unconfirmed.amount) == (1, 330_000_000)
    assert (view.unpriced_questions, view.unpriced_tasks) == (1, ["cover_observation"])
    assert view.reached is None
    # Too large for the whole limit, then one that does not fit.
    for worst_case in (1_260_000_000, 400_000_000):
        assert (
            store.open_question(
                "description_rewrite",
                "anthropic",
                "claude_sonnet",
                revision,
                now[0] + 60,
                9,
                worst_case,
                early=False,
            )
            == "spending_limit"
        )
    reached = operations.spending().reached
    assert reached is not None
    assert (reached.at, reached.too_large, reached.left_out) == (
        now[0] + 60,
        1_260_000_000,
        0,
    )
    assert reached.resumes_at == 31 * _DAY
    # The read is shown only while preparation is busy.
    assert operations.spending().read is None
    store._connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,"
        "library_id,producer_fingerprint,state,requested_at,updated_at) "
        "VALUES(?,'primary','ebooks','lib',?,'processing',1,1)",
        ("review_scan_" + "0" * 64, "0" * 64),
    )
    read = operations.spending().read
    assert read is not None and (read.questions, read.cost) == (3, 630_000_000)
    # A new month starts again.
    now[0] = 31 * _DAY
    view = operations.spending()
    assert (view.month, view.used, view.reached) == ("1970-02", 0, None)


# --- Asking first (ADR-0120 S8 to S12, #2278) ----------------------------------


def _held_operations(tmp_path: Any) -> tuple[ReviewerAccessOperations, list[int]]:
    """Every task on Anthropic under a $30 limit, with the window the limit's
    own weighing closed: a read nobody confirmed."""
    operations, _calls, now, _seen = _limited_operations(tmp_path, cover=9)
    revision = operations.read().revision
    for task in ("cover_taste_build", "cover_taste_judge"):
        revision = operations.configure_lab(
            "anthropic", revision, "", "claude_sonnet", cast("Any", task)
        ).revision
    operations.set_monthly_limit(30, 0)
    return operations, now


def test_the_owners_own_questions_and_taste_builds_are_not_held_only_limited(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 16: with a limit set and no read let ask, an automatic cover
    or description question and an uncleared judgement are held; the
    owner's Retry of a cover or a description, a taste profile build and a
    judgement the application cleared are asked. Each is still limited:
    once the month is used up, the owner's own question is refused."""
    from tests.support import reviewer_access_doubles

    # Each lab question priced at $0.01 at most.
    monkeypatch.setattr(
        reviewer_access_doubles,
        "charged",
        lambda charge, answer: charged(charge, answer, worst_case=10_000_000),
    )
    operations, now = _held_operations(tmp_path)
    for task in ("cover", "description"):
        with pytest.raises(ReviewerAccessApplicationError, match="^spending_held$"):
            _ask(operations, task)
    for dispatch in (
        operations.dispatch_cover_observation(owner=True),
        operations.dispatch_description_rewrite(owner=True),
    ):
        assert dispatch.runner(dispatch.profile, b"i", b"{}", b"{}", ()) == "{}"
    _engine, _model, _profile, judged = operations.open_taste_judge()
    with pytest.raises(ReviewerAccessApplicationError, match="^spending_held$"):
        judged._charge.open(1_000)
    for opened in (
        operations.open_taste_build()[2],
        operations.open_taste_judge(cleared=True)[3],
    ):
        opened._charge.open(1_000)
        opened._charge.settle(1_000)
    # The rest of the month, used up.
    _spend(operations, now[0], 30 * _DOLLAR - operations.spending().used)
    owner = operations.dispatch_cover_observation(owner=True)
    with pytest.raises(ReviewerAccessApplicationError, match="^spending_limit$"):
        owner.runner(owner.profile, b"i", b"{}", b"{}", ())
    with pytest.raises(ReviewerAccessApplicationError, match="^spending_limit$"):
        operations.open_taste_build()[2]._charge.open(1_000)


def test_with_no_limit_nothing_is_held_and_nothing_waits(tmp_path: Any) -> None:
    """Decision 18: with no limit every question is asked, the suggestions
    are cleared and nothing waits; the estimates are still given."""
    operations, _calls, _now, _seen = _limited_operations(tmp_path, cover=9)
    _let_ask(cast("Any", operations._repository)._connection)
    store = cast("Any", operations._repository)
    store._connection.execute("UPDATE reviewer_spending_state SET asking=0")
    assert _ask(operations) == "{}" and _ask(operations, "description") == "{}"
    assert operations.suggestions_cleared(10_000) is True
    view = operations.spending()
    assert (view.limit, view.waiting) == (None, None)
    assert {row.engine for row in view.estimates} == {"anthropic"}


def test_the_suggestions_due_wait_unless_the_window_is_open_or_the_owner_pressed(
    tmp_path: Any,
) -> None:
    """Decision 16: a taste model has no estimate until 20 of its questions
    are settled, so under a limit the due suggestions wait until a read is
    let ask or the owner presses. The taste page says they wait; the group
    Activity weighs is the wake's, covers and descriptions only, so its
    estimate and fit are the ones the wake acts on (R6)."""
    operations, _now = _held_operations(tmp_path)
    assert operations.suggestions_cleared(310) is False
    view = operations.spending()
    assert view.waiting is None
    assert view.taste.suggestions_held is True
    view = operations.ask_until_the_limit(view.revision)
    assert operations.suggestions_cleared(310) is True
    assert operations.spending().taste.suggestions_held is False


@pytest.mark.parametrize("judge", ("claude_sonnet", None))
def test_a_profiles_estimate_includes_its_check_on_the_owners_picks(
    tmp_path: Any, judge: Any
) -> None:
    """#1418: 12 questions of the suggestion model, or of the profile's own
    while none is chosen; no estimate until both are known."""
    operations, _now = _held_operations(tmp_path)
    document = operations._keys()[0]
    if judge is None:
        document = document.model_copy(update={"cover_taste_judge": None})
    build = ("cover_taste_build", "anthropic", "claude-sonnet-5-5")
    check = ("cover_taste_judge", "anthropic", "claude-sonnet-5-5")
    group = cast("Any", SimpleNamespace(settled={build: (800, 20)}, bounds={}))
    assert _profile_estimate(group, document) is None
    group.settled[check] = (100, 20)
    assert _profile_estimate(group, document) == 40 + 12 * 5


def test_without_holds_the_group_and_only_a_new_month_or_limit_voids_it(
    tmp_path: Any,
) -> None:
    """Decision 12: the owner's 'without' is kept for this month and limit;
    the group is not released by itself while it holds. A raised limit
    voids it, and an answer with no limit set keeps nothing."""
    operations, now = _held_operations(tmp_path)
    store = cast("Any", operations._repository)
    operations.answer_spending("without")
    answer = "SELECT answer,answer_month,pressed FROM reviewer_spending_limit"
    assert store._connection.execute(answer).fetchall() == [("without", "1970-01", 0)]
    group = store.spending_group(now[0])
    assert (group.answer, group.pressed) == ("without", False)
    view = operations.set_monthly_limit(40, operations.spending().revision)
    assert store.spending_group(now[0]).answer is None
    view = operations.set_monthly_limit(None, view.revision)
    operations.answer_spending("ask")
    assert store.spending_group(now[0]).answer is None
    # With no limit 'ask' opens no window, so a limit set later holds.
    assert store.spending_group(now[0]).asking is False
    operations.set_monthly_limit(40, view.revision)
    operations.answer_spending("ask")
    # 'ask' opens the window once the click's work is queued: idle, the
    # next wake closes it.
    assert store.spending_group(now[0]).asking is True
    assert operations.resume_after_spending() is False
    assert store.spending_group(now[0]).asking is False


def test_an_idle_wake_with_nothing_changed_writes_nothing(tmp_path: Any) -> None:
    """S8: once weighed, an idle wake runs no write at all, so the database
    adds no frame; a read beginning and ending each write once."""
    operations, _now = _held_operations(tmp_path)
    store = cast("Any", operations._repository)
    operations.resume_after_spending()
    before = store._connection.total_changes
    for _wake in range(5):
        assert operations.resume_after_spending() is False
    assert store._connection.total_changes == before
    store._connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,"
        "library_id,producer_fingerprint,state,requested_at,updated_at) "
        "VALUES(?,'primary','ebooks','lib',?,'processing',1,1)",
        ("review_scan_" + "0" * 64, "0" * 64),
    )
    begun = store._connection.total_changes
    operations.resume_after_spending()
    operations.resume_after_spending()
    assert store._connection.total_changes == begun + 1
    store._connection.execute("UPDATE review_preparation_scans SET state='completed'")
    ended = store._connection.total_changes
    operations.resume_after_spending()
    operations.resume_after_spending()
    assert store._connection.total_changes == ended + 1


def test_a_model_change_is_estimated_at_one_question_a_work_after_any_read(
    tmp_path: Any,
) -> None:
    """2278-u2-settled: a model change asks each work once a task, so its
    estimate is a question a work whatever the last read asked; a read
    that needed no new question does not make it free (ADR-0120
    decision 12)."""
    operations, _now = _held_operations(tmp_path)
    store = cast("Any", operations._repository)
    store._connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,"
        "library_id,producer_fingerprint,state,requested_at,updated_at,total) "
        "VALUES(?,'primary','ebooks','lib',?,'processing',1,1,40)",
        ("review_scan_" + "0" * 64, "0" * 64),
    )
    operations.resume_after_spending()
    store._connection.execute("UPDATE review_preparation_scans SET state='completed'")
    operations.resume_after_spending()
    rows = operations.spending().estimates
    assert rows
    for row in rows:
        assert row.works == 40
        assert row.per_question is not None
        assert row.estimate == row.per_question * 40


def test_a_read_that_ends_after_a_limit_is_set_or_lowered_releases_what_fits() -> None:
    """S9, R4: a limit first set or lowered releases nothing by itself, but
    the end of a read during which it was set still weighs the read's held
    questions, and releases them when they fit."""
    from mechanical_librarian.application.reviewer_access import (
        SpendingGroup,
        SpendingLimit,
        _weigh,
    )

    document = ReviewerAccessDocument(
        schema_version=REVIEWER_ACCESS_SCHEMA,
        revision=1,
        description_rewrite=OpenAITaskSelection(engine="openai", family="gpt_luna"),
    )

    def group(evaluated: tuple[str, int, int | None], ended: bool) -> SpendingGroup:
        return SpendingGroup(
            SpendingLimit(30, 2),
            "2024-10",
            0,
            evaluated,
            ended,
            False,
            False,
            (0, 1),
            (0, 0),
            1,
            False,
            None,
            False,
            2,
            {},
            {},
            (),
        )

    assert _weigh(group(("2024-10", 2, 30), True), document) == "fitting"
    for earlier in (("2024-10", 1, None), ("2024-10", 1, 40)):
        assert _weigh(group(earlier, True), document) == "fitting"
        assert _weigh(group(earlier, False), document) == "none"


def _scanned(operations: ReviewerAccessOperations, works: int) -> None:
    """One library's latest scan, read to its end with ``works`` works."""
    cast("Any", operations._repository)._connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,"
        "library_id,producer_fingerprint,state,requested_at,updated_at,total) "
        "VALUES(?,'primary','ebooks','lib',?,'completed',1,1,?)",
        ("review_scan_" + "0" * 64, "0" * 64, works),
    )


def test_a_tested_openrouter_description_model_comes_with_its_estimate() -> None:
    """R5: a description model tested on OpenRouter, its prices known, has
    an estimate for every work as any listed model has, so choosing it asks
    first when it does not fit (ADR-0120 decision 12)."""
    operations, _calls = _operations()
    _scanned(operations, 40)
    tested = operations.test_description_model("secret-key", "example/new")
    assert tested.estimate is not None
    assert (tested.estimate.task, tested.estimate.engine, tested.estimate.model) == (
        "description_rewrite",
        "openrouter",
        "example/new",
    )
    assert tested.estimate.works == 40
    assert tested.estimate.per_question is not None
    assert tested.estimate.estimate == tested.estimate.per_question * 40


def test_a_price_too_large_to_count_leaves_no_estimate_and_the_page_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-obs2: an OpenRouter price at the bound a saved selection allows
    makes estimates no wire amount can hold; there is then no estimate, and
    the spending page still reads."""
    from dataclasses import replace

    from tests.support import reviewer_access_doubles

    def absurd(self: Any) -> Any:
        return replace(
            self.probe(),
            observed_at=1,
            prompt_price="1000000",
            completion_price="1000000",
            request_price="0",
        )

    monkeypatch.setattr(
        reviewer_access_doubles._OpenRouter, "probe_description", absurd
    )
    operations, _calls = _operations()
    _scanned(operations, 1_722)
    revision = operations.configure_openrouter(
        expected_revision=1,
        api_key="secret-key",
        model="example/dear",
        task="description_rewrite",
    ).revision
    operations.set_monthly_limit(30, 0)
    assert operations.revision_is_current(revision)
    view = operations.spending()
    row = next(
        row
        for row in view.estimates
        if (row.engine, row.model) == ("openrouter", "example/dear")
    )
    assert (row.per_question, row.estimate) == (None, None)
    assert operations.test_description_model("", "example/dear").estimate is not None
