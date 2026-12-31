from __future__ import annotations

import hashlib
import inspect
import sqlite3
import threading
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any, cast, get_protocol_members, get_type_hints

import pytest

from mechanical_librarian.application import operations as operations_module
from mechanical_librarian.application import (
    review_application as review_application_module,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationError,
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.metadata_policy import (
    AutomaticSafetyControls,
    AutomaticSafetyRepository,
    MetadataPolicyApplicationError,
    PolicyImpactRepository,
)
from mechanical_librarian.application.operations import TimingRepository
from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
    OwnerSettingsRepository,
)
from mechanical_librarian.application.review_application import (
    CaseDetailView,
    ReviewApplication,
    ReviewApplicationError,
    compose_review_application,
)
from mechanical_librarian.application.review_pipeline import (
    PipelineProgress,
    ReviewPipelineError,
    ReviewPreparationSupervisor,
    TargetConnectionCondition,
    pipeline_scan_id,
)
from mechanical_librarian.application.review_web import (
    REVIEW_ATTENTION_SCHEMA,
    REVIEW_CASE_DETAIL_SCHEMA,
    REVIEW_LIBRARY_SCHEMA,
    InspectCurrentReviewCase,
    RecordHumanDecision,
    ReviewWebError,
)
from mechanical_librarian.domain.description_advice import DescriptionAdviceBinding
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.web import create_review_app
from mechanical_librarian.interfaces.web.app import _PreparationResponse
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    set_aside_sidecars,
)
from tests.support.review_cases import _report
from tests.support.review_web_doubles import FakeReviewRepository

_NOW = 1_000


@pytest.fixture
def repository() -> FakeReviewRepository:
    """One fake store holding a single actionable review case."""

    report = _report()
    return FakeReviewRepository(
        ReviewCase.create(evaluate_report(report), report), report
    )


@pytest.fixture
def application(repository: FakeReviewRepository) -> ReviewApplication:
    return compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
    )


# The two tests below prove the composed policy store declares both seams it is
# bound to.
#
# `compose_review_application` builds a policy notebook and the owner-only
# automatic-safety controls from one `policy_store`. `AutomaticSafetyControls`
# accepted `object` and cast to the protocol it names, so a store without the
# safety members composed cleanly and turned every safety read, pause,
# suspend, and recover on the served path into "automatic safety is
# unavailable" -- a capability outage wearing a storage-failure message
# (#658).


def test_composed_policy_store_declares_the_safety_seam() -> None:
    safety = get_protocol_members(AutomaticSafetyRepository)
    declared = get_type_hints(compose_review_application)["policy_store"]
    assert safety <= get_protocol_members(declared)
    # The notebook's own contract does not carry these members, so the
    # assertion above is a live check of what the composition declares
    # rather than a restatement of the policy contract.
    assert frozenset() == safety & get_protocol_members(PolicyImpactRepository)


@pytest.mark.parametrize(
    "parameter",
    (
        "state_owner",
        "session_store",
        "case_store",
        "decision_store",
        "library_store",
        "policy_store",
    ),
)
def test_shared_double_implements_every_port_it_is_composed_into(
    repository: FakeReviewRepository, parameter: str
) -> None:
    # Stated by reflection rather than left to call sites (#780): the served
    # transport fixture composes the double through an unannotated argument,
    # so the type gate never sees most of its bindings.
    port = get_type_hints(compose_review_application)[parameter]
    assert set() == {
        name
        for name in get_protocol_members(port)
        if not callable(getattr(repository, name, None))
    }


def test_automatic_safety_controls_declare_the_store_they_require() -> None:
    assert (
        AutomaticSafetyRepository
        is get_type_hints(AutomaticSafetyControls.__init__)["repository"]
    )


def test_named_case_operation_returns_bounded_view(
    application: ReviewApplication, repository: FakeReviewRepository
) -> None:
    view = application.case_detail(repository.case.review_case_id)

    assert view.review_case_id == repository.case.review_case_id
    assert view.current
    assert view.to_data()["schema_version"] == REVIEW_CASE_DETAIL_SCHEMA


def test_case_detail_carries_the_files_set_aside_through_the_view() -> None:
    """The composition root's view keeps Media health's set-aside list (#1795)."""
    report = admitted_audiobook_report(sidecars=set_aside_sidecars())
    store = FakeReviewRepository(
        ReviewCase.create(evaluate_report(report), report), report
    )
    detail = InspectCurrentReviewCase(store).run(store.case.review_case_id)

    view = CaseDetailView.from_data(detail)

    assert view.sidecars_set_aside
    assert view.to_data()["sidecars_set_aside"] == detail["sidecars_set_aside"]


def test_named_browse_operations_return_bounded_views(
    application: ReviewApplication,
) -> None:
    library = application.library(lens="all", search=None, limit=20, cursor=None)
    attention = application.attention(search=None, limit=20, cursor=None)

    assert library.schema_version == REVIEW_LIBRARY_SCHEMA
    assert library.counts["all"] == 1
    assert attention.schema_version == REVIEW_ATTENTION_SCHEMA
    assert attention.total == 1


def test_settings_commit_updates_live_cover_policy_inside_the_application_gate(
    repository: FakeReviewRepository,
) -> None:
    document = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 2,
            "connections": [{"name": "primary", "endpoint": "https://example.invalid"}],
            "libraries": [
                {
                    "name": "books",
                    "connection": "primary",
                    "library_id": "library",
                    "media_kind": "ebook",
                }
            ],
            "cover_preferences": {
                "avoid_promotional_text": True,
                "avoid_tie_in_branding": True,
                "prefer_minimal_composition": True,
            },
        }
    )

    class Settings:
        def read(self):
            return SimpleNamespace(document=document)

        def read_document(self):
            return document

        def write(
            self,
            _document,
            _revision,
            _secrets,
            live_update=None,
            *,
            accepted_at=0,
        ):
            assert accepted_at == _NOW
            with live_update or nullcontext():
                return SimpleNamespace(document=document)

    class Covers:
        def __init__(self) -> None:
            self.policy: CoverPolicy | None = None

        @contextmanager
        def policy_update(self, policy: CoverPolicy, _level: object):
            assert application._gate._is_owned()
            self.policy = policy
            yield

    covers = Covers()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(cast("OwnerSettingsRepository", Settings())),
        cover_considerations=cast("CoverConsiderationService", covers),
    )

    result = application.write_owner_settings(document, 1, ())

    assert result.document == document
    assert covers.policy == CoverPolicy(True, True, True)


def test_a_save_of_only_switching_binds_the_same_cover_policy(
    repository: FakeReviewRepository,
) -> None:
    """Switching is not part of the cover policy, so saving only it gives
    the live binding the policy it already had: no comparison is prepared
    again (#1372 PR 5, K3; dry proof b)."""
    base: dict[str, object] = {
        "schema_version": OWNER_SETTINGS_SCHEMA,
        "revision": 2,
        "connections": [{"name": "primary", "endpoint": "https://example.invalid"}],
        "libraries": [
            {
                "name": "books",
                "connection": "primary",
                "library_id": "library",
                "media_kind": "ebook",
            }
        ],
    }
    documents = [
        OwnerSettingsDocument.model_validate(
            {**base, "cover_preferences": {"taste_switching": switching}}
        )
        for switching in ("suggest_only", "automatic")
    ]
    saved: list[object] = []

    class Settings:
        def read(self):
            return SimpleNamespace(document=documents[0])

        def read_document(self):
            return documents[0]

        def write(
            self, document, _revision, _secrets, live_update=None, *, accepted_at=0
        ):
            with live_update or nullcontext():
                saved.append(document)
                return SimpleNamespace(document=document)

    bound: list[CoverPolicy] = []

    class Covers:
        @contextmanager
        def policy_update(self, policy: CoverPolicy, _level: object):
            bound.append(policy)
            yield

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(cast("OwnerSettingsRepository", Settings())),
        cover_considerations=cast("CoverConsiderationService", Covers()),
    )
    for document in documents:
        application.write_owner_settings(document, 1, ())

    assert saved == documents
    assert bound[0] == bound[1] == CoverPolicy()
    assert bound[0].reference == bound[1].reference


