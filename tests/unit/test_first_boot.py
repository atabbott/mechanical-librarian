from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.cover_downloads import (
    SQLiteCoverDownloadStore,
    open_cover_download_store,
)
from mechanical_librarian.adapters.persistence.mount_census import open_mount_census
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.provider_responses import (
    SQLiteProviderResponseStore,
    open_provider_response_store,
)
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
    open_reviewer_answer_store,
)
from mechanical_librarian.adapters.persistence.store_set_aside import set_aside_stores
from mechanical_librarian.adapters.private_recovery import PrivateCoverRecoveryStore
from mechanical_librarian.adapters.retained_covers import RetainedCoverStore
from mechanical_librarian.application.metadata_report import (
    CoverRedirects,
    DerivedIndexUpdateRequired,
    DerivedRegenerationRequired,
    LedgerFromNewerBuild,
    LedgerRebuildRequired,
    MetadataReportError,
    PersistedStateRefusal,
)
from mechanical_librarian.bootstrap.composition import _open_review_session_store
from mechanical_librarian.infrastructure.first_boot import (
    FirstBootError,
    FirstBootMode,
    select_first_boot_mode,
)


def _select(root: Path, complete: bool = False, resume: bool = False) -> FirstBootMode:
    return select_first_boot_mode(
        root,
        complete_store=lambda: complete,
        resumable_setup=lambda: resume,
    )


def test_true_empty_volume_selects_setup_before_any_runtime_artifact(
    tmp_path: Path,
) -> None:
    assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP


def test_present_file_is_authoritative_even_when_the_rest_is_invalid(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.json").write_text("not parsed here", encoding="utf-8")
    (tmp_path / "orphan").write_text("x", encoding="utf-8")
    assert _select(tmp_path) is FirstBootMode.FILE


def test_complete_store_selects_normal_mode_with_its_existing_runtime_artifacts(
    tmp_path: Path,
) -> None:
    for name in ("application.sqlite3", "catalogue.sqlite3", "artifacts"):
        (tmp_path / name).touch()
    assert _select(tmp_path, complete=True) is FirstBootMode.NORMAL


def test_only_exact_bootstrap_bound_database_can_resume_setup(tmp_path: Path) -> None:
    (tmp_path / "application.sqlite3").touch()
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP


def test_private_session_store_does_not_block_setup_resume(tmp_path: Path) -> None:
    """Setup's first sign-in creates the session database inside private/ (#912)."""
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "review-sessions.sqlite").touch()
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP


def test_interrupted_session_write_still_resumes_setup(tmp_path: Path) -> None:
    """A crash mid sign-in leaves a rollback journal; setup must still resume.

    The session store is `journal_mode=DELETE`, so an interrupted write leaves
    `review-sessions.sqlite-journal` beside the database and the next open
    rolls it back. Treating that as runtime state would turn a power loss
    during setup into a volume that never boots again (#912).
    """
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "review-sessions.sqlite").touch()
    (private / "review-sessions.sqlite-journal").touch()
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP


def test_orphan_session_journal_fails_closed(tmp_path: Path) -> None:
    """A rollback journal is resumable only beside its database."""
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    journal = private / "review-sessions.sqlite-journal"
    journal.touch()

    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)

    assert journal.exists()


def test_session_write_ahead_sidecars_still_fail_closed(tmp_path: Path) -> None:
    """No WAL is adopted anywhere, so a `-wal` sidecar is not this store's."""
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "review-sessions.sqlite").touch()
    (private / "review-sessions.sqlite-wal").touch()
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


def test_owner_only_setup_claim_token_does_not_block_setup_resume(
    tmp_path: Path,
) -> None:
    """Every unclaimed start leaves its claim token in private/ (ADR-0086)."""
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "review-sessions.sqlite").touch()
    token = private / "setup-claim-token"
    token.write_text("token\n", encoding="ascii")
    token.chmod(0o600)
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP
    (private / "review-sessions.sqlite").unlink()
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP


