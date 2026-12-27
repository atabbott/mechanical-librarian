"""No write decided under a work's old book link is sent until a preparation
reads the current one (#2246, #2240; ADR-0104).

Each work is read under one link, or none, through the real publication and
decisions, and its writes run through the real schedule, claim and guarded
writer over a fake library that counts them. The owner then links, changes or
withdraws the book link at each stage of the write.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeDependencyCurrentness,
    FakeForwardReevaluation,
    FakePreclaimHook,
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import PersistedEffectConsent
from mechanical_librarian.adapters.persistence import cover_question_check
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.owner_links import owner_link_bound
from mechanical_librarian.adapters.persistence.schema import _link_unread_case_sql
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    GuardedApplicationError,
    GuardedFieldApplication,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.field_effect import (
    FIELD_EFFECT_RETRY_ROUNDS,
    FieldEffectError,
    FieldEffectPlan,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.owner_link import OwnerLinkScope, OwnerLinkTarget
from mechanical_librarian.domain.review_case import ReviewCase
from tests.integration.test_cover_choice_carry import (
    _choose,
    _without,
)
from tests.integration.test_cover_rules_activation import (
    _attention,
    _read_again,
    _selections,
    _service,
)
from tests.integration.test_cover_rules_activation import (
    _prepared as _cover_prepared,
)
from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
from tests.support.author_evidence import author_report
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.description_advice import (
    _prepared as _description_prepared,
)
from tests.support.description_advice import _preserved_description_report
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.level_offers import owner_client
from tests.support.owner_links import OTHER_LINK, WORK_LINK, read_under, set_link
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.prepared_library import accept, current_proposal
from tests.support.rereading_library import reader
from tests.support.waiting_stamp import (
    assert_stamp_lists_what_evaluation_reads,
    evaluated,
)

# How each change starts and ends: the link the work was read under, and the
# link, or none, the owner leaves it with.
CHANGES: dict[str, tuple[OwnerLinkTarget | None, OwnerLinkTarget | None]] = {
    "linked": (None, WORK_LINK),
    "replaced": (WORK_LINK, OTHER_LINK),
    "withdrawn": (WORK_LINK, None),
}
KINDS = (
    "automatic_authors",
    "owner_authors",
    "automatic_cover",
    "owner_cover",
    "automatic_description",
)
# Where the write stands when the link changes: not planned; planned; past the
# first guard, while the capability is observed; past every guard, before the
# claim; claimed, before anything is sent; sent, with no answer and nothing
# written; and read back as not written, to be tried again.
STAGES = (
    "unplanned",
    "planned",
    "observing",
    "claiming",
    "claimed",
    "sent",
    "retryable",
)


class _Library(FakeTargetService):
    """A library that holds each field as its plan read it and counts writes."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[str] = []

    def read(self, plan: FieldEffectPlan) -> Any:
        if self._key(plan) not in self._values:
            self.seed(plan)
        return super().read(plan)

    def _write(self, plan: FieldEffectPlan, value: object) -> None:
        self.writes.append(plan.authority.decision_id)
        super()._write(plan, value)


class _Capability(FakeCapabilityObserver):
    """An allowed capability whose next observation may run `callback`."""

    callback: Callable[[], None] | None = None

    def observe(self, plan: FieldEffectPlan) -> CapabilityObservation:
        if self.callback is not None:
            callback, self.callback = self.callback, None
            callback()
        return super().observe(plan)


