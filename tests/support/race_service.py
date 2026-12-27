"""The demo service composed in this process, with its background lanes held.

`prepare_library` runs the real demo once until its first preparation is done.
`RaceService` opens a copy of that data the way the container starts, sends
real requests to the served ASGI application, and runs the background lanes'
own passes only when a test asks, so a test decides what overlaps.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import json
import shutil
import ssl
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import httpx
from httpx._transports import default

from mechanical_librarian.adapters import cover_evidence_observer, owner_previews
from mechanical_librarian.adapters.library_services import audiobookshelf_item
from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    FieldEffectError,
    GuardedApplicationError,
)
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.review_application import ReviewApplication
from mechanical_librarian.application.review_pipeline import (
    ReviewPreparationSupervisor,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.infrastructure.settings_authority import (
    REVIEW_BOOTSTRAP_SCHEMA,
    BootstrapMount,
    ReviewBootstrap,
)
from mechanical_librarian.interfaces.web import app
from mechanical_librarian.interfaces.web.runtime_dispatch import (
    MutableRuntimeDispatcher,
)
from tests.support.interleaving import (
    VisibleCondition,
    scheduling_point,
    visible_locks,
    wait_until,
)
from tests.support.readme_demo import (
    OWNER_PASSWORD,
    PROVIDER_CLIENTS,
    SERVICE_ROOT,
    FakeAudiobookshelf,
    demo_remote_cover,
    provider_answer,
)
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    font_asset_loader,
)

# No client here opens a TLS connection.
_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


@dataclass(frozen=True, slots=True)
class Answer:
    status: int
    body: object


@dataclass(slots=True)
class Tab:
    """One signed-in browser tab."""

    service: RaceService
    cookie: str
    csrf: str

    def send(
        self,
        method: str,
        path: str,
        body: object = None,
        headers: dict[str, str] | None = None,
    ) -> Answer:
        return self.service.request(
            method,
            path,
            body,
            {
                "cookie": f"ml_session={self.cookie}",
                "x-csrf-token": self.csrf,
                **(headers or {}),
            },
        )[0]

    def get(self, path: str) -> Answer:
        return self.send("GET", path)

    def post(self, path: str, body: object = None, **headers: str) -> Answer:
        return self.send(
            "POST", path, body, {k.replace("_", "-"): v for k, v in headers.items()}
        )


class RaceService:
    """The served runtime over one data directory, its lanes run on request."""

    def __init__(
        self, data: Path, library: FakeAudiobookshelf, origin: str, media: Path
    ) -> None:
        self.data = data
        self.library = library
        self.origin = origin
        self.applications: list[ReviewApplication] = []
        self.shutdown_requested = False
        # Each write Audiobookshelf was sent: its request and exact content.
        self.sent: list[tuple[str, bytes]] = []
        # Why each turn of the write lane stopped short, as its loop records it.
        self.stopped_short: list[str] = []
        # The runtimes whose one write thread is taking a turn.
        self._writing: list[object] = []
        self._bootstrap = ReviewBootstrap(
            schema_version=REVIEW_BOOTSTRAP_SCHEMA,
            canonical_origin=origin,
            mounts=[
                BootstrapMount(
                    name="books",
                    container_path=str(media),
                    service_path=SERVICE_ROOT,
                    read_only=True,
                )
            ],
        )

    @contextmanager
    def running(self) -> Iterator[RaceService]:
        with ExitStack() as stack:
            self._patch(stack)
            stores = (
                self.data / "application.sqlite3",
                self.data / "catalogue.sqlite3",
                self.data / "artifacts",
            )
            admission, documents = OperationAdmission(), ActivityDocuments()
            admission._workers = VisibleCondition()
            self.admission = admission
            control = open_repository(
                stores[0],
                create=True,
                cross_thread=True,
                admission=admission,
                recover_stale_bindings=True,
                activity_documents=documents,
            )
            stack.callback(control.close)
            activation = composition._StoreRuntimeActivation(
                self._bootstrap,
                *stores,
                control.owner_settings_store(),
                control.authority,
                operation_admission=admission,
                activity_documents=documents,
            )
            stack.callback(activation.close)
            runtime, _ = composition.compose_store_runtime_generation(
                self._bootstrap,
                *stores,
                repository_authority=control.authority,
                operation_admission=admission,
                activation=activation,
            )
            self.dispatcher = MutableRuntimeDispatcher(runtime)
            activation.bind(self.dispatcher)
            self.dispatcher.bind_outer_server(self._shut_down, lambda _seconds: None)
            stack.callback(self._stop)
            self.dispatcher.start()
            activation.acknowledge_initial_runtime()
            yield self

    def _patch(self, stack: ExitStack) -> None:
        stack.enter_context(visible_locks())
        # Reading the machine's certificates for every client doubles a run.
        stack.enter_context(
            patch.object(default, "create_ssl_context", lambda **_: _TLS)
        )
        transport = httpx.MockTransport(provider_answer)
        for name in PROVIDER_CLIENTS:
            client = functools.partial(getattr(composition, name), transport=transport)
            stack.enter_context(patch.object(composition, name, client))
        for module in (cover_evidence_observer, owner_previews):
            stack.enter_context(
                patch.object(module, "fetch_remote_cover", demo_remote_cover)
            )
        stack.enter_context(
            patch.object(composition, "target_client_token", self._client())
        )
        # Covers are read by a client of their own, which carries no key.
        stack.enter_context(
            patch.object(audiobookshelf_item, "httpx", _CoverReads(_ToLibrary(self)))
        )
        stack.enter_context(
            patch.object(app, "ReactAssetLoader", lambda *_: font_asset_loader({}))
        )
        stack.enter_context(
            patch.object(
                composition,
                "compose_review_application",
                self._held(composition.compose_review_application),
            )
        )
        stack.enter_context(
            patch.object(ReviewPreparationSupervisor, "admit", _admit_preparation)
        )
        stack.enter_context(
            patch.object(ContinuousGuardedApplication, "admit", _admit_writes)
        )
        for lane in (ReviewPreparationSupervisor, ContinuousGuardedApplication):
            stack.enter_context(
                patch.object(lane, "wait_for_drain", self._worker_ended())
            )

    def _worker_ended(self) -> Callable[[object, float | None], None]:
        """A runtime closes its stores only once its own worker has ended."""

        def ended(lane: object, deadline: float | None = None) -> None:
            wait_until(
                lambda: all(holder is not lane for _, holder in self.admission._working)
            )

        return ended

    def _client(self) -> Callable[[str, str, int], httpx.Client]:
        """Reach the fake library through the address the settings hold."""
        real = composition.target_client_token

        def connect(endpoint: str, token: str, timeout: int) -> httpx.Client:
            client = real(endpoint, token, timeout)
            client._transport = _ToLibrary(self)
            return client

        return connect

    def _held(
        self, compose: Callable[..., ReviewApplication]
    ) -> Callable[..., ReviewApplication]:
        def composed(**parts: object) -> ReviewApplication:
            application = compose(**parts)
            # The lanes a test does not run stay closed: the Activity facts
            # projector, the owner health refresh and the restore point's day.
            application._admit_activity_projection = None
            application._restore_point_lapse = None
            if application._operations is not None:
                application._operations.start_owner_refresh = lambda: None  # type: ignore[method-assign]
            self.applications.append(application)
            return application

        return composed

    def _shut_down(self) -> None:
        self.shutdown_requested = True

    def _stop(self) -> None:
        current = self.dispatcher.current()
        current.stop_admission()
        current.begin_drain()
        current.close()

    def request(
        self,
        method: str,
        path: str,
        body: object = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[Answer, httpx.Response]:
        """Send one request through the served dispatcher."""

        async def exchange() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(self.dispatcher), base_url=self.origin
            ) as client:
                return await client.request(
                    method,
                    path,
                    json=body,
                    headers={
                        "origin": self.origin,
                        "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
                        **(headers or {}),
                    },
                )

        response = asyncio.run(exchange())
        try:
            value = response.json() if response.content else None
        except json.JSONDecodeError:
            value = response.text
        return Answer(response.status_code, value), response

    def sign_in(self, password: str = OWNER_PASSWORD) -> Tab:
        answer, response = self.request(
            "POST", "/api/v1/session/login", {"password": password}
        )
        assert answer.status == 200, answer
        assert isinstance(answer.body, dict)
        return Tab(self, response.cookies["ml_session"], answer.body["csrf_token"])

    @property
    def application(self) -> ReviewApplication:
        """The generation now served; a refused Settings save leaves a closed one."""
        admit = self.dispatcher.current().admit
        return next(item for item in self.applications if item.admit == admit)

    def run_writes(self) -> None:
        """One turn of the write lane, as its own thread takes it.

        A runtime has one such thread, so a second turn waits for the first.
        """
        lane = self.application._field_application
        assert isinstance(lane, ContinuousGuardedApplication)
        admission = lane._operation_admission
        assert admission is not None
        wait_until(lambda: lane not in self._writing)
        self._writing.append(lane)
        try:
            with (
                admission.workers("writes", lane, lane._stop.is_set) as taken,
                admission.classify("background"),
            ):
                if taken and lane._dormant_start:
                    lane._dormant_start = False
                    lane._recover_startup()
                if taken:
                    lane._run_until_idle()
        except (FieldEffectError, GuardedApplicationError, ValueError) as error:
            self.stopped_short.append(str(error))
        finally:
            self._writing.remove(lane)

    def run_preparation(self) -> None:
        """Every preparation step now due, as the first lane takes them.

        One turn takes the start steps while another waits for them. What the
        loop would record or, for a busy database, try again is raised here.
        The lanes' other work, provider recovery and what the owner asked to
        run in the background, stays closed.
        """
        lane = self.application._preparation
        assert lane is not None
        admission = lane._pipeline._operation_admission
        assert admission is not None
        with (
            admission.workers("preparation", lane, lane._stop.is_set) as taken,
            admission.classify("background"),
        ):
            if taken and lane._dormant_start:
                with lane._startup_lock:
                    if lane._dormant_start:
                        try:
                            lane._finish_start_steps()
                            if not lane._stop.is_set():
                                lane._schedule_due()
                        finally:
                            lane._dormant_start = False
            if taken and not lane._stop.is_set():
                lane._schedule_due()
                advanced = True
                while advanced and not lane._stop.is_set():
                    advanced = lane._pipeline.run_next()
                    lane._schedule_due()
                    lane._check_connection_due()


class _CoverReads:
    """The module `httpx`, its clients reaching this run's library."""

    def __init__(self, transport: httpx.BaseTransport) -> None:
        self.Client = functools.partial(httpx.Client, transport=transport)

    def __getattr__(self, name: str) -> object:
        return getattr(httpx, name)