def _settings_with(
    endpoint: str, revision: int = 2, browser_address: str | None = None
) -> OwnerSettingsDocument:
    return OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": revision,
            "connections": [
                {
                    "name": "primary",
                    "endpoint": endpoint,
                    "browser_address": browser_address,
                }
            ],
            "libraries": [
                {
                    "name": "books",
                    "connection": "primary",
                    "library_id": "library",
                    "media_kind": "ebook",
                }
            ],
        }
    )


def _saved_settings(
    repository: FakeReviewRepository,
    saved: OwnerSettingsDocument,
    endpoint: str,
    browser_address: str | None = None,
) -> list[object]:
    """Save both addresses over `saved` and return what reached the store."""
    written: list[object] = []

    class Settings:
        def read_document(self):
            return saved

        def write(
            self, document, _revision, _secrets, live_update=None, *, accepted_at=0
        ):
            written.append(document)
            return SimpleNamespace(document=document)

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(cast("OwnerSettingsRepository", Settings())),
    )
    application.write_owner_settings(
        _settings_with(endpoint, browser_address=browser_address), 1, ()
    )
    return written


@pytest.mark.parametrize(
    "endpoint",
    (
        "192.168.1.10:13378",
        "library.local",
        "ftp://127.0.0.1",
        "http://",
        "http://:13378",
        "http://127.0.0.1:port",
        "http://127.0.0.1:99999",
        "http://library example",
        "\u202e",
    ),
    ids=(
        "no scheme",
        "bare name",
        "another scheme",
        "no host",
        "port alone",
        "port not a number",
        "port out of range",
        "space",
        "format character",
    ),
)
def test_an_address_with_no_scheme_or_host_is_refused_and_not_saved(
    repository: FakeReviewRepository, endpoint: str
) -> None:
    """The address is what is wrong, so the refusal is not `unavailable`
    (#2576)."""
    with pytest.raises(ReviewApplicationError) as error:
        _saved_settings(repository, _settings_with("http://127.0.0.1", 1), endpoint)
    assert error.value.code == "settings_invalid"


@pytest.mark.parametrize(
    "endpoint",
    (
        "http://192.168.1.10:13378/",
        "https://library.example.invalid/audiobookshelf",
        "http://abs_server:13378",
        "http://[::1]:13378",
    ),
    ids=("trailing slash", "path behind a proxy", "service name", "ipv6"),
)
def test_an_address_that_names_a_host_is_saved(
    repository: FakeReviewRepository, endpoint: str
) -> None:
    saved = _saved_settings(repository, _settings_with("http://127.0.0.1", 1), endpoint)
    assert saved == [_settings_with(endpoint)]


@pytest.mark.parametrize(
    "address",
    (
        "books.example.net",
        "https://owner:pass@books.example.net",
        "https://books.example.net?library=1",
        "https://books.example.net/#shelf",
    ),
    ids=("no scheme", "user and password", "query", "fragment"),
)
def test_a_browser_address_that_cannot_carry_a_link_is_refused_and_not_saved(
    repository: FakeReviewRepository, address: str
) -> None:
    """A work's path is added to it, and it shows in the page (#2876)."""
    endpoint = "http://127.0.0.1"
    with pytest.raises(ReviewApplicationError) as error:
        _saved_settings(repository, _settings_with(endpoint, 1), endpoint, address)
    assert error.value.code == "settings_invalid"


@pytest.mark.parametrize(
    "address",
    ("https://books.example.net/audiobookshelf", None),
    ids=("set", "cleared"),
)
def test_a_browser_address_is_saved_and_cleared(
    repository: FakeReviewRepository, address: str | None
) -> None:
    endpoint = "http://127.0.0.1"
    before = _settings_with(endpoint, 1, "https://earlier.example.net")
    saved = _saved_settings(repository, before, endpoint, address)
    assert saved == [_settings_with(endpoint, browser_address=address)]


def test_an_address_saved_before_this_check_does_not_block_other_settings(
    repository: FakeReviewRepository,
) -> None:
    saved = _saved_settings(repository, _settings_with("http://", 1), "http://")
    assert saved == [_settings_with("http://")]


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        (RuntimeError("synthetic binding fault"), "settings_unavailable"),
        (CoverConsiderationError("policy"), "settings_unavailable"),
        # Another save published its cover rules first (#2628).
        (CoverConsiderationError("stale"), "settings_stale"),
    ],
    ids=["unexpected", "refused", "overtaken"],
)
def test_live_cover_binding_fault_is_a_fixed_settings_failure(
    repository: FakeReviewRepository, fault: RuntimeError, code: str
) -> None:
    document = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 2,
            "connections": [{"name": "primary", "endpoint": "https://example.invalid"}],
            "libraries": [
                {
                    "name": "books",
                    "connection": "primary",
                    "library_id": "library",
                    "media_kind": "ebook",
                }
            ],
        }
    )

    class Settings:
        def read(self):
            return SimpleNamespace(document=document)

        def read_document(self):
            return document

        def write(
            self,
            _document,
            _revision,
            _secrets,
            live_update=None,
            *,
            accepted_at=0,
        ):
            assert accepted_at == _NOW
            with live_update or nullcontext():
                return SimpleNamespace(document=document)

    class Covers:
        @contextmanager
        def policy_update(self, _policy: CoverPolicy, _level: object):
            raise fault
            yield

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(cast("OwnerSettingsRepository", Settings())),
        cover_considerations=cast("CoverConsiderationService", Covers()),
    )

    with pytest.raises(ReviewApplicationError) as raised:
        application.write_owner_settings(document, 1, ())

    assert raised.value.code == code
    assert raised.value.__cause__ is fault


def test_session_operations_are_composed_before_transport(
    application: ReviewApplication,
) -> None:
    tokens = application.login("correct horse", "client:192.0.2.10")

    assert application.authenticate(tokens.session_token) == "owner"
    browser_csrf = application.issue_browser_csrf(tokens.session_token)
    assert application.authenticate(tokens.session_token, browser_csrf) == "owner"


def test_password_verifier_fault_is_not_reported_as_a_wrong_password(
    repository: FakeReviewRepository,
) -> None:
    """A verifier that raises has not decided the password is wrong.

    The verifier's contract is a bool, so `False` is the wrong-password
    answer and a raise is a fault in the hasher or its stored digest. That
    raise was absorbed into `verified = False`, so a broken Argon2 hash, a
    signature change, or an exhausted memory cost all reached the owner as
    `invalid_credentials` and a 401 -- a fault presented as a rejection no
    correct password could clear (#698).
    """
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: (_ for _ in ()).throw(
            MemoryError("argon2 memory cost unavailable")
        ),
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
    )

    with pytest.raises(ReviewWebError) as raised:
        application.login("correct horse", "client:192.0.2.10")

    assert raised.value.code == "runtime"
    assert isinstance(raised.value.__cause__, MemoryError)


def test_a_later_shutdown_failure_is_kept_on_the_one_that_propagates(
    repository: FakeReviewRepository,
) -> None:
    """A second lane that also failed to stop must stay visible.

    `stop` attempts every step and then raises the first failure. Raising
    it alone discarded every later one with its traceback, so an owner
    shutting the server down saw one lane's failure and no sign that a
    second background lane was also still running (#698).
    """

    class _FailingPreparation:
        def attach_updates(self, announce: object) -> None:
            return None

        def begin_drain(self) -> None:
            raise RuntimeError("drain lane did not stop")

        def stop(self, deadline: float | None = None) -> None:
            raise RuntimeError("preparation lane did not stop")

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", _FailingPreparation()),
    )

    with pytest.raises(RuntimeError) as raised:
        application.stop()

    assert str(raised.value) == "drain lane did not stop"
    assert getattr(raised.value, "__notes__", []) == [
        "further shutdown failure: RuntimeError('preparation lane did not stop')"
    ]