@dataclass
class _Work:
    """One read work, its one decision, and the writer over it."""

    repository: SQLiteMetadataReportRepository
    report: MetadataReport
    review_case_id: str
    root: Path
    originals: CoverArtifactStore | None = None
    library: _Library = field(default_factory=_Library)
    capability: _Capability = field(default_factory=lambda: _Capability(CAPABILITY))

    def __post_init__(self) -> None:
        target = self.report.target
        self.repository.grant_field_effect_consents(
            target.connection,
            (target.library,),
            ("authors", "cover", "description"),
            12,
        )
        self.before_claim = FakePreclaimHook()
        self.clock = Clock()
        authority = PersistedFieldEffectAuthority(self.repository)
        self.service = GuardedFieldApplication(
            self.repository,
            self.library,
            FakeBackupReadiness(),
            self.capability,
            authority,
            FakeDependencyCurrentness(),
            PersistedEffectConsent(self.repository),
            PrivateCoverRecoveryStore(self.root / "recovery", self._original),
            FakeForwardReevaluation(),
            self.clock,
            claim_hook=self.before_claim,
        )
        key = (target.connection, target.library)
        self.application = ContinuousGuardedApplication(
            self.repository,
            {key: self.service},
            {key: self.capability},
            authority,
            (key,),
            self.clock,
            lambda *_: None,
            scan_progress=lambda *_: None,
        )

    def _original(self, plan: FieldEffectPlan) -> bytes | None:
        if self.originals is None:
            return b"synthetic"
        return self.originals.read_original_digest(
            str(plan.pre_value).removeprefix("cover_")
        )

    def link(self, link: OwnerLinkTarget | None) -> None:
        set_link(self.repository._connection, self.report, link)

    def run(self) -> None:
        """Walk every decision again and run the writer until it is idle."""
        self.application.wake()
        for _ in range(40):
            if not self.application.run_cycle():
                return
        pytest.fail("the writer did not come to rest")

    def effects(self) -> list[tuple[str, str | None]]:
        return self.repository._connection.execute(
            "SELECT state,json_extract(document,'$.failure') FROM field_effects "
            "ORDER BY rowid"
        ).fetchall()

    def awaiting_preparation(self) -> object:
        """The changes Activity's status counts as waiting only for their
        works to be prepared again (#2260)."""
        page = self.application.activity()
        reasons = cast("dict[str, object]", page["waiting"])
        return reasons["awaiting_preparation"]

    def notes(self) -> set[object]:
        """The notes on the rows of changes not yet sent."""
        page = self.application.activity()
        return {
            event["note"]
            for event in cast("list[dict[str, object]]", page["events"])
            if event["state"] in {"planned", "retryable"}
        }


@contextmanager
def _work(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    link: OwnerLinkTarget | None = None,
) -> Iterator[_Work]:
    """Read one work under `link` and leave its one decision to be written."""
    os.chmod(root, 0o700)
    if kind.endswith("cover"):
        monkeypatch.setattr(
            cover_qualification_policy,
            "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
            SYNTHETIC_MEASURED_RECORD,
        )
        with _cover_prepared(root, duplicate_size=(1200, 1800), link=link) as prepared:
            _service(prepared)
            if kind == "owner_cover":
                _choose(prepared)
            yield _Work(
                prepared.repository,
                prepared.report,
                prepared.review_case_id,
                root,
                CoverArtifactStore(root / "artifacts"),
            )
        return
    if kind.endswith("description"):
        report = read_under(_preserved_description_report(), link)
        repository, store, binding, candidate, _ = _description_prepared(
            root,
            report_override=report,
            pipeline_probe=lambda repository, *_: (
                None if link is None else set_link(repository._connection, report, link)
            ),
        )
        store.admit(
            candidate.candidate_id,
            binding,
            "human" if kind.startswith("owner") else "automatic_policy",
            "b" * 64,
            11,
        )
        case_id = binding.review_case_id
    else:
        report = read_under(author_report(root / "media"), link)
        repository = open_repository(root / "reports.sqlite", cross_thread=True)
        if link is not None:
            set_link(repository._connection, report, link)
        (decision,) = _automatic_decisions(
            SimpleNamespace(repository=repository),
            report,
            "contributor_names",
            "canonical",
            qualified=True,
        )
        case_id = decision.review_case_id
        if kind.startswith("owner"):
            repository.record_human_decision(
                accept(_case(repository, case_id), "authors", "owner-authors-0001", 9)
            )
    try:
        yield _Work(repository, report, case_id, root)
    finally:
        repository.close()


def _case(repository: SQLiteMetadataReportRepository, case_id: str) -> ReviewCase:
    return ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )


def _reach(
    work: _Work,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    change: Callable[[], None],
) -> None:
    """Change the link while the write stands at `stage`."""
    if stage == "unplanned":
        change()
        return
    assert work.application.schedule() == 1
    if stage == "observing":
        work.capability.callback = change
    elif stage == "claiming":
        work.before_claim.callback = lambda _: change()
    elif stage == "claimed":
        transition = work.repository.transition_field_effect

        def started(plan_id: str, expected: str, *rest: Any) -> Any:
            if (expected, rest[0]) == ("claimed", "applying"):
                change()
            return transition(plan_id, expected, *rest)

        monkeypatch.setattr(work.repository, "transition_field_effect", started)
    else:
        if stage != "planned":
            work.library.ambiguous_next = "pre"
        if stage == "sent":
            work.library.before_apply = lambda _: change()
            return
        if stage == "retryable":
            assert work.application.run_cycle()
            assert work.effects() == [("retryable", "not_applied")]
        change()


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("kind", KINDS)
def test_a_write_waits_until_its_work_is_read_with_the_current_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, change: str, stage: str
) -> None:
    """Nothing is written while the work's reading is of another link, the
    change stays waiting and Activity says why, and it is written once if the
    link returns. Two edges: a write the owner chose and the writer already
    claimed finishes, and one Automatic decided closes unsent, for the next
    reading to decide again.

    Negative control (main at ffa529c): every case fails but an owner's
    claimed write, and a description that is not planned or is claimed."""
    before, after = CHANGES[change]
    with _work(tmp_path, monkeypatch, kind, before) as work:
        assert owner_link_bound(work.repository._connection, work.review_case_id)
        _reach(work, monkeypatch, stage, lambda: work.link(after))
        work.run()
        if stage == "claimed":
            owner = kind.startswith("owner")
            assert work.effects() == [
                ("verified", None) if owner else ("stale", "authority")
            ]
            work.link(before)
            work.run()
            assert len(work.library.writes) == owner
            return
        assert work.library.writes == []
        waiting = work.effects()
        if (kind, stage) == ("automatic_description", "unplanned"):
            # Advice for another book is not planned at all (#2229).
            assert waiting == []
        else:
            assert waiting == [
                ("retryable", "not_applied")
                if stage in {"sent", "retryable"}
                else ("planned", None)
            ]
            assert work.notes() == {"waiting_for_link"}
            assert work.awaiting_preparation() == 1
        work.link(before)
        assert work.notes() <= {None}
        assert work.awaiting_preparation() == 0
        work.run()
        assert work.effects() == [("verified", None)]
        assert len(work.library.writes) == 1


