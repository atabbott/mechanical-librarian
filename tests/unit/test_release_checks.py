"""The release workflow's refusals (ADR-0116 decision 6) and what it labels."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from scripts.release_checks import (
    IMAGE,
    ROOT,
    Facts,
    GitFacts,
    GitHubFacts,
    Release,
    changelog_section,
    decide_mode,
    git_facts,
    github_facts,
    image_labels,
    main,
    parse_python_version,
    parse_tag,
    price_table,
    prices_checked,
    refusals,
    rehearsal_version,
)


@pytest.mark.parametrize(
    ("tag", "expected"),
    (
        ("v1.0.0", Release(1, 0, 0, None)),
        ("v1.2.3-rc.4", Release(1, 2, 3, 4)),
        ("v0.0.0", Release(0, 0, 0, None)),
        ("v10.20.30-rc.12", Release(10, 20, 30, 12)),
    ),
    ids=("final", "candidate", "zero", "wide"),
)
def test_release_tags_parse(tag: str, expected: Release) -> None:
    assert parse_tag(tag) == expected
    assert expected.tag == tag


@pytest.mark.parametrize(
    "tag",
    (
        "1.0.0",
        "v1.0",
        "v1.0.0-rc.0",
        "v1.0.0-rc1",
        "v01.0.0",
        "v1.0.0-beta.1",
        "v1.0.0+build",
        "v1.0.0 ",
    ),
    ids=(
        "no_v",
        "two_parts",
        "rc_zero",
        "rc_without_dot",
        "leading_zero",
        "beta",
        "build_metadata",
        "trailing_space",
    ),
)
def test_other_tags_are_not_releases(tag: str) -> None:
    assert parse_tag(tag) is None


def test_the_python_form_of_a_candidate_is_pep_440() -> None:
    candidate = Release(1, 0, 0, 1)
    assert candidate.python == "1.0.0rc1"
    assert candidate.version == "1.0.0-rc.1"
    assert candidate.branch == "release/1.0"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.0.0rc1", Release(1, 0, 0, 1)),
        ("1.0.0", Release(1, 0, 0, None)),
        ("1.0.0-rc.1", None),
    ],
    ids=["candidate", "final", "tag_form"],
)
def test_a_checkout_version_is_read_in_its_python_form(
    text: str, expected: Release | None
) -> None:
    assert parse_python_version(text) == expected


CHANGELOG = """# Changelog

Intro.

## 1.1.0 — Next

- Later.

## 1.0.0 — First release

- One.
- Two.

## 0.40.0 — Checkpoint