def test_status_and_the_owner_word_read_only_the_configured_libraries(
    repository: FakeReviewRepository,
) -> None:
    """#2208: both reads name the configured libraries, so the store leaves a
    removed library's failed books out before its limit."""
    reads: list[tuple[str, object]] = []

    def operational(libraries: object = None) -> dict[str, object]:
        reads.append(("status", libraries))
        return {"signals": []}

    def owner_stops(libraries: object = None) -> dict[str, object]:
        reads.append(("word", libraries))
        return {"signals": []}

    repository.operational_snapshot = operational
    repository.owner_stop_snapshot = owner_stops

    class Preparation:
        libraries = (("primary", "fiction", "lib-1"), ("primary", "history", "lib-2"))
        recovery_incidents = ()

        def attach_updates(self, announce: object) -> None:
            return None

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", Preparation()),
        operational_timings=cast("TimingRepository", SimpleNamespace(list=lambda: ())),
    )
    operations = application._operations
    assert operations is not None
    operations.refresh_owner_word()
    application.operations_status()
    configured = (("primary", "fiction"), ("primary", "history"))
    assert reads == [("word", configured), ("status", configured)]


def test_a_removed_librarys_provider_stop_never_waits_on_the_owner(
    repository: FakeReviewRepository,
) -> None:
    """#2208: a dormant source in a library no longer configured is neither
    in the owner word nor in status's needs_owner."""

    def row(library: str) -> dict[str, object]:
        return {
            "connection": "hardcover-main",
            "adapter": "hardcover",
            "scope": library,
            "state": "dormant",
            "next_eligible_at": None,
            "reason": "authentication",
            "deferred": 2,
            "waiting_since": 10,
        }

    rows = [row("removed")]

    class Preparation:
        libraries = (("primary", "fiction", "lib-1"),)
        recovery_incidents = ()

        def attach_updates(self, announce: object) -> None:
            return None

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", Preparation()),
        operational_timings=cast("TimingRepository", SimpleNamespace(list=lambda: ())),
        provider_recovery_rows=lambda: rows,
    )
    operations = application._operations
    assert operations is not None
    operations.start()
    summary = cast("dict[str, object]", application.operations_status()["summary"])
    assert (operations.owner_word(), summary["needs_owner"]) == ("ok", False)
    rows.append(row("fiction"))
    operations.refresh_owner_word()
    summary = cast("dict[str, object]", application.operations_status()["summary"])
    assert (operations.owner_word(), summary["needs_owner"]) == ("needs_owner", True)


def test_activity_projection_bypasses_the_owner_operation_gate(
    repository: FakeReviewRepository,
) -> None:
    class ActivityProjection:
        def activity(self, **_query: object) -> dict[str, object]:
            assert not application._gate._is_owned()
            return {"events": []}

        def activity_transitions(
            self, _event_id: str, _after_sequence: int | None = None
        ) -> dict[str, object]:
            assert not application._gate._is_owned()
            return {"transitions": []}

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        activity_projection=cast("ContinuousGuardedApplication", ActivityProjection()),
    )

    assert application.activity() == {"events": [], "writes_failing": False}
    assert application.activity_transitions("event-1") == {"transitions": []}


@pytest.mark.parametrize(
    "read",
    (
        lambda application: application.activity(),
        lambda application: application.activity_transitions("event-1"),
    ),
    ids=("page", "transitions"),
)
def test_fallback_activity_serializes_a_worker_commit_past_its_read_snapshot(
    repository: FakeReviewRepository,
    read: Callable[[ReviewApplication], object],
) -> None:
    entered = threading.Event()
    release = threading.Event()
    worker_committed = threading.Event()
    connection = sqlite3.connect(
        ":memory:", isolation_level=None, check_same_thread=False
    )
    connection.execute("CREATE TABLE state(value TEXT NOT NULL)")
    connection.execute("INSERT INTO state VALUES('before')")

    class SharedFieldApplication(ContinuousGuardedApplication):
        def __init__(self) -> None:
            self.serialize: Callable[[Callable[[], object]], object] = lambda call: (
                call()
            )

        def attach_timing(self, _timing: object) -> None:
            return None

        def attach_serialization(
            self, serialize: Callable[[Callable[[], object]], object]
        ) -> None:
            self.serialize = serialize

        def attach_updates(self, _announce: object) -> None:
            return None

        def _read_snapshot(self) -> None:
            connection.execute("BEGIN")
            connection.execute("SELECT value FROM state").fetchone()
            entered.set()
            assert release.wait(1)
            connection.rollback()

        def activity(self, **_query: object) -> dict[str, object]:
            self.serialize(self._read_snapshot)
            return {"events": []}

        def activity_transitions(
            self, _event_id: str, _after_sequence: int | None = None
        ) -> dict[str, object]:
            self.serialize(self._read_snapshot)
            return {"transitions": []}

        def commit_worker_transition(self) -> None:
            def commit() -> None:
                if connection.in_transaction:
                    connection.execute("SAVEPOINT worker")
                    connection.execute("UPDATE state SET value='committed'")
                    connection.execute("RELEASE SAVEPOINT worker")
                else:
                    connection.execute("BEGIN")
                    connection.execute("UPDATE state SET value='committed'")
                    connection.commit()
                worker_committed.set()

            self.serialize(commit)

    field_application = SharedFieldApplication()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        field_application=field_application,
    )
    errors: list[BaseException] = []

    def capture(call: Callable[[], object]) -> None:
        try:
            call()
        except BaseException as error:
            errors.append(error)

    reader = threading.Thread(target=lambda: capture(lambda: read(application)))
    worker = threading.Thread(
        target=lambda: capture(field_application.commit_worker_transition)
    )
    try:
        reader.start()
        assert entered.wait(1)
        worker.start()
        assert not worker_committed.wait(0.05)
        release.set()
        reader.join(1)
        worker.join(1)

        assert not errors
        assert not reader.is_alive()
        assert not worker.is_alive()
        assert worker_committed.is_set()
        assert connection.execute("SELECT value FROM state").fetchone() == (
            "committed",
        )
    finally:
        release.set()
        reader.join(1)
        worker.join(1)
        connection.close()


def test_shutdown_closes_activity_projection_after_another_lane_fails(
    repository: FakeReviewRepository,
) -> None:
    closed: list[str] = []

    class FailingPreparation:
        def attach_updates(self, _announce: object) -> None:
            return None

        def begin_drain(self) -> None:
            raise RuntimeError("preparation lane did not stop")

        def stop(self, _deadline: float | None = None) -> None:
            return None

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", FailingPreparation()),
        close_activity_projection=lambda: closed.append("activity-reader"),
    )

    with pytest.raises(RuntimeError, match="preparation lane did not stop"):
        application.stop()

    assert closed == ["activity-reader"]


def test_published_preparation_work_notices_its_case_to_the_guarded_scheduler(
    repository: FakeReviewRepository,
) -> None:
    """A published work costs the worker a read of its case, not a walk (#2115)."""

    class Preparation:
        recovery_required = False
        recovery_incidents = ()

        def attach_updates(self, announce) -> None:
            self.announce = announce

    class FieldApplication(ContinuousGuardedApplication):
        def __init__(self) -> None:
            self.wakes = 0
            self.notices: list[str | None] = []

        def attach_timing(self, _timing) -> None:
            return None

        def attach_serialization(self, _serialize) -> None:
            return None

        def attach_updates(self, _announce) -> None:
            return None

        def wake(self) -> None:
            self.wakes += 1

        def case_changed(self, review_case_id: str | None) -> None:
            self.notices.append(review_case_id)

    preparation = Preparation()
    field_application = FieldApplication()
    compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", preparation),
        field_application=field_application,
    )

    preparation.announce("preparation", None)
    assert field_application.notices == []
    preparation.announce("library", "review_case")
    assert field_application.notices == ["review_case"]
    # A change named for no case is left to the worker's unsolicited walk.
    preparation.announce("library", None)
    assert field_application.notices == ["review_case", None]
    assert field_application.wakes == 0