@pytest.mark.parametrize("unsafe", ("0644", "0400", "symlink", "directory", "fifo"))
def test_setup_claim_token_other_than_an_owner_file_fails_closed(
    tmp_path: Path, unsafe: str
) -> None:
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    token = private / "setup-claim-token"
    if unsafe == "symlink":
        target = tmp_path / "elsewhere"
        target.write_text("token\n", encoding="ascii")
        target.chmod(0o600)
        token.symlink_to(target)
    elif unsafe == "directory":
        token.mkdir(mode=0o700)
    elif unsafe == "fifo":
        os.mkfifo(token, 0o600)
    else:
        token.write_text("token\n", encoding="ascii")
        token.chmod(int(unsafe, 8))
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


def test_other_setup_claim_names_fail_closed(tmp_path: Path) -> None:
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    token = private / "setup-claim-token.tmp"
    token.write_text("token\n", encoding="ascii")
    token.chmod(0o600)
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


def test_other_private_runtime_state_still_fails_closed(tmp_path: Path) -> None:
    """Setup, and Start preparation at its end, make closed sets of names."""
    (tmp_path / "application.sqlite3").touch()
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "review-sessions.sqlite").touch()
    (private / "activity-facts.sqlite").touch(mode=0o600)
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


def _kept_answers(
    root: Path, *, journal: bool = False, name: str = "provider-responses.sqlite"
) -> Path:
    """Leave a store a clean rebuild may keep (ADR-0101, ADR-0112, ADR-0113)."""
    private = root / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    kept = private / name
    kept.write_bytes(b"synthetic")
    kept.chmod(0o600)
    if journal:
        beside = private / (name + "-journal")
        beside.write_bytes(b"synthetic")
        beside.chmod(0o600)
    return kept


@pytest.mark.parametrize(
    "reviewer", [False, True], ids=["no_reviewer", "empty_reviewer"]
)
@pytest.mark.parametrize("journal", [False, True], ids=["alone", "with_journal"])
def test_kept_provider_answers_do_not_block_first_run_setup(
    tmp_path: Path, reviewer: bool, journal: bool
) -> None:
    kept = _kept_answers(tmp_path, journal=journal)
    if reviewer:
        (tmp_path / "reviewer").mkdir(mode=0o700)
        (tmp_path / "reviewer" / "auth").mkdir(mode=0o700)
    assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP
    # First boot never opens or changes the kept file.
    assert kept.read_bytes() == b"synthetic"


def test_kept_provider_answers_do_not_block_setup_resume(tmp_path: Path) -> None:
    kept = _kept_answers(tmp_path, journal=True)
    (tmp_path / "application.sqlite3").touch()
    (kept.parent / "review-sessions.sqlite").touch()
    token = kept.parent / "setup-claim-token"
    token.write_text("token\n", encoding="ascii")
    token.chmod(0o600)
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP
    assert (
        select_first_boot_mode(
            tmp_path,
            complete_store=lambda: False,
            resumable_setup=lambda: False,
            uninitialized_setup=lambda: True,
        )
        is FirstBootMode.INITIALIZE_SETUP
    )


def test_a_real_kept_store_is_still_readable_after_setup_starts(
    tmp_path: Path,
) -> None:
    """The file an earlier build wrote passes first boot, sits beside the
    session database setup creates, and still serves its answer."""
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    digest = "a" * 64
    store = SQLiteProviderResponseStore.open(private / "provider-responses.sqlite")
    store.commit("open_library", ((digest, 1, b"kept"),))
    store.close()

    assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP
    database = tmp_path / "application.sqlite3"
    _open_review_session_store(database).close()
    database.touch()
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP

    store = SQLiteProviderResponseStore.open(private / "provider-responses.sqlite")
    assert store.get("open_library", digest) == (b"kept", 1)
    store.close()


_REVIEWER_ANSWERS = "reviewer-answers.sqlite"
_COVER_DOWNLOADS = "cover-downloads.sqlite"
_KEPT = {
    "provider": "provider-responses.sqlite",
    "reviewer": _REVIEWER_ANSWERS,
    "cover": _COVER_DOWNLOADS,
}


@pytest.mark.parametrize(
    "stores",
    (
        ("reviewer",),
        ("cover",),
        ("provider", "reviewer"),
        ("provider", "reviewer", "cover"),
    ),
    ids=("reviewer_alone", "cover_alone", "provider_and_reviewer", "all_three"),
)
@pytest.mark.parametrize("journal", [False, True], ids=["alone", "with_journal"])
@pytest.mark.parametrize("resume", [False, True], ids=["first_run", "setup_resume"])
def test_kept_stores_do_not_block_setup(
    tmp_path: Path, stores: tuple[str, ...], journal: bool, resume: bool
) -> None:
    kept = [
        _kept_answers(tmp_path, journal=journal, name=_KEPT[store]) for store in stores
    ]
    if resume:
        (tmp_path / "application.sqlite3").touch()
        (tmp_path / "private" / "review-sessions.sqlite").touch()
        assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP
    else:
        assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP
    assert all(path.read_bytes() == b"synthetic" for path in kept)


