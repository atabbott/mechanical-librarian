from __future__ import annotations

import sqlite3

import pytest
from pydantic import TypeAdapter

from mechanical_librarian.adapters.persistence.setup_state import SetupStateStore
from mechanical_librarian.application.setup_connection import (
    SetupConnectionOperation,
    SetupConnectionVerification,
)
from mechanical_librarian.application.setup_journey import (
    SetupJourneyError,
    SetupJourneyOperation,
)
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    LibrarySettings,
    ProviderSettings,
)
from mechanical_librarian.domain.setup_state import (
    SetupLibraryCandidate,
    SetupStateDocument,
    SetupStep,
    claim_token_digest,
)

_BOOTSTRAP = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$hash"
_CLAIM_TOKEN = "deployment-held-claim-token-0123456789abcdef"
_PROVIDER: TypeAdapter[ProviderSettings] = TypeAdapter(ProviderSettings)


def _store() -> tuple[sqlite3.Connection, SetupStateStore]:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute(
        "CREATE TABLE owner_settings (singleton INTEGER PRIMARY KEY,revision INTEGER,document TEXT)"
    )
    connection.execute(
        "CREATE TABLE owner_setting_secrets (field_id TEXT PRIMARY KEY,value TEXT)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY,revision INTEGER,document TEXT)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT)"
    )
    return connection, SetupStateStore(connection)


def _connected(store: SetupStateStore) -> SetupStateDocument:
    state = store.initialize(claim_token_digest(_CLAIM_TOKEN))
    state = store.claim_owner(
        expected_revision=state.revision,
        # The claimed verifier is the one later promotion retains.
        owner_verifier=_BOOTSTRAP,
        claim_token=_CLAIM_TOKEN,
    )
    return SetupConnectionOperation(
        SetupConnectionVerification(lambda _endpoint, _key: None), store, _BOOTSTRAP
    ).connect(2, "primary", "https://abs.invalid", "abs-secret")


def _journey(
    store: SetupStateStore,
    candidates: tuple[SetupLibraryCandidate, ...] = (),
    mounts: dict[str, tuple[str, ...]] | None = None,
) -> SetupJourneyOperation:
    return SetupJourneyOperation(
        store,
        _BOOTSTRAP,
        lambda _document: candidates,
        {} if mounts is None else mounts,
    )


_FOUND = SetupLibraryCandidate(
    library_id="books",
    name="Books",
    media_kind="book",
    service_paths=("/service/books",),
)


_BOOKS = LibrarySettings(
    name="books", connection="primary", library_id="books", media_kind="book"
)


def _sources_ready(
    store: SetupStateStore, candidate: SetupLibraryCandidate = _FOUND
) -> tuple[SetupStateDocument, SetupJourneyOperation]:
    """Record one library whose reported folder is found, so sources is next."""
    state = _connected(store)
    journey = _journey(store, (candidate,), {"/service/books": ("books",)})
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id=candidate.library_id,
                media_kind="book",
            )
        ],
    )
    assert state.next_step() == "providers"
    return state, journey


def test_provider_keys_and_open_library_contact_are_recorded_without_exposure() -> None:
    connection, store = _store()
    state, journey = _sources_ready(store)
    providers = [
        _PROVIDER.validate_python(
            {
                "name": "hardcover",
                "adapter": "hardcover",
                "enabled": True,
                "cover_enabled": False,
            }
        ),
        _PROVIDER.validate_python(
            {
                "name": "inventaire",
                "adapter": "inventaire",
                "enabled": True,
                "cover_enabled": True,
            }
        ),
        _PROVIDER.validate_python(
            {
                "name": "open",
                "adapter": "open_library",
                "enabled": True,
                "cover_enabled": False,
                "contact_email": "operator@example.invalid",
            }
        ),
    ]

    recorded = journey.providers(
        state.revision, providers, {"provider.hardcover.key": "provider-secret"}
    )

    assert recorded.providers[1].adapter == "inventaire"
    assert recorded.providers[1].cover_enabled is True
    assert recorded.providers[2].contact_email == "operator@example.invalid"  # type: ignore[union-attr]
    # Every library compares every enabled source.
    assert recorded.libraries[0].provider_connections == [
        "hardcover",
        "inventaire",
        "open",
    ]
    assert "provider-secret" not in recorded.model_dump_json()
    assert connection.execute(
        "SELECT field_id FROM owner_setting_secrets ORDER BY field_id"
    ).fetchall() == [
        ("connection.primary.key",),
        ("owner.password.verifier",),
        ("provider.hardcover.key",),
    ]


