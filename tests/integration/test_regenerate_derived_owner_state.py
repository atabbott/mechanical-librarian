"""The owner's state across `regenerate-derived` (ADR-0108, #2040).

Each proof makes its store through the product's own writers, runs the real
command over it as an upgrade leaves it (the ledger names another derived
version) and reads the result through the real readers.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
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
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import PersistedEffectConsent
from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.regenerate_derived import (
    Reason,
    Refusal,
    RegenerationRefusal,
)
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support import authored_descriptions as carry
from tests.support import ledger_fixture
from tests.support.cover_rule_changes import (
    _prepared as _cover_prepared,
)
from tests.support.cover_rule_changes import (
    _reprepare,
    _selections,
    _service,
)
from tests.support.cover_taste_carry import _republished
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.genre_reports import genre_report
from tests.support.ledger_partition import opens, rewrite
from tests.support.owner_field_record import (
    assert_record_recomputes,
    complete_resume,
    record_recomputes,  # noqa: F401
    request_resume,
    resume,
)
from tests.support.owner_field_writes import _write_all, _writes
from tests.support.owner_state_runs import _another_build, _run
from tests.support.owner_values import OwnerStore
from tests.support.policy_activations import (
    _current_case_with_completed_work,
    _draft,
)
from tests.support.prepared_library import (
    Library,
    accept,
    applier,
    decided_after_the_run,
    planned,
    prepared,
    regenerate,
)
from tests.support.regenerated_stores import _stage


def _rows(path: Path, sql: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


# --- The report the flag confirms (ADR-0108 step 4) ----------------------------


def _pointer_rows(path: Path) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT * FROM owner_cover_pointers ORDER BY 1,2,3"
        ).fetchall()
    finally:
        connection.close()


class _BeforeTheRun(Exception):
    """Stops the ledger fixture's generator where it would regenerate."""


def test_the_report_lists_unwritten_cover_choices_and_the_run_goes_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger fixture's store as the server leaves it, with a waiting
    title write and unwritten cover choices. Since #2154 the cover choices no
    longer stop the run: without the flag it prints the whole report, lists
    no waiting write, as every run closes those, lists each unwritten cover
    choice as kept if offered again (C1), and goes ahead; the result keeps
    the answers only as listed. A later run says the restore point it
    replaced."""
    captured: dict[str, Path] = {}

    def before_the_run(database: Path, **_arguments: object) -> None:
        captured["database"] = database
        raise _BeforeTheRun

    monkeypatch.setattr(ledger_fixture, "regenerate", before_the_run)
    # Without the open Resume and policy check the generator adds for the
    # set-aside list (#2155), which only the flag closes.
    monkeypatch.setattr(ledger_fixture, "request_resume", lambda *_: True)
    monkeypatch.setattr(ledger_fixture, "_check_the_policy_again", lambda *_: None)
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    with pytest.raises(_BeforeTheRun):
        ledger_fixture.generate(root)
    path = captured["database"]
    _another_build(path)
    pointers = _pointer_rows(path)
    status, done, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), done
    report = done[:-1]
    assert (report[0], done[-1]) == ("primary/ebooks", cli.REGENERATED_AS_LISTED)
    assert cli.STILL_WAITING not in done
    assert not {line for line in done if line.startswith(tuple(cli.REASONS.values()))}
    start = report.index("  " + cli.COVERS.format(n=24))
    works = report[start + 1 : start + 25]
    assert len(works) == 24
    assert all(
        line.startswith("    work ") and line.endswith(", Cover") for line in works
    )
    assert "  " + cli.COVERS_ASKED.format(n=0) not in report
    assert report[-1] == cli.UPPER_LIMITS
    assert opens(path)
    assert _pointer_rows(path) == pointers

    _another_build(path)
    status, later, _ = _run(path)
    assert (status, later[-2:]) == (0, [cli.REPLACED, cli.REGENERATED_AS_LISTED])


# --- Resume, through the page's own request -----------------------------------


def test_an_open_resume_refuses_until_the_flag_closes_it_over_its_answer(
    tmp_path: Path,
) -> None:
    """A Resume the owner asked through the real request blocks the command;
    with `--retire-pending` it closes `resume_superseded` naming the answer
    it covered, the answer stays the record's, no longer carried, and the
    record still equals the ledger's fold."""
    with prepared(tmp_path, automatic=True) as library:
        root = library.root
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        root.record_human_decision(owner)
        request = request_resume(root, library.case_id(), "authors", 12)
        assert request is not None
        target = library.case().target
        root.close()
        path = tmp_path / "application.sqlite3"
        _another_build(path)
        before = path.read_bytes()
        status, lines, outcome = _run(path)
        assert status == 1
        assert [item.reason for item in outcome.items] == [Reason.RESUME]
        # Without the flag the open Resume stops the run with the report, so
        # the flag confirms what was printed (ADR-0108 step 4).
        library_name = f"{target['connection']}/{target['library']}"
        assert lines[:3] == [
            cli.STILL_WAITING,
            f"{cli.REASONS[Reason.RESUME]} {cli.READ_ACTIVITY}",
            f"  {library_name}, work {target['item']}, Authors",
        ]
        assert lines[-1] == cli.GO_AHEAD
        assert path.read_bytes() == before
        assert not (tmp_path / "regeneration-backup").exists()
        # The answer under the Resume is asked again, not kept, so no report
        # counts it (#2162 review).
        assert cli.UNWRITTEN.format(n=1) not in "\n".join(lines)
        status, lines, _ = _run(path, retire_pending=True)
        assert (status, lines) == (0, [cli.REGENERATED]), lines
        assert opens(path)
        assert _rows(
            path,
            "SELECT kind,request_id,answer_id FROM owner_field_events ORDER BY rowid",
        ) == [
            ("resume_requested", None, owner.decision_id),
            ("resume_superseded", request, owner.decision_id),
        ]
        assert _rows(
            path,
            "SELECT answer_id,open_resume_id,carry_eligible FROM owner_field_answers",
        ) == [(owner.decision_id, None, 0)]
        connection = sqlite3.connect(path)
        try:
            assert_record_recomputes(connection)
            (counts,) = connection.execute(
                "SELECT counts_document FROM derived_regenerations"
            ).fetchone()
        finally:
            connection.close()
        assert json.loads(counts)["resume_requests_closed"] == 1


