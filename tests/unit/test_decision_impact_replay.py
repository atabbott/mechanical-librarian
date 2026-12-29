"""The decision-impact replay decides a copy again under each build (#1418).

The stores are built by the product, and the two builds of the end-to-end case
are two real commits: this checkout's product, and the same product with one
number of its decision rule changed.
"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import scripts.decision_impact_replay as replay

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application import proposal_sets
from mechanical_librarian.domain.cover_evidence import (
    EpubCoverFallback,
    EpubCoverRecovery,
    EpubCoverRecoveryRefusal,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.audiobook_reports import asserted_asin_report
from tests.support.cold_start_stores import publish_current_cover_consideration
from tests.support.correctness_stores import (
    CURRENT_TITLE,
    SOURCE_TITLE,
    decision_store,
    plain_store,
    title_report,
)
from tests.support.level_answers import _refused, _report, _synopsis
from tests.support.proposal_evidence import isbn10_report

ROOT = Path(__file__).resolve().parents[2]
_RULE = "        2 if provider_consensus_title and not field_support else 1\n"
# The real ledger reads the full history of this repository. This one says
# which form ran, and how many cases the copy it was handed holds.
_LEDGER = """
import sqlite3, sys
if "--refuse" in sys.argv:
    raise SystemExit(2)