def test_library_selection_rechecks_discovery_and_rejects_none_or_unsupported() -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(
        store,
        (
            SetupLibraryCandidate(library_id="books", name="Books", media_kind="book"),
            SetupLibraryCandidate(
                library_id="podcasts", name="Podcasts", media_kind="unsupported"
            ),
        ),
    )
    with pytest.raises(SetupJourneyError) as empty:
        journey.libraries(state.revision, [])
    with pytest.raises(SetupJourneyError) as unsupported:
        journey.libraries(
            state.revision,
            [
                LibrarySettings(
                    name="podcasts",
                    connection="primary",
                    library_id="podcasts",
                    media_kind="audiobook",
                )
            ],
        )

    assert empty.value.code == "invalid_libraries"
    assert unsupported.value.code == "invalid_libraries"
    assert store.read(_BOOTSTRAP).next_step() == "libraries"


def test_library_selection_rejects_duplicate_canonical_local_names() -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(
        store,
        (
            SetupLibraryCandidate(library_id="one", name="One", media_kind="book"),
            SetupLibraryCandidate(library_id="two", name="Two", media_kind="book"),
        ),
    )

    with pytest.raises(SetupJourneyError) as error:
        journey.libraries(
            state.revision,
            [
                LibrarySettings(
                    name="books",
                    connection="primary",
                    library_id=library_id,
                    media_kind="ebook",
                )
                for library_id in ("one", "two")
            ],
        )

    assert error.value.code == "invalid_libraries"
    assert store.read(_BOOTSTRAP) == state


@pytest.mark.parametrize(
    "second", ("Reading Shelf", "reading shelf", "READING SHELF", " Reading Shelf ")
)
def test_library_selection_refuses_a_display_name_another_library_carries(
    second: str,
) -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(
        store,
        (
            SetupLibraryCandidate(
                library_id="one", name="Reading Shelf", media_kind="book"
            ),
            SetupLibraryCandidate(library_id="two", name=second, media_kind="book"),
        ),
    )

    with pytest.raises(SetupJourneyError) as error:
        journey.libraries(
            state.revision,
            [
                LibrarySettings(
                    name="reading-shelf",
                    connection="primary",
                    library_id="one",
                    media_kind="book",
                ),
                LibrarySettings(
                    name="split-shelf",
                    connection="primary",
                    library_id="two",
                    media_kind="book",
                ),
            ],
        )

    assert error.value.code == "invalid_library_display_name_duplicate"
    assert store.read(_BOOTSTRAP) == state


def test_library_selection_preserves_discovered_name() -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(
        store,
        (
            SetupLibraryCandidate(
                library_id="one",
                name="Ebooks & Audiobooks: Collected Editions",
                media_kind="book",
            ),
            SetupLibraryCandidate(
                library_id="two", name="  Second Shelf ", media_kind="book"
            ),
        ),
    )

    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id="one",
                media_kind="book",
            ),
            # A name sent by a direct caller is not kept either.
            LibrarySettings(
                name="personal",
                display_name="My Reading Shelf",
                connection="primary",
                library_id="two",
                media_kind="book",
            ),
        ],
    )

    assert [library.display_name for library in state.libraries] == [
        "Ebooks & Audiobooks: Collected Editions",
        "Second Shelf",
    ]


