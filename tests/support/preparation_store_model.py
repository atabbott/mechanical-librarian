"""A seeded random model of what an owner and the clock do to preparation.

`plan` turns a seed into a list of steps. `run` plays them against the real
`ReviewPreparationPipeline`, the supervisor's own scheduling rule and the real
Settings store over one SQLite file. Only the library, the files and the
sources are made up. After every step the store is copied and the copy is
started as the next process would start it. A run then settles: the owner
resumes, the library answers again, and preparation runs until it is idle.

A `StoreModelFailure` therefore means one of these:

- a commit left a store that the next start refuses;
- the product refused a write it has no stated reason to refuse, so the
  owner's save, the scan or a book's result was lost;
- an accepted request was never carried out.

Every step is one an owner, the clock or a restart can cause. Nothing here
writes a preparation row itself. The lanes run in turn on fixed steps, not as
free threads, so a seed always plays the same way. Another lane's or the
owner's action inside a running stage (`Step.during`) happens where the real
stage holds no transaction: while it reads the library, a file or a source.
"""

from __future__ import annotations

import hashlib
import json
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    requeue_case_projection,
)
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    TargetConnectionError,
)
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.metadata_policy import (
    PolicyContentionError,
    current_resolved_policy,
)
from mechanical_librarian.application.review_cases import AdmitReviewCase
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    PipelineProgress,
    ReviewPipelineError,
    ReviewPipelineRepository,
    ReviewPreparationPipeline,
    ReviewPreparationSupervisor,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.preparation_presentation import (
    PreparationTrigger,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewAdmissionResult
from tests.support.review_cases import _report

CONNECTION: Final = "primary"
LIBRARIES: Final = ("ebooks", "fiction", "poetry")
SOURCE: Final = "inventaire"
MATCHING_LEVELS: Final = ("identifier", "title_and_creator")
POLLING_SECONDS: Final = 60
# Far enough from zero that no step back reaches a time the store refuses.
START: Final = 1_000_000
# The failures the model makes up, and `failed`, which a start gives a book that
# was stopped in the same stage three times. Any other failure a scan or a book
# records is the store refusing what a stage found.
_EXPECTED_FAILURES: Final = {
    "scan": ("library_unavailable",),
    "book": ("stale", "transient", "unsupported_media", "failed"),
}

# How the clock moves before a step. Most steps share a second or are close,
# because equal and reversed times are where the store's order rules meet.
CLOCK: Final = (0, 0, 0, 0, 1, 1, 2, 7, 61, 3_700, -1, -1, -2, -8, -90)

# What happens at a step, repeated by how often it is chosen.
OWNER_ACTS: Final = (
    "scan_now",
    "scan_now",
    "link_scan",
    "retry",
    "pause",
    "resume",
    "resume",
    "dismiss",
    "acknowledge",
    "check_connection",
    "save_library",
    "save_library",
    "save_matching",
    "save_matching",
    "save_unchanged",
    "save_sources",
    "save_description",
    "save_covers",
    "save_policy",
    "save_policy",
    "retry_policy",
    "hand_back",
    "confirm_automatic",
    "confirm_automatic",
)
ACTS: Final = (
    *OWNER_ACTS,
    *("work",) * 16,
    *("work_on",) * 4,
    "poll",
    "poll",
    "restart",
)
# What may happen while a stage reads the library, a file or a source.
DURING: Final = (*OWNER_ACTS, "other_lane", "other_lane", "poll", "stop")


@dataclass(frozen=True)
class Step:
    """One step: when it happens, what happens and how its choices fall."""

    at: int
    act: str
    choice: int = 0
    during: str | None = None
    during_choice: int = 0


class StoreModelFailure(AssertionError):
    """The store refused, or lost, something it had no reason to."""


class _ProcessStopped(BaseException):
    """The process ends inside a stage, between two of its transactions."""


def plan(seed: int, steps: int) -> tuple[Step, ...]:
    """The steps `seed` stands for; the same on every run."""
    chance = random.Random(seed)
    at = 0
    planned = []
    for _ in range(steps):
        at = max(at + chance.choice(CLOCK), -500)
        act = chance.choice(ACTS)
        planned.append(
            Step(
                at,
                act,
                chance.randrange(1 << 16),
                chance.choice(DURING)
                if act.startswith("work") and chance.randrange(4) == 0
                else None,
                chance.randrange(1 << 16),
            )
        )
    return tuple(planned)


@dataclass
class _Process:
    """One Settings generation: the pipeline and the scheduler over it."""

    pipeline: ReviewPreparationPipeline
    supervisor: ReviewPreparationSupervisor


@dataclass
class PreparationStoreModel:
    """The store, the process over it and what the owner has been promised."""

    path: Path
    now: int = START
    trace: list[str] = field(default_factory=list)
    # The library's books, by library, each with the revision it is at.
    shelves: dict[str, dict[str, int]] = field(default_factory=dict)
    # Libraries the owner was told would be scanned, and are still owed it.
    owed: set[str] = field(default_factory=set)
    # Libraries given the source by a save whose scan is not checked yet: at
    # once, or at Resume when the save was made while paused (#1495).
    gained: set[str] = field(default_factory=set)
    # Cases projected since Automatic was last confirmed.
    decided: set[str] = field(default_factory=set)
    paused: bool = False
    healthy: bool = False
    sources: int = 0
    discoveries: int = 0
    policies: int = 0
    # The store's bytes at the last start that was checked.
    _started_from: bytes = b""
    _started_at: int = 0
    # Whether the last save's generation took over what was running.
    _taken_over: bool = False
    _failed: StoreModelFailure | None = None
    _choice: int = 0
    _during: tuple[str, int] | None = None

    def __post_init__(self) -> None:
        self.shelves = {
            library: {f"{library}-{number}": 0 for number in range(1, 4)}
            for library in LIBRARIES
        }
        self.document = _settings(1, ("ebooks",))
        self.root = open_repository(self.path, cross_thread=True)
        # Setup's own commit, which the model does not play.
        self.root._connection.execute(
            "INSERT INTO owner_settings VALUES(1,1,?)",
            (_canonical_json(self.document.model_dump()),),
        )
        self.root._connection.executemany(
            "INSERT INTO owner_setting_secrets VALUES(?,?)",
            (
                ("connection.primary.key", "synthetic-target-secret"),
                ("owner.password.verifier", "$argon2id$synthetic"),
            ),
        )
        self.root._connection.commit()
        self.root.enter_shadow_preview(self.now, ())
        self.first_boot = True
        self.owed.add("ebooks")
        self.process = self._compose(self.root)
        self._start(self.root, self.process)

    # --- The process ---------------------------------------------------------

    def _producer(self, library: str) -> str:
        """As `batch_fingerprint`: every configured library is part of it."""
        names = sorted(configured.name for configured in self.document.libraries)
        return hashlib.sha256(repr((self.sources, names, library)).encode()).hexdigest()

    def _scope(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(
            (CONNECTION, library.name, library.library_id, self._producer(library.name))
            for library in self.document.libraries
        )

    def _compose(self, root: SQLiteMetadataReportRepository) -> _Process:
        path = self.path if root is self.root else self._copy
        pipeline = ReviewPreparationPipeline(
            repository_factory=lambda: open_repository(path, authority=root.authority),
            libraries=self._scope(),
            discover=self._discover,
            extract=self._extract,
            providers=self._providers,
            propose=self._propose,
            admit=self._admit,
            project=self._project,
            before_projection=self._before_projection,
            check_connection=self._probe_connection,
            clock=lambda: self.now,
            first_boot=self.first_boot,
        )
        return _Process(
            pipeline,
            ReviewPreparationSupervisor(
                pipeline,
                polling_interval_seconds=POLLING_SECONDS,
                clock=lambda: self.now,
            ),
        )

    def _start(self, root: SQLiteMetadataReportRepository, process: _Process) -> None:
        """What a start and a Settings save's new generation both do.

        `ReviewApplication.admit` and the supervisor's lanes run these steps in
        this order; the model runs them without the lanes' threads.
        """
        pipeline = process.pipeline
        pipeline.begin_start()
        pipeline.open_observation()
        root.align_book_matching(self.document.matching.work_identity, self.now)
        pipeline.drain_library_additions()
        pipeline.resume_claiming()
        pipeline.recover()
        # The lanes' own scheduling step, which only their threads call.
        process.supervisor._schedule_due()

    def _restart(self) -> None:
        self.process.pipeline.close_observation()
        self.root.close()
        self.root = self._open(self.path)
        self.process = self._compose(self.root)
        self._start(self.root, self.process)

    def _open(self, path: Path) -> SQLiteMetadataReportRepository:
        """Open the store as the container's start does."""
        root = open_repository(
            path, create=False, cross_thread=True, recover_stale_bindings=True
        )
        root.owner_settings_store().activate_runtime()
        self.first_boot = root.has_first_boot_preparation()
        return root

    @property
    def _copy(self) -> Path:
        # A folder of its own: a store locks the folder it is opened in.
        return self.path.parent / "next-start" / self.path.name

    def _require_next_start(self) -> None:
        """Start a copy of the store as the next process would, then open what
        that start leaves as the one after it would."""
        content = self.path.read_bytes()
        if content == self._started_from and self.now >= self._started_at:
            return
        self._copy.parent.mkdir(mode=0o700, exist_ok=True)
        self._copy.unlink(missing_ok=True)
        self._copy.touch(mode=0o600)
        self._copy.write_bytes(content)
        first_boot = self.first_boot
        start = "next"
        try:
            root = self._open(self._copy)
            try:
                process = self._compose(root)
                self._start(root, process)
                process.pipeline.close_observation()
            finally:
                root.close()
            start = "following"
            self._open(self._copy).close()
        except Exception as error:
            raise self._failure(f"the {start} start is refused", error) from error
        finally:
            self.first_boot = first_boot
        self._started_from = content
        self._started_at = self.now

    def _require_kept_results(self) -> None:
        """No scan or book may have failed for a reason the model did not make up.

        A stage turns whatever its write raised into a recorded failure, so a
        refused write inside a stage shows only here.
        """
        # What a failure is recorded as is the contract; no public read names it.
        refused = [
            (name, code)
            for kind, name, code in self.root._connection.execute(
                "SELECT 'scan',library_name,discovery_failure FROM review_preparation_scans "
                "WHERE discovery_failure IS NOT NULL UNION ALL "
                "SELECT 'book',item_id,failure_code FROM review_preparation_work "
                "WHERE failure_code IS NOT NULL"
            )
            if code not in _EXPECTED_FAILURES[kind]
        ]
        if refused:
            raise self._failure(f"a stage could not keep its result: {refused}")

    def _failure(self, what: str, error: BaseException | None = None) -> Exception:
        """The run's first failure; a stage may catch it and fail in turn."""
        if self._failed is not None:
            return self._failed
        causes = []
        while error is not None:
            causes.append(f"{type(error).__name__}: {error}")
            error = error.__cause__ or error.__context__
        self._failed = StoreModelFailure("\n".join((*self.trace, what, *causes)))
        return self._failed

    # --- The library, the files and the sources ------------------------------

    def _pick(self, *choices: str) -> str:
        """The step's own choice; everything goes well once the run settles."""
        return choices[0] if self.healthy else choices[self._choice % len(choices)]

    def _interrupt(self) -> None:
        """Let the step's second actor act while this stage reads outside."""
        if self._during is None:
            return
        act, choice = self._during
        self._during = None
        if act == "stop":
            raise _ProcessStopped
        kept, self._choice = self._choice, choice
        try:
            if act == "other_lane":
                self._other_lane()
            else:
                self._act(act, choice)
        finally:
            self._choice = kept

    def _other_lane(self) -> None:
        """The second lane runs one action while the first waits outside."""
        raised: list[BaseException] = []

        def lane() -> None:
            try:
                self.process.pipeline.run_next(1)
            except BaseException as error:  # noqa: BLE001 - re-raised below
                raised.append(error)

        thread = threading.Thread(target=lane, name="model-other-lane")
        thread.start()
        thread.join()
        if raised:
            raise self._failure("the other lane stopped", raised[0]) from raised[0]

    def _owe_again(self, library: str, owed: bool) -> None:
        """A scan cut short is still to come, unless its library has left."""
        if owed and library in {kept.name for kept in self.document.libraries}:
            self.owed.add(library)

    def _discover(
        self, _connection: str, library: str
    ) -> tuple[int, str, tuple[CatalogueEntry, ...]]:
        owed = library in self.owed
        self.owed.discard(library)
        running = self.root._connection.execute(
            "SELECT producer_fingerprint FROM review_preparation_scans "
            "WHERE library_name=? AND state='discovering'",
            (library,),
        ).fetchone()
        if running == (self._producer(library),):
            # A scan left open through the save, even one paused, is this one.
            self.gained.discard(library)
        outcome = self._pick(
            "same", "same", "changed", "changed", "gone", "back", "unread", "down"
        )
        self.trace.append(f"    {library} discovery: {outcome}")
        try:
            self._interrupt()
        except _ProcessStopped:
            self._owe_again(library, owed)
            raise
        if outcome == "down":
            # The connection holds the scan, so it is still to come.
            self._owe_again(library, owed)
            raise TargetConnectionError("unavailable")
        if outcome == "unread":
            raise ReviewPipelineError("library_unavailable")
        shelf = self.shelves[library]
        book = f"{library}-{self._choice // 8 % 3 + 1}"
        if outcome == "changed" and book in shelf:
            shelf[book] += 1
        elif outcome == "gone" and len(shelf) > 1:
            shelf.pop(book, None)
        elif outcome == "back":
            shelf.setdefault(book, 0)
        self.discoveries += 1
        return (
            self.discoveries,
            f"{self.discoveries:064x}",
            tuple(
                _entry(library, item, revision)
                for item, revision in sorted(shelf.items())
            ),
        )

    def _extract(
        self,
        repository: ReviewPipelineRepository,
        action: PipelineAction,
        claim_next: bool,
    ) -> tuple[str, bool]:
        outcome = self._pick(
            *("read",) * 6, "stale", "transient", "unsupported_media", "down"
        )
        self.trace.append(f"    {action.item_id} extraction: {outcome}")
        self._interrupt()
        if outcome == "down":
            raise TargetConnectionError("unavailable")
        if outcome != "read":
            raise ReviewPipelineError(outcome)
        assert action.item_id is not None
        revision = self.shelves[action.library].get(action.item_id)
        if (
            revision is None
            or _entry(action.library, action.item_id, revision).source_fingerprint
            != action.source_fingerprint
        ):
            # The book is gone or has changed since the scan listed it.
            raise ReviewPipelineError("stale")
        store = cast(SQLiteMetadataReportRepository, repository)
        report = _book(action.library, action.item_id, revision)
        # The report a publication replaces is the contract; no public read
        # takes an item.
        current = store._connection.execute(
            "SELECT report_id FROM current_metadata_reports "
            "WHERE connection_name=? AND library_name=? AND item_id=? "
            "AND file_identity=?",
            (
                action.connection,
                action.library,
                action.item_id,
                report.file.identity,
            ),
        ).fetchone()
        store.publish(
            report,
            lambda: True,
            None if current is None else current[0],
            after_publication=lambda bound, published: cast(
                SQLiteMetadataReportRepository, bound
            ).complete_review_extraction_publication(
                action, published.report_id, self.now, claim_next=claim_next
            ),
        )
        return report.report_id, True

    def _providers(self, _repository: object, _report_id: str) -> tuple[()]:
        self._interrupt()
        return ()

    def _propose(self, repository: ReviewPipelineRepository, report_id: str) -> str:
        # A proposal checks the item again, so the library may be down here too.
        outcome = self._pick(*("proposed",) * 7, "stale", "down")
        if outcome != "proposed":
            self.trace.append(f"    proposal: {outcome}")
        if outcome == "stale":
            raise ReviewPipelineError("stale")
        if outcome == "down":
            raise TargetConnectionError("unavailable")
        store = cast(SQLiteMetadataReportRepository, repository)
        report = MetadataReport.from_json(store.get(report_id))
        # The product's own step, which stores the policy a library is prepared
        # under the first time: Settings is the configuration it reads here.
        policy = current_resolved_policy(
            cast(ApplicationConfiguration, self.document), store, report.target.library
        )
        proposal = evaluate_report(
            report,
            policy.resolved_id,
            dict(policy.destinations),
            derived_epoch=store.derived_epoch(),
        )
        store.publish_proposal(proposal)
        return proposal.proposal_set_id

    def _admit(
        self, repository: ReviewPipelineRepository, proposal_set_id: str
    ) -> tuple[str, str | None]:
        store = cast(SQLiteMetadataReportRepository, repository)
        # Through the product's own admission, which answers a proposal made
        # before a policy save as stale rather than failing on it.
        result = ReviewAdmissionResult.from_json(
            AdmitReviewCase(store, lambda _proposal: True).run(
                proposal_set_id, now=self.now
            )
        )
        if result.status == "stale":
            raise ReviewPipelineError("stale")
        return result.status, result.review_case_id

    def _before_projection(self, _repository: object, action: PipelineAction) -> None:
        outcome = self._pick(*("compared",) * 6, "stale")
        self.trace.append(f"    {action.item_id} covers: {outcome}")
        self._interrupt()
        if outcome != "compared":
            raise ReviewPipelineError(outcome)

    def _project(
        self, repository: ReviewPipelineRepository, action: PipelineAction
    ) -> bool | str:
        # As `ReviewPipelineStages.project` does: Book matching first.
        assert action.review_case_id is not None
        store = cast(SQLiteMetadataReportRepository, repository)
        store.reconcile_case_level(action.review_case_id, self.now)
        automatic = store.shadow_posture() == "automatic"
        outcome = store.persist_shadow_outcome(
            action.review_case_id, self.now, staged_action=action
        )
        if automatic and outcome != "stale":
            self.decided.add(action.review_case_id)
        return "stale" if outcome == "stale" else "complete"

    def _probe_connection(self, _connection: str) -> None:
        if self._pick("up", "up", "down") == "down":
            raise TargetConnectionError("unavailable")

    # --- What the owner, the clock and the lanes do --------------------------

    def play(self, step: Step) -> None:
        self.now = START + step.at
        self._choice = step.choice
        self._during = (
            None if step.during is None else (step.during, step.during_choice)
        )
        self.trace.append(f"{step!r}")
        self._act(step.act, step.choice)
        self._during = None
        self._require_next_start()

    def _act(self, act: str, choice: int) -> bool:
        """Do one thing; whether a lane had work is all that is returned."""
        worked = False
        try:
            worked = getattr(self, f"_do_{act}")(choice) is True
        except StoreModelFailure:
            raise
        except _ProcessStopped:
            self.trace.append("    the process stops")
            self._restart()
        except Exception as error:
            raise self._failure(f"{act} was refused", error) from error
        if self._failed is not None:
            # A stage caught it and went on.
            raise self._failed
        if self.process.pipeline.recovery_required:
            raise self._failure(f"preparation stopped after {act}")
        self._require_kept_results()
        return worked

    def _library(self, choice: int) -> str:
        names = [library.name for library in self.document.libraries]
        return names[choice % len(names)]

    def _request(self, library: str, call: Callable[[], object], refusal: str) -> None:
        """One request for a scan: accepted and owed, or refused for a reason."""
        try:
            call()
        except ReviewPipelineError as error:
            if error.code == "paused" and self.paused:
                return
            if error.code == refusal:
                return
            raise
        if self.paused:
            raise self._failure("a scan was accepted while preparation is paused")
        self.owed.add(library)

    def _do_scan_now(self, choice: int) -> None:
        library = self._library(choice)
        self._request(
            library,
            lambda: self.process.supervisor.request(
                CONNECTION, library, trigger=PreparationTrigger.MANUAL_SCAN
            ),
            "",
        )

    def _do_link_scan(self, choice: int) -> None:
        library = self._library(choice)
        self._request(
            library,
            lambda: self.process.supervisor.request(
                CONNECTION, library, trigger=PreparationTrigger.BOOK_LINKED
            ),
            "",
        )

    def _do_retry(self, choice: int) -> None:
        library = self._library(choice)
        progress = self.process.supervisor.progress(CONNECTION, library)
        offered = progress is not None and progress.state == "completed_with_failures"
        self._request(
            library,
            lambda: self.process.supervisor.retry(CONNECTION, library),
            "" if offered else "retry",
        )

    def _do_pause(self, _choice: int) -> None:
        self.process.supervisor.set_paused(True)
        self.paused = True

    def _do_resume(self, _choice: int) -> None:
        self.process.supervisor.set_paused(False)
        self.paused = False
        self._require_source_scans()

    def _do_dismiss(self, _choice: int) -> None:
        shown = self.root.preparation_presentation(self.now)
        if shown is not None and shown.dismissible:
            self.root.dismiss_preparation_presentation(shown.run_id, self.now)

    def _do_acknowledge(self, _choice: int) -> None:
        if self.first_boot:
            self.root.acknowledge_first_boot_preparation()

    def _do_check_connection(self, _choice: int) -> None:
        self.process.supervisor.check_connection(CONNECTION)

    def _do_save_library(self, choice: int) -> None:
        """Add a library in Settings, or remove one, keeping at least one."""
        names = {library.name for library in self.document.libraries}
        toggled = LIBRARIES[choice % len(LIBRARIES)]
        wanted = names ^ {toggled}
        if not wanted:
            return
        self._save({"libraries": _libraries(wanted, self._with_source() & wanted)})
        if toggled in wanted:
            self.owed.add(toggled)
        else:
            self.owed.discard(toggled)
            self.gained.discard(toggled)

    def _do_save_matching(self, choice: int) -> None:
        self._save(
            {
                "matching": {
                    "work_identity": MATCHING_LEVELS[choice % len(MATCHING_LEVELS)]
                }
            }
        )

    def _do_save_unchanged(self, _choice: int) -> None:
        self._save({})

    def _with_source(self) -> set[str]:
        return {
            library.name
            for library in self.document.libraries
            if library.provider_connections
        }

    def _do_save_sources(self, choice: int) -> None:
        """Tick the source for a library, or untick it; one choice in three does
        so for all of them. Every library then has another producer."""
        self.sources += 1
        names = {library.name for library in self.document.libraries}
        chosen = names if choice % 3 == 0 else {self._library(choice)}
        before = self._with_source()
        after = before ^ chosen
        self._save({"libraries": _libraries(names, after)})
        self.owed |= after - before
        self.gained = (self.gained | (after - before)) & after
        if not self.paused:
            self._require_source_scans()

    def _require_source_scans(self) -> None:
        """Each library given the source has a scan open under its new producer."""
        for library in sorted(self.gained):
            # No public read gives the producer a scan runs under.
            latest = self.root._connection.execute(
                "SELECT state,producer_fingerprint FROM review_preparation_scans "
                "WHERE library_name=? ORDER BY requested_at DESC,scan_id DESC LIMIT 1",
                (library,),
            ).fetchone()
            if latest is None or latest not in {
                (state, self._producer(library))
                for state in ("queued", "discovering", "processing")
            }:
                raise self._failure(f"{library} gained a source and has {latest}")
        self.gained.clear()

    def _do_save_description(self, _choice: int) -> None:
        advice = self.document.description_advice
        self._save(
            {"description_advice": {"remove_marketing": not advice.remove_marketing}}
        )

    def _do_save_covers(self, _choice: int) -> None:
        covers = self.document.cover_preferences
        self._save({"cover_preferences": {"prefer_edition": not covers.prefer_edition}})

    def _do_save_policy(self, _choice: int) -> None:
        """Save another Metadata policy: every current book is projected again."""
        self.policies += 1
        base = MetadataPolicyProfile.builtin()
        profile = MetadataPolicyProfile.create(
            f"Policy {self.policies}", dict(base.options), dict(base.destinations)
        )
        active, generation = self.root._connection.execute(
            "SELECT active_policy_id,generation FROM metadata_policy_state"
        ).fetchone()
        self.root.create_metadata_policy_draft(profile.canonical_json)
        try:
            self.root.activate_metadata_policy(
                profile.policy_id,
                active,
                tuple(
                    (library, resolved.resolved_id, resolved.canonical_json)
                    for library in sorted(
                        configured.name for configured in self.document.libraries
                    )
                    for resolved in (resolve_policy(profile, library),)
                ),
                self.now,
                expected_active_generation=generation,
            )
        except PolicyContentionError as error:
            # The books of the last policy are still being projected.
            if error.condition != "processing":
                raise

    def _do_confirm_automatic(self, _choice: int) -> None:
        """Turn Automatic on, or go back to Preview, as Settings does."""
        names = tuple(sorted(library.name for library in self.document.libraries))
        if self.root.shadow_posture() == "automatic":
            self.root.enter_shadow_preview(self.now, names)
            self.decided.clear()
            return
        transition = self.root.metadata_policy_transition()
        if transition is not None and transition.state == "completed":
            self.root.activate_qualified_automatic(self.now, names)

    def _do_retry_policy(self, _choice: int) -> None:
        """Retry the books the last policy save skipped, as its notice offers."""
        transition = self.root.metadata_policy_transition()
        if (
            transition is not None
            and transition.state == "completed_with_failures"
            and transition.generation > 1
        ):
            self.root.retry_metadata_policy_transition(
                transition.transition_id, self.now
            )

    def _do_hand_back(self, choice: int) -> None:
        """Give a field back to Automatic, which projects its book again.

        Only the projection's own request runs: the model records no answer of
        the owner's to give back.
        """
        cases = self.root._connection.execute(
            "SELECT review_case_id FROM review_preparation_work "
            "WHERE state='complete' AND review_case_id IS NOT NULL "
            "AND library_name IN (SELECT value FROM json_each(?)) ORDER BY work_id",
            (json.dumps([library.name for library in self.document.libraries]),),
        ).fetchall()
        if cases:
            with self.root._connection:
                requeue_case_projection(
                    self.root._connection, cases[choice % len(cases)][0], self.now
                )

    def _save(self, change: dict[str, object]) -> None:
        """Save Settings and put a new generation in front of the store.

        As `RuntimeDispatch.transition` does: the old generation stops
        claiming, the save commits, and the new one is admitted while an
        action the old one claimed may still be running.
        """
        previous = self.process
        document = OwnerSettingsDocument.model_validate(
            {
                **self.document.model_dump(),
                **change,
                "revision": self.document.revision + 1,
            }
        )
        previous.pipeline.begin_drain()
        self.root.owner_settings_store().write(
            document, self.document.revision, (), accepted_at=self.now
        )
        self.document = document
        if self.root.owner_settings_store().read().document != document:
            raise self._failure("the saved settings are not the stored ones")
        self.first_boot = self.root.has_first_boot_preparation()
        self.process = self._compose(self.root)
        self._start(self.root, self.process)
        previous.pipeline.close_observation()
        # A claim is the store's own; no public read lists the running ones.
        self._taken_over = (
            self.root._connection.execute(
                "SELECT 1 FROM review_preparation_work WHERE state='running' UNION ALL "
                "SELECT 1 FROM review_preparation_scans WHERE state='discovering'"
            ).fetchone()
            is None
        )

    def _do_poll(self, _choice: int) -> None:
        self.process.supervisor._schedule_due()

    def _do_restart(self, _choice: int) -> None:
        self._restart()

    def _do_work(self, _choice: int) -> bool:
        return self._work(1)

    def _do_work_on(self, _choice: int) -> bool:
        return self._work(3)

    def _work(self, actions: int) -> bool:
        lane = self.process.pipeline
        try:
            return lane.run_next(actions)
        except ReviewPipelineError:
            # A generation a save has replaced may find its action taken over
            # by the new one; only the new one has to keep running.
            if lane is self.process.pipeline or not self._taken_over:
                raise
            return True

    # --- The end of a run ----------------------------------------------------

    def settle(self) -> None:
        """Everything is well again; whatever was accepted must now happen."""
        self.healthy = True
        self.trace.append("settle")
        # The clock has caught up with every time the run used.
        self.now = START + 1_000_000
        if self.paused:
            self._act("resume", 0)
        retried: set[str] = set()
        for _ in range(400):
            self._act("check_connection", 0)
            if self._act("work", 0):
                continue
            states = self._states()
            if not self.owed and all(
                progress is not None and progress.state == "completed"
                for progress in states.values()
            ):
                break
            for index, (library, progress) in enumerate(states.items()):
                if (
                    progress is not None
                    and progress.state == "completed_with_failures"
                    and progress.discovery_failure is None
                    and library not in retried
                ):
                    # A book that failed for good waits for the owner's Retry.
                    retried.add(library)
                    self._act("retry", index)
            # A library that could not be read is read again at the next poll.
            self.now += POLLING_SECONDS
            self._act("poll", 0)
        else:
            raise self._failure(
                f"preparation never settled: owed {sorted(self.owed)}, {self._states()}"
            )
        checked = self.root.owner_settings_store().read().matching_check
        if checked is None or checked.checking:
            raise self._failure(f"Book matching is still being checked: {checked}")
        self._require_current_policy()
        self._require_next_start()

    def _require_current_policy(self) -> None:
        """The last policy save finished, no book in Review is under another, and
        Automatic, once confirmed, has decided each of them."""
        transition = self.root.metadata_policy_transition()
        if transition is not None and transition.state == "processing":
            raise self._failure(f"a policy save never finished: {transition}")
        # What a case was proposed under is the contract; no public read names it.
        cases = self.root._connection.execute(
            "SELECT current.library_name,current.item_id,"
            "json_extract(proposal.document,'$.resolved_policy_id'),"
            "current.review_case_id "
            "FROM current_review_packages current JOIN proposal_sets proposal "
            "ON proposal.proposal_set_id=current.proposal_set_id "
            "WHERE current.review_case_id IS NOT NULL"
        ).fetchall()
        configured = {library.name for library in self.document.libraries}
        automatic = self.root.shadow_posture() == "automatic"
        for library, item, policy, case_id in cases:
            if library in configured and policy != self.root.current_resolved_policy_id(
                library
            ):
                raise self._failure(f"{item} is in Review under a replaced policy")
            if automatic and library in configured and case_id not in self.decided:
                raise self._failure(f"{item} was never decided in Automatic")

    def _states(self) -> dict[str, PipelineProgress | None]:
        progresses, _paused = self.process.pipeline.status()
        return dict(
            zip(
                (library for _, library, _ in self.process.pipeline.libraries),
                progresses,
                strict=True,
            )
        )

    def close(self) -> None:
        self.process.pipeline.close_observation()
        self.root.close()


def run(path: Path, steps: tuple[Step, ...]) -> PreparationStoreModel:
    """Play `steps` on a new store, settle it, and return the closed model."""
    model = PreparationStoreModel(path)
    try:
        for step in steps:
            model.play(step)
        model.settle()
    finally:
        model.close()
    return model


def _libraries(
    names: set[str] | tuple[str, ...], with_source: set[str]
) -> list[dict[str, object]]:
    return [
        {
            "name": name,
            "connection": CONNECTION,
            "library_id": f"lib-{name}",
            "media_kind": "ebook",
            "provider_connections": [SOURCE] if name in with_source else [],
            "mount": name,
        }
        for name in sorted(names)
    ]


def _settings(revision: int, libraries: tuple[str, ...]) -> OwnerSettingsDocument:
    return OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": revision,
            "connections": [
                {"name": CONNECTION, "endpoint": "https://library.example.invalid"}
            ],
            "providers": [{"name": SOURCE, "adapter": SOURCE, "enabled": True}],
            "libraries": _libraries(libraries, set()),
        }
    )


def _book(library: str, item: str, revision: int) -> MetadataReport:
    """The report of one book as its file stands at `revision`.

    Every third revision has nothing to choose, so its case ends without one.
    """
    return _report(
        f"{item} title",
        "abcdef"[revision % 6],
        f"{LIBRARIES.index(library) + 1:x}",
        actionable=revision % 3 != 1,
        library=library,
        item=item,
    )


def _entry(library: str, item: str, revision: int) -> CatalogueEntry:
    return CatalogueEntry(
        CONNECTION,
        library,
        f"lib-{library}",
        item,
        1,
        f"{item} title",
        ("Example Author",),
        True,
        False,
        "singular-supported",
        _book(library, item, revision).file.identity,
        f"/{item}.epub",
        "epub",
        "books",
        source_fingerprint=f"{revision + 1:064x}",
    )