# --- Covers (design 14.5 case 3) ----------------------------------------------


def _write_owner_cover(prepared: Any, decision: HumanDecision) -> None:
    """Plan and write the owner's cover choice through the guarded writer, as
    the scheduler does, over the fake library."""
    repository = prepared.repository
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    repository.grant_field_effect_consents(
        snapshot.connection, (snapshot.library,), (snapshot.destination,), 20
    )
    originals = CoverArtifactStore(prepared.root / "artifacts")
    recovery = PrivateCoverRecoveryStore(
        prepared.root / "recovery",
        lambda plan: (
            None
            if plan.pre_value is None
            else originals.read_original_digest(
                str(plan.pre_value).removeprefix("cover_")
            )
        ),
    )
    target = FakeTargetService()
    application = GuardedFieldApplication(
        repository,
        target,
        FakeBackupReadiness(),
        FakeCapabilityObserver(CAPABILITY),
        authority,
        FakeDependencyCurrentness(),
        PersistedEffectConsent(repository),
        recovery,
        FakeForwardReevaluation(),
        Clock(),
    )
    operation = application.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination=snapshot.destination,
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    target.seed(operation.plan)
    assert application.apply(operation.plan.plan_id).state == "verified"


def _choose_cover(
    prepared: Any,
    candidate: dict[str, Any],
    key: str = "synthetic-owner-cover-0001",
    at: int = 11,
) -> HumanDecision:
    """The owner chooses `candidate` on the work's case, through the real
    decision command."""
    repository = prepared.repository
    case_id = prepared.review_case_id
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    document = repository.current_cover_consideration_document(case_id)
    assert document is not None
    return HumanDecision.from_json(
        repository.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=str(proposal["proposal_id"]),
                target_fingerprint=case.target_fingerprint,
                destination="cover",
                actor="owner",
                outcome="accept",
                selected_value={"kind": "cover", "value": candidate["artifact_id"]},
                idempotency_key=key,
                occurred_at=at,
            ),
            cover_consideration_id=json.loads(document)["consideration_id"],
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": True,
            },
        )
    )