def test_colliding_discovered_names_keep_unique_stable_names_and_exact_labels() -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(
        store,
        (
            SetupLibraryCandidate(library_id="one", name="Books", media_kind="book"),
            SetupLibraryCandidate(library_id="two", name="Books!", media_kind="book"),
        ),
    )

    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id="one",
                media_kind="book",
            ),
            LibrarySettings(
                name="books-2",
                connection="primary",
                library_id="two",
                media_kind="book",
            ),
        ],
    )

    assert [(library.name, library.display_name) for library in state.libraries] == [
        ("books", "Books"),
        ("books-2", "Books!"),
    ]


def test_providers_step_reads_libraries_to_suggest_and_records_nothing() -> None:
    _connection, store = _store()
    candidate = SetupLibraryCandidate(
        library_id="audio",
        name="Audio",
        media_kind="book",
        audiobooks_only=True,
        service_paths=("/service/books",),
    )
    state, journey = _sources_ready(store, candidate)

    assert state.next_step() == "providers"
    assert journey.discover(state.revision) == (candidate,)
    assert store.read(_BOOTSTRAP) == state


class _CodedFailure(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"private detail {code}")


@pytest.mark.parametrize(
    "code",
    ["name_resolution", "refused", "tls", "timeout", "unauthorized", "private"],
)
def test_library_discovery_keeps_the_closed_connection_codes(code: str) -> None:
    _connection, store = _store()
    state = _connected(store)

    def fail(document: SetupStateDocument) -> tuple[SetupLibraryCandidate, ...]:
        del document
        raise _CodedFailure(code)

    journey = SetupJourneyOperation(store, _BOOTSTRAP, fail, {})
    with pytest.raises(SetupJourneyError) as error:
        journey.discover(state.revision)

    assert error.value.code == ("unavailable" if code == "private" else code)
    assert store.read(_BOOTSTRAP) == state


def test_library_discovery_failure_is_retryable_and_records_nothing() -> None:
    _connection, store = _store()
    state = _connected(store)

    def fail(document: SetupStateDocument) -> tuple[SetupLibraryCandidate, ...]:
        del document
        raise RuntimeError("private detail")

    journey = SetupJourneyOperation(store, _BOOTSTRAP, fail, {})

    with pytest.raises(SetupJourneyError) as error:
        journey.discover(state.revision)

    assert error.value.code == "unavailable"
    assert "private detail" not in str(error.value)
    assert store.read(_BOOTSTRAP) == state


def test_mount_comparison_records_matched_ambiguous_missing_and_unavailable() -> None:
    _connection, store = _store()
    state = _connected(store)
    candidates = tuple(
        SetupLibraryCandidate(library_id=name, name=name.title(), media_kind="book")
        for name in ("matched", "ambiguous", "unmatched", "audio")
    )
    journey = _journey(
        store,
        candidates,
        {"/matched": ("books",), "/ambiguous": ("a", "b")},
    )
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name=name,
                connection="primary",
                library_id=name,
                media_kind="book",
            )
            for name in ("matched", "ambiguous", "unmatched", "audio")
        ],
    )
    # Audiobookshelf reported no folders, so the folder step asks for them.
    assert {value.state for value in state.mounts} == {"unavailable"}
    assert state.next_step() == "mounts"

    state = journey.mounts(
        state.revision,
        {
            "matched": "/matched",
            "ambiguous": "/ambiguous",
            "unmatched": "/missing",
            "audio": None,
        },
    )

    assert {value.library: value.state for value in state.mounts} == {
        "ambiguous": "ambiguous",
        "audio": "unavailable",
        "matched": "matched",
        "unmatched": "missing",
    }
    assert state.next_step() == "mounts"
    assert "mounts" not in state.completed_steps
    assert (
        next(value for value in state.libraries if value.name == "matched").mount
        == "books"
    )


def test_mount_retest_uses_discovered_service_path_without_browser_input() -> None:
    _connection, store = _store()
    state = _connected(store)
    mounts: dict[str, tuple[str, ...]] = {}
    journey = _journey(store, (_FOUND,), mounts)
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id="books",
                media_kind="book",
            )
        ],
    )
    assert state.mounts[0].state == "missing"
    assert state.next_step() == "mounts"

    # The folder is added to the container, then checked again.
    mounts["/service/books"] = ("books",)
    state = journey.mounts(state.revision, {"books": None})
    assert state.mounts[0].state == "matched"
    assert state.libraries[0].mount == "books"
    assert state.next_step() == "providers"