@pytest.mark.parametrize(
    "unsafe",
    ("0644", "symlink", "journal_alone", "journal_beside_the_other_store"),
)
@pytest.mark.parametrize(
    "name", (_REVIEWER_ANSWERS, _COVER_DOWNLOADS), ids=("reviewer", "cover")
)
@pytest.mark.parametrize("resume", [False, True], ids=["first_run", "setup_resume"])
def test_kept_stores_other_than_owner_files_fail_closed(
    tmp_path: Path, unsafe: str, name: str, resume: bool
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    private = root / "private"
    kept = private / name
    if unsafe == "0644":
        _kept_answers(root, name=name).chmod(0o644)
    elif unsafe == "symlink":
        private.mkdir(mode=0o700)
        target = tmp_path / "elsewhere"
        target.write_bytes(b"synthetic")
        target.chmod(0o600)
        kept.symlink_to(target)
    else:
        if unsafe == "journal_beside_the_other_store":
            _kept_answers(root)
        else:
            private.mkdir(mode=0o700)
        journal = private / (name + "-journal")
        journal.write_bytes(b"synthetic")
        journal.chmod(0o600)
    if resume:
        (root / "application.sqlite3").touch()
    with pytest.raises(FirstBootError):
        _select(root, resume=resume)


def test_a_real_kept_reviewer_store_is_still_readable_after_setup_starts(
    tmp_path: Path,
) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    store = SQLiteReviewerAnswerStore.open(private / _REVIEWER_ANSWERS)
    store.put("description_rewrite", "a" * 64, "kept")
    store.close()

    assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP
    database = tmp_path / "application.sqlite3"
    _open_review_session_store(database).close()
    database.touch()
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP

    store = SQLiteReviewerAnswerStore.open(private / _REVIEWER_ANSWERS)
    assert store.get("description_rewrite", "a" * 64) == "kept"
    store.close()


def test_a_real_kept_cover_store_is_still_readable_after_setup_starts(
    tmp_path: Path,
) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    store = SQLiteCoverDownloadStore.open(private / _COVER_DOWNLOADS)
    url = "https://assets.example.invalid/1.jpg"
    store.keep(url, CoverRedirects.NONE, b"kept", "image/jpeg", None, 1)
    store.close()

    assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP
    database = tmp_path / "application.sqlite3"
    _open_review_session_store(database).close()
    database.touch()
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP

    store = SQLiteCoverDownloadStore.open(private / _COVER_DOWNLOADS)
    kept = store.get(url, CoverRedirects.NONE)
    assert kept is not None and kept.content == b"kept"
    store.close()


@pytest.mark.parametrize(
    "unsafe",
    (
        "0644",
        "0400",
        "symlink",
        "directory",
        "fifo",
        "journal_alone",
        "journal_0644",
        "beside_runtime_store",
        "beside_write_ahead_log",
    ),
)
@pytest.mark.parametrize("resume", [False, True], ids=["first_run", "setup_resume"])
def test_kept_provider_answers_other_than_owner_files_fail_closed(
    tmp_path: Path, unsafe: str, resume: bool
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    private = root / "private"
    kept = private / "provider-responses.sqlite"
    journal = private / "provider-responses.sqlite-journal"
    if unsafe in {"symlink", "directory", "fifo", "journal_alone"}:
        private.mkdir(mode=0o700)
    else:
        _kept_answers(root, journal=unsafe == "journal_0644")
    if unsafe == "symlink":
        target = tmp_path / "elsewhere"
        target.write_bytes(b"synthetic")
        target.chmod(0o600)
        kept.symlink_to(target)
    elif unsafe == "directory":
        kept.mkdir(mode=0o700)
    elif unsafe == "fifo":
        os.mkfifo(kept, 0o600)
    elif unsafe == "journal_alone":
        journal.write_bytes(b"synthetic")
        journal.chmod(0o600)
    elif unsafe == "journal_0644":
        journal.chmod(0o644)
    elif unsafe == "beside_runtime_store":
        (private / "activity-facts.sqlite").touch(mode=0o600)
    elif unsafe == "beside_write_ahead_log":
        (private / "provider-responses.sqlite-wal").touch(mode=0o600)
    else:
        kept.chmod(int(unsafe, 8))
    if resume:
        (root / "application.sqlite3").touch()
    with pytest.raises(FirstBootError):
        _select(root, resume=resume)


@pytest.mark.parametrize(
    "unsafe", ("mode_0755", "symlink", "empty", "reviewer_holds_a_credential")
)
def test_first_run_refuses_kept_answers_in_an_unsafe_volume(
    tmp_path: Path, unsafe: str
) -> None:
    """The directory is judged before setup creates anything inside it."""
    root = tmp_path / "data"
    root.mkdir()
    if unsafe == "symlink":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _kept_answers(elsewhere)
        (root / "private").symlink_to(elsewhere / "private")
    elif unsafe == "empty":
        (root / "private").mkdir(mode=0o700)
    else:
        _kept_answers(root)
    if unsafe == "mode_0755":
        (root / "private").chmod(0o755)
    elif unsafe == "reviewer_holds_a_credential":
        auth = root / "reviewer" / "auth"
        auth.parent.mkdir(mode=0o700)
        auth.mkdir(mode=0o700)
        (auth / "auth.json").write_bytes(b'{"synthetic":true}')
    with pytest.raises(FirstBootError):
        _select(root)


def _preparation_start(root: Path) -> None:
    """What Start preparation makes before setup is saved as complete, made
    by the stores that make it, beside setup's own files."""
    private = root / "private"
    private.mkdir(mode=0o700, parents=True)
    (root / "application.sqlite3").touch(mode=0o600)
    (private / "review-sessions.sqlite").touch(mode=0o600)
    SQLiteProviderRecoveryStore.open(private / "provider-recovery.sqlite").close()
    for opener, name in (
        (open_provider_response_store, "provider-responses.sqlite"),
        (open_reviewer_answer_store, "reviewer-answers.sqlite"),
        (open_cover_download_store, "cover-downloads.sqlite"),
    ):
        store = opener(private / name)
        assert store is not None
        store.close()
    CoverArtifactStore(root / "artifacts")
    PrivateCoverRecoveryStore(private / "cover-recovery", lambda _: b"")
    RetainedCoverStore(private / "retained-covers")


def test_a_stopped_preparation_start_resumes_setup(tmp_path: Path) -> None:
    """#2565: nothing it made is used until setup is saved as complete."""
    root = tmp_path / "data"
    _preparation_start(root)
    before = sorted(path.relative_to(root) for path in root.rglob("*"))

    assert _select(root, resume=True) is FirstBootMode.RESUME_SETUP

    journal = root / "private" / "provider-recovery.sqlite-journal"
    journal.touch(mode=0o644)
    assert _select(root, resume=True) is FirstBootMode.RESUME_SETUP
    journal.unlink()
    assert before == sorted(path.relative_to(root) for path in root.rglob("*"))


def test_a_preparation_start_holding_a_file_census_fails_closed(
    tmp_path: Path,
) -> None:
    """So the census makes its store at its first check, once setup is saved
    as complete, never while the server is composed (#1344)."""
    root = tmp_path / "data"
    _preparation_start(root)
    store = open_mount_census(root / "private" / "mount-census.sqlite", create=True)
    assert store is not None
    store.close()

    with pytest.raises(FirstBootError):
        _select(root, resume=True)


def test_a_stopped_preparation_start_without_readable_setup_fails_closed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    _preparation_start(root)

    with pytest.raises(FirstBootError):
        select_first_boot_mode(
            root,
            complete_store=lambda: False,
            resumable_setup=lambda: False,
            uninitialized_setup=lambda: True,
        )


def _filled(root: Path, name: str) -> None:
    (root / name / "kept").touch(mode=0o600)


def _shared(root: Path, name: str) -> None:
    (root / name).chmod(0o770 if (root / name).is_dir() else 0o664)


def _linked(root: Path, name: str) -> None:
    (root / name).rename(root.parent / "elsewhere")
    (root / name).symlink_to(root.parent / "elsewhere")


def _orphaned(root: Path, name: str) -> None:
    (root / name).rename(root / f"{name}-journal")


@pytest.mark.parametrize(
    ("change", "name"),
    [
        (change, name)
        for name in ("artifacts", "private/cover-recovery", "private/retained-covers")
        for change in (_filled, _shared, _linked)
    ]
    + [
        (change, "private/provider-recovery.sqlite")
        for change in (_shared, _linked, _orphaned)
    ]
    + [
        (change, "private/provider-recovery.sqlite-journal")
        for change in (_shared, _linked)
    ],
)
def test_a_preparation_start_left_any_other_way_fails_closed(
    tmp_path: Path, change: Callable[[Path, str], None], name: str
) -> None:
    root = tmp_path / "data"
    _preparation_start(root)
    if name.endswith("-journal"):
        (root / name).touch(mode=0o600)
    change(root, name)

    with pytest.raises(FirstBootError):
        _select(root, resume=True)


@pytest.mark.parametrize(
    "names", (("orphan",), ("application.sqlite3", "artifacts"), ("catalogue.sqlite3",))
)
def test_every_other_nonempty_state_fails_closed(
    tmp_path: Path, names: tuple[str, ...]
) -> None:
    for name in names:
        (tmp_path / name).touch()
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


@pytest.mark.parametrize("foreign", [False, True])
def test_setup_inventory_is_refreshed_after_root_admission(
    tmp_path: Path, foreign: bool
) -> None:
    (tmp_path / "application.sqlite3").touch()
    alias = tmp_path / (".metadata-report-binding-" + "a" * 32 + ".sqlite")
    alias.touch()

    def complete() -> bool:
        alias.unlink()
        if foreign:
            (tmp_path / "foreign").touch()
        return False

    def select() -> FirstBootMode:
        return select_first_boot_mode(
            tmp_path, complete_store=complete, resumable_setup=lambda: True
        )

    if foreign:
        with pytest.raises(FirstBootError):
            select()
        assert (tmp_path / "foreign").exists()
    else:
        assert select() is FirstBootMode.RESUME_SETUP


@pytest.mark.parametrize("unsafe", ["unknown", "symlink", "mode"])
def test_reviewer_directory_refuses_unsafe_setup_entries(tmp_path, unsafe):
    reviewer = tmp_path / "reviewer"
    reviewer.mkdir(mode=0o700)
    auth = reviewer / "auth"
    if unsafe == "unknown":
        (reviewer / "unexpected").mkdir(mode=0o700)
    elif unsafe == "symlink":
        auth.symlink_to(tmp_path, target_is_directory=True)
    else:
        auth.mkdir(mode=0o755)
    with pytest.raises(FirstBootError):
        select_first_boot_mode(
            tmp_path, complete_store=lambda: False, resumable_setup=lambda: True
        )


def test_empty_fixed_reviewer_directories_preserve_fresh_and_resume(tmp_path):
    reviewer = tmp_path / "reviewer"
    reviewer.mkdir(mode=0o700)
    for name in ("auth", "jobs"):
        (reviewer / name).mkdir(mode=0o700)
    assert (
        select_first_boot_mode(
            tmp_path, complete_store=lambda: False, resumable_setup=lambda: False
        )
        == FirstBootMode.INITIALIZE_SETUP
    )
    (tmp_path / "application.sqlite3").touch()
    assert (
        select_first_boot_mode(
            tmp_path, complete_store=lambda: False, resumable_setup=lambda: True
        )
        == FirstBootMode.RESUME_SETUP
    )
    assert (
        select_first_boot_mode(
            tmp_path, complete_store=lambda: True, resumable_setup=lambda: False
        )
        == FirstBootMode.NORMAL
    )
    (tmp_path / "unrelated").touch()
    with pytest.raises(FirstBootError):
        select_first_boot_mode(
            tmp_path, complete_store=lambda: False, resumable_setup=lambda: True
        )


@pytest.mark.parametrize(
    "name",
    [
        "reviewer-auth-",
        "reviewer-auth-1234567",
        "reviewer-auth-123456789",
        "reviewer-auth-ABCDEFGH",
        "reviewer-auth-1234.678",
    ],
)
def test_malformed_reviewer_staging_name_refuses_resume(
    tmp_path: Path, name: str
) -> None:
    (tmp_path / "application.sqlite3").touch()
    reviewer = tmp_path / "reviewer"
    reviewer.mkdir(mode=0o700)
    (reviewer / name).mkdir(mode=0o700)
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


@pytest.mark.parametrize("name", ["auth", "jobs", "reviewer-auth-abcd1234"])
def test_reviewer_child_must_be_a_private_directory(tmp_path: Path, name: str) -> None:
    (tmp_path / "application.sqlite3").touch()
    reviewer = tmp_path / "reviewer"
    reviewer.mkdir(mode=0o700)
    (reviewer / name).touch(mode=0o600)
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


@pytest.mark.parametrize("credential", [False, True])
def test_schema_only_database_ignores_only_empty_reviewer_directories(
    tmp_path: Path, credential: bool
) -> None:
    (tmp_path / "application.sqlite3").touch()
    auth = tmp_path / "reviewer" / "auth"
    auth.parent.mkdir(mode=0o700)
    auth.mkdir(mode=0o700)
    retained = auth / "auth.json"
    if credential:
        retained.write_bytes(b'{"synthetic":true}')
    for _ in range(2):
        if credential:
            with pytest.raises(FirstBootError):
                select_first_boot_mode(
                    tmp_path,
                    complete_store=lambda: False,
                    resumable_setup=lambda: False,
                    uninitialized_setup=lambda: True,
                )
            assert retained.read_bytes() == b'{"synthetic":true}'
        else:
            assert (
                select_first_boot_mode(
                    tmp_path,
                    complete_store=lambda: False,
                    resumable_setup=lambda: False,
                    uninitialized_setup=lambda: True,
                )
                is FirstBootMode.INITIALIZE_SETUP
            )
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP


@pytest.mark.parametrize("overflow", [False, True])
def test_reviewer_inventory_scans_are_bounded_and_closed(
    tmp_path, monkeypatch, overflow
):
    import os

    from mechanical_librarian.infrastructure import first_boot

    reviewer = tmp_path / "reviewer"
    reviewer.mkdir(mode=0o700)
    for index in range(67 if overflow else 1):
        child = reviewer / (f"reviewer-auth-{index:08d}" if overflow else "auth")
        child.mkdir(mode=0o700)
        if not overflow:
            for number in range(3):
                (child / str(number)).touch()
    original = os.scandir
    scans = []

    class Scan:
        def __init__(self, descriptor):
            self.descriptor = descriptor
            self.iterator = original(descriptor)
            self.count = 0
            self.closed = False
            scans.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.iterator.close()
            self.closed = True

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.iterator)
            self.count += 1
            assert self.count <= (67 if len(scans) == 1 else 1)
            return entry

    monkeypatch.setattr(first_boot.os, "scandir", Scan)
    if overflow:
        with pytest.raises(FirstBootError):
            first_boot._reviewer_setup_entries(tmp_path)
        assert [scan.count for scan in scans] == [67]
    else:
        assert not first_boot._reviewer_setup_entries(tmp_path)
        assert [scan.count for scan in scans] == [1, 1]
    assert all(scan.closed for scan in scans)
    for scan in scans:
        with pytest.raises(OSError):
            os.fstat(scan.descriptor)


def test_a_v4_setup_record_left_mid_setup_fails_closed(tmp_path: Path) -> None:
    """An unfinished setup-state-v4 volume is refused, never converted."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from tests.support.setup_states import _retain_v4

    database = tmp_path / "application.sqlite3"
    _retain_v4(database)
    before = database.read_bytes()

    # The same bodies as the closures `bootstrap/container.py` `main` passes.
    def complete_store() -> bool:
        repository = open_repository(
            database, create=False, recover_stale_bindings=True
        )
        try:
            repository.owner_settings_store().activate_runtime()
            return True
        except Exception:
            return False
        finally:
            repository.close()

    def resumable_setup() -> bool:
        repository = open_repository(database, create=False)
        try:
            repository.setup_state_store().read()
            return True
        except Exception:
            return False
        finally:
            repository.close()

    with pytest.raises(FirstBootError):
        select_first_boot_mode(
            tmp_path,
            complete_store=complete_store,
            resumable_setup=resumable_setup,
        )
    assert database.read_bytes() == before


@pytest.mark.parametrize(
    "refusal",
    [
        DerivedRegenerationRequired,
        DerivedIndexUpdateRequired,
        LedgerRebuildRequired,
        LedgerFromNewerBuild,
    ],
    ids=["derived", "plain_index", "ledger", "newer_ledger"],
)
@pytest.mark.parametrize("probe", ["complete", "resume"], ids=["complete", "resume"])
def test_a_persisted_state_refusal_passes_through_unchanged(
    tmp_path: Path, refusal: type[PersistedStateRefusal], probe: str
) -> None:
    """The owner reads startup's guidance in file and store mode (ADR-0108)."""
    (tmp_path / "application.sqlite3").touch()
    raised = refusal()

    def refuse() -> bool:
        raise raised

    with pytest.raises(refusal) as caught:
        select_first_boot_mode(
            tmp_path,
            complete_store=refuse if probe == "complete" else lambda: False,
            resumable_setup=refuse if probe == "resume" else lambda: False,
        )
    assert caught.value is raised


def test_any_other_probe_failure_still_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "application.sqlite3").touch()

    def fail() -> bool:
        raise MetadataReportError("database is unavailable or incompatible")

    with pytest.raises(FirstBootError):
        select_first_boot_mode(tmp_path, complete_store=fail, resumable_setup=fail)