def test_recording_or_preparing_a_case_notices_only_that_case(
    repository: FakeReviewRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision, a description choice and a cover consideration each send
    the worker their case once they commit, and never restart its walk (#2115)."""

    class FieldApplication(ContinuousGuardedApplication):
        def __init__(self) -> None:
            self.wakes = 0
            self.notices: list[str | None] = []

        def attach_timing(self, _timing) -> None:
            return None

        def attach_serialization(self, _serialize) -> None:
            return None

        def attach_updates(self, _announce) -> None:
            return None

        def wake(self) -> None:
            self.wakes += 1

        def case_changed(self, review_case_id: str | None) -> None:
            self.notices.append(review_case_id)

    class Decisions:
        def run(self, review_case_id: str, **_request: object) -> dict[str, object]:
            return {"review_case_id": review_case_id}

        def select_description(
            self, review_case_id: str, *_selection: object
        ) -> dict[str, object]:
            return {"review_case_id": review_case_id}

    field_application = FieldApplication()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        field_application=field_application,
    )
    application._decisions = cast("RecordHumanDecision", Decisions())
    monkeypatch.setattr(
        review_application_module,
        "prepare_cover_consideration",
        lambda *_arguments, **_options: {"prepared": True},
    )

    application.record_decision(
        "case-recorded",
        proposal_id="proposal",
        target_fingerprint="a" * 64,
        destination="title",
        actor="owner",
        outcome="accept",
        selected_value=None,
        idempotency_key="recorded",
    )
    application.select_description_advice(
        "case-described",
        "candidate",
        cast("DescriptionAdviceBinding", object()),
        "described",
    )
    assert application.prepare_cover_consideration("case-covered") == {"prepared": True}

    assert field_application.notices == [
        "case-recorded",
        "case-described",
        "case-covered",
    ]
    assert field_application.wakes == 0


@pytest.mark.parametrize("aligns", (True, False))
def test_admission_aligns_book_matching_before_any_lane_opens(
    repository: FakeReviewRepository, aligns: bool
) -> None:
    """Every case follows the configured level before owner writes (#1355).

    The Activity projector is admitted last, and not at all when alignment
    fails, so its first read never holds the database across it (#2122).
    """
    events: list[object] = []
    failure = RuntimeError("synthetic alignment failure")

    def align(aligned_at: int) -> None:
        events.append(("align", aligned_at))
        if not aligns:
            raise failure

    class Preparation:
        recovery_required = False
        recovery_incidents = ()

        def attach_updates(self, _announce) -> None:
            return None

        def admit(self) -> None:
            events.append("preparation")

    class FieldApplication(ContinuousGuardedApplication):
        def __init__(self) -> None:
            return None

        def attach_timing(self, _timing) -> None:
            return None

        def attach_serialization(self, _serialize) -> None:
            return None

        def attach_updates(self, _announce) -> None:
            return None

        def admit(self) -> None:
            events.append("field_application")

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", Preparation()),
        field_application=FieldApplication(),
        align_book_matching=align,
        admit_activity_projection=lambda: events.append("activity_projection"),
    )

    if aligns:
        application.admit()
        assert events == [
            ("align", _NOW),
            "field_application",
            "preparation",
            "activity_projection",
        ]
    else:
        with pytest.raises(RuntimeError) as raised:
            application.admit()
        assert raised.value is failure
        assert events == [("align", _NOW)]


def test_confirming_automatic_wakes_the_guarded_scheduler_once(
    repository: FakeReviewRepository,
) -> None:
    """Confirm decides prepared works again, so the applier looks (#1573)."""

    class FieldApplication(ContinuousGuardedApplication):
        def __init__(self) -> None:
            self.wakes = 0

        def attach_timing(self, _timing) -> None:
            return None

        def attach_serialization(self, _serialize) -> None:
            return None

        def attach_updates(self, _announce) -> None:
            return None

        def wake(self) -> None:
            self.wakes += 1

    field_application = FieldApplication()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        field_application=field_application,
    )

    # The double seals no qualification, so confirmation is refused.
    with pytest.raises(MetadataPolicyApplicationError):
        application.policy.confirm_automatic(_NOW)
    assert field_application.wakes == 0

    def confirmed(_updated_at: int, _libraries: tuple[str, ...] | None = None) -> str:
        repository.shadow_mode = "automatic"
        return "automatic"

    repository.activate_qualified_automatic = confirmed  # type: ignore[method-assign]
    assert application.policy.confirm_automatic(_NOW)["posture"] == "automatic"
    assert field_application.wakes == 1


@pytest.mark.parametrize("from_file", (False, True), ids=("stored", "file"))
def test_confirming_automatic_takes_the_libraries_of_the_settings_in_use(
    repository: FakeReviewRepository, from_file: bool
) -> None:
    """A save can add a library while this app confirms, so stored settings
    name the libraries themselves. A file's stand until the next start, and a
    store beside the file can hold an older list (#3048)."""
    settings = FileOwnerSettingsRepository(_settings_with("http://library"))
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        policy_libraries=(("audiobooks", None), ("ebooks", None)),
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(
            settings if from_file else cast("OwnerSettingsRepository", object())
        ),
    )
    taken: list[tuple[str, ...] | None] = []

    def confirmed(_updated_at: int, _libraries: tuple[str, ...] | None) -> str:
        taken.append(_libraries)
        repository.shadow_mode = "automatic"
        return "automatic"

    repository.activate_qualified_automatic = confirmed  # type: ignore[method-assign]
    application.policy.confirm_automatic(_NOW)

    assert taken == [("audiobooks", "ebooks") if from_file else None]


def test_first_boot_presentation_survives_first_ready_until_terminal_measurement(
    repository: FakeReviewRepository,
) -> None:
    class Preparation:
        recovery_required = False
        recovery_incidents = ()
        libraries = (("primary", "Books", "books"),)

        def __init__(self) -> None:
            self.progress = PipelineProgress(
                pipeline_scan_id("primary", "Books", first_boot=True),
                "primary",
                "Books",
                "processing",
                1,
                7,
                1,
                0,
                0,
                0,
                False,
            )

        def attach_updates(self, announce: object) -> None:
            return None

        def status(self):
            return ((self.progress,), False)

        def connection_conditions(self):
            return ()

        def next_scan_at(self, connection, library, progress):
            return None

    preparation = Preparation()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", preparation),
        first_boot=True,
    )

    view = application.preparation()
    assert view.first_boot is True
    assert view.first_boot_complete is False
    assert view.first_boot_works is None

    preparation.progress = PipelineProgress(
        pipeline_scan_id("primary", "Books", first_boot=True),
        "primary",
        "Books",
        "completed_with_failures",
        7,
        7,
        5,
        2,
        0,
        0,
        False,
        waiting=2,
    )
    view = application.preparation()
    assert view.first_boot_complete is True
    assert view.first_boot_works == 7
    assert view.actionable is True

    # #2013: failed books leave the scan `completed` so it keeps polling.
    # Those that wait for Scan now or Retry mark that the owner is needed.
    preparation.progress = PipelineProgress(
        pipeline_scan_id("primary", "Books", first_boot=True),
        "primary",
        "Books",
        "completed",
        7,
        7,
        5,
        2,
        0,
        0,
        False,
        waiting=2,
    )
    assert application.preparation().actionable is True

    # Failed books that are tried again by themselves do not: status and the
    # owner word say nothing waits on the owner (ADR-0114).
    for state in ("completed", "completed_with_failures"):
        preparation.progress = PipelineProgress(
            pipeline_scan_id("primary", "Books", first_boot=True),
            "primary",
            "Books",
            state,
            7,
            7,
            5,
            2,
            0,
            0,
            False,
        )
        assert application.preparation().actionable is False, state

    preparation.progress = PipelineProgress(
        pipeline_scan_id("primary", "Books"),
        "primary",
        "Books",
        "completed",
        7,
        7,
        7,
        0,
        0,
        0,
        False,
    )
    view = application.preparation()
    assert view.first_boot is False
    assert view.actionable is False


def test_preparation_view_says_when_a_connection_is_checked_again(
    repository: FakeReviewRepository,
) -> None:
    conditions = (
        TargetConnectionCondition("primary", "unavailable", "paused", 3, 2, 100),
        TargetConnectionCondition("secondary", "tls", "paused", 1, 1, 100),
        TargetConnectionCondition("third", "unavailable", "checking", 2, 1, 100),
        TargetConnectionCondition("fourth", "unavailable", "recovered", 2, 0, 100),
    )
    # The supervisor's schedule, which says nothing for any but the first.
    schedule = {"primary": 400}

    class Preparation:
        recovery_required = False
        recovery_incidents = ()
        libraries = ()
        paused = False

        def attach_updates(self, announce: object) -> None:
            return None

        def status(self):
            return ((), self.paused)

        def connection_conditions(self):
            return conditions

        def next_connection_check_at(self, condition):
            return schedule.get(condition.connection)

    preparation = Preparation()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", preparation),
    )

    def next_checks() -> list[object]:
        data = application.preparation().to_data()
        _PreparationResponse.model_validate(data)
        connections = cast("list[dict[str, object]]", data["connections"])
        return [item["next_check_at"] for item in connections]

    assert next_checks() == [400, None, None, None]
    # The owner's pause stops automatic checks, so no time is due.
    preparation.paused = True
    assert next_checks() == [None] * 4