def test_a_found_folder_keeps_the_path_it_was_found_with_while_another_is_checked() -> (
    None
):
    _connection, store = _store()
    state = _connected(store)
    candidates = tuple(
        SetupLibraryCandidate(
            library_id=name,
            name=name.title(),
            media_kind="book",
            service_paths=(f"/reported/{name}",),
        )
        for name in ("books", "audio")
    )
    mounts: dict[str, tuple[str, ...]] = {"/owner/books": ("books",)}
    journey = _journey(store, candidates, mounts)
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name=name, connection="primary", library_id=name, media_kind="book"
            )
            for name in ("books", "audio")
        ],
    )
    assert {value.state for value in state.mounts} == {"missing"}

    # The owner corrects one path; the other folder is still not found.
    state = journey.mounts(state.revision, {"books": "/owner/books", "audio": None})
    assert {value.library: value.state for value in state.mounts} == {
        "audio": "missing",
        "books": "matched",
    }

    # The found library's field is hidden now, so it comes back without a path.
    # It keeps its match while the other folder is found.
    mounts["/owner/audio"] = ("audio",)
    state = journey.mounts(state.revision, {"books": None, "audio": "/owner/audio"})
    assert {value.library: value.state for value in state.mounts} == {
        "audio": "matched",
        "books": "matched",
    }
    assert {value.name: value.mount for value in state.libraries} == {
        "audio": "audio",
        "books": "books",
    }
    assert state.next_step() == "providers"


@pytest.mark.parametrize(
    ("service_paths", "mounts", "expected"),
    (
        (
            ("/service/one", "/service/missing"),
            {"/service/one": ("books",)},
            "missing",
        ),
        (
            ("/service/one", "/service/two"),
            {"/service/one": ("books",), "/service/two": ("other",)},
            "ambiguous",
        ),
        (
            ("/service/one", "/service/ambiguous"),
            {
                "/service/one": ("books",),
                "/service/ambiguous": ("books", "other"),
            },
            "ambiguous",
        ),
    ),
    ids=("missing-folder", "mixed-mounts", "ambiguous-folder"),
)
def test_every_discovered_service_path_must_resolve_to_one_consistent_mount(
    service_paths: tuple[str, ...],
    mounts: dict[str, tuple[str, ...]],
    expected: str,
) -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(
        store,
        (
            SetupLibraryCandidate(
                library_id="books",
                name="Books",
                media_kind="book",
                service_paths=service_paths,
            ),
        ),
        mounts,
    )
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id="books",
                media_kind="book",
            )
        ],
    )
    assert state.mounts[0].state == expected
    assert state.next_step() == "mounts"

    state = journey.mounts(state.revision, {"books": None})

    assert state.mounts[0].state == expected
    assert state.libraries[0].mount is None
    assert state.next_step() == "mounts"


def test_every_discovered_service_path_may_resolve_to_the_same_mount() -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(
        store,
        (
            SetupLibraryCandidate(
                library_id="books",
                name="Books",
                media_kind="book",
                service_paths=("/service/one", "/service/two"),
            ),
        ),
        {"/service/one": ("books",), "/service/two": ("books",)},
    )
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id="books",
                media_kind="book",
            )
        ],
    )

    assert state.mounts[0].state == "matched"
    assert state.libraries[0].mount == "books"
    assert state.next_step() == "providers"