- Old.
"""


def test_the_changelog_section_is_the_versions_own() -> None:
    assert changelog_section(CHANGELOG, "1.0.0") == "- One.\n- Two.\n"
    assert changelog_section(CHANGELOG, "1.0") is None
    assert changelog_section(CHANGELOG, "2.0.0") is None


PROMOTED = ("CHANGELOG.md", "src/mechanical_librarian/_version.py")


def _git_facts(**changes: object) -> GitFacts:
    values: dict[str, object] = {
        "annotated": True,
        "on_release_branch": True,
        "line_candidates": ("v1.0.0-rc.1", "v1.0.0-rc.2"),
        "changed_since": {"v1.0.0-rc.2": PROMOTED},
        "commit_time": 0,
        "candidate_problems": {"v1.0.0-rc.2": ()},
    }
    values.update(changes)
    return GitFacts(**values)  # type: ignore[arg-type]


def _github_facts(**changes: object) -> GitHubFacts:
    values: dict[str, object] = {
        "gate_passed": True,
        "registry_tags": frozenset({"1.0.0-rc.1", "1.0.0-rc.2"}),
        "published_line": frozenset({"v1.0.0-rc.1", "v1.0.0-rc.2"}),
        "published_finals": frozenset(),
    }
    values.update(changes)
    return GitHubFacts(**values)  # type: ignore[arg-type]


def _facts(tag: str = "v1.0.0", **changes: object) -> Facts:
    release = parse_tag(tag)
    values: dict[str, object] = {
        "tag": tag,
        "release": release,
        "source_version": release.python if release else "0.0.0",
        "changelog_has_section": True,
        "git": _git_facts(),
        "github": _github_facts(),
    }
    values.update(changes)
    return Facts(**values)  # type: ignore[arg-type]


def test_a_promoted_final_with_every_check_green_is_not_refused() -> None:
    assert refusals(_facts()) == ()


_DAY = 86_400
_CHECKED = 20_814  # 2026-12-27, in days since 1970


@pytest.mark.parametrize("tag", ("v1.0.0", "v1.0.0-rc.3"))
@pytest.mark.parametrize(
    ("days", "refused"), ((0, False), (30, False), (31, True), (400, True))
)
def test_a_price_table_older_than_30_days_at_the_tagged_commit_is_refused(
    tag: str, days: int, refused: bool
) -> None:
    """ADR-0120 decision 7: the lab prices a release ships were checked at
    most 30 days before its tagged commit; a candidate is held to it too."""
    facts = _facts(
        tag,
        git=_git_facts(commit_time=(_CHECKED + days) * _DAY + 3_600),
        prices_checked=("2026-12-27",),
    )
    found = [line for line in refusals(facts) if "price table" in line]
    assert found == (
        [
            "the reviewer price table was checked on 2026-12-27, more than 30"
            " days before the tagged commit"
        ]
        if refused
        else []
    )


@pytest.mark.parametrize(("days", "refused"), ((-1, True), (0, False), (1, False)))
def test_a_price_table_checked_after_the_tagged_commit_is_refused(
    days: int, refused: bool
) -> None:
    """F-obs3: no family's prices were checked after the tagged commit's
    day: such a day cannot be true, and the age check would trust it."""
    facts = _facts(
        "v1.0.0",
        git=_git_facts(commit_time=(_CHECKED + 1 + days) * _DAY + 3_600),
        prices_checked=("2026-12-27", "2026-12-28"),
    )
    found = [line for line in refusals(facts) if "price table" in line]
    assert found == (
        ["the reviewer price table was checked on 2026-12-28, after the tagged commit"]
        if refused
        else []
    )


def test_the_shipped_price_table_names_the_days_it_was_checked() -> None:
    checked = prices_checked(ROOT)
    assert checked
    assert all(len(day) == 10 for day in checked)


@pytest.mark.parametrize(
    ("problems", "expected"),
    (
        (
            ("is not an annotated tag",),
            ("v1.0.0-rc.2, the candidate it promotes, is not an annotated tag",),
        ),
        (
            ("is not on release/1.0",),
            ("v1.0.0-rc.2, the candidate it promotes, is not on release/1.0",),
        ),
    ),
    ids=("lightweight", "off_branch"),
)
def test_a_candidate_that_would_be_refused_cannot_stand_for_a_final(
    problems: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    git = _git_facts(candidate_problems={"v1.0.0-rc.2": problems})
    assert refusals(_facts(git=git)) == expected


@pytest.mark.parametrize(
    ("found", "expected"),
    (
        ("1.0.0", "1.0.0"),
        ("1.0.0rc2", "1.0.0-rc.2"),
        ("1.1.0.dev0", "1.1.0-rc.1"),
        ("2.0.0.dev12", "2.0.0-rc.1"),
        ("1.1.0.dev", None),
        ("1.1.0a1", None),
        ("01.1.0.dev0", None),
    ),
)
def test_a_dry_run_rehearses_a_release_version(
    found: str, expected: str | None
) -> None:
    assert rehearsal_version(found) == expected
    if expected is not None:
        # The same form a tag and the release bundle take.
        assert parse_tag(f"v{expected}") is not None


def test_a_candidate_needs_no_earlier_candidate() -> None:
    facts = _facts(
        "v1.0.0-rc.1",
        git=_git_facts(line_candidates=(), changed_since={}),
        github=_github_facts(registry_tags=frozenset(), published_line=frozenset()),
    )
    assert refusals(facts) == ()


def test_a_later_patch_may_ship_without_a_candidate() -> None:
    facts = _facts(
        "v1.0.1",
        git=_git_facts(changed_since={}),
        github=_github_facts(published_finals=frozenset({"v1.0.0"})),
    )
    assert refusals(facts) == ()


def test_a_later_patch_with_candidates_promotes_its_own_newest() -> None:
    line = ("v1.0.0-rc.1", "v1.0.1-rc.1", "v1.0.1-rc.2")
    github = _github_facts(published_finals=frozenset({"v1.0.0"}))
    clean = _facts(
        "v1.0.1",
        git=_git_facts(line_candidates=line, changed_since={"v1.0.1-rc.2": PROMOTED}),
        github=github,
    )
    assert refusals(clean) == ()
    changed = _facts(
        "v1.0.1",
        git=_git_facts(
            line_candidates=line, changed_since={"v1.0.1-rc.2": ("src/x.py",)}
        ),
        github=github,
    )
    assert refusals(changed) == (
        "changes since v1.0.1-rc.2 beyond the version and changelog: src/x.py",
    )


def test_a_patch_replacing_an_unpublished_final_promotes_the_minors_candidate() -> None:
    # v1.0.0 was tagged but never published, so v1.0.1 is the minor's first
    # published final and must be the newest candidate of 1.0 re-versioned.
    line = ("v1.0.0-rc.1", "v1.0.1-rc.1")
    facts = _facts(
        "v1.0.1",
        git=_git_facts(
            line_candidates=line, changed_since={"v1.0.1-rc.1": ("src/fix.py",)}
        ),
    )
    assert refusals(facts) == (
        "changes since v1.0.1-rc.1 beyond the version and changelog: src/fix.py",
    )
    without = _facts("v1.0.1", git=_git_facts(line_candidates=(), changed_since={}))
    assert refusals(without) == ("v1.0.1 has no candidate of 1.0 (v1.0.Z-rc.N)",)


@pytest.mark.parametrize(
    ("facts", "reason"),
    (
        (_facts("v1.0"), "'v1.0' is not vX.Y.Z or vX.Y.Z-rc.N"),
        (_facts(git=_git_facts(annotated=False)), "v1.0.0 is not an annotated tag"),
        (
            _facts(git=_git_facts(on_release_branch=False)),
            "the tagged commit is not on release/1.0",
        ),
        (
            _facts(source_version="1.0.0rc2"),
            "__version__ is '1.0.0rc2', not '1.0.0'",
        ),
        (
            _facts(git=_git_facts(line_candidates=(), changed_since={})),
            "v1.0.0 has no candidate of 1.0 (v1.0.Z-rc.N)",
        ),
        (
            _facts(
                git=_git_facts(
                    changed_since={
                        "v1.0.0-rc.2": ("CHANGELOG.md", "src/mechanical_librarian/x.py")
                    }
                )
            ),
            "changes since v1.0.0-rc.2 beyond the version and changelog:"
            " src/mechanical_librarian/x.py",
        ),
        (
            _facts(git=_git_facts(changed_since={"v1.0.0-rc.2": None})),
            "cannot compare with v1.0.0-rc.2",
        ),
        (
            _facts(changelog_has_section=False),
            "CHANGELOG.md has no '## 1.0.0' section",
        ),
        (
            _facts(github=_github_facts(gate_passed=False)),
            "the public gate has not passed on a push of this commit",
        ),
        (
            _facts(github=_github_facts(registry_tags=frozenset({"1.0.0"}))),
            f"{IMAGE}:1.0.0 already exists",
        ),
        (
            _facts(
                github=_github_facts(
                    published_line=frozenset({"v1.0.0"}),
                    published_finals=frozenset({"v1.0.0"}),
                )
            ),
            "a published Release for v1.0.0 already exists",
        ),
        (
            _facts(github=_github_facts(problems=("could not read X",))),
            "could not read X",
        ),
        (
            _facts(github=None),
            "GitHub was not asked (no token), so its checks did not run",
        ),
    ),
    ids=(
        "not_a_release_tag",
        "lightweight_tag",
        "off_the_release_branch",
        "version_mismatch",
        "final_without_candidate",
        "changed_after_candidate",
        "no_comparison",
        "no_changelog_section",
        "gate_not_passed",
        "registry_holds_version",
        "release_published",
        "github_unreadable",
        "github_not_asked",
    ),
)
def test_each_refusal_is_reported(facts: Facts, reason: str) -> None:
    assert refusals(facts) == (reason,)


@pytest.mark.parametrize(
    ("event", "ref", "repository", "variable", "mode"),
    (
        (
            "push",
            "refs/tags/v1.0.0",
            "atabbott/mechanical-librarian",
            "true",
            "publish",
        ),
        ("push", "refs/tags/v1.0.0", "atabbott/mechanical-librarian", "", "dry-run"),
        (
            "push",
            "refs/tags/v1.0.0",
            "atabbott/mechanical-librarian",
            "TRUE",
            "dry-run",
        ),
        ("push", "refs/tags/v1.0.0", "someone/fork", "true", "dry-run"),
        ("push", "refs/heads/main", "atabbott/mechanical-librarian", "true", "dry-run"),
        (
            "workflow_dispatch",
            "refs/tags/v1.0.0",
            "atabbott/mechanical-librarian",
            "true",
            "dry-run",
        ),
    ),
    ids=(
        "tag_and_variable",
        "no_variable",
        "variable_case",
        "fork",
        "branch",
        "by_hand",
    ),
)
def test_only_a_pushed_tag_with_the_variable_publishes(
    event: str, ref: str, repository: str, variable: str, mode: str
) -> None:
    assert decide_mode(event, ref, repository, variable) == mode


def test_the_labels_carry_what_release_engineering_requires() -> None:
    labels = dict(
        image_labels(
            "1.1.0-rc.1", "1.1.0.dev0", "a" * 40, 0, ("first-v3", "second-v2"), 7, 18
        )
    )
    assert labels == {
        "org.opencontainers.image.title": "Mechanical Librarian",
        "org.opencontainers.image.version": "1.1.0-rc.1",
        "org.opencontainers.image.revision": "a" * 40,
        "org.opencontainers.image.created": "1970-01-01T00:00:00Z",
        "org.opencontainers.image.licenses": "AGPL-3.0-or-later",
        "org.opencontainers.image.source": "https://github.com/atabbott/mechanical-librarian",
        "io.github.atabbott.mechanical-librarian.source-version": "1.1.0.dev0",
        "io.github.atabbott.mechanical-librarian.ledger-format": "7",
        "io.github.atabbott.mechanical-librarian.derived-version": "18",
        "io.github.atabbott.mechanical-librarian.document-versions": "first-v3,second-v2",
    }


# --- git facts on a real repository ----------------------------------------


def _run(root: Path, *arguments: str) -> str:
    return subprocess.run(
        arguments, cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(root: Path, path: str, text: str) -> str:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text, encoding="utf-8")
    _run(root, "git", "add", path)
    _run(root, "git", "commit", "--quiet", "-m", f"change {path}")
    return _run(root, "git", "rev-parse", "HEAD")


def _commit_price_table(root: Path) -> None:
    """A price table checked today, so the commits made now may release."""
    today = datetime.now(UTC).date().isoformat()
    _commit(
        root,
        price_table().as_posix(),
        json.dumps({"families": [{"prices_checked": today}]}),
    )


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    root.mkdir()
    _run(root, "git", "init", "--quiet", "--initial-branch=main")
    _run(root, "git", "config", "user.email", "release@example.invalid")
    _run(root, "git", "config", "user.name", "Release Test")
    _run(root, "git", "config", "tag.gpgSign", "false")
    _run(root, "git", "config", "commit.gpgSign", "false")
    _commit_price_table(root)
    _commit(root, "src/mechanical_librarian/_version.py", '__version__ = "1.0.0rc1"\n')
    _run(root, "git", "tag", "-a", "-m", "rc1", "v1.0.0-rc.1")
    _run(root, "git", "update-ref", "refs/remotes/origin/release/1.0", "HEAD")
    return root


def test_git_facts_read_the_tag_branch_and_promotion_diff(repository: Path) -> None:
    _commit(
        repository, "src/mechanical_librarian/_version.py", '__version__ = "1.0.0"\n'
    )
    final = _commit(repository, "CHANGELOG.md", "## 1.0.0\n")
    _run(repository, "git", "tag", "-a", "-m", "final", "v1.0.0")
    _run(repository, "git", "update-ref", "refs/remotes/origin/release/1.0", "HEAD")
    facts = git_facts(repository, Release(1, 0, 0, None), final)
    assert facts.annotated
    assert facts.on_release_branch
    assert facts.line_candidates == ("v1.0.0-rc.1",)
    assert facts.changed_since == {"v1.0.0-rc.1": PROMOTED}


def test_git_facts_see_a_lightweight_tag_off_the_branch(repository: Path) -> None:
    stray = _commit(repository, "src/mechanical_librarian/other.py", "x = 1\n")
    _run(repository, "git", "tag", "v1.0.0")
    facts = git_facts(repository, Release(1, 0, 0, None), stray)
    assert not facts.annotated
    assert not facts.on_release_branch
    assert facts.changed_since == {
        "v1.0.0-rc.1": ("src/mechanical_librarian/other.py",)
    }


def test_a_lightweight_candidate_cannot_qualify_a_final(repository: Path) -> None:
    lightweight = repository / "lightweight"
    _run(repository, "git", "clone", "--quiet", str(repository), str(lightweight))
    for setting in ("user.email", "user.name"):
        value = _run(repository, "git", "config", setting)
        _run(lightweight, "git", "config", setting, value)
    _run(lightweight, "git", "tag", "--delete", "v1.0.0-rc.1")
    _run(lightweight, "git", "tag", "v1.0.0-rc.1")
    _run(lightweight, "git", "update-ref", "refs/remotes/origin/release/1.0", "HEAD")
    final = _commit(
        lightweight, "src/mechanical_librarian/_version.py", '__version__ = "1.0.0"\n'
    )
    _run(lightweight, "git", "tag", "-a", "-m", "final", "v1.0.0")
    _run(lightweight, "git", "update-ref", "refs/remotes/origin/release/1.0", "HEAD")
    facts = git_facts(lightweight, Release(1, 0, 0, None), final)
    assert facts.annotated
    assert facts.line_candidates == ("v1.0.0-rc.1",)
    assert facts.changed_since == {
        "v1.0.0-rc.1": ("src/mechanical_librarian/_version.py",)
    }
    assert facts.candidate_problems == {"v1.0.0-rc.1": ("is not an annotated tag",)}
    found = refusals(_facts(git=facts))
    assert found == ("v1.0.0-rc.1, the candidate it promotes, is not an annotated tag",)


def test_a_candidate_off_the_release_branch_cannot_qualify_a_final(
    repository: Path,
) -> None:
    _run(repository, "git", "checkout", "--quiet", "-b", "elsewhere")
    _commit(
        repository, "src/mechanical_librarian/_version.py", '__version__ = "1.0.0rc2"\n'
    )
    _run(repository, "git", "tag", "-a", "-m", "rc2", "v1.0.0-rc.2")
    _run(repository, "git", "checkout", "--quiet", "main")
    final = _commit(
        repository, "src/mechanical_librarian/_version.py", '__version__ = "1.0.0"\n'
    )
    _run(repository, "git", "update-ref", "refs/remotes/origin/release/1.0", "HEAD")
    facts = git_facts(repository, Release(1, 0, 0, None), final)
    assert facts.line_candidates == ("v1.0.0-rc.1", "v1.0.0-rc.2")
    assert facts.candidate_problems == {"v1.0.0-rc.2": ("is not on release/1.0",)}


def test_a_candidate_with_the_wrong_version_cannot_qualify_a_final(
    tmp_path: Path,
) -> None:
    root = tmp_path / "wrong-version"
    root.mkdir()
    _run(root, "git", "init", "--quiet", "--initial-branch=main")
    _run(root, "git", "config", "user.email", "release@example.invalid")
    _run(root, "git", "config", "user.name", "Release Test")
    _run(root, "git", "config", "tag.gpgSign", "false")
    _run(root, "git", "config", "commit.gpgSign", "false")
    _commit_price_table(root)
    _commit(
        root, "src/mechanical_librarian/_version.py", '__version__ = "1.0.0.dev0"\n'
    )
    _run(root, "git", "tag", "-a", "-m", "rc1", "v1.0.0-rc.1")
    _commit(root, "src/mechanical_librarian/_version.py", '__version__ = "1.0.0"\n')
    final = _commit(root, "CHANGELOG.md", "## 1.0.0\n")
    _run(root, "git", "tag", "-a", "-m", "final", "v1.0.0")
    _run(root, "git", "update-ref", "refs/remotes/origin/release/1.0", "HEAD")
    facts = git_facts(root, Release(1, 0, 0, None), final)
    assert facts.annotated
    assert facts.on_release_branch
    assert facts.changed_since == {"v1.0.0-rc.1": PROMOTED}
    assert facts.candidate_problems == {
        "v1.0.0-rc.1": ("has __version__ '1.0.0.dev0', not '1.0.0rc1'",)
    }
    assert refusals(_facts(git=facts)) == (
        "v1.0.0-rc.1, the candidate it promotes, has __version__ '1.0.0.dev0',"
        " not '1.0.0rc1'",
    )


def test_candidates_sort_by_patch_then_number_not_text(repository: Path) -> None:
    for number in range(2, 11):
        _commit(repository, "CHANGELOG.md", f"rc {number}\n")
        _run(repository, "git", "tag", "-a", "-m", "rc", f"v1.0.0-rc.{number}")
    _commit(repository, "CHANGELOG.md", "patch\n")
    _run(repository, "git", "tag", "-a", "-m", "rc", "v1.0.1-rc.1")
    _run(repository, "git", "tag", "-a", "-m", "other minor", "v1.1.0-rc.1")
    facts = git_facts(repository, Release(1, 0, 1, None), "HEAD")
    assert facts.line_candidates[-2:] == ("v1.0.0-rc.10", "v1.0.1-rc.1")
    assert "v1.1.0-rc.1" not in facts.line_candidates
    # The minor's newest and the patch's own newest are the same tag here.
    assert list(facts.changed_since) == ["v1.0.1-rc.1"]
    candidate = git_facts(repository, Release(1, 0, 1, 2), "HEAD")
    assert candidate.changed_since == {}


# --- GitHub facts through an injected fetcher -------------------------------


def _fetcher(
    answers: dict[str, tuple[int, object]],
) -> tuple[Callable[[str], tuple[int, object]], list[str]]:
    asked: list[str] = []

    def fetch(path: str) -> tuple[int, object]:
        asked.append(path)
        for prefix, answer in answers.items():
            if path.startswith(prefix):
                return answer
        raise AssertionError(f"unexpected request {path}")

    return fetch, asked


RUNS = "/repos/atabbott/mechanical-librarian/actions/workflows/public-gate.yml/runs"
PACKAGE = "/users/atabbott/packages/container/mechanical-librarian/versions"
RELEASES = "/repos/atabbott/mechanical-librarian/releases?"
FINAL = Release(1, 0, 0, None)


def test_a_package_that_does_not_exist_yet_holds_no_version() -> None:
    fetch, asked = _fetcher(
        {RUNS: (200, {"total_count": 1}), PACKAGE: (404, None), RELEASES: (200, [])}
    )
    facts = github_facts(fetch, "atabbott/mechanical-librarian", FINAL, "c")
    assert facts == GitHubFacts(True, frozenset(), frozenset(), frozenset(), ())
    assert asked[0] == f"{RUNS}?head_sha=c&event=push&status=success&per_page=1"


def test_package_tags_and_published_releases_of_the_minor_are_read() -> None:
    versions = [{"metadata": {"container": {"tags": ["1.0.0-rc.1"]}}}, {"metadata": {}}]
    releases = [
        {"tag_name": "v1.0.0-rc.1", "draft": False},
        {"tag_name": "v1.0.0", "draft": True},
        {"tag_name": "v0.9.0", "draft": False},
        {"tag_name": "notes", "draft": False},
    ]
    fetch, _ = _fetcher(
        {
            RUNS: (200, {"total_count": 0}),
            PACKAGE: (200, versions),
            RELEASES: (200, releases),
        }
    )
    facts = github_facts(fetch, "atabbott/mechanical-librarian", FINAL, "c")
    assert facts == GitHubFacts(
        False, frozenset({"1.0.0-rc.1"}), frozenset({"v1.0.0-rc.1"}), frozenset(), ()
    )


def test_unreadable_answers_become_refusals_not_passes() -> None:
    fetch, _ = _fetcher(
        {RUNS: (403, None), PACKAGE: (403, None), RELEASES: (500, None)}
    )
    facts = github_facts(fetch, "atabbott/mechanical-librarian", FINAL, "c")
    assert facts.gate_passed is None
    assert facts.registry_tags is None
    assert facts.published_line is None
    assert facts.published_finals is None
    assert facts.problems == (
        "could not read the public gate's runs (HTTP 403)",
        "could not read the container package's tags",
        "could not list the published Releases",
    )
    assert "could not list the published Releases" in refusals(_facts(github=facts))


# --- subcommands -----------------------------------------------------------


def _scan(tmp_path: Path, packages: list[dict[str, object]]) -> Path:
    path = tmp_path / "scan.json"
    path.write_text(json.dumps({"results": [{"packages": packages}]}), encoding="utf-8")
    return path


def test_an_empty_scan_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "scan.json"
    path.write_text(json.dumps({"results": []}), encoding="utf-8")
    assert main(["scan-summary", "--scan", str(path), "--summary", ""]) == 1
    assert "proves nothing" in capsys.readouterr().out


def test_a_scan_with_findings_is_summarised_not_failed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _scan(
        tmp_path,
        [
            {
                "package": {"name": "a"},
                "vulnerabilities": [{"id": "CVE-1"}, {"id": "CVE-2"}],
            },
            {"package": {"name": "b"}, "vulnerabilities": [{"id": "CVE-1"}]},
            {"package": {"name": "c"}},
        ],
    )
    summary = tmp_path / "summary.md"
    assert main(["scan-summary", "--scan", str(path), "--summary", str(summary)]) == 0
    line = (
        "Image scan: 3 packages, 2 with known vulnerabilities, 2 distinct advisories.\n"
    )
    assert summary.read_text(encoding="utf-8") == line
    assert capsys.readouterr().out == line


def test_the_changelog_subcommand_prints_the_notes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG, encoding="utf-8")
    assert main(["changelog", "--root", str(tmp_path), "--tag", "v1.0.0-rc.2"]) == 0
    assert capsys.readouterr().out == "- One.\n- Two.\n"
    assert main(["changelog", "--root", str(tmp_path), "--tag", "v3.0.0"]) == 1


def test_prepare_reports_a_dry_run_of_the_checkout_version(
    repository: Path, tmp_path: Path
) -> None:
    (repository / "CHANGELOG.md").write_text("## 1.0.0\n", encoding="utf-8")
    output = tmp_path / "checks.json"
    github_output = tmp_path / "github-output"
    status = main(
        [
            "prepare",
            "--root",
            str(repository),
            "--event",
            "workflow_dispatch",
            "--ref",
            "refs/heads/main",
            # Named, so the runner's own GITHUB_SHA is not the default.
            "--commit",
            "HEAD",
            "--repository",
            "atabbott/mechanical-librarian",
            "--publish-variable",
            "true",
            "--github-token",
            "",
            "--github-output",
            str(github_output),
            "--output",
            str(output),
        ]
    )
    assert status == 0
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["mode"] == "dry-run"
    assert document["publish"] is False
    assert document["version"] == "1.0.0-rc.1"
    assert document["prerelease"] is True
    assert document["refusals"] == [
        "GitHub was not asked (no token), so its checks did not run"
    ]
    assert len(document["commit"]) == 40
    written = github_output.read_text(encoding="utf-8")
    assert "publish=false\n" in written
    assert "version=1.0.0-rc.1\n" in written
    assert document["labels"]["org.opencontainers.image.version"] == "1.0.0-rc.1"


def test_prepare_stops_a_publishing_run_that_is_refused(
    repository: Path, tmp_path: Path
) -> None:
    status = main(
        [
            "prepare",
            "--root",
            str(repository),
            "--event",
            "push",
            "--ref",
            "refs/tags/v1.0.0-rc.1",
            "--commit",
            "HEAD",
            "--repository",
            "atabbott/mechanical-librarian",
            "--publish-variable",
            "true",
            "--github-token",
            "",
            "--github-output",
            "",
            "--output",
            str(tmp_path / "checks.json"),
        ]
    )
    assert status == 1
    document = json.loads((tmp_path / "checks.json").read_text(encoding="utf-8"))
    assert document["mode"] == "publish"
    assert document["publish"] is False
    assert "CHANGELOG.md has no '## 1.0.0' section" in document["refusals"]


def _prepare_by_hand(repository: Path, tmp_path: Path) -> list[str]:
    return [
        "prepare",
        "--root",
        str(repository),
        "--event",
        "workflow_dispatch",
        "--ref",
        "refs/heads/main",
        "--commit",
        "HEAD",
        "--repository",
        "atabbott/mechanical-librarian",
        "--publish-variable",
        "true",
        "--github-token",
        "",
        "--github-output",
        str(tmp_path / "github-output"),
        "--output",
        str(tmp_path / "checks.json"),
    ]


def test_a_dry_run_of_a_development_checkout_rehearses_its_first_candidate(
    repository: Path, tmp_path: Path
) -> None:
    _commit(
        repository,
        "src/mechanical_librarian/_version.py",
        '__version__ = "1.1.0.dev0"\n',
    )
    assert main(_prepare_by_hand(repository, tmp_path)) == 0
    document = json.loads((tmp_path / "checks.json").read_text(encoding="utf-8"))
    assert document["mode"] == "dry-run"
    assert document["publish"] is False
    assert document["version"] == "1.1.0-rc.1"
    assert document["source_version"] == "1.1.0.dev0"
    # The checkout's own version and commit stay on the image.
    assert document["labels"]["org.opencontainers.image.version"] == "1.1.0-rc.1"
    assert (
        document["labels"]["io.github.atabbott.mechanical-librarian.source-version"]
        == "1.1.0.dev0"
    )
    assert document["labels"]["org.opencontainers.image.revision"] == document["commit"]
    # It is still reported as not releasable.
    assert document["refusals"] == ["'v1.1.0.dev0' is not vX.Y.Z or vX.Y.Z-rc.N"]
    written = (tmp_path / "github-output").read_text(encoding="utf-8")
    assert "version=1.1.0-rc.1\n" in written


def test_a_dry_run_of_a_version_with_no_release_form_stops(
    repository: Path, tmp_path: Path
) -> None:
    _commit(
        repository, "src/mechanical_librarian/_version.py", '__version__ = "1.1.0a1"\n'
    )
    with pytest.raises(SystemExit, match="nothing to rehearse"):
        main(_prepare_by_hand(repository, tmp_path))


def test_the_version_labels_need_no_development_dependency() -> None:
    """The workflow installs the runtime closure alone before `prepare`."""
    script = """
import sys, tomllib
from importlib.metadata import packages_distributions

with open("pyproject.toml", "rb") as file:
    group = tomllib.load(file)["dependency-groups"]["dev"]
names = {entry.split("==")[0] for entry in group}
held = {
    module
    for module, owners in packages_distributions().items()
    if {owner.lower() for owner in owners} & names
}
assert {"playwright", "pytest"} <= held


class Missing:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] in held:
            raise ModuleNotFoundError(name)


sys.meta_path.insert(0, Missing())
from scripts.release_checks import document_versions, stored_versions

assert document_versions() and stored_versions()
"""
    found = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode == 0, found.stderr