def test_preparation_view_names_each_paused_reviewer_service(
    repository: FakeReviewRepository,
) -> None:
    """S9: the shell-wide preparation answer carries each paused service,
    its reason and its next check, and nothing else of the service (#2279)."""
    from pydantic import ValidationError

    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessOperations,
        ReviewerAccessRepositoryError,
    )

    pauses: tuple[dict[str, object], ...] = (
        {"service": "anthropic", "reason": "quota_exhausted", "next_check_at": 4_600},
        {"service": "openai", "reason": "spend_limit_reached", "next_check_at": None},
    )
    limits: tuple[dict[str, object], ...] = (
        {
            "task": "cover_observation",
            "limit": 5_000,
            "reached_at": 1_000,
            "resumes_at": 86_400,
        },
    )

    class Access:
        def attach_serialization(self, _serialized: object) -> None:
            return None

        def attach_changes(self, _changed: object) -> None:
            return None

        unreadable = False

        def paused_services(self, _libraries: object) -> tuple[dict[str, object], ...]:
            if self.unreadable:
                raise ReviewerAccessRepositoryError("reviewer access is unavailable")
            return pauses

        def daily_limits(self) -> tuple[dict[str, object], ...]:
            if self.unreadable:
                raise ReviewerAccessRepositoryError("reviewer access is unavailable")
            return limits

    access = Access()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        reviewer_access=cast("ReviewerAccessOperations", access),
    )
    data = application.preparation().to_data()
    assert data["reviewer_pauses"] == list(pauses)
    response = _PreparationResponse.model_validate(data)
    assert response.model_dump()["reviewer_pauses"] == list(pauses)
    with pytest.raises(ValidationError):
        _PreparationResponse.model_validate(
            {**data, "reviewer_pauses": [{**pauses[0], "reason": "rate_limited"}]}
        )
    # Each task at its daily limit too (#2773), and no other task.
    assert data["reviewer_limits"] == list(limits)
    assert response.model_dump()["reviewer_limits"] == list(limits)
    with pytest.raises(ValidationError):
        _PreparationResponse.model_validate(
            {**data, "reviewer_limits": [{**limits[0], "task": "cover_taste_judge"}]}
        )
    # Reviewer access that cannot be read leaves the pauses and limits out;
    # the shell-wide answer still stands.
    access.unreadable = True
    assert application.preparation().to_data()["reviewer_pauses"] == []
    assert application.preparation().to_data()["reviewer_limits"] == []


def test_preparation_view_says_when_a_library_is_scanned_again(
    repository: FakeReviewRepository,
) -> None:
    def progress(library: str, state: str) -> PipelineProgress:
        return PipelineProgress(
            pipeline_scan_id("primary", library),
            "primary",
            library,
            state,
            7,
            7,
            5,
            2,
            0,
            0,
            False,
            100,
        )

    progresses = (
        progress("Books", "completed_with_failures"),
        progress("Audio", "completed"),
        None,
    )
    asked: list[tuple[str, str, PipelineProgress | None]] = []

    class Preparation:
        recovery_required = False
        recovery_incidents = ()
        libraries = (
            ("primary", "Books", "books"),
            ("primary", "Audio", "audio"),
            ("primary", "New", "new"),
        )
        paused = False

        def attach_updates(self, announce: object) -> None:
            return None

        def status(self):
            return (progresses, self.paused)

        def connection_conditions(self):
            return ()

        def next_scan_at(self, connection, library, progress):
            # The supervisor's schedule, which sets a time for the first only.
            asked.append((connection, library, progress))
            return 3700 if library == "Books" else None

    preparation = Preparation()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", preparation),
    )

    def next_scans() -> list[object]:
        data = application.preparation().to_data()
        _PreparationResponse.model_validate(data)
        libraries = cast("list[dict[str, object]]", data["libraries"])
        return [item["next_scan_at"] for item in libraries]

    assert next_scans() == [3700, None, None]
    assert asked == [
        ("primary", "Books", progresses[0]),
        ("primary", "Audio", progresses[1]),
        ("primary", "New", None),
    ]
    # The owner's pause stops automatic scans, so no time is due.
    preparation.paused = True
    assert next_scans() == [None] * 3


def test_first_boot_status_length_mismatch_keeps_typed_persistence_error(
    repository: FakeReviewRepository,
) -> None:
    class Preparation:
        recovery_required = False
        recovery_incidents = ()
        libraries = (("primary", "Books", "books"),)

        def attach_updates(self, announce: object) -> None:
            return None

        def status(self):
            return ((), False)

        def connection_conditions(self):
            raise AssertionError("length mismatch must fail first")

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", Preparation()),
        first_boot=True,
    )

    with pytest.raises(ReviewApplicationError, match="^persistence$"):
        application.preparation()


def test_policy_candidate_workflows_are_application_operations(
    application: ReviewApplication,
) -> None:
    candidate = MetadataPolicyProfile.builtin()
    values = (
        "Candidate",
        dict(candidate.options),
        dict(candidate.destinations),
    )
    validated = application.validate_policy(*values)
    created = application.create_policy_draft(*values)
    previewed, impact = application.preview_policy(*values)

    assert validated.policy_id == created.policy_id
    assert previewed.policy_id == created.policy_id
    assert impact.profile_id == created.policy_id


@pytest.mark.parametrize(
    "call",
    (
        lambda application: application.apply_field_effect("effect_plan_" + "a" * 64),
        lambda application: application.reconcile_field_effect(
            "effect_plan_" + "a" * 64
        ),
        lambda application: application.pause_field_effects(),
        lambda application: application.resume_field_effects(),
        lambda application: application.request_review_scan("primary", "books"),
        lambda application: application.retry_review_scan("primary", "books"),
        lambda application: application.pause_review_preparation(),
        lambda application: application.resume_review_preparation(),
        lambda application: application.activity(),
    ),
    ids=(
        "apply_field_effect",
        "reconcile_field_effect",
        "pause_field_effects",
        "resume_field_effects",
        "request_review_scan",
        "retry_review_scan",
        "pause_review_preparation",
        "resume_review_preparation",
        "activity",
    ),
)
def test_unavailable_mutations_have_named_typed_application_failures(
    application: ReviewApplication, call: Callable[[ReviewApplication], object]
) -> None:
    with pytest.raises(ReviewApplicationError) as captured:
        call(application)
    assert captured.value.code == "unavailable"


def test_http_factory_accepts_only_composed_application_and_configuration() -> None:
    assert tuple(inspect.signature(create_review_app).parameters) == (
        "application",
        "configuration",
    )
    source = inspect.getsource(create_review_app)
    assert "ReviewWebRepository" not in source
    assert "_SerializedReviewRepository" not in source
    assert "repository." not in source


def test_connection_probe_does_not_hold_the_global_application_gate(
    repository: FakeReviewRepository,
) -> None:
    started = threading.Event()
    release = threading.Event()
    browse_finished = threading.Event()

    class BlockingPreparation:
        recovery_required = False
        recovery_incidents = ()
        libraries: tuple[tuple[str, str, str], ...] = ()

        def attach_updates(self, announce: object) -> None:
            return None

        def check_connection(self, _connection: str) -> bool:
            started.set()
            assert release.wait(2)
            return True

        def status(self):
            return (), False

        def connection_conditions(self):
            return ()

    preparation = BlockingPreparation()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", preparation),
    )
    probe = threading.Thread(
        target=lambda: application.check_review_preparation_connection("primary")
    )
    probe.start()
    assert started.wait(1)
    browse = threading.Thread(
        # The tuple sequences the browse call and the `set()` signal inside one
        # lambda, so the discarded `None` element is the point, not a mistake.
        target=lambda: (
            application.library(lens="all", search=None, limit=20, cursor=None),
            browse_finished.set(),  # type: ignore[func-returns-value]  # reason: the record-then-yield idiom is deliberate; the discarded None never reaches an assertion
        )
    )
    browse.start()
    assert browse_finished.wait(1)
    release.set()
    probe.join(1)
    browse.join(1)
    assert not probe.is_alive()
    assert not browse.is_alive()