def test_change_removes_dependent_answers_and_only_their_secrets() -> None:
    connection, store = _store()
    state, journey = _sources_ready(store)
    provider = _PROVIDER.validate_python(
        {
            "name": "hardcover",
            "adapter": "hardcover",
            "enabled": True,
            "cover_enabled": False,
        }
    )
    state = journey.providers(
        state.revision, [provider], {"provider.hardcover.key": "provider-secret"}
    )

    changed = journey.change(state.revision, "providers")

    assert changed.next_step() == "providers"
    assert changed.libraries[0].provider_connections == []
    assert connection.execute(
        "SELECT field_id FROM owner_setting_secrets ORDER BY field_id"
    ).fetchall() == [("connection.primary.key",), ("owner.password.verifier",)]


@pytest.mark.parametrize(
    "step", ("mounts", "providers", "reviewer"), ids=("mounts", "providers", "reviewer")
)
def test_a_step_not_yet_answered_cannot_be_reopened(step: SetupStep) -> None:
    _, store = _store()
    connected = _connected(store)
    journey = _journey(store, (_FOUND,))
    # Straight after the connection, no later step has an answer.
    with pytest.raises(SetupJourneyError, match="invalid_change"):
        journey.change(connected.revision, step)
    assert store.read() == connected
    # The library's folder is not found, so the folder step stays unanswered.
    waiting = journey.libraries(connected.revision, [_BOOKS])
    assert waiting.next_step() == "mounts"
    with pytest.raises(SetupJourneyError, match="invalid_change"):
        journey.change(waiting.revision, step)
    assert store.read() == waiting


@pytest.mark.parametrize(
    "sources",
    (
        pytest.param(
            (
                {"name": "source", "adapter": "inventaire", "enabled": True},
                {"name": "source", "adapter": "audnexus", "enabled": True},
            ),
            id="one-name-twice",
        ),
        pytest.param(
            (
                {
                    "name": "source",
                    "adapter": "inventaire",
                    "enabled": False,
                    "cover_enabled": True,
                },
            ),
            id="covers-from-a-source-that-is-off",
        ),
        pytest.param(
            ({"name": "source", "adapter": "open_library", "enabled": True},),
            id="open-library-without-a-contact",
        ),
    ),
)
def test_sources_the_last_step_could_not_save_are_refused_at_their_step(
    sources: tuple[dict[str, object], ...],
) -> None:
    _, store = _store()
    state, journey = _sources_ready(store)

    with pytest.raises(SetupJourneyError, match="invalid_providers"):
        journey.providers(
            state.revision, [_PROVIDER.validate_python(value) for value in sources], {}
        )

    assert store.read() == state


@pytest.mark.parametrize(
    "adapter", ("hardcover", "google_books"), ids=("hardcover", "google-books")
)
def test_a_source_that_needs_a_key_is_refused_for_the_key_it_lacks(
    adapter: str,
) -> None:
    _, store = _store()
    state, journey = _sources_ready(store)
    source = _PROVIDER.validate_python(
        {"name": "source", "adapter": adapter, "enabled": True}
    )

    with pytest.raises(SetupJourneyError, match="missing_provider_key"):
        journey.providers(state.revision, [source], {})
    assert store.read() == state

    # Reopening the step forgets the key, so the next answer needs it again.
    answered = journey.providers(
        state.revision, [source], {"provider.source.key": "provider-secret"}
    )
    reopened = journey.change(answered.revision, "providers")
    with pytest.raises(SetupJourneyError, match="missing_provider_key"):
        journey.providers(reopened.revision, [source], {})