def _read_under_the_new_link(work: _Work, kind: str) -> str:
    """Read the work again under `WORK_LINK` and return its new case."""
    repository = work.repository
    report = read_under(work.report, WORK_LINK)
    if kind.endswith("cover"):
        later, _ = _read_again(work.root, repository, report, work.report)
        case_id = later.review_case_id
    else:
        repository.publish(report, lambda: True, work.report.report_id)
        proposal = current_proposal(repository, report)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        repository.persist_shadow_outcome(case_id, 20)
    assert case_id != work.review_case_id
    return case_id


@pytest.mark.parametrize("kind", ("owner_authors", "owner_cover", "owner_description"))
def test_a_choice_still_put_off_gives_an_idle_writer_no_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """While writes are paused the old change stays planned, so the check on
    the new case stays put off. Each idle run checks it again and reads no
    decision for it; the run after writes resume writes the choice once."""
    with _work(tmp_path, monkeypatch, kind) as work:
        repository, application = work.repository, work.application
        assert application.schedule() == 1
        work.link(WORK_LINK)
        work.run()
        work.service.set_paused(True)
        application.case_changed(_read_under_the_new_link(work, kind))
        application._run_until_idle()

        def outcomes() -> list[tuple[str]]:
            return repository._connection.execute(
                "SELECT outcome FROM carry_outcomes"
            ).fetchall()

        assert outcomes() == [("deferred",)]
        reads: list[object] = []

        def read(*arguments: object) -> tuple[str, ...]:
            reads.append(arguments)
            return ()

        def standing() -> tuple[object, ...]:
            return (
                application._schedule_generation,
                application._notice_epoch,
                repository.field_effect_revision(),
            )

        stood = standing()
        with monkeypatch.context() as patch:
            for name in (
                "pending_field_effect_decision_documents",
                "pending_field_effect_case_decision_documents",
            ):
                patch.setattr(repository, name, read)
            for _ in range(20):
                application._run_until_idle()
        assert (reads, outcomes(), standing()) == ([], [("deferred",)], stood)

        work.service.set_paused(False)
        application._run_until_idle()
        assert outcomes() == [("carried",)]
        assert [state for state, _ in work.effects()][1:] == ["verified"]
        assert len(work.library.writes) == 1