def test_attached_reviewer_selection_returns_success_and_supported_invalidations(
    repository: FakeReviewRepository, tmp_path
) -> None:
    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessOperations,
    )
    from tests.support.description_advice import DESCRIPTION_MODEL, _prepared

    captured: list[ReviewerAccessOperations] = []
    persisted, _store, binding, _candidate, _deterministic = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, _report, _decision, access, _calls: (
            captured.append(access)
        ),
    )
    access = captured[0]
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _value: False,
        session_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        reviewer_access=access,
    )
    subscription = application.updates.subscribe(application.updates.sequence)
    try:
        removed = access.select_none(
            expected_revision=binding.access_revision, task="description_rewrite"
        )
        assert removed.revision == binding.access_revision + 1
        assert removed.description_mapping is None
        assert removed.mapping is None
        assert access.read().revision == removed.revision
        selected = access.configure_openrouter(
            expected_revision=removed.revision,
            api_key="",
            model=DESCRIPTION_MODEL,
            task="description_rewrite",
        )
        assert selected.revision == removed.revision + 1
        assert selected.description_mapping is not None
        assert selected.description_mapping.engine == "openrouter"
        assert selected.mapping is None
        assert access.read().description_mapping == selected.description_mapping
        assert persisted._connection.execute(
            "SELECT review_case_id FROM description_preparation_pending"
        ).fetchall() == [(binding.review_case_id,)]
        assert {event.topic for event in subscription.take()} == {
            "preparation",
            "case",
            "library",
        }
    finally:
        application.updates.release(subscription)
        persisted.close()


def test_reviewer_change_publishes_when_preparation_refuses(
    repository: FakeReviewRepository,
) -> None:
    requested: list[tuple[str, str]] = []

    class RefusingPreparation:
        recovery_required = True
        recovery_incidents = ()
        libraries: tuple[tuple[str, str, str], ...] = (
            ("primary", "ebooks", "ebook"),
            ("primary", "audio", "audiobook"),
        )

        def attach_updates(self, announce: object) -> None:
            return None

        def request(self, connection: str, library: str) -> None:
            requested.append((connection, library))
            raise ReviewPipelineError("preparation_restart_required")

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", RefusingPreparation()),
    )
    subscription = application.updates.subscribe(application.updates.sequence)
    try:
        with pytest.raises(ReviewPipelineError):
            application._reviewer_changed()
        assert requested == [("primary", "ebooks")]
        assert {event.topic for event in subscription.take()} == {
            "preparation",
            "case",
            "library",
        }
    finally:
        application.updates.release(subscription)


@pytest.mark.parametrize("refuses", [False, True], ids=["queued", "refused"])
def test_reviewer_change_compares_covers_again_before_the_scans(
    repository: FakeReviewRepository, refuses: bool
) -> None:
    """A committed reviewer save binds the live cover authority, then asks
    preparation to compare again each cover due under it with the cover
    reviewer's readiness, then asks for each library's scan, which it still
    does when that request is refused (#2289)."""
    calls: list[tuple[object, ...]] = []
    replay = "cover_replay_" + "c" * 64

    class Considerations:
        replay_reference = replay

        def refresh_authority(self) -> None:
            calls.append(("refresh",))

    class Access:
        def attach_serialization(self, _serialized: object) -> None:
            return None

        def attach_changes(self, _changed: object) -> None:
            return None

        def cover_observation_ready(self) -> tuple[int, str] | None:
            return 7, "openrouter"

        def paused_services(self, _libraries: object) -> tuple[dict[str, object], ...]:
            return ()

        def daily_limits(self) -> tuple[dict[str, object], ...]:
            return ()

    class Preparation:
        recovery_required = False
        recovery_incidents = ()
        libraries: tuple[tuple[str, str, str], ...] = (("primary", "ebooks", "ebook"),)

        def attach_updates(self, announce: object) -> None:
            return None

        def request_cover_comparison(
            self, reference: str, ready: tuple[int, str] | None
        ) -> int:
            calls.append(("compare", reference, ready))
            if refuses:
                raise ReviewPipelineError("preparation_restart_required")
            return 1

        def request(self, connection: str, library: str) -> None:
            calls.append(("scan", connection, library))

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        preparation=cast("ReviewPreparationSupervisor", Preparation()),
        cover_considerations=cast("Any", Considerations()),
        reviewer_access=cast("Any", Access()),
    )
    subscription = application.updates.subscribe(application.updates.sequence)
    try:
        if refuses:
            with pytest.raises(ReviewPipelineError):
                application._reviewer_changed()
        else:
            application._reviewer_changed()
        assert calls == [
            ("refresh",),
            ("compare", replay, (7, "openrouter")),
            ("scan", "primary", "ebooks"),
        ]
        assert {event.topic for event in subscription.take()} >= {
            "preparation",
            "case",
            "library",
        }
    finally:
        application.updates.release(subscription)


def test_library_progress_follows_settings_order_and_names(repository):
    """Configured libraries in Settings order, then the rest alphabetically (#1335)."""
    from mechanical_librarian.domain.metadata_report import (
        MetadataReport,
        TargetFacts,
    )

    for library in ("zeta", "alpha"):
        source = _report(title=f"{library} work", actionable=False)
        repository.browse_without_cases.append(
            MetadataReport.create(
                target=TargetFacts(
                    source.target.connection,
                    library,
                    f"{library}-item",
                    source.target.fields,
                ),
                file=source.file,
                local_claims=source.local_claims,
                local_reasons=source.local_reasons,
                providers=source.providers,
            )
        )
    document = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [{"name": "primary", "endpoint": "https://example.invalid"}],
            "libraries": [
                {
                    "name": name,
                    "connection": "primary",
                    "library_id": name,
                    "media_kind": "ebook",
                    **({"display_name": label} if label else {}),
                }
                for name, label in (
                    ("ebooks", "Reading Room"),
                    ("empty", None),
                    ("zeta", "Last Shelf"),
                )
            ],
        }
    )

    class Settings:
        def read(self):
            return SimpleNamespace(document=document)

        def read_document(self):
            return document

    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(cast("OwnerSettingsRepository", Settings())),
    )
    progress = application.library_progress()
    libraries = cast("list[dict[str, object]]", progress["libraries"])
    # A configured library with no works has no row; `alpha`, which no
    # setting names, follows every configured one.
    assert [(row["library"], row["library_display_name"]) for row in libraries] == [
        ("ebooks", "Reading Room"),
        ("zeta", "Last Shelf"),
        ("alpha", "alpha"),
    ]
    assert (
        progress["totals"]
        == application.library(lens="all", search=None, limit=20, cursor=None).counts
    )


def test_library_display_rename_preserves_case_and_target_identity(repository):
    document = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [{"name": "primary", "endpoint": "https://example.invalid"}],
            "libraries": [
                {
                    "name": "ebooks",
                    "connection": "primary",
                    "library_id": "library",
                    "media_kind": "ebook",
                    "display_name": "Reading Room",
                }
            ],
        }
    )

    class Settings:
        reads = 0

        def read_document(self):
            self.reads += 1
            return document

    settings = Settings()
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(cast("OwnerSettingsRepository", settings)),
    )
    before = application.library(
        lens="all", search=None, limit=20, cursor=None
    ).to_data()
    assert settings.reads == 1
    identity = application.case_detail(repository.case.review_case_id).to_data()
    assert settings.reads == 2
    document = document.model_copy(
        update={
            "revision": 2,
            "libraries": tuple(
                item.model_copy(update={"display_name": "Renamed Room"})
                for item in document.libraries
            ),
        }
    )
    after = application.library(
        lens="all", search=None, limit=20, cursor=None
    ).to_data()
    renamed = application.case_detail(repository.case.review_case_id).to_data()
    assert settings.reads == 4
    assert before["items"][0].pop("library_display_name") == "Reading Room"
    assert after["items"][0].pop("library_display_name") == "Renamed Room"
    assert before == after
    assert identity["target"].pop("library_display_name") == "Reading Room"
    assert renamed["target"].pop("library_display_name") == "Renamed Room"
    assert identity == renamed