def test_a_written_cover_keeps_its_preview_across_two_regenerations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design 14.5 case 3, the written choice: the owner writes cover A. The
    sweep keeps every file present when the restore point was taken while it
    is kept, and removes an unreferenced file added since (#2187); once it is
    discarded, A's original and preview still read, because the ledger
    references them, and still do after a second regeneration whose copy is
    discarded too. Files only derived rows referenced are removed."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(
        tmp_path, duplicate_size=(1200, 1800), candidate_size=(250, 375)
    ) as prepared:
        repository = prepared.repository
        _service(prepared)
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        chosen = next(
            candidate
            for candidate in json.loads(document)["candidates"]
            if not candidate["incumbent"] and candidate["selectable"]
        )
        _write_owner_cover(prepared, _choose_cover(prepared, chosen))
        (selection,) = _selections(repository)
        repository.close()
    path = tmp_path / "reports.sqlite"
    artifacts = CoverArtifactStore(tmp_path / "artifacts")
    files = {entry.name for entry in (tmp_path / "artifacts").iterdir()}
    original, preview = selection["original_sha256"], selection["preview_sha256"]
    assert {original, preview} <= files

    def sweep() -> set[str]:
        reopened = open_repository(path, create=False)
        try:
            artifacts.recover_unreferenced(reopened.artifact_is_referenced)
        finally:
            reopened.close()
        return {entry.name for entry in (tmp_path / "artifacts").iterdir()}

    _another_build(path)
    status, lines, _ = _run(path)
    assert (status, lines[-1]) == (0, cli.REGENERATED), lines
    assert _rows(path, "SELECT selection_id FROM owner_cover_pointers") == [
        (selection["selection_id"],)
    ]
    late = tmp_path / "artifacts" / ("f" * 64)
    late.write_bytes(b"staged after the restore point was taken")
    late.chmod(0o600)
    assert sweep() == files
    shutil.rmtree(tmp_path / "regeneration-backup")
    kept = sweep()
    assert kept == {original, preview}
    assert artifacts.read_preview_digest(preview)
    assert artifacts.read_original_digest(original)
    _another_build(path)
    status, lines, _ = _run(path)
    assert (status, lines[-1]) == (0, cli.REGENERATED), lines
    shutil.rmtree(tmp_path / "regeneration-backup")
    assert sweep() == kept
    assert artifacts.read_preview_digest(preview)
    with pytest.raises(MetadataReportError):
        artifacts.read_preview_digest(next(iter(files - kept)))