@pytest.mark.parametrize("kind", (*KINDS, "owner_description"))
def test_the_next_reading_decides_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Once the work is read with its new link, the waiting change closes
    unsent and only what the new case decides is written, once: Automatic
    decides it afresh, and the owner's own choice is carried to it.

    The writer has walked already and is told only that the case was
    published, so the choice, carried after the old change closes, is written
    in that same run: no scan, no second wake, and minutes before the
    unsolicited walk that would otherwise find it."""
    with _work(tmp_path, monkeypatch, kind) as work:
        repository = work.repository
        assert work.application.schedule() == 1
        work.link(WORK_LINK)
        work.run()
        assert (work.effects(), work.library.writes) == ([("planned", None)], [])
        case_id = _read_under_the_new_link(work, kind)
        started, generation = work.clock.value, work.application._schedule_generation
        work.application.case_changed(case_id)
        work.application._run_until_idle()
        assert work.clock.value - started < 300
        assert work.application._schedule_generation == generation
        ((state, failure), *after) = work.effects()
        assert (state, failure) in {
            ("stale", "authority"),
            ("superseded", "authority_superseded"),
        }
        if kind == "automatic_description":
            # Its advice is asked for again with the new reading.
            assert (after, work.library.writes) == ([], [])
            return
        assert after == [("verified", None)]
        (written,) = work.library.writes
        carried = repository._connection.execute(
            "SELECT review_case_id,outcome,carried_decision_id FROM carry_outcomes"
        ).fetchall()
        assert carried == (
            [(case_id, "carried", written)] if kind.startswith("owner") else []
        )


@pytest.mark.parametrize("gone", [False, True], ids=["offered", "gone"])
def test_a_cover_whose_check_was_refused_is_checked_again_by_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    """The new case's check of the chosen cover is refused for a reason that
    passes. While it lasts the check stays put off: an idle writer reads and
    announces nothing for it. Once it passes, the writer's next run settles
    it with no scan and no new comparison, writes the cover where the picture
    is offered and asks again where it is not, and tells the open pages.

    Negative control (45beb6329): the refusal wrote no row, so the cover was
    neither written nor asked again."""
    with _work(tmp_path, monkeypatch, "owner_cover") as work:
        repository, application = work.repository, work.application
        announced: list[tuple[str, str | None]] = []
        application.attach_updates(lambda topic, case: announced.append((topic, case)))
        (chosen,) = _selections(repository)
        report = work.report
        if gone:
            report = _without(report, chosen["candidate_artifact_id"])
        report = read_under(report, WORK_LINK)

        def outcomes() -> list[tuple[str, str]]:
            return repository._connection.execute(
                "SELECT review_case_id,outcome FROM carry_outcomes"
            ).fetchall()

        def comparisons() -> tuple[int]:
            return repository._connection.execute(
                "SELECT count(*) FROM cover_considerations"
            ).fetchone()

        def refused(*_: object) -> object:
            raise ValueError

        work.link(WORK_LINK)
        with monkeypatch.context() as patch:
            patch.setattr(cover_question_check, "check_cover_question", refused)
            later, _ = _read_again(work.root, repository, report, work.report)
            case = later.review_case_id
            repository._cover_considerations.check_published_cover_answer(case, 20)
            assert outcomes() == [(case, "deferred")]
            application.case_changed(case)
            application._run_until_idle()
            announced.clear()
            stood = (
                application._schedule_generation,
                application._notice_epoch,
                repository.field_effect_revision(),
            )
            for _ in range(20):
                application._run_until_idle()
            assert (outcomes(), announced) == ([(case, "deferred")], [])
            assert stood == (
                application._schedule_generation,
                application._notice_epoch,
                repository.field_effect_revision(),
            )
        compared = comparisons()
        assert work.library.writes == []

        application._run_until_idle()
        assert comparisons() == compared
        assert announced[:2] == [("library", case), ("case", case)]
        asked = "cover" in {item["destination"] for item in _attention(repository)}
        if gone:
            assert outcomes() == [(case, "question_changed")]
            assert (asked, work.library.writes) == (True, [])
            # Activity's row for the choice now says it is asked again.
            assert announced[2:] == [("activity", None)]
        else:
            assert outcomes() == [(case, "carried")]
            assert (asked, len(work.library.writes)) == (False, 1)
            assert work.effects() == [("verified", None)]
        announced.clear()
        application._run_until_idle()
        assert announced == []


def test_a_storage_fault_while_putting_a_check_off_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The storage fails while the put-off row is written, which ends the
    transaction: the comparison that was not saved is reported as a failure.

    Negative control (4bed0dbd7): the fault was dropped, and the unsaved
    comparison returned."""
    with _work(tmp_path, monkeypatch, "owner_cover") as work:
        repository = work.repository
        connection = repository._connection
        report = read_under(work.report, WORK_LINK)
        work.link(WORK_LINK)

        def comparisons() -> tuple[int]:
            return connection.execute(
                "SELECT count(*) FROM cover_considerations"
            ).fetchone()

        def refused(*_: object) -> object:
            raise ValueError

        def fault(*_: object, **__: object) -> None:
            connection.execute("ROLLBACK")
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(cover_question_check, "check_cover_question", refused)
        monkeypatch.setattr(cover_question_check, "record_carry_outcome", fault)
        compared = comparisons()
        with pytest.raises(MetadataReportError, match="unavailable"):
            _read_again(work.root, repository, report, work.report)
        assert comparisons() == compared


RECORDING = OwnerLinkTarget(
    OwnerLinkScope.RECORDING, "audible_catalog", "B000000001", "A Title"
)
# An identifiers file names the recording and no provider (#1478).
FILE_RECORDING = OwnerLinkTarget(OwnerLinkScope.RECORDING, None, "B000000001", None)