def test_kickoff_atomically_promotes_and_preserves_connection_secret() -> None:
    connection, store = _store()
    state = _connected(store)
    candidate = SetupLibraryCandidate(
        library_id="books", name="Books", media_kind="book"
    )
    journey = _journey(store, (candidate,), {"/library": ("books",)})
    google = _PROVIDER.validate_python(
        {
            "name": "google",
            "adapter": "google_books",
            "enabled": True,
            "cover_enabled": False,
        }
    )
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id="books",
                media_kind="book",
            )
        ],
    )
    state = journey.mounts(state.revision, {"books": "/library"})
    state = journey.providers(
        state.revision, [google], {"provider.google.key": "google-secret"}
    )
    state = journey.reviewer(state.revision, 1, "skipped")

    journey.kick_off(state.revision)

    document = connection.execute("SELECT document FROM owner_settings").fetchone()[0]
    assert f'"schema_version":"{OWNER_SETTINGS_SCHEMA}"' in document
    assert '"pending_restart":[]' in document
    assert '"provider_connections":["google"]' in document
    assert connection.execute(
        "SELECT field_id,value FROM owner_setting_secrets ORDER BY field_id"
    ).fetchall() == [
        ("connection.primary.key", "abs-secret"),
        ("owner.password.verifier", _BOOTSTRAP),
        ("provider.google.key", "google-secret"),
    ]

    before = (
        connection.execute("SELECT revision,document FROM owner_settings").fetchall(),
        connection.execute(
            "SELECT field_id,value FROM owner_setting_secrets ORDER BY field_id"
        ).fetchall(),
    )
    with pytest.raises(SetupJourneyError, match="stale"):
        journey.kick_off(state.revision)
    after = (
        connection.execute("SELECT revision,document FROM owner_settings").fetchall(),
        connection.execute(
            "SELECT field_id,value FROM owner_setting_secrets ORDER BY field_id"
        ).fetchall(),
    )
    assert after == before


class _CountingStore:
    """Count the setup writes a step makes through the real store."""

    def __init__(self, store: SetupStateStore) -> None:
        self._store = store
        self.writes = 0

    def __getattr__(self, name: str) -> object:
        return getattr(self._store, name)

    def write(self, *args: object, **kwargs: object) -> SetupStateDocument:
        self.writes += 1
        return self._store.write(*args, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("mounts", "expected_next", "expected_states"),
    (
        (
            {"/service/books": ("books",), "/service/audio": ("audio",)},
            "providers",
            {"books": "matched", "audio": "matched"},
        ),
        (
            {"/service/books": ("books",)},
            "mounts",
            {"books": "matched", "audio": "missing"},
        ),
    ),
    ids=("all-found", "one-not-found"),
)
def test_library_selection_compares_folders_with_the_reported_paths_in_one_write(
    mounts: dict[str, tuple[str, ...]],
    expected_next: str,
    expected_states: dict[str, str],
) -> None:
    _connection, store = _store()
    state = _connected(store)
    counting = _CountingStore(store)
    journey = SetupJourneyOperation(
        counting,  # type: ignore[arg-type]
        _BOOTSTRAP,
        lambda _document: (
            _FOUND,
            SetupLibraryCandidate(
                library_id="audio",
                name="Audio",
                media_kind="book",
                audiobooks_only=True,
                service_paths=("/service/audio",),
            ),
        ),
        mounts,
    )

    recorded = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name=name, connection="primary", library_id=name, media_kind="book"
            )
            for name in ("books", "audio")
        ],
    )

    assert counting.writes == 1
    assert recorded.revision == state.revision + 1
    assert recorded.next_step() == expected_next
    assert {value.library: value.state for value in recorded.mounts} == (
        expected_states
    )
    assert {value.name: value.mount for value in recorded.libraries} == {
        name: (name if result == "matched" else None)
        for name, result in expected_states.items()
    }
    assert store.read(_BOOTSTRAP) == recorded


def test_sources_and_start_refuse_while_a_folder_is_not_found() -> None:
    _connection, store = _store()
    state = _connected(store)
    journey = _journey(store, (_FOUND,), {})
    state = journey.libraries(
        state.revision,
        [
            LibrarySettings(
                name="books",
                connection="primary",
                library_id="books",
                media_kind="book",
            )
        ],
    )
    assert state.next_step() == "mounts"

    with pytest.raises(SetupJourneyError) as sources:
        journey.providers(state.revision, [], {})
    with pytest.raises(SetupJourneyError) as start:
        journey.kick_off(state.revision)
    with pytest.raises(SetupJourneyError) as reviewer:
        journey.reviewer(state.revision, 1, "skipped")

    assert sources.value.code == "stale"
    assert start.value.code == "stale"
    assert reviewer.value.code == "stale"
    assert store.read(_BOOTSTRAP) == state