# The restore point (ADR-0108) and the stores a start set aside (#2202).
_KEPT_FOLDERS = ["regeneration-backup", "set-aside"]


@pytest.mark.parametrize("name", _KEPT_FOLDERS)
def test_a_private_kept_folder_does_not_block_setup_resume(
    tmp_path: Path, name: str
) -> None:
    (tmp_path / "application.sqlite3").touch()
    backup = tmp_path / name
    backup.mkdir(mode=0o700)
    (backup / "epoch-1.sqlite3").touch(mode=0o600)
    assert _select(tmp_path, resume=True) is FirstBootMode.RESUME_SETUP


def _wide_directory(path: Path) -> None:
    path.mkdir(mode=0o700)
    path.chmod(0o755)


def _regular_file(path: Path) -> None:
    path.touch(mode=0o600)


def _directory_link(path: Path) -> None:
    # The target sits outside the data root, so only the link itself is new
    # on the volume.
    target = path.parent.parent / f"{path.parent.name}-elsewhere"
    target.mkdir(mode=0o700)
    path.symlink_to(target)


@pytest.mark.parametrize("name", _KEPT_FOLDERS)
@pytest.mark.parametrize(
    "make",
    [_wide_directory, _regular_file, _directory_link],
    ids=["wide_directory", "regular_file", "link"],
)
def test_an_unsafe_kept_folder_entry_fails_closed(
    tmp_path: Path, make: Callable[[Path], None], name: str
) -> None:
    (tmp_path / "application.sqlite3").touch()
    make(tmp_path / name)
    with pytest.raises(FirstBootError):
        _select(tmp_path, resume=True)