def test_browse_does_not_mask_unrelated_programming_fault(
    application: ReviewApplication,
) -> None:
    def broken_projection():
        raise ValueError("programming fault")

    with pytest.raises(ValueError, match="^programming fault$"):
        application._browse_serialized(broken_projection)
    assert application._active_browses == 0


@pytest.mark.parametrize("transition", (False, True), ids=("page", "transitions"))
def test_real_activity_lifetime_retains_active_and_queued_reads(tmp_path, transition):
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.adapters.persistence.review_sessions import (
        SQLiteReviewSessionRepository,
    )
    from mechanical_librarian.application.operation_admission import OperationAdmission
    from tests.support.owner_responsiveness import activity_generation

    root_admission = OperationAdmission()
    root = open_repository(
        tmp_path / "application.sqlite3",
        cross_thread=True,
        admission=root_admission,
    )
    sessions = SQLiteReviewSessionRepository.open(tmp_path / "sessions.sqlite3")
    errors = []
    results = []
    active = threading.Event()
    queued = threading.Event()
    release = threading.Event()
    try:
        with activity_generation(
            root, tmp_path / "application.sqlite3", sessions
        ) as app:
            projection = app._activity_projection
            assert projection is not None
            assert projection._operation_admission is not None
            original_lock = projection._activity_reader_lock

            class HeldReader:
                # This private lock is the complete-request ownership contract.
                # Both accepted callers announce arrival before waiting on it.
                def __enter__(self):
                    if active.is_set():
                        queued.set()
                    original_lock.acquire()
                    active.set()
                    assert release.wait(5)

                def __exit__(self, *_):
                    original_lock.release()

            projection._activity_reader_lock = cast("threading.Lock", HeldReader())

            def read():
                try:
                    results.append(
                        app.activity_transitions("event-1")
                        if transition
                        else app.activity()
                    )
                except BaseException as error:
                    errors.append(error)

            readers = [threading.Thread(target=read) for _ in range(2)]
            try:
                readers[0].start()
                assert active.wait(3)
                readers[1].start()
                assert queued.wait(3)
                assert app._active_browses == 2
                # Real independent admission proceeds while the root is owned.
                with root_admission.enter():
                    assert root._connection.execute("SELECT 1").fetchone() == (1,)
                app.begin_drain()
                # A read accepted before the drain is still answered (#2627);
                # one that comes after the stop is refused.
                with app._accepted_read():
                    pass
                with pytest.raises(ReviewApplicationError, match="unavailable"):
                    app.stop()
                with pytest.raises(ReviewApplicationError, match="unavailable"):
                    app.activity()
                with pytest.raises(ReviewApplicationError, match="unavailable"):
                    app.activity_transitions("event-1")
                assert not projection._operation_admission._closed
                assert app._state_owner._connection.execute("SELECT 1").fetchone() == (
                    1,
                )
                release.set()
                for reader in readers:
                    reader.join(3)
                    assert not reader.is_alive()
                assert not errors and len(results) == 2
                app.stop()
                assert projection._operation_admission._closed
                assert not root_admission._closed
            finally:
                release.set()
                for reader in readers:
                    reader.join(3)
    finally:
        sessions.close()
        root.close()


@pytest.mark.parametrize("read_kind", ("history", "permission", "consent"))
@pytest.mark.parametrize("lane_failure", (False, True))
def test_preparation_dependencies_outlive_all_accepted_reads(
    tmp_path, monkeypatch, lane_failure, read_kind
):
    from mechanical_librarian.adapters.persistence.provider_recovery import (
        SQLiteProviderRecoveryStore,
    )
    from tests.support.owner_responsiveness import OwnerResponsivenessFixture

    fixture = OwnerResponsivenessFixture(tmp_path, works=1, prepare=True)
    app = fixture.application
    preparation = fixture.preparation
    assert preparation is not None
    projection = (
        app._activity_projection
        if read_kind == "history"
        else app._permission_projection
    )
    assert projection is not None
    borrowers = (app._activity_projection, app._permission_projection)
    assert all(borrower is not None for borrower in borrowers)
    active, queued, rechecking, release = (threading.Event() for _ in range(4))
    errors, results, closed, deadlines = [], [], [], []
    admission = projection._operation_admission
    assert admission is not None
    original_lock = projection._activity_reader_lock
    original_recheck = fixture.browse.recheck_browse_observation
    original_wait = preparation.wait_for_drain
    first_error = RuntimeError("guarded lane failed")
    preparation_error = RuntimeError("preparation wait failed")

    class HeldReader:
        def __enter__(self):
            if active.is_set():
                queued.set()
            original_lock.acquire()
            active.set()
            assert release.wait(10)

        def __exit__(self, *_):
            original_lock.release()

    def recheck(observation):
        rechecking.set()
        assert release.wait(10)
        return original_recheck(observation)

    def wait(deadline=None):
        deadlines.append(deadline)
        original_wait(deadline)
        if lane_failure:
            raise preparation_error

    class FailingGuardedLane(ContinuousGuardedApplication):
        # Built without its constructor; Activity reads this one field (#2711).
        _writes_failing = False

        def close_admission(self):
            return None

        def wait_for_drain(self, deadline=None):
            deadlines.append(deadline)
            raise first_error

    def tracked(name, callback):
        def close():
            if name == "recovery":
                for borrower in borrowers:
                    assert borrower is not None
                    assert borrower._operation_admission is not None
                    assert borrower._operation_admission._closed
                    with pytest.raises(sqlite3.ProgrammingError):
                        borrower._repository._connection.execute("SELECT 1")
            closed.append(name)
            callback()

        return close

    def read(callback):
        try:
            results.append(callback())
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(projection, "_activity_reader_lock", HeldReader())
    monkeypatch.setattr(fixture.browse, "recheck_browse_observation", recheck)
    monkeypatch.setattr(preparation, "wait_for_drain", wait)
    # The real fixture callback owns the same recovery store borrowed by both reads.
    preparation._on_stop = tracked("recovery", preparation._on_stop)
    monkeypatch.setattr(
        preparation._pipeline,
        "close_observation",
        tracked("observation", preparation._pipeline.close_observation),
    )
    app._close_activity_projection = tracked("activity", app._close_activity_projection)
    monkeypatch.setattr(
        fixture.repository, "close", tracked("owner", fixture.repository.close)
    )
    if lane_failure:
        app._field_application = FailingGuardedLane.__new__(FailingGuardedLane)
    # Library's consent read is served by the permission reader (#1236).
    callback = {
        "history": app.activity,
        "permission": app.activity_permission_readiness,
        "consent": app.activity_consent,
    }[read_kind]
    readers = [
        threading.Thread(target=lambda: read(callback)),
        threading.Thread(target=lambda: read(callback)),
        threading.Thread(
            target=lambda: read(
                lambda: app.library(lens="all", search=None, limit=20, cursor=None)
            )
        ),
    ]
    successor = None
    try:
        preparation.start_dormant()
        workers = preparation._threads
        assert len(workers) == 2 and all(worker.is_alive() for worker in workers)
        readers[0].start()
        assert active.wait(3)
        readers[1].start()
        assert queued.wait(3)
        readers[2].start()
        assert rechecking.wait(3)
        assert app._active_browses == 3
        with pytest.raises(
            RuntimeError if lane_failure else ReviewApplicationError
        ) as raised:
            app.stop()
        if lane_failure:
            assert raised.value is first_error
            assert raised.value.__notes__ == [
                "further shutdown failure: RuntimeError('preparation wait failed')",
                "further shutdown failure: ReviewApplicationError('unavailable')",
            ]
            assert len(deadlines) == 2 and deadlines[0] == deadlines[1]
        else:
            assert str(raised.value) == "unavailable"
        assert closed == []
        assert all(not worker.is_alive() for worker in workers)
        assert preparation._threads == ()
        assert preparation._observation_open
        assert preparation._pipeline._observation_repository is not None
        assert preparation.status() == ((None,) * 5, False)
        assert fixture.recovery.snapshot() == ()
        for borrower in borrowers:
            assert borrower is not None
            assert borrower._operation_admission is not None
            assert not borrower._operation_admission._closed
            assert borrower._repository._connection.execute("SELECT 1").fetchone() == (
                1,
            )
        assert not admission._closed
        assert fixture.repository._connection.execute("SELECT 1").fetchone() == (1,)
        for late_read in (
            app.activity,
            app.activity_permission_readiness,
            app.activity_consent,
            lambda: app.activity_transitions("event-1"),
            lambda: app.library(lens="all", search=None, limit=20, cursor=None),
        ):
            with pytest.raises(ReviewApplicationError, match="unavailable"):
                late_read()
        successor = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
        release.set()
        for reader in readers:
            reader.join(3)
            assert not reader.is_alive()
        assert errors == [] and len(results) == 3
        activity_pages = [result for result in results if isinstance(result, dict)]
        assert len(activity_pages) == 2 and activity_pages[0] == activity_pages[1]
        library_page = next(
            result for result in results if not isinstance(result, dict)
        )
        assert len(library_page.to_data()["items"]) == 1
        assert app._active_browses == 0
        app._field_application = None
        monkeypatch.setattr(preparation, "wait_for_drain", original_wait)
        app.stop()
        assert closed == ["activity", "recovery", "observation", "owner"]
        assert not preparation._observation_open
        assert preparation._pipeline._observation_repository is None
        assert admission._closed
        with pytest.raises(sqlite3.ProgrammingError):
            fixture.recovery._connection.execute("SELECT 1")
        assert successor.snapshot() == ()
        preparation.stop()
        assert closed.count("recovery") == closed.count("observation") == 1
    finally:
        release.set()
        for reader in readers:
            if reader.ident is not None:
                reader.join(3)
        app._field_application = None
        monkeypatch.setattr(preparation, "wait_for_drain", original_wait)
        fixture.close()
        if successor is not None:
            successor.close()