connection = sqlite3.connect(sys.argv[3])
(cases,) = connection.execute("SELECT count(*) FROM review_cases").fetchone()
print(cases, sys.argv[12:])
"""


@pytest.fixture
def store(tmp_path: Path) -> Path:
    folder = tmp_path / "copy"
    folder.mkdir(mode=0o700)
    database = folder / "application.sqlite3"
    decision_store(database)
    return database


def _emit(database: Path, tmp_path: Path, commit: str = "a" * 40) -> dict[str, Any]:
    scratch = tmp_path / f"scratch-{len(list(tmp_path.iterdir()))}"
    scratch.mkdir(mode=0o700)
    return {**replay.emit(database, scratch), "commit": commit}


def _state(emission: dict[str, Any], item: str, field: str) -> str:
    work = emission["works"][json.dumps(["primary", "ebooks", item])]
    return str(work["fields"][field]["state"])


def _git(folder: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        + ["-c", "commit.gpgsign=false", *arguments],
        cwd=folder,
        check=True,
        capture_output=True,
    )


def _two_builds(folder: Path) -> None:
    """This checkout's product, then the same product asking for more sources
    than any title has before Automatic replaces it."""
    folder.mkdir()
    _git(folder, "init", "--quiet")
    files = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "src"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    for file in files:
        if (ROOT / file).is_file():
            (folder / file).parent.mkdir(parents=True, exist_ok=True)
            (folder / file).write_bytes((ROOT / file).read_bytes())
    (folder / "scripts").mkdir()
    (folder / "scripts/admission_rule_ledger.py").write_text(_LEDGER, encoding="utf-8")
    _git(folder, "add", "--all")
    _git(folder, "commit", "--quiet", "--message", "before")
    module = folder / "src/mechanical_librarian/domain/shadow_decision.py"
    text = module.read_text(encoding="utf-8")
    assert text.count(_RULE) == 1, "the rule this case changes has moved"
    module.write_text(text.replace(_RULE, "        99\n"), encoding="utf-8")
    _git(folder, "commit", "--quiet", "--all", "--message", "after")


def test_a_field_one_build_decides_differently_is_counted_with_its_reasons(
    tmp_path: Path, store: Path
) -> None:
    repository, output = tmp_path / "repository", tmp_path / "results"
    _two_builds(repository)
    given = store.read_bytes()

    errors = io.StringIO()
    code = replay.main(
        ["run", "--database", str(store), "--output", str(output)]
        + ["--build", "HEAD~1", "--build", "HEAD", "--repository", str(repository)]
        + ["--ledger"],
        stderr=errors,
    )

    assert (code, errors.getvalue()) == (0, "")
    assert store.read_bytes() == given
    text = (output / "decision-impact.json").read_text(encoding="utf-8")
    document = json.loads(text)
    total = document["total"]
    assert total["changes"] == [
        {
            "medium": "ebook",
            "field": "title",
            "from": "replaces",
            "to": "asks",
            "from_reasons": "unique_supported_candidate+isbn_creator_supported_title",
            "to_reasons": "insufficient_support+isbn_creator_supported_title",
            "count": 1,
        }
    ]
    attention = total["attention"]
    assert attention["after"]["fields"] == attention["before"]["fields"] + 1
    assert (attention["entered"], attention["left"]) == (1, 0)
    assert document["steps"] == []
    # The copy came from the first build's product, so all it stores is found
    # again; the second build differs in the field that changed.
    first, second = (build["fidelity"] for build in document["builds"])
    assert first["differs"] == 0 < first["same"]
    assert second == {"same": first["same"] - 1, "differs": 1}

    page = (output / "decision-impact.md").read_text(encoding="utf-8")
    assert "| ebook | title | replaces | asks |" in page
    for private in (CURRENT_TITLE, SOURCE_TITLE, "Example Author", str(tmp_path)):
        assert private not in text + page
    (changed,) = json.loads((output / "private/changed.json").read_text("utf-8"))
    assert changed["title"] == CURRENT_TITLE
    assert changed["before"]["value"]["value"] == SOURCE_TITLE
    # The admission ledger reads what the last build prepared, once per form.
    assert {
        path.stem: path.read_text(encoding="utf-8")
        for path in output.glob("admission-ledger*.md")
    } == {
        "admission-ledger": "3 []\n",
        "admission-ledger-a6": "3 ['--a6-abstention']\n",
        "admission-ledger-a3": "3 ['--a3-combination']\n",
        "admission-ledger-levels": "3 ['--work-identity-levels']\n",
    }
    assert output.stat().st_mode & 0o777 == 0o700
    assert all(
        path.stat().st_mode & 0o077 == 0 for path in output.rglob("*") if path.is_file()
    )


def test_the_owners_answers_and_pins_are_carried_into_the_replay(
    tmp_path: Path, store: Path
) -> None:
    emission = _emit(store, tmp_path)
    assert _state(emission, "a", "title") == "replaces"
    assert _state(emission, "a", "language") == "owner"
    assert _state(emission, "c", "title") == "owner"
    assert emission["fidelity"]["differs"] == 0
    # `d` was read but never proposed, so the copy holds no decision on it.
    assert (emission["read"], len(emission["works"])) == (3, 3)
    assert emission["not_prepared"] == 1


def test_a_book_that_left_the_library_is_not_waiting_for_preparation(
    tmp_path: Path, store: Path
) -> None:
    # The scan that confirms a removal deletes the package and keeps the reading.
    with closing(open_repository(store)) as repository, repository._connection as open_:
        open_.execute("DELETE FROM current_review_packages WHERE item_id='b'")
    emission = _emit(store, tmp_path)
    assert (emission["read"], emission["not_prepared"]) == (2, 1)


def test_an_answered_field_that_asks_again_is_counted_apart(
    tmp_path: Path, store: Path
) -> None:
    before = _emit(store, tmp_path)
    after = json.loads(json.dumps(before))
    fields = after["works"][json.dumps(["primary", "ebooks", "a"])]["fields"]
    fields["language"]["state"] = "asks"
    total = replay.compare(before, after)[0]
    assert total["owner_answers"] == {"asked_again": 1}
    assert total["changes"][0]["from"] == "owner"


def test_covers_are_decided_again_from_their_stored_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "copy"
    folder.mkdir(mode=0o700)
    database = folder / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        publish_current_cover_consideration(
            repository,
            root=tmp_path / "pictures",
            connection="primary",
            library="ebooks",
            item="covered",
            identity="4",
        )
    before = _emit(database, tmp_path)
    (cover,) = before["covers"].values()
    assert (cover["outcome"], cover["title_and_author_only"]) == ("keep", False)

    elect = replay.cover_policy.elect_measured_covers

    def no_current(candidates: Any, **options: Any) -> Any:
        return elect(candidates, **{**options, "current": None})

    monkeypatch.setattr(replay.cover_policy, "elect_measured_covers", no_current)
    after = _emit(database, tmp_path, "b" * 40)
    document, detail = replay.summarise([before, after])
    (change,) = document["total"]["covers"]["changes"]
    assert (change["from"], change["to"], change["count"]) == (
        "keep",
        "fill",
        1,
    )
    assert [row["field"] for row in detail] == ["cover"]
    # A cover is never counted as a field, asking or not.
    assert document["total"]["changed_fields"] == 0
    assert "cover" not in document["total"]["attention"]["after"]["by_field"]
    # The current cover is there and unreadable, so nothing fills unasked.
    assert document["total"]["covers"]["after"]["automatic"] == 0

    def failing(*_arguments: Any, **_options: Any) -> Any:
        raise ValueError("a surprising comparison")

    monkeypatch.setattr(replay.cover_policy, "elect_measured_covers", failing)
    document, _ = replay.summarise([before, _emit(database, tmp_path, "c" * 40)])
    assert document["builds"][1]["covers_not_replayed"] == {"replay_failed": 1}
    page = replay.markdown(document)
    assert "Covers, over 0 stored comparisons, and 1 replayed by one build" in page


def _recovered(item: str, recovery: EpubCoverRecovery) -> MetadataReport:
    source = title_report(item)
    return MetadataReport.create(
        target=source.target,
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_recovery=recovery,
    )


def test_recovered_epub_covers_and_refusals_are_counted(tmp_path: Path) -> None:
    database = tmp_path / "copy" / "application.sqlite3"
    database.parent.mkdir(mode=0o700)
    wrapper = EpubCoverFallback.COVER_IMAGE_WRAPPER
    plain_store(
        database,
        [
            _recovered("one", EpubCoverRecovery((wrapper,))),
            _recovered(
                "two",
                EpubCoverRecovery(
                    (wrapper,), EpubCoverRecoveryRefusal.WRAPPER_MULTIPLE_IMAGES
                ),
            ),
            title_report("three"),
        ],
    )
    assert _emit(database, tmp_path)["epub_cover_recovery"] == {
        "recovered": {"cover_image_wrapper": 1},
        "refused": {"cover_wrapper_multiple_images": 1},
    }


def test_a_recording_nothing_identifies_is_replayed_without_a_case(
    tmp_path: Path,
) -> None:
    source = asserted_asin_report(provider_duration="58244")
    report = MetadataReport.create(
        target=source.target,
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=(),
        audio=source.audio,
    )
    assert replay.audiobook_review_scope(report) is None
    database = tmp_path / "copy" / "application.sqlite3"
    database.parent.mkdir(mode=0o700)
    with closing(open_repository(database)) as repository:
        replay.prepare(repository, report)
    with closing(sqlite3.connect(database)) as connection:
        works, missed = replay.read_works(connection)
        assert connection.execute("SELECT count(*) FROM review_cases").fetchone() == (
            0,
        )
    (work,) = works.values()
    assert not missed
    assert work["medium"] == "audiobook"
    assert {field["state"] for field in work["fields"].values()} == {"none"}


def test_a_field_the_book_matching_level_fills_is_replayed(tmp_path: Path) -> None:
    """Admission refuses a set without the level's fills, so a work that gains
    one would otherwise count as a failed replay (#2971)."""
    report = _report(_refused(_synopsis()))
    database = tmp_path / "copy" / "application.sqlite3"
    database.parent.mkdir(mode=0o700)
    with closing(open_repository(database)) as repository:
        repository.align_book_matching(WorkIdentityLevel.TITLE_AND_CREATOR.value, 0)
        replay.prepare(repository, report)

    emission = _emit(database, tmp_path)

    assert emission["not_replayed"] == {}
    (work,) = emission["works"].values()
    assert work["fields"]["description"]["state"] == "fills"


def test_a_chosen_option_decides_the_copy_without_changing_it(tmp_path: Path) -> None:
    """An option the owner has not picked can be tried over their library
    (#2992): Prefer ISBN-13 writes an ISBN-10 their own option keeps."""
    database = tmp_path / "copy" / "application.sqlite3"
    database.parent.mkdir(mode=0o700)
    plain_store(database, [isbn10_report()])
    given = database.read_bytes()

    def isbn(options: dict[str, str]) -> dict[str, Any]:
        scratch = tmp_path / f"options-{len(options)}"
        scratch.mkdir(mode=0o700)
        (work,) = replay.emit(database, scratch, options)["works"].values()
        return dict(work["fields"]["isbn"])

    assert isbn({})["state"] in {"keeps", "none"}
    chosen = isbn({"isbn_form": "prefer_isbn13"})
    assert chosen["state"] == "replaces"
    assert "9780306406157" in json.dumps(chosen["value"])
    assert database.read_bytes() == given


@pytest.mark.parametrize("option", ["isbn_form", "isbn_form=longest", "shelf=top"])
def test_an_option_no_build_has_is_refused(
    tmp_path: Path, store: Path, option: str
) -> None:
    errors = io.StringIO()
    code = replay.main(
        ["emit", "--database", str(store), "--output", str(tmp_path / "out.json")]
        + ["--option", option],
        stderr=errors,
    )
    assert code == 2
    assert "an option is not" in errors.getvalue()
    assert not (tmp_path / "out.json").exists()


def test_reports_of_another_schema_are_counted_and_never_upgraded(
    tmp_path: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay, "REPORT_SCHEMA", "metadata-report-v0")
    emission = _emit(store, tmp_path)
    assert emission["not_replayed"] == {"schema_unsupported": 3}
    assert (emission["works"], emission["fidelity"]) == ({}, None)
    document, _ = replay.summarise([emission, {**emission, "commit": "b" * 40}])
    assert document["builds"][0]["report_schema"] == "metadata-report-v0"


def test_one_work_that_fails_does_not_hide_the_others(
    tmp_path: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _emit(store, tmp_path)
    evaluate = proposal_sets.live_proposal_set

    def failing(report: MetadataReport, *arguments: Any, **options: Any) -> Any:
        if report.target.item == "b":
            raise ValueError("a surprising work")
        return evaluate(report, *arguments, **options)

    # The work is published by now, so the copy holds it with nothing decided.
    monkeypatch.setattr(proposal_sets, "live_proposal_set", failing)
    after = _emit(store, tmp_path, "b" * 40)
    assert after["not_replayed"] == {"replay_failed": 1}
    total = replay.summarise([before, after])[0]["total"]
    assert (total["works"], total["not_compared"]) == (2, 1)
    assert total["changed_fields"] == total["attention"]["left"] == 0


def test_only_the_works_both_builds_replayed_are_compared(
    tmp_path: Path, store: Path
) -> None:
    before = _emit(store, tmp_path)
    after = json.loads(json.dumps(before))
    after["works"].popitem()
    total = replay.compare(before, after)[0]
    assert (total["works"], total["not_compared"]) == (2, 1)
    assert total["changed_fields"] == 0


def test_an_admission_ledger_that_refuses_is_named_and_not_written(
    tmp_path: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "scripts").mkdir()
    ledger = tmp_path / "scripts" / "admission_rule_ledger.py"
    ledger.write_text(_LEDGER, encoding="utf-8")
    monkeypatch.setattr(replay, "LEDGER_FORMS", {"one": (), "two": ("--refuse",)})
    failed = replay._ledgers(store.parent, tmp_path, tmp_path, "a" * 40, tmp_path)
    assert failed == ["two"]
    assert [path.name for path in tmp_path.glob("*.md")] == ["one.md"]


def _absent(store: Path) -> None:
    store.unlink()


def _another_product(store: Path) -> None:
    store.unlink()
    with closing(sqlite3.connect(store)) as connection:
        connection.execute("CREATE TABLE something(value TEXT)")


def _pending_changes(store: Path) -> None:
    store.with_name(store.name + "-wal").write_bytes(b"pending")


@pytest.mark.parametrize(
    ("builds", "damage", "message"),
    [
        (["HEAD"], None, "give at least two builds, the earliest first"),
        (["HEAD", "HEAD"], None, "the same build is given twice"),
        (
            ["HEAD", "no-such-commit"],
            None,
            "a build is not a commit of this repository",
        ),
        (["HEAD", "HEAD"], _absent, "database not found"),
        (
            ["HEAD", "HEAD"],
            _another_product,
            "not an application database this replay reads",
        ),
        (
            ["HEAD", "HEAD"],
            _pending_changes,
            "the copy has changes still in its -wal file",
        ),
    ],
    ids=[
        "one_build",
        "build_given_twice",
        "unknown_commit",
        "missing_database",
        "another_database",
        "pending_wal",
    ],
)
def test_a_run_that_cannot_compare_is_refused_before_it_writes(
    tmp_path: Path,
    store: Path,
    builds: list[str],
    damage: Callable[[Path], None] | None,
    message: str,
) -> None:
    if damage is not None:
        damage(store)
    output, errors = tmp_path / "results", io.StringIO()
    code = replay.main(
        ["run", "--database", str(store), "--output", str(output)]
        + [part for build in builds for part in ("--build", build)],
        stderr=errors,
    )
    assert (code, errors.getvalue()) == (2, f"decision-impact-replay: {message}\n")
    assert not output.exists()


def test_a_copy_with_a_newer_ledger_than_the_build_is_refused(
    tmp_path: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay.schema, "LEDGER_FORMAT_VERSION", 1)
    with pytest.raises(replay.Refusal, match="ledger is newer"):
        _emit(store, tmp_path)


def test_two_copies_are_never_compared(tmp_path: Path, store: Path) -> None:
    before = _emit(store, tmp_path)
    with pytest.raises(replay.Refusal, match="different databases"):
        replay.compare(before, {**before, "database": "0" * 64})


@pytest.mark.parametrize(
    "value",
    [
        {"A Title": 1},
        {"field": "A Title"},
        {"from_reasons": "no_reason+A Title"},
        {"commit": "A Title"},
        {"count": 0.5},
        {"changes": [{"count": True}]},
    ],
)
def test_a_string_outside_the_vocabulary_is_never_written(value: object) -> None:
    with pytest.raises(replay.Refusal):
        replay.require_aggregate(value, replay.vocabulary([]))


def test_a_reason_neither_build_lists_is_named_as_such(
    tmp_path: Path, store: Path
) -> None:
    before = _emit(store, tmp_path)
    after = json.loads(json.dumps(before))
    title = after["works"][json.dumps(["primary", "ebooks", "a"])]["fields"]["title"]
    title.update(state="asks", reasons=["A Title"])
    document, _ = replay.summarise([before, {**after, "commit": "b" * 40}])
    assert document["total"]["changes"][0]["to_reasons"] == "unlisted_reason"
    with pytest.raises(replay.Refusal, match="not codes"):
        replay.vocabulary([{**before, "codes": ["A Title"]}])
    with pytest.raises(replay.Refusal, match="report schema"):
        replay.vocabulary([{**before, "report_schema": "A Title"}])