def _set_aside_volume(root: Path, kept: bool) -> None:
    """A clean-rebuild volume after a start moved a kept store of another
    schema aside (#2244): `private/` empty, or still holding another kept
    store."""
    (root / "private").mkdir(mode=0o700)
    if kept:
        _kept_answers(root, name=_REVIEWER_ANSWERS)
    folder = root / "set-aside" / "cover_downloads-2027-01-15T080000Z"
    folder.mkdir(parents=True, mode=0o700)
    (root / "set-aside").chmod(0o700)
    (folder / _COVER_DOWNLOADS).write_bytes(b"synthetic")


@pytest.mark.parametrize(
    "reviewer", [False, True], ids=["no_reviewer", "empty_reviewer"]
)
@pytest.mark.parametrize("kept", [False, True], ids=["emptied", "kept_store"])
def test_a_clean_rebuild_with_a_store_set_aside_still_starts_setup(
    tmp_path: Path, kept: bool, reviewer: bool
) -> None:
    _set_aside_volume(tmp_path, kept)
    if reviewer:
        (tmp_path / "reviewer").mkdir(mode=0o700)
        (tmp_path / "reviewer" / "auth").mkdir(mode=0o700)
    assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP


@pytest.mark.parametrize("moved", [["provider"], ["provider", "reviewer", "cover"]])
def test_setup_starts_after_a_real_start_moved_kept_stores_aside(
    tmp_path: Path, moved: list[str]
) -> None:
    # Ties first boot's set-aside rule to the folders store_set_aside writes:
    # a renamed store or a changed time stamp would refuse a real rebuild.
    (tmp_path / "private").mkdir(mode=0o700)
    for key in moved:
        path = tmp_path / "private" / _KEPT[key]
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE another_schema(x)")
        connection.close()
        path.chmod(0o600)
    set_aside_stores(tmp_path)
    assert not any((tmp_path / "private").iterdir())
    assert len(list((tmp_path / "set-aside").iterdir())) == len(moved)
    assert _select(tmp_path) is FirstBootMode.INITIALIZE_SETUP