@pytest.mark.parametrize(
    "read",
    [None, WORK_LINK, RECORDING, FILE_RECORDING],
    ids=["none", "work", "recording", "file_recording"],
)
def test_the_rule_agrees_with_the_case_page(
    tmp_path: Path, read: OwnerLinkTarget | None
) -> None:
    """A case waits exactly while its page says its report has not read the
    current link, over every state a link reaches: one recording named by a
    file or chosen from a search is read in another runtime band (#2220). A
    case its work has left never waits, so its changes end by the ordinary
    guards."""
    report = read_under(isbn_title_report(), read)
    store = OwnerStore(tmp_path, report)
    connection = store.repository._connection
    case_id = store.case.review_case_id

    def waits() -> bool:
        return bool(
            connection.execute(
                "SELECT " + _link_unread_case_sql("?"), (case_id,)
            ).fetchone()[0]
        )

    try:
        assert waits() is False
        for link in (WORK_LINK, OTHER_LINK, None, RECORDING, FILE_RECORDING, WORK_LINK):
            set_link(connection, report, link)
            assert waits() is (link != read), link
            assert owner_link_bound(connection, case_id) is (link == read), link
        set_link(connection, report, OTHER_LINK)
        assert waits()
        store.publish(read_under(rewritten(report, title="A Later Title"), OTHER_LINK))
        assert store.case.review_case_id != case_id
        assert not owner_link_bound(connection, case_id)
        assert not waits()
    finally:
        store.close()


def test_a_storage_fault_never_reads_as_a_changed_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the links cannot be read, every guard that asks answers with the
    storage fault: the change keeps its state, neither sent nor closed."""
    with _work(tmp_path, monkeypatch, "automatic_authors") as work:
        assert work.application.schedule() == 1
        repository = work.repository
        (plan_id,) = repository._connection.execute(
            "SELECT plan_id FROM field_effects"
        ).fetchone()
        authority = repository.get_field_effect(plan_id).plan.authority
        repository._connection.execute("ALTER TABLE owner_links RENAME TO unreadable")
        for guard in (
            lambda: repository.next_field_effect_plan_id(None),
            lambda: repository.field_effect_deferred(plan_id),
            lambda: repository.claim_field_effect(plan_id, "planned", "c" * 64, 50),
            lambda: repository.field_effect_authority_is_current(authority),
            work.notes,
        ):
            with pytest.raises(FieldEffectError) as fault:
                guard()
            assert fault.value.code == "persistence"
        assert (work.effects(), work.library.writes) == ([("planned", None)], [])


def test_the_owner_reads_why_a_chosen_title_waits(tmp_path: Path) -> None:
    """A title the owner chose waits too, and the served Activity row gives
    the reason while it does."""
    report = isbn_title_report()
    store = OwnerStore(tmp_path, report)
    connection = store.repository._connection
    try:
        operation = store.plan(
            store.decide("owner_entered", {"kind": "text", "value": "An Owner Title"})
        )
        with owner_client(store, tmp_path) as (client, _csrf):

            def notes() -> set[object]:
                return {
                    event["note"]
                    for event in client.get("/api/v1/activity").json()["events"]
                    if event.get("change_id") == operation.plan.plan_id
                }

            assert notes() == {None}
            set_link(connection, report, WORK_LINK)
            assert notes() == {"waiting_for_link"}
            with pytest.raises(GuardedApplicationError, match="deferred"):
                store.service.apply(operation.plan.plan_id)
            assert store.patches == []
            set_link(connection, report, None)
            assert notes() == {None}
        assert store.service.apply(operation.plan.plan_id).state == "verified"
    finally:
        store.close()


def _stopped(work: _Work) -> tuple[str, int, set[object]]:
    """The one write's state, its rounds, and the notes on its stopped rows."""
    connection = work.repository._connection
    ((plan_id, state),) = connection.execute(
        "SELECT plan_id,state FROM field_effects"
    ).fetchall()
    (rounds,) = connection.execute(
        "SELECT count(*) FROM field_effect_events WHERE plan_id=? AND kind='stale'",
        (plan_id,),
    ).fetchone()
    page = work.application.activity()
    notes = {
        event["note"]
        for event in cast("list[dict[str, object]]", page["events"])
        if event["state"] in {"stale", "retryable"}
    }
    return state, rounds, notes