class _ToLibrary(httpx.HTTPTransport):
    """Every request goes to this run's library, between two scheduling points."""

    def __init__(self, service: RaceService) -> None:
        super().__init__(trust_env=False)
        self._port = httpx.URL(service.library.endpoint).port
        self._sent = service.sent

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        call = f"{request.method} {request.url.path}"
        scheduling_point(call)
        if request.method != "GET":
            self._sent.append((call, request.read()))
        request.url = request.url.copy_with(host="127.0.0.1", port=self._port)
        response = super().handle_request(request)
        response.read()
        scheduling_point("answered")
        return response


def _admit_preparation(lane: ReviewPreparationSupervisor) -> None:
    """Admission without its threads: a test takes their turns itself."""
    with lane._schedule_lock:
        lane._pipeline.drain_library_additions()
        lane.resume_admission()


def _admit_writes(lane: ContinuousGuardedApplication) -> None:
    for application in lane._applications.values():
        application.resume_admission()


class PreparedLibrary:
    """A prepared data directory and library, copied afresh for every run."""

    def __init__(
        self, data: Path, origin: str, media: Path, library: FakeAudiobookshelf
    ) -> None:
        self.data = data
        self.origin = origin
        self.media = media
        self.library = library
        self._items = copy.deepcopy(library.items)
        self._covers = dict(library.covers)

    def service(self, copy_to: Path) -> RaceService:
        # A stopped container leaves its private name for the database, a hard
        # link that a copy would turn into a second file.
        shutil.copytree(
            self.data,
            copy_to,
            ignore=shutil.ignore_patterns(".metadata-report-binding-*"),
        )
        self.library.items = copy.deepcopy(self._items)
        self.library.covers = dict(self._covers)
        self.library.forget_edits()
        self.library.writes.clear()
        return RaceService(copy_to, self.library, self.origin, self.media)