def test_opening_a_work_parses_each_document_once_per_text(tmp_path, monkeypatch):
    """Detail reads each stored text once; a repeat read parses none (#2115).

    What remains on a repeat read is outside the store: the two direct case
    builds, each with the proposal parse inside it, and the cover
    consideration's own report checks.
    """
    import traceback
    from collections import Counter

    from mechanical_librarian.adapters.persistence import activity_documents
    from mechanical_librarian.domain.metadata_report import MetadataReport
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
    from tests.support.owner_responsiveness import OwnerResponsivenessFixture

    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    fixture = OwnerResponsivenessFixture(root, 3, mixed=True)
    try:
        fixture.repository.enter_shadow_preview(1, ())
        for index, case in enumerate(fixture.cases):
            fixture.repository.persist_shadow_outcome(case.review_case_id, index + 2)
        # Start cold: the fixture's own reads already filled the store.
        cold = activity_documents.ActivityDocuments()
        for aggregate in (
            fixture.repository._review_cases,
            fixture.repository._review_projections,
            fixture.repository._field_effect_activity,
        ):
            aggregate._documents = cold
        owner = threading.get_ident()
        parsed: Counter[tuple[str, object]] = Counter()
        covers = ("cover_consideration_documents.py", "cover_consideration.py")

        def counting(name, original):
            def counted(*args, **kwargs):
                if threading.get_ident() == owner:
                    text = args[0] if args and type(args[0]) is str else None
                    if any(
                        frame.filename.endswith(covers)
                        for frame in traceback.extract_stack()
                    ):
                        name_seen = name + " for a cover consideration"
                    else:
                        name_seen = name
                    parsed[(name_seen, text)] += 1
                return original(*args, **kwargs)

            return counted

        for kind in (MetadataReport, ReviewCase, ProposalSet, ShadowOutcomeSet):
            monkeypatch.setattr(
                kind, "from_json", counting(kind.__name__, kind.from_json)
            )
        monkeypatch.setattr(
            ReviewCase,
            "create_from_data",
            counting("create_from_data", ReviewCase.create_from_data),
        )
        monkeypatch.setattr(
            activity_documents,
            "evaluate_report",
            counting("evaluate", activity_documents.evaluate_report),
        )
        review_case_id = fixture.cases[0].review_case_id
        first = fixture.application.case_detail(review_case_id).to_data()
        for label in ("MetadataReport", "ReviewCase", "ShadowOutcomeSet", "evaluate"):
            counts = [count for (name, _), count in parsed.items() if name == label]
            # This fixture's detail reads no outcome set without a policy.
            assert set(counts) == ({1} if label != "ShadowOutcomeSet" else set()), label
        assert sum(n for (name, _), n in parsed.items() if name == "evaluate") == 1
        parsed.clear()
        assert fixture.application.case_detail(review_case_id).to_data() == first
        totals: Counter[str] = Counter()
        for (name, _), count in parsed.items():
            totals[name] += count
        for label in ("MetadataReport", "ReviewCase", "ShadowOutcomeSet", "evaluate"):
            assert totals[label] == 0, label
        assert totals["create_from_data"] > 0
        assert totals["ProposalSet"] == totals["create_from_data"]
    finally:
        fixture.close()


def test_shutdown_keeps_the_state_owner_open_while_a_restore_point_check_runs(
    repository: FakeReviewRepository,
) -> None:
    """A 30-day check still deleting when the shutdown budget ends uses the
    state owner, so `stop` reports the lane unfinished and leaves the owner
    open instead of closing it under the delete (#2187)."""
    entered = threading.Event()
    release = threading.Event()
    closed: list[str] = []

    def lapse_restore_point(now: int) -> bool:
        entered.set()
        release.wait(10)
        return False

    repository.restore_point_deletes_at = lambda: _NOW  # type: ignore[method-assign]
    repository.lapse_restore_point = lapse_restore_point  # type: ignore[method-assign]
    repository.close = lambda: closed.append("closed")  # type: ignore[method-assign]
    application = compose_review_application(
        state_owner=repository,
        session_store=repository,
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda value: value == "correct horse",
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: _NOW,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=0,
        close_state_owner=True,
        restore_point_lapse=True,
    )
    application.start()
    try:
        assert entered.wait(10)
        with pytest.raises(ReviewApplicationError, match="^unavailable$"):
            application.stop()
        assert closed == []
    finally:
        release.set()


def test_shutdown_keeps_the_state_owner_open_while_an_owner_word_refresh_runs(
    repository: FakeReviewRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh of the owner word reads the state owner, so `stop` waits for
    one under way within its budget and, past the budget, reports the lane
    unfinished and leaves the owner open instead of closing it under the
    read (#2619)."""
    monkeypatch.setattr(operations_module, "OWNER_WORD_REFRESH_SECONDS", 0.01)
    entered = threading.Event()
    release = threading.Event()
    closed: list[str] = []
    reads: list[int] = []

    def owner_stops(_libraries: object) -> dict[str, object]:
        reads.append(1)
        # The first read is the start's own; the next is the background one.
        if len(reads) > 1:
            entered.set()
            release.wait(10)
        return {"signals": []}

    repository.operational_snapshot = lambda _libraries=None: {"signals": []}
    repository.owner_stop_snapshot = owner_stops
    repository.close = lambda: closed.append("closed")  # type: ignore[method-assign]

    def compose(shutdown_seconds: int) -> ReviewApplication:
        return compose_review_application(
            state_owner=repository,
            session_store=repository,
            case_store=repository,
            decision_store=repository,
            library_store=repository,
            policy_store=repository,
            verify_password=lambda value: value == "correct horse",
            session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
            client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
            clock=lambda: _NOW,
            session_lifetime_seconds=600,
            graceful_shutdown_seconds=shutdown_seconds,
            close_state_owner=True,
            operational_timings=cast(
                "TimingRepository", SimpleNamespace(list=lambda: ())
            ),
        )

    application = compose(0)
    application.start()
    try:
        assert entered.wait(10)
        with pytest.raises(ReviewApplicationError, match="^unavailable$"):
            application.stop()
        assert closed == []
    finally:
        release.set()

    # Within the budget, `stop` waits for the refresh, then closes.
    entered.clear()
    release.clear()
    reads.clear()
    application = compose(10)
    application.start()
    assert entered.wait(10)
    threading.Timer(0.05, release.set).start()
    application.stop()
    assert closed == ["closed"]