@pytest.mark.parametrize("failure", ("capability", "connection_exhausted"))
@pytest.mark.parametrize("kind", ("automatic_authors", "owner_authors"))
def test_a_stopped_write_waits_for_the_book_link_without_a_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, failure: str
) -> None:
    """A write that stopped and would be tried again waits, without a round
    or a send, while its work has not been read with the current book link:
    neither its wait passing nor its stop clearing revives it, and Activity
    says it waits for the link rather than that it is tried within a day
    (#2245, #2246). Once the link returns it is tried on its schedule."""
    with _work(tmp_path, monkeypatch, kind, WORK_LINK) as work:
        repository = work.repository
        assert work.application.schedule() == 1
        (plan_id,) = repository._connection.execute(
            "SELECT plan_id FROM field_effects"
        ).fetchone()
        scope, destination, reason = (
            ("destination", "authors", "insufficient_permission")
            if failure == "capability"
            else ("connection", "authors", "connection_unavailable")
        )
        connection = work.report.target.connection
        repository.suspend_field_effect_capability(
            scope=scope,
            connection=connection,
            destination=destination,
            reason=reason,
            changed_at=work.clock(),
        )
        repository.transition_field_effect(
            plan_id, "planned", "stale", work.clock(), failure
        )
        work.link(OTHER_LINK)
        assert _stopped(work) == ("stale", 1, {"waiting_for_link"})
        # The suspension holds it first.
        assert work.awaiting_preparation() == 0
        # The stop clears, as a restored permission or an answering
        # connection clears it, and the wait passes: nothing is tried.
        repository.clear_field_effect_capability_suspension(
            scope=scope,
            connection=connection,
            destination=destination if scope == "destination" else "",
            reason=reason,
            observed_at=work.clock(),
        )
        work.clock.value += 2 * 86_400
        assert repository.revive_due_field_effect_retries(work.clock()) == 0
        work.run()
        assert _stopped(work) == ("stale", 1, {"waiting_for_link"})
        assert work.library.writes == []
        summary = repository.field_effect_activity_summary()
        assert summary["retry_waiting"] == 0
        assert work.awaiting_preparation() == 1
        work.link(WORK_LINK)
        assert _stopped(work) == ("stale", 1, {"retry_waiting"})
        assert work.awaiting_preparation() == 0
        assert repository.revive_due_field_effect_retries(work.clock()) == 1
        work.run()
        assert work.effects() == [("verified", None)]
        assert len(work.library.writes) == 1