@pytest.mark.parametrize(
    "make",
    [_wide_directory, _regular_file, _directory_link],
    ids=["wide_directory", "regular_file", "link"],
)
@pytest.mark.parametrize("kept", [False, True], ids=["emptied", "kept_store"])
def test_a_clean_rebuild_beside_an_unsafe_set_aside_entry_fails_closed(
    tmp_path: Path, make: Callable[[Path], None], kept: bool
) -> None:
    (tmp_path / "private").mkdir(mode=0o700)
    if kept:
        _kept_answers(tmp_path, name=_REVIEWER_ANSWERS)
    make(tmp_path / "set-aside")
    with pytest.raises(FirstBootError):
        _select(tmp_path)


@pytest.mark.parametrize(
    "folder",
    [
        "review_sessions-2027-01-15T080000Z",
        "catalogue-2027-01-15T080000Z",
        ".cover_downloads-2027-01-15T080000Z.partial",
        "notes",
    ],
    ids=["session_store", "catalogue", "unfinished_move", "other_entry"],
)
@pytest.mark.parametrize("kept", [False, True], ids=["emptied", "kept_store"])
def test_a_set_aside_folder_holding_more_than_kept_stores_fails_closed(
    tmp_path: Path, folder: str, kept: bool
) -> None:
    """Only kept stores a start moved show a clean rebuild: a session store
    or catalogue set aside is other runtime state (#2244)."""
    _set_aside_volume(tmp_path, kept)
    (tmp_path / "set-aside" / folder).mkdir(mode=0o700)
    with pytest.raises(FirstBootError):
        _select(tmp_path)