def test_a_written_then_released_cover_keeps_its_bytes_and_the_unwritten_choice_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design 14.5 case 3(b), through cover Resume: the owner writes cover A,
    Resume hands the cover back (the pointer goes), the work is read again as
    a new case, and the owner chooses B there, which is not written. The
    command lists B's work, a larger copy, as asked again (C4) and goes
    ahead without the flag; the pointer stays at B (#2154). After that regeneration and a second one, each with its restore point
    discarded, A's original and preview still read, because the ledger
    references them (B's files are kept too: the record's answer names B);
    nothing is planned after either run."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(
        tmp_path, duplicate_size=(1200, 1800), candidate_size=(250, 375)
    ) as prepared:
        repository = prepared.repository
        service = _service(prepared)
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        first, second = (
            candidate
            for candidate in json.loads(document)["candidates"]
            if not candidate["incumbent"] and candidate["selectable"]
        )
        _write_owner_cover(prepared, _choose_cover(prepared, first))
        (written,) = _selections(repository)
        request = request_resume(repository, prepared.review_case_id, "cover", 30)
        assert request is not None
        assert complete_resume(repository, request, 31)
        assert _selections(repository) == []
        case_id, successor = _republished(repository, prepared.report)
        later = dataclasses.replace(prepared, review_case_id=case_id, report=successor)
        _reprepare(service, later)
        unwritten = _choose_cover(later, second, "synthetic-owner-cover-0002", 32)
        (chosen,) = _selections(repository)
        assert chosen["decision_id"] == unwritten.decision_id
        target = prepared.report.target.to_data()
        repository.close()
    path = tmp_path / "reports.sqlite"
    artifacts = CoverArtifactStore(tmp_path / "artifacts")
    files = {entry.name for entry in (tmp_path / "artifacts").iterdir()}
    original, preview = written["original_sha256"], written["preview_sha256"]
    assert {original, preview} <= files

    def sweep() -> set[str]:
        reopened = open_repository(path, create=False)
        try:
            artifacts.recover_unreferenced(reopened.artifact_is_referenced)
        finally:
            reopened.close()
        return {entry.name for entry in (tmp_path / "artifacts").iterdir()}

    _another_build(path)
    status, lines, _ = _run(path)
    assert (status, lines[-1]) == (0, cli.REGENERATED_AS_LISTED), lines
    # B is a larger copy of the current cover, so it is listed apart (C4).
    listed = lines.index("  " + cli.COVERS_ASKED.format(n=1))
    assert lines[listed + 1] == f"    work {target['item']}, Cover", lines
    # The run keeps the owner's pointer at B; its question is checked at the
    # work's next complete comparison (#2154).
    assert _rows(path, "SELECT selection_id FROM owner_cover_pointers") == [
        (chosen["selection_id"],)
    ]
    assert sweep() == files
    shutil.rmtree(tmp_path / "regeneration-backup")
    kept = sweep()
    # A's files, which the ledger references as the written choice, and B's,
    # behind the record's answer.
    assert kept == {
        original,
        preview,
        chosen["original_sha256"],
        chosen["preview_sha256"],
    }
    assert artifacts.read_preview_digest(preview)
    assert artifacts.read_original_digest(original)
    _another_build(path)
    status, lines, _ = _run(path)
    assert (status, lines[-1]) == (0, cli.REGENERATED_AS_LISTED), lines
    shutil.rmtree(tmp_path / "regeneration-backup")
    assert sweep() == kept
    assert artifacts.read_preview_digest(preview)
    assert artifacts.read_original_digest(original)
    # Write discipline (case 6): no plan was made after either run.
    assert _rows(path, "SELECT count(*) FROM field_effects") == [(1,)]


# --- Kept rows, write discipline and the epoch control (design 14.5, 5-7) ------


def _ledger_digests(path: Path) -> dict[str, str]:
    """A digest of every ledger table's rows, in primary-key order."""
    connection = sqlite3.connect(path)
    try:
        return {
            table: hashlib.sha256(
                repr(
                    sorted(connection.execute(f"SELECT * FROM {table}").fetchall())
                ).encode()
            ).hexdigest()
            for table in sorted(schema.LEDGER_TABLES)
        }
    finally:
        connection.close()


# The rows the run writes (ADR-0108, "The offline command", 6.1-6.6): the
# epoch, version and digest, its audit row, and every authority it revokes.
_WRITTEN_BY_THE_RUN = frozenset(
    {"ledger_meta", "derived_regenerations", "field_effect_authorities"}
)