@pytest.mark.parametrize("kind", ("automatic_authors", "owner_authors"))
def test_try_again_waits_for_the_book_link_without_a_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A write that stopped trying says it waits for the book link, and the
    owner's Try again leaves it waiting, unclaimed and unsent, its rounds
    kept, until the link returns (#2245, #2246)."""
    with _work(tmp_path, monkeypatch, kind, WORK_LINK) as work:
        repository = work.repository
        assert work.application.schedule() == 1
        (plan_id,) = repository._connection.execute(
            "SELECT plan_id FROM field_effects"
        ).fetchone()
        repository.transition_field_effect(
            plan_id, "planned", "stale", work.clock(), "retry_exhausted"
        )
        for _ in range(FIELD_EFFECT_RETRY_ROUNDS - 1):
            work.clock.value += 2 * 86_400
            assert repository.revive_due_field_effect_retries(work.clock()) == 1
            repository.transition_field_effect(
                plan_id, "retryable", "stale", work.clock(), "retry_exhausted"
            )
        rounds = FIELD_EFFECT_RETRY_ROUNDS
        assert _stopped(work) == ("stale", rounds, {"retry_stopped"})
        work.link(OTHER_LINK)
        assert _stopped(work) == ("stale", rounds, {"waiting_for_link"})
        work.application.retry_stopped(plan_id)
        work.run()
        assert _stopped(work) == ("retryable", rounds, {"waiting_for_link"})
        assert work.library.writes == []
        work.link(WORK_LINK)
        work.run()
        assert work.effects() == [("verified", None)]
        assert len(work.library.writes) == 1


@contextmanager
def _unpermitted(
    root: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> Iterator[_Work]:
    """One work whose decision waits while no write permission is given."""
    with _work(
        root, monkeypatch, "owner_authors" if kind == "owner_keep" else kind
    ) as work:
        if kind == "owner_keep":
            # A keep writes only after the write it goes back from (#1523).
            work.run()
            assert work.effects() == [("verified", None)]
            case = _case(work.repository, work.review_case_id)
            proposal = next(
                row for row in case.proposals if row["destination"] == "authors"
            )
            work.repository.record_human_decision(
                HumanDecision.create(
                    case,
                    proposal_id=str(proposal["proposal_id"]),
                    target_fingerprint=case.target_fingerprint,
                    destination="authors",
                    actor="owner",
                    outcome="keep_current",
                    selected_value=None,
                    idempotency_key="owner-authors-keep-0001",
                    occurred_at=work.clock(),
                )
            )
        yield _withdrawn_permission(work)


def _withdrawn_permission(work: _Work) -> _Work:
    target = work.report.target
    work.repository.revoke_library_field_effect_consents(
        target.connection, target.library, work.clock()
    )
    return work


def _committed_elsewhere(work: _Work, statement: str) -> None:
    """Commit one statement as another connection, announced to nobody."""
    path = work.repository._connection.execute("PRAGMA database_list").fetchone()[2]
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(statement)
    finally:
        connection.close()


def _library_check(work: _Work) -> None:
    """Move the database as a library check that finds nothing new does."""
    _committed_elsewhere(
        work,
        "INSERT INTO review_preparation_control(singleton,claim_sequence,"
        "circuit_failures,circuit_open_until,updated_at) VALUES(1,0,0,0,1) "
        "ON CONFLICT(singleton) DO UPDATE SET updated_at=updated_at+1",
    )


def _ten_minutes_on(work: _Work) -> None:
    work.clock.value += 600
    work.application._run_until_idle()


@pytest.mark.parametrize("kind", (*KINDS, "owner_description", "owner_keep"))
def test_the_waiting_stamp_lists_what_evaluation_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """While no write permission is given, a walk is skipped when nothing an
    evaluation reads in the database has moved, so the stamp must list all of
    it, for every kind of decision (#2653). The kind that reads a cover
    judge's verdict is in `test_cover_taste_automatic.py`."""
    with _unpermitted(tmp_path, monkeypatch, kind) as work:
        assert_stamp_lists_what_evaluation_reads(
            work.repository, work.application, monkeypatch
        )


def test_an_unchanged_library_check_evaluates_no_waiting_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real preparation checks a library that did not change, which
    commits, while its automatic change waits for a write permission. The
    writer evaluates nothing again, whatever the number of checks, and a
    change nobody announced is still found at the next ten minutes (#2653).

    Negative control (main at 0652677e): each check brought one walk."""
    os.chmod(tmp_path, 0o700)
    report = isbn_title_report(titles=("Another Title", "Another Title"))
    value = reader(tmp_path, report, title_layout="automatic")
    try:
        work = _withdrawn_permission(
            _Work(value.store.repository, value.report, value.case_id(), tmp_path)
        )
        waiting = work.repository.pending_field_effect_decision_documents(100)
        assert waiting
        taken = evaluated(work.application, monkeypatch)
        work.application._run_until_idle()
        assert len(taken) == len(waiting)
        for _ in range(3):
            revision = work.repository.field_effect_revision()
            value.now += 900
            value.drain()
            assert work.repository.field_effect_revision() != revision
            _ten_minutes_on(work)
        assert len(taken) == len(waiting)
        _committed_elsewhere(work, "DELETE FROM current_review_case_lineages")
        assert work.application._schedule_next(set()) is False
        generation = work.application._schedule_generation
        _ten_minutes_on(work)
        assert work.application._schedule_generation == generation + 1
    finally:
        value.store.close()


def test_a_decision_that_failed_is_checked_again_after_each_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unannounced change that stops a waiting decision is named at the
    next ten minutes; the named decision is evaluated after every check, and
    the failure clears once what stopped it is put back (#2653)."""
    with _unpermitted(tmp_path, monkeypatch, "owner_authors") as work:
        application = work.application
        application._run_until_idle()
        taken = evaluated(work.application, monkeypatch)
        for step, failure, count in (
            (None, None, 0),
            ("checkpoint+1", "authority_binding", 1),
            (None, "authority_binding", 2),
            ("checkpoint-1", None, 3),
            (None, None, 3),
        ):
            if step is None:
                _library_check(work)
            else:
                _committed_elsewhere(
                    work, f"UPDATE current_review_packages SET checkpoint={step}"
                )
            _ten_minutes_on(work)
            assert (application._last_failure, len(taken)) == (failure, count)


@pytest.mark.parametrize(
    ("read", "found_at"),
    [("field_effect_revision", 1), ("field_effect_waiting_stamp", 2)],
)
def test_a_change_during_a_check_is_found_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, found_at: int
) -> None:
    """The ten-minute check keeps the revision it read before the stamp. An
    unannounced change that lands between the two is in the stamp, so this
    check finds it; one that lands right after the stamp moved the revision
    kept, so the next check does, though nothing else moves the database
    (#2653)."""
    with _unpermitted(tmp_path, monkeypatch, "owner_authors") as work:
        application, repository = work.application, work.repository
        application._run_until_idle()
        taken = evaluated(application, monkeypatch)
        _library_check(work)
        real = getattr(repository, read)

        def overtaken() -> object:
            value = real()
            monkeypatch.setattr(repository, read, real)
            _committed_elsewhere(
                work, "UPDATE current_review_packages SET checkpoint=checkpoint+1"
            )
            return value

        monkeypatch.setattr(repository, read, overtaken)
        for check in (1, 2):
            _ten_minutes_on(work)
            assert getattr(repository, read) == real
            found = check >= found_at
            assert application._last_failure == ("authority_binding" if found else None)
            assert bool(taken) is found


def test_a_change_put_back_after_a_walk_evaluated_it_is_walked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change that lands during a walk, after its stamp, and is put back
    before the next check leaves a stamp equal to the walk's first. The walk
    reads the stamp again as it ends, so the next check walks again and finds
    the decision it evaluated under the change (#2653)."""
    with _unpermitted(tmp_path, monkeypatch, "owner_authors") as work:
        application, repository = work.application, work.repository
        application._run_until_idle()
        assert application._last_failure is None
        _committed_elsewhere(
            work, "UPDATE current_review_packages SET checkpoint=checkpoint+1"
        )
        real = repository.pending_field_effect_decision_documents

        def page(*arguments: Any) -> Any:
            value = real(*arguments)
            monkeypatch.setattr(
                repository, "pending_field_effect_decision_documents", real
            )
            # After the walk's stamp and before its evaluation, so it binds.
            _committed_elsewhere(
                work, "UPDATE current_review_packages SET checkpoint=checkpoint-1"
            )
            return value

        monkeypatch.setattr(repository, "pending_field_effect_decision_documents", page)
        taken = evaluated(application, monkeypatch)
        _ten_minutes_on(work)
        assert len(taken) == 1
        assert application._last_failure is None
        # Put back, unannounced; a library check moves the revision.
        _committed_elsewhere(
            work, "UPDATE current_review_packages SET checkpoint=checkpoint+1"
        )
        _library_check(work)
        _ten_minutes_on(work)
        assert application._last_failure == "authority_binding"


def test_a_chosen_cover_whose_file_is_lost_is_found_after_a_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No row says that a chosen picture's file is gone, so an owner's cover
    choice is evaluated after every check that moved the database, though
    nothing in it that evaluation reads has (#2653)."""
    with _unpermitted(tmp_path, monkeypatch, "owner_cover") as work:
        application = work.application
        application._run_until_idle()
        taken = evaluated(work.application, monkeypatch)

        def retired() -> int:
            return work.repository._connection.execute(
                "SELECT count(*) FROM cover_consideration_events WHERE kind='stale'"
            ).fetchone()[0]

        _library_check(work)
        generation = application._schedule_generation
        _ten_minutes_on(work)
        assert (len(taken), retired()) == (1, 0)
        assert application._schedule_generation == generation
        for path in (work.root / "artifacts").rglob("*"):
            if path.is_file():
                path.unlink()
        _library_check(work)
        _ten_minutes_on(work)
        assert (len(taken), retired()) == (2, 1)


def _second_choice(work: _Work) -> str:
    """The owner accepts another work's authors after the first work's cover;
    returns that work's case."""
    first, target = author_report(work.root / "second-media"), work.report.target
    report = MetadataReport.create(
        target=replace(
            first.target,
            connection=target.connection,
            library=target.library,
            item="second-item",
        ),
        file=first.file,
        local_claims=first.local_claims,
        local_reasons=first.local_reasons,
        providers=first.providers,
        cover_sources=first.cover_sources,
    )
    repository = work.repository
    repository.publish(report, lambda: True)
    proposal = current_proposal(repository, report)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    repository.record_human_decision(
        accept(_case(repository, case_id), "authors", "owner-authors-0002", 20)
    )
    return cast("str", case_id)


@pytest.mark.parametrize(
    "found",
    ("announced", "unannounced", "restarted"),
    ids=("announced", "unannounced", "restarted"),
)
def test_a_chosen_cover_whose_file_is_lost_holds_back_no_other_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    """A chosen cover whose picture file is gone is retired once and stays
    pending on its current case. Each later walk names it and goes on, so a
    choice made after it is still written, whether the writer is told of it,
    finds it at a library check or starts again after it (#2862).

    Negative control (main at 1cc238b): every later check raises at the
    cover, and only the announced choice is written."""
    with _work(tmp_path, monkeypatch, "owner_cover") as work:
        for path in (work.root / "artifacts").rglob("*"):
            if path.is_file():
                path.unlink()
        _library_check(work)
        _ten_minutes_on(work)
        case_id = _second_choice(work)
        if found == "announced":
            work.application.case_changed(case_id)
        elif found == "restarted":
            # The app's own writer, built again over the same store.
            work.__post_init__()
        for _ in range(3):
            _library_check(work)
            _ten_minutes_on(work)
        assert work.effects() == [("verified", None)]
        assert len(work.library.writes) == 1
        assert work.application._last_failure == "authority_binding"
        assert work.repository._connection.execute(
            "SELECT count(*) FROM cover_consideration_events WHERE kind='stale'"
        ).fetchone() == (1,)