def test_an_empty_private_directory_without_a_set_aside_folder_fails_closed(
    tmp_path: Path,
) -> None:
    (tmp_path / "private").mkdir(mode=0o700)
    with pytest.raises(FirstBootError):
        _select(tmp_path)


@pytest.mark.parametrize(
    "other",
    ["catalogue.sqlite3", "notes", "private/review-sessions.sqlite"],
    ids=["catalogue", "other_entry", "other_private_file"],
)
@pytest.mark.parametrize("kept", [False, True], ids=["emptied", "kept_store"])
def test_a_set_aside_folder_beside_any_other_entry_fails_closed(
    tmp_path: Path, other: str, kept: bool
) -> None:
    _set_aside_volume(tmp_path, kept)
    (tmp_path / other).touch(mode=0o600)
    with pytest.raises(FirstBootError):
        _select(tmp_path)


@pytest.mark.parametrize("unreadable", ["", "private", "set-aside"])
def test_an_unreadable_folder_is_not_an_unrecognised_volume(
    tmp_path: Path, unreadable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder first boot cannot list keeps its cause: the start must not
    treat it as a volume to restore or empty (#2379)."""
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "provider-responses.sqlite").write_bytes(b"")
    (private / "provider-responses.sqlite").chmod(0o600)
    (tmp_path / "set-aside").mkdir(mode=0o700)
    target = tmp_path / unreadable
    listing = Path.iterdir

    def iterdir(path: Path) -> Any:
        if path == target:
            raise PermissionError(13, "denied", str(path))
        return listing(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    with pytest.raises(FirstBootError) as raised:
        _select(tmp_path)
    assert type(raised.value) is FirstBootError
    assert isinstance(raised.value.__cause__, PermissionError)


def test_an_unreadable_preparation_folder_keeps_its_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _preparation_start(tmp_path)
    listing = Path.iterdir

    def iterdir(path: Path) -> Any:
        if path == tmp_path / "artifacts":
            raise PermissionError(13, "denied", str(path))
        return listing(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    with pytest.raises(FirstBootError) as raised:
        _select(tmp_path, resume=True)
    assert isinstance(raised.value.__cause__, PermissionError)