def _spend(path: Path) -> None:
    """One question settled into its month and one still open, and a
    monthly limit (ADR-0120, #2278)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.reviewer_access import OpenedQuestion

    repository = open_repository(path, create=False)
    try:
        store = repository.reviewer_access_store()
        for cost in (400, None):
            opened = store.open_question(
                "cover_observation",
                "openrouter",
                "example/vision",
                1,
                1_769_903_999,
                10,
                1_000,
                early=False,
            )
            assert isinstance(opened, OpenedQuestion)
            if cost is not None:
                store.settle_question(opened.charge_id, cost)
        store.set_spending_limit(30, 0, 1_769_903_999)
    finally:
        repository.close()


def test_the_run_keeps_every_ledger_row_it_does_not_name(tmp_path: Path) -> None:
    """Design 14.5 case 5: a store with consents, a written answer (its plan,
    events and actions), a Resume answered and completed, policy rows and the
    record keeps every ledger row across the run, except the rows the run
    names: the epoch and version, its audit row, and the authorities it
    revokes, which keep their decisions and are no longer current."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        root = library.root
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        root.record_human_decision(owner)
        root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
        scheduler, service, target = applier(library, tmp_path)
        writes = _writes(target)
        _write_all(library, scheduler, service, target, 13)
        assert writes == [owner.decision_id]
        assert resume(root, library.case_id(), "authors", 14)
        library.close()
    path = tmp_path / "application.sqlite3"
    _spend(path)
    _another_build(path)
    before = _ledger_digests(path)
    authorities = _rows(path, "SELECT decision_id FROM field_effect_authorities")
    assert authorities
    for table in (
        "reviewer_open_charges",
        "reviewer_spending",
        "reviewer_spending_limit",
        "field_effect_consents",
        "field_effects",
        "field_effect_events",
        "human_decisions",
        "owner_field_events",
        "metadata_policy_state",
    ):
        assert _rows(path, f"SELECT count(*) FROM {table}") != [(0,)], table

    status, lines, _ = _run(path)

    assert (status, lines[-1]) == (0, cli.REGENERATED), lines
    after = _ledger_digests(path)
    assert {
        table for table in before if before[table] != after[table]
    } <= _WRITTEN_BY_THE_RUN
    assert {table: before[table] for table in before.keys() - _WRITTEN_BY_THE_RUN} == {
        table: after[table] for table in after.keys() - _WRITTEN_BY_THE_RUN
    }
    assert (
        _rows(path, "SELECT decision_id FROM field_effect_authorities") == authorities
    )
    assert _rows(
        path, "SELECT count(*) FROM field_effect_authorities WHERE current=1"
    ) == [(0,)]
    assert opens(path)


@pytest.mark.parametrize(
    ("epoch", "waiting", "field"),
    (
        ("increments", False, "authors"),
        ("never_increments", False, "authors"),
        ("increments", True, "authors"),
        ("on_start", True, "authors"),
        ("never_increments_on_start", False, "authors"),
        ("increments", False, "description"),
        ("increments", False, "cover"),
        ("never_increments", False, "cover"),
    ),
    ids=(
        "increments",
        "never_increments",
        "waiting",
        "waiting_on_start",
        "never_increments_on_start",
        "description",
        "cover",
        "cover_never_increments",
    ),
)
def test_the_recurring_case_writes_only_what_was_decided_after_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    epoch: str,
    waiting: bool,
    field: str,
) -> None:
    """Design 14.5 cases 1, 6 and 7. The work reads the same report before
    and after the run. The owner's answer was not written: no consent at
    the run, or (`waiting`) consent and a plan never sent, which the run
    closes (#2162). After it, the case the upgrade makes differs, the old
    decision is never pending, the question check carries it, and once
    consent is given the one write the fake library receives is the carried
    row's, recorded after the run; the original's only plan is the one the
    run closed.

    Case 7, the negative control: with an epoch that never increments (a
    test-side rewrite of `ledger_meta` reaching every real reader, contract
    S9) the same case comes back, nothing is checked and the old decision is
    pending, so the proof fails on its pending listing. The id comparison is
    skipped in that mode, so the control cannot pass for the wrong reason.

    `description`: the owner's chosen description of one more work, not yet
    written, is carried the same way (#2153). `cover`: so is the owner's
    unwritten cover choice, its picture offered again (#2154), with the same
    negative control. `waiting_on_start`: the container start's run, as the
    command's (#2155)."""
    if field == "description":
        _recurring_description(tmp_path)
        return
    if field == "cover":
        _recurring_cover(tmp_path, monkeypatch, frozen=epoch == "never_increments")
        return
    frozen = epoch.startswith("never_increments")
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        if waiting:
            library.root.grant_field_effect_consents(
                "primary", ("ebooks",), ("authors",), 12
            )
            scheduler, _, _ = applier(library, tmp_path)
            library.now[0] = 13
            scheduler.schedule()
            assert list(planned(library)) == [owner.decision_id]
        first, report = library.case_id(), library.case().report_id

        regenerate(
            library,
            20,
            epoch_never_increments=frozen,
            entry="start" if epoch.endswith("on_start") else "command",
        )

        assert library.case().report_id == report
        if not frozen:
            assert library.case_id() != first

        def proof(library: Library) -> None:
            pending = library.pending()
            assert owner.decision_id not in pending, "the old decision is pending"
            (outcome,) = library.root._connection.execute(
                "SELECT outcome,carried_decision_id FROM carry_outcomes"
            ).fetchall()
            assert outcome == ("carried", pending[0]) and len(pending) == 1
            writes: list[str] = []
            library.root.grant_field_effect_consents(
                "primary", ("ebooks",), ("authors",), 30
            )
            scheduler, service, target = applier(library, tmp_path)
            _writes(target, writes)
            _write_all(library, scheduler, service, target, 31)
            assert writes == pending
            assert all(decided_after_the_run(library, written) for written in writes)
            if waiting:
                assert library.root._connection.execute(
                    "SELECT state,json_extract(document,'$.failure') "
                    "FROM field_effects WHERE decision_id=?",
                    (owner.decision_id,),
                ).fetchall() == [("superseded", "authority_superseded")]
            else:
                assert owner.decision_id not in planned(library)

        if frozen:
            assert library.case_id() == first
            with pytest.raises(AssertionError, match="the old decision is pending"):
                proof(library)
        else:
            proof(library)
        assert_record_recomputes(library.root._connection)


def _recurring_description(tmp_path: Path) -> None:
    """The description case of the test above: the run needs no flag, the
    chosen description is never pending after it, the question check carries
    it on the work's next case, and once consent is given the one write the
    fake library receives is the carried row's, recorded after the run."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        carry._store(library)
        _, chosen = carry._choose(library, carry._book())
        regenerate(library, 20)
        carry._store(library)
        case_id = carry._read(library, carry._book(), 22)
        pending = library.pending()
        assert chosen not in pending, "the old decision is pending"
        outcome, carried = carry._outcome(library, chosen, case_id)
        assert outcome == "carried" and carried in pending
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 30
        )
        written = carry._written(library, tmp_path, 31)
        assert written == [(carried, carry._CHOSEN)]
        assert decided_after_the_run(library, str(carried))
        assert chosen not in planned(library)
        assert_record_recomputes(library.root._connection)


def _recurring_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, frozen: bool
) -> None:
    """The cover case of the test above: the run keeps the owner's pointer,
    the old decision is never pending after it, the cover check carries it
    on the work's next comparison, and once consent is given the one write
    is the carried row's, recorded after the run. With `frozen` the same
    case comes back, nothing is checked, and the proof fails on its pending
    listing."""
    from types import SimpleNamespace

    from tests.support import carried_cover_choices as covers
    from tests.support import cover_rule_changes

    with covers._upgraded(
        tmp_path, monkeypatch, retire_pending=False, epoch_never_increments=frozen
    ) as upgraded:
        repository = upgraded.later.repository
        root = upgraded.root.decision_id
        assert (upgraded.later.review_case_id == _root_case(upgraded)) is frozen

        def proof() -> None:
            pending = cover_rule_changes._pending(repository)
            assert root not in pending, "the old decision is pending"
            ((_, _, _, outcome, carried),) = covers._outcomes(repository)
            assert outcome == "carried" and pending == [carried]
            (selection,) = _selections(repository)
            decision = HumanDecision.from_json(selection["decision_document"])
            verified = covers._write(upgraded.later, decision)
            assert verified.plan.authority.decision_id == carried
            assert decided_after_the_run(
                cast("Library", SimpleNamespace(root=repository)), carried
            )
            assert _plans_of(repository, root) == []

        if frozen:
            with pytest.raises(AssertionError, match="the old decision is pending"):
                proof()
        else:
            proof()


def _root_case(upgraded: Any) -> str:
    return str(upgraded.root.review_case_id)


def _plans_of(repository: Any, decision_id: str) -> list[tuple[Any, ...]]:
    return cast(
        "list[tuple[Any, ...]]",
        repository._connection.execute(
            "SELECT plan_id FROM field_effects WHERE decision_id=?", (decision_id,)
        ).fetchall(),
    )


# --- The index update keeps everything (#2149) -----------------------------------

GENRES = {"kind": "list", "value": ["Fantasy"]}


def _plan_in(state: str) -> Callable[[Path], Path]:
    """A store holding one planned write moved to `state`, as the applier
    leaves it when the server stops."""

    def make(tmp_path: Path) -> Path:
        root = tmp_path / "owner"
        root.mkdir(mode=0o700)
        owner = OwnerStore(root, genre_report())
        try:
            operation = owner.plan(owner.decide("accept", GENRES, destination="genres"))
            _stage(owner, operation.plan.plan_id, state)
        finally:
            owner.close()
        return root / "owner.sqlite"

    return make


def _open_resume(tmp_path: Path) -> Path:
    """A Resume the owner asked through the real request, still open."""
    with prepared(tmp_path, automatic=True) as library:
        root = library.root
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        root.record_human_decision(owner)
        assert request_resume(root, library.case_id(), "authors", 12) is not None
        root.close()
        return tmp_path / "application.sqlite3"


def _policy_processing(tmp_path: Path) -> Path:
    """A policy activation's check of works, still processing."""
    path = tmp_path / "policy.sqlite"
    repository, report, _, _ = _current_case_with_completed_work(path)
    try:
        draft = _draft()
        repository.create_metadata_policy_draft(draft.canonical_json)
        resolved = resolve_policy(draft, report.target.library)
        transition = repository.activate_metadata_policy(
            draft.policy_id,
            MetadataPolicyProfile.builtin().policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            30,
            expected_active_generation=1,
        )
        assert transition is not None and transition.state == "processing"
    finally:
        repository.close()
    return path


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (_plan_in("planned"), "regenerated"),
        (_plan_in("claimed"), "regenerated"),
        (_plan_in("applying"), "regenerated"),
        (_plan_in("retryable"), "regenerated"),
        (_open_resume, "report"),
        (_policy_processing, "report"),
    ],
    ids=[
        "plan_planned",
        "plan_claimed",
        "plan_applying",
        "plan_retryable",
        "open_resume",
        "policy_processing",
    ],
)
def test_an_index_update_keeps_the_ledger_and_everything_waiting(
    tmp_path: Path, make: Callable[[Path], Path], expected: str
) -> None:
    """With only a plain index changed, the run updates it in place: every
    ledger table's rows, `ledger_meta` and the regeneration count are as
    they were, so a plan in any state, an open Resume and a running policy
    check are still waiting (#2149). A later regeneration still stops for an
    open Resume and a running policy check, closes a write never sent
    (#2162), and keeps one that may have reached Audiobookshelf for its
    read-back (#2200)."""
    path = make(tmp_path)
    rewrite(path, "DROP INDEX review_cases_report")
    before = _ledger_digests(path)
    regenerations = _rows(path, "SELECT count(*) FROM derived_regenerations")

    status, lines, outcome = _run(path)

    assert (status, lines, outcome.kind) == (
        0,
        [cli.INDEXES_UPDATED],
        "indexes_updated",
    )
    assert _ledger_digests(path) == before
    assert _rows(path, "SELECT count(*) FROM derived_regenerations") == regenerations
    assert opens(path)
    _another_build(path)
    assert _run(path)[2].kind == expected


@pytest.mark.parametrize(
    "make", [_open_resume, _policy_processing], ids=["open_resume", "policy_processing"]
)
def test_the_transaction_without_the_flag_rolls_back_over_waiting_work(
    tmp_path: Path, make: Callable[[Path], Path]
) -> None:
    """The command stops at the report before a run without the flag, and
    the transaction itself holds the same line: asked to regenerate over an
    open Resume or a running policy check without the flag, it rolls back
    and the database is unchanged."""
    path = make(tmp_path)
    _another_build(path)
    before = path.read_bytes()
    session = SQLiteRegenerationStore(path, lambda: 1_700_000_000).admit()
    try:
        inspection = session.inspect(session.store_libraries())
        assert inspection.retirable
        session.back_up()
        with pytest.raises(RegenerationRefusal) as refused:
            session.regenerate(retire_pending=False, inspection=inspection)
    finally:
        session.close()
    assert refused.value.refusal is Refusal.ROLLED_BACK
    assert path.read_bytes() == before
