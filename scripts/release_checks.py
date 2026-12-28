#!/usr/bin/env python3
"""Decide what one run of `.github/workflows/release.yml` may do, before it builds.

ADR-0116 decision 6 lists what the release workflow refuses before it builds a
release: a tag that is not `vX.Y.Z` or `vX.Y.Z-rc.N`, a commit that is not on
`release/X.Y`, a `__version__` that is not the tag's Python form, a final
that breaks decision 5 (a minor's first published final needs a candidate of
that minor, and a final may differ from the candidate it promotes only in the
version and the changelog), a version the registry or a published GitHub
Release already holds, and a commit whose public gate did not pass. This script finds each of those facts and reports
every refusal. The workflow builds anyway in a dry run, so a dry run shows
what a real tag would be refused for; only a publishing run stops on them.

Subcommands:

- `prepare` resolves the version, the image labels and the refusals, writes
  them as JSON, and appends the step outputs the workflow reads.
- `scan-summary` reads the OSV image scan and fails when it saw no package at
  all, because an empty extraction would otherwise read as a clean image.
- `changelog` prints the version's `## X.Y.Z` section of `CHANGELOG.md`, which
  is the draft Release's notes.
- `draft-free` fails when a Release for the tag already exists, draft or
  published, so a re-run never adds assets to an earlier run's draft.

Everything but the label set uses the standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = Path("src") / "mechanical_librarian" / "_version.py"
CHANGELOG = Path("CHANGELOG.md")
# ADR-0120 decision 7: the lab price table a release ships is at most this
# old at the tagged commit's date.
PRICE_TABLE_DAYS = 30
IMAGE = "ghcr.io/atabbott/mechanical-librarian"
SOURCE = "https://github.com/atabbott/mechanical-librarian"
LICENCE = "AGPL-3.0-or-later"
LABEL_PREFIX = "io.github.atabbott.mechanical-librarian"
GATE_WORKFLOW = "public-gate.yml"
# The only paths a final release's commit may change after its last candidate
# (ADR-0116 decision 5): what settled is what ships.
PROMOTION_PATHS = frozenset({VERSION_FILE.as_posix(), CHANGELOG.as_posix()})

_TAG = re.compile(
    r"v(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-rc\.(?P<rc>[1-9][0-9]*))?"
)
_PYTHON_VERSION = re.compile(
    r"(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:rc(?P<rc>[1-9][0-9]*))?"
)
_DEVELOPMENT_VERSION = re.compile(
    r"(?P<base>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\.dev(?:0|[1-9][0-9]*)"
)
_VERSION_ASSIGNMENT = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)


@dataclass(frozen=True)
class Release:
    """One release identity, in the forms the tag, Python and the image use."""

    major: int
    minor: int
    patch: int
    rc: int | None

    @property
    def base(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    @property
    def version(self) -> str:
        """The semantic version: the image tag and the bundle's version."""

        return self.base if self.rc is None else f"{self.base}-rc.{self.rc}"

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def python(self) -> str:
        """The PEP 440 form `__version__` must hold (`1.0.0rc1` for `v1.0.0-rc.1`)."""

        return self.base if self.rc is None else f"{self.base}rc{self.rc}"

    @property
    def line(self) -> str:
        return f"{self.major}.{self.minor}"

    @property
    def branch(self) -> str:
        return f"release/{self.line}"


def parse_tag(tag: str) -> Release | None:
    match = _TAG.fullmatch(tag)
    if match is None:
        return None
    rc = match["rc"]
    return Release(
        int(match["major"]),
        int(match["minor"]),
        int(match["patch"]),
        None if rc is None else int(rc),
    )


def parse_python_version(version: str) -> Release | None:
    match = _PYTHON_VERSION.fullmatch(version)
    if match is None:
        return None
    rc = match["rc"]
    return Release(
        int(match["major"]),
        int(match["minor"]),
        int(match["patch"]),
        None if rc is None else int(rc),
    )


def rehearsal_version(found: str) -> str | None:
    """The release version a dry run of a checkout rehearses, if it has one.

    A release or candidate rehearses itself. `main` carries the next minor's
    development version (ADR-0116), `X.Y.Z.devN`, which rehearses as that
    version's first candidate, `X.Y.Z-rc.1`, so the bundle and every name a
    release uses stay valid. The image's labels still carry the checkout's own
    version and commit.
    """

    release = parse_python_version(found)
    if release is not None:
        return release.version
    development = _DEVELOPMENT_VERSION.fullmatch(found)
    if development is not None:
        return f"{development['base']}-rc.1"
    return None


def source_version(root: Path) -> str:
    """`__version__` as the checkout spells it, read without importing the package."""

    match = _VERSION_ASSIGNMENT.search(
        (root / VERSION_FILE).read_text(encoding="utf-8")
    )
    if match is None:
        raise SystemExit(f"{VERSION_FILE}: no __version__ assignment")
    return match[1]


def changelog_section(text: str, version: str) -> str | None:
    """The body of the `## <version>` section, or None when there is none.

    A heading may carry a title after the version (`## 1.0.0 — First release`).
    The section ends at the next `## ` heading.
    """

    heading = re.compile(rf"^## {re.escape(version)}(?: .*)?$", re.MULTILINE)
    match = heading.search(text)
    if match is None:
        return None
    rest = text[match.end() :]
    following = re.search(r"^## ", rest, re.MULTILINE)
    body = rest if following is None else rest[: following.start()]
    return body.strip("\n") + "\n"


# --- facts ----------------------------------------------------------------


@dataclass(frozen=True)
class GitFacts:
    annotated: bool
    on_release_branch: bool
    # Every `vX.Y.*-rc.N` tag of the release's minor, oldest first.
    line_candidates: tuple[str, ...]
    # The paths the commit changes since each candidate it could promote:
    # the minor's newest, and the newest of its own version.
    changed_since: Mapping[str, tuple[str, ...] | None]
    commit_time: int
    # Why each candidate it could promote would itself be refused: a
    # candidate must be an annotated tag on the release branch whose
    # `__version__` is its own, as the one being built must, or it cannot
    # stand for the final.
    candidate_problems: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class GitHubFacts:
    gate_passed: bool | None
    registry_tags: frozenset[str] | None
    # Tags of the published Releases of the release's minor; None if unread.
    published_line: frozenset[str] | None
    # The tags of those that are finals.
    published_finals: frozenset[str] | None
    problems: tuple[str, ...] = ()


Fetch = Callable[[str], tuple[int, object]]


def _git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ("git", *arguments),
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def _candidate_order(tag: str) -> tuple[int, int]:
    release = parse_tag(tag)
    if release is None or release.rc is None:
        return (-1, -1)
    return (release.patch, release.rc)


def promoted_candidates(
    release: Release, line_candidates: Sequence[str]
) -> tuple[str, str | None]:
    """The minor's newest candidate, and this version's own newest, if any."""

    own = [tag for tag in line_candidates if tag.startswith(f"v{release.base}-rc.")]
    return (line_candidates[-1] if line_candidates else "", own[-1] if own else None)


def _version_at(root: Path, revision: str) -> str | None:
    """`__version__` as `revision` spells it, or None if it cannot be read."""

    shown = _git(root, "show", f"{revision}:{VERSION_FILE.as_posix()}")
    if shown.returncode != 0:
        return None
    match = _VERSION_ASSIGNMENT.search(shown.stdout)
    return None if match is None else match[1]


def _annotated(root: Path, tag: str) -> bool:
    return _git(root, "cat-file", "-t", f"refs/tags/{tag}").stdout.strip() == "tag"


def _on_branch(root: Path, commit: str, release: Release) -> bool:
    ancestor = _git(
        root,
        "merge-base",
        "--is-ancestor",
        commit,
        f"refs/remotes/origin/{release.branch}",
    )
    return ancestor.returncode == 0


def git_facts(root: Path, release: Release, commit: str) -> GitFacts:
    listed = _git(root, "tag", "--list", f"v{release.line}.*-rc.*").stdout.split()
    candidates = tuple(
        sorted(
            (
                tag
                for tag in listed
                if (found := parse_tag(tag)) is not None
                and found.rc is not None
                and found.line == release.line
            ),
            key=_candidate_order,
        )
    )
    changed: dict[str, tuple[str, ...] | None] = {}
    problems: dict[str, tuple[str, ...]] = {}
    if release.rc is None:
        newest, own = promoted_candidates(release, candidates)
        for candidate in {newest, own} - {"", None}:
            assert candidate is not None
            diff = _git(root, "diff", "--name-only", f"refs/tags/{candidate}", commit)
            changed[candidate] = (
                tuple(sorted(diff.stdout.split())) if diff.returncode == 0 else None
            )
            unfit: list[str] = []
            if not _annotated(root, candidate):
                unfit.append("is not an annotated tag")
            if not _on_branch(root, f"refs/tags/{candidate}^{{commit}}", release):
                unfit.append(f"is not on {release.branch}")
            expected = parse_tag(candidate)
            assert expected is not None
            spelled = _version_at(root, f"refs/tags/{candidate}")
            if spelled != expected.python:
                unfit.append(
                    f"has __version__ {spelled!r}, not {expected.python!r}"
                    if spelled is not None
                    else "has no readable __version__"
                )
            problems[candidate] = tuple(unfit)
    shown = _git(root, "show", "-s", "--format=%ct", commit)
    if shown.returncode != 0:
        raise SystemExit(f"cannot read commit {commit}: {shown.stderr.strip()}")
    return GitFacts(
        annotated=_annotated(root, release.tag),
        on_release_branch=_on_branch(root, commit, release),
        line_candidates=candidates,
        changed_since=changed,
        commit_time=int(shown.stdout.strip()),
        candidate_problems=problems,
    )


def github_fetcher(api: str, token: str) -> Fetch:
    """GET one GitHub REST path; return the status and the decoded JSON body."""

    def fetch(path: str) -> tuple[int, object]:
        request = urllib.request.Request(
            api.rstrip("/") + path,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as error:
            return error.code, None

    return fetch


def _registry_tags(fetch: Fetch, owner: str, package: str) -> frozenset[str] | None:
    """Every tag the container package holds, or None when it could not be read.

    A package that does not exist yet answers 404 and holds no tag. The
    registry itself cannot say that: GHCR answers 403 for a repository that
    does not exist, the same as for one this token may not read. GitHub also
    answers 404 for a private package the token cannot see; the published
    Release refusal still covers that version.
    """

    tags: set[str] = set()
    quoted = urllib.parse.quote(package, safe="")
    for page in range(1, 51):
        status, body = fetch(
            f"/users/{owner}/packages/container/{quoted}/versions"
            f"?per_page=100&page={page}"
        )
        if status == 404 and page == 1:
            return frozenset()
        if status != 200 or not isinstance(body, list):
            return None
        for version in body:
            metadata = version.get("metadata", {}) if isinstance(version, dict) else {}
            container = (
                metadata.get("container", {}) if isinstance(metadata, dict) else {}
            )
            found = container.get("tags", []) if isinstance(container, dict) else []
            tags.update(tag for tag in found if isinstance(tag, str))
        if len(body) < 100:
            return frozenset(tags)
    return None


def github_facts(
    fetch: Fetch, repository: str, release: Release, commit: str
) -> GitHubFacts:
    problems: list[str] = []
    status, body = fetch(
        f"/repos/{repository}/actions/workflows/{GATE_WORKFLOW}/runs"
        f"?head_sha={commit}&event=push&status=success&per_page=1"
    )
    gate: bool | None = None
    if status == 200 and isinstance(body, dict):
        gate = int(body.get("total_count", 0)) > 0
    else:
        problems.append(f"could not read the public gate's runs (HTTP {status})")
    owner, _, name = IMAGE.removeprefix("ghcr.io/").partition("/")
    registry = _registry_tags(fetch, owner, name)
    if registry is None:
        problems.append("could not read the container package's tags")
    line, finals = _published_line(fetch, repository, release)
    if line is None:
        problems.append("could not list the published Releases")
    return GitHubFacts(gate, registry, line, finals, tuple(problems))


def _published_line(
    fetch: Fetch, repository: str, release: Release
) -> tuple[frozenset[str] | None, frozenset[str] | None]:
    """The published Releases of the release's minor, and which are finals."""

    line: set[str] = set()
    finals: set[str] = set()
    for page in range(1, 51):
        status, body = fetch(f"/repos/{repository}/releases?per_page=100&page={page}")
        if status != 200 or not isinstance(body, list):
            return None, None
        for item in body:
            if not isinstance(item, dict) or item.get("draft", True):
                continue
            found = parse_tag(str(item.get("tag_name", "")))
            if found is None or found.line != release.line:
                continue
            line.add(found.tag)
            if found.rc is None:
                finals.add(found.tag)
        if len(body) < 100:
            return frozenset(line), frozenset(finals)
    return None, None


# --- decisions ------------------------------------------------------------


@dataclass(frozen=True)
class Facts:
    tag: str
    release: Release | None
    source_version: str
    changelog_has_section: bool
    git: GitFacts | None
    github: GitHubFacts | None
    # Each family's `prices_checked` day in the release's price table.
    prices_checked: tuple[str, ...] = ()


def price_table() -> Path:
    """The lab price table a release ships, relative to the checkout."""
    from mechanical_librarian.application.reviewer_model_families import (  # noqa: PLC0415
        REVIEWER_MODEL_FAMILIES_SCHEMA,
    )

    resources = Path("src") / "mechanical_librarian" / "resources"
    return resources / f"{REVIEWER_MODEL_FAMILIES_SCHEMA}.json"


def prices_checked(root: Path) -> tuple[str, ...]:
    """The days the price table's families were checked, oldest first."""

    table = json.loads((root / price_table()).read_text(encoding="utf-8"))
    return tuple(sorted({family["prices_checked"] for family in table["families"]}))


def _stale_prices(checked: tuple[str, ...], commit_time: int) -> str | None:
    if not checked:
        return None
    oldest = datetime.strptime(checked[0], "%Y-%m-%d").replace(tzinfo=UTC)
    tagged = datetime.fromtimestamp(commit_time, UTC)
    if checked[-1] > tagged.strftime("%Y-%m-%d"):
        return (
            f"the reviewer price table was checked on {checked[-1]}, after the"
            " tagged commit"
        )
    if (tagged - oldest).days <= PRICE_TABLE_DAYS:
        return None
    return (
        f"the reviewer price table was checked on {checked[0]}, more than"
        f" {PRICE_TABLE_DAYS} days before the tagged commit"
    )


def refusals(facts: Facts) -> tuple[str, ...]:
    """Every reason ADR-0116 decision 6 gives for not releasing this commit."""

    release = facts.release
    if release is None:
        return (f"{facts.tag!r} is not vX.Y.Z or vX.Y.Z-rc.N",)
    found: list[str] = []
    git = facts.git
    if git is not None:
        if not git.annotated:
            found.append(f"{release.tag} is not an annotated tag")
        if not git.on_release_branch:
            found.append(f"the tagged commit is not on {release.branch}")
        if release.rc is None:
            found.extend(_promotion_refusals(release, git, facts.github))
        stale = _stale_prices(facts.prices_checked, git.commit_time)
        if stale is not None:
            found.append(stale)
    if facts.source_version != release.python:
        found.append(f"__version__ is {facts.source_version!r}, not {release.python!r}")
    if not facts.changelog_has_section:
        found.append(f"CHANGELOG.md has no '## {release.base}' section")
    github = facts.github
    if github is None:
        found.append("GitHub was not asked (no token), so its checks did not run")
    else:
        found.extend(github.problems)
        if github.gate_passed is False:
            found.append("the public gate has not passed on a push of this commit")
        if github.registry_tags is not None and release.version in github.registry_tags:
            found.append(f"{IMAGE}:{release.version} already exists")
        if github.published_line is not None and release.tag in github.published_line:
            found.append(f"a published Release for {release.tag} already exists")
    return tuple(found)


def _promotion_refusals(
    release: Release, git: GitFacts, github: GitHubFacts | None
) -> tuple[str, ...]:
    """ADR-0116 decision 5 for a final.

    A minor's first published final (`vX.Y.0`, or a patch replacing an
    unpublished one) promotes the minor's newest candidate and needs one. A
    later patch promotes its own newest candidate when it has one, and may
    have none.
    """

    if github is None or github.published_finals is None:
        first = release.patch == 0
    else:
        first = not (github.published_finals - {release.tag})
    newest, own = promoted_candidates(release, git.line_candidates)
    if first:
        if not newest:
            return (
                f"{release.tag} has no candidate of {release.line} (v{release.line}.Z-rc.N)",
            )
        promoted = newest
    elif own is None:
        return ()
    else:
        promoted = own
    unfit = tuple(
        f"{promoted}, the candidate it promotes, {problem}"
        for problem in git.candidate_problems.get(promoted, ())
    )
    if unfit:
        return unfit
    changed = git.changed_since.get(promoted)
    if changed is None:
        return (f"cannot compare with {promoted}",)
    extra = sorted(set(changed) - PROMOTION_PATHS)
    if extra:
        return (
            f"changes since {promoted} beyond the version and changelog: {', '.join(extra)}",
        )
    return ()


def document_versions() -> tuple[str, ...]:
    """Every document version the compatibility page names, from the code."""

    try:
        from scripts import compatibility_versions  # noqa: PLC0415
    except ImportError:  # pragma: no cover - direct `python scripts/...` execution
        import compatibility_versions  # type: ignore[no-redef,import-not-found]  # noqa: PLC0415  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

    return tuple(compatibility_versions.current_versions())


def stored_versions() -> tuple[int, int]:
    from mechanical_librarian.adapters.persistence.schema import (  # noqa: PLC0415
        DERIVED_VERSION,
        LEDGER_FORMAT_VERSION,
    )

    return LEDGER_FORMAT_VERSION, DERIVED_VERSION


def image_labels(
    version: str,
    source: str,
    commit: str,
    commit_time: int,
    documents: Sequence[str],
    ledger_format: int,
    derived_version: int,
) -> tuple[tuple[str, str], ...]:
    """The OCI labels release engineering requires, in a fixed order.

    `created` is the commit's time, which is also the build's
    `SOURCE_DATE_EPOCH`, so two builds of one commit label the same instant.
    """

    created = datetime.fromtimestamp(commit_time, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        ("org.opencontainers.image.title", "Mechanical Librarian"),
        ("org.opencontainers.image.version", version),
        ("org.opencontainers.image.revision", commit),
        ("org.opencontainers.image.created", created),
        ("org.opencontainers.image.licenses", LICENCE),
        ("org.opencontainers.image.source", SOURCE),
        (f"{LABEL_PREFIX}.source-version", source),
        (f"{LABEL_PREFIX}.ledger-format", str(ledger_format)),
        (f"{LABEL_PREFIX}.derived-version", str(derived_version)),
        (f"{LABEL_PREFIX}.document-versions", ",".join(documents)),
    )


@dataclass(frozen=True)
class Plan:
    mode: str
    version: str
    tag: str
    prerelease: bool
    publish: bool
    refusals: tuple[str, ...]
    labels: tuple[tuple[str, str], ...]
    source_date_epoch: int
    notes: dict[str, str] = field(default_factory=dict)


def decide_mode(event: str, ref: str, repository: str, publish_variable: str) -> str:
    """`publish` only for a pushed `v*` tag in the product repository with the
    maintainer's variable set; every other run is a dry run."""

    if (
        event == "push"
        and ref.startswith("refs/tags/v")
        and repository == SOURCE.removeprefix("https://github.com/")
        and publish_variable == "true"
    ):
        return "publish"
    return "dry-run"


def _github_output(path: Path, values: Mapping[str, str]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for name, value in values.items():
            stream.write(f"{name}={value}\n")


def prepare(arguments: argparse.Namespace) -> int:
    root = Path(arguments.root)
    event, ref = arguments.event, arguments.ref
    found_version = source_version(root)
    if event == "push" and ref.startswith("refs/tags/"):
        tag = ref.removeprefix("refs/tags/")
        release = parse_tag(tag)
    else:
        # A run by hand rehearses the release the checkout's own version names.
        release = parse_python_version(found_version)
        tag = release.tag if release is not None else f"v{found_version}"
    mode = decide_mode(event, ref, arguments.repository, arguments.publish_variable)
    resolved = _git(root, "rev-parse", "--verify", f"{arguments.commit}^{{commit}}")
    if resolved.returncode != 0:
        raise SystemExit(
            f"cannot resolve {arguments.commit}: {resolved.stderr.strip()}"
        )
    commit = resolved.stdout.strip()
    git = None if release is None else git_facts(root, release, commit)
    github = None
    if release is not None and arguments.github_token:
        fetch = github_fetcher(arguments.github_api, arguments.github_token)
        github = github_facts(fetch, arguments.repository, release, commit)
    changelog_path = root / CHANGELOG
    text = changelog_path.read_text(encoding="utf-8") if changelog_path.exists() else ""
    facts = Facts(
        tag=tag,
        release=release,
        source_version=found_version,
        changelog_has_section=(
            release is not None and changelog_section(text, release.base) is not None
        ),
        git=git,
        github=github,
        prices_checked=prices_checked(root),
    )
    found = refusals(facts)
    commit_time = (
        git.commit_time
        if git is not None
        else int(_git(root, "show", "-s", "--format=%ct", commit).stdout.strip())
    )
    if release is not None:
        version = release.version
    else:
        rehearsed = rehearsal_version(found_version)
        if rehearsed is None:
            raise SystemExit(
                f"__version__ {found_version!r} is not a release, a candidate or a"
                " development version, so there is nothing to rehearse"
            )
        version = rehearsed
    ledger_format, derived_version = stored_versions()
    plan = Plan(
        mode=mode,
        version=version,
        tag=tag,
        prerelease=release is None or release.rc is not None,
        publish=mode == "publish" and not found,
        refusals=found,
        labels=image_labels(
            version,
            found_version,
            commit,
            commit_time,
            document_versions(),
            ledger_format,
            derived_version,
        ),
        source_date_epoch=commit_time,
    )
    document = {
        "mode": plan.mode,
        "version": plan.version,
        "tag": plan.tag,
        "prerelease": plan.prerelease,
        "publish": plan.publish,
        "refusals": list(plan.refusals),
        "labels": dict(plan.labels),
        "source_date_epoch": plan.source_date_epoch,
        "commit": commit,
        "source_version": found_version,
    }
    Path(arguments.output).write_text(json.dumps(document, indent=2) + "\n", "utf-8")
    if arguments.github_output:
        _github_output(
            Path(arguments.github_output),
            {
                "version": plan.version,
                "tag": plan.tag,
                "prerelease": str(plan.prerelease).lower(),
                "publish": str(plan.publish).lower(),
                "source-date-epoch": str(plan.source_date_epoch),
            },
        )
    for refusal in plan.refusals:
        print(f"refused: {refusal}")
    if mode == "publish" and found:
        print("this tag is not released: every refusal above must be fixed first")
        return 1
    print(
        f"{plan.mode}: {plan.tag} ({plan.version}), publish={str(plan.publish).lower()}"
    )
    return 0


def scan_summary(arguments: argparse.Namespace) -> int:
    document = json.loads(Path(arguments.scan).read_text(encoding="utf-8"))
    results = document.get("results", []) if isinstance(document, dict) else []
    packages = 0
    vulnerable = 0
    identifiers: set[str] = set()
    for result in results:
        for entry in result.get("packages", []):
            packages += 1
            found = entry.get("vulnerabilities") or []
            if found:
                vulnerable += 1
            identifiers.update(item.get("id", "") for item in found)
    identifiers.discard("")
    line = (
        f"Image scan: {packages} packages, {vulnerable} with known vulnerabilities,"
        f" {len(identifiers)} distinct advisories."
    )
    print(line)
    if arguments.summary:
        with Path(arguments.summary).open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
    if packages == 0:
        print("the scan read no package from the image, so it proves nothing")
        return 1
    return 0


def changelog(arguments: argparse.Namespace) -> int:
    release = parse_tag(arguments.tag)
    if release is None:
        print(f"{arguments.tag!r} is not a release tag")
        return 1
    text = (Path(arguments.root) / CHANGELOG).read_text(encoding="utf-8")
    section = changelog_section(text, release.base)
    if section is None:
        print(f"CHANGELOG.md has no '## {release.base}' section")
        return 1
    sys.stdout.write(section)
    return 0


def draft_free(arguments: argparse.Namespace) -> int:
    fetch = github_fetcher(arguments.github_api, arguments.github_token)
    for page in range(1, 11):
        status, body = fetch(
            f"/repos/{arguments.repository}/releases?per_page=100&page={page}"
        )
        if status != 200 or not isinstance(body, list):
            print(f"could not list Releases (HTTP {status})")
            return 1
        if any(
            isinstance(item, dict) and item.get("tag_name") == arguments.tag
            for item in body
        ):
            print(
                f"a Release for {arguments.tag} already exists; delete its draft to re-run"
            )
            return 1
        if len(body) < 100:
            return 0
    print("too many Releases to check")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    environment = os.environ

    found = commands.add_parser("prepare")
    found.add_argument("--root", default=".")
    found.add_argument("--event", default=environment.get("GITHUB_EVENT_NAME", ""))
    found.add_argument("--ref", default=environment.get("GITHUB_REF", ""))
    found.add_argument("--commit", default=environment.get("GITHUB_SHA", "HEAD"))
    found.add_argument("--repository", default=environment.get("GITHUB_REPOSITORY", ""))
    found.add_argument("--publish-variable", default="")
    found.add_argument(
        "--github-api",
        default=environment.get("GITHUB_API_URL", "https://api.github.com"),
    )
    found.add_argument("--github-token", default=environment.get("GITHUB_TOKEN", ""))
    found.add_argument("--github-output", default=environment.get("GITHUB_OUTPUT", ""))
    found.add_argument("--output", required=True)
    found.set_defaults(handler=prepare)

    scan = commands.add_parser("scan-summary")
    scan.add_argument("--scan", required=True)
    scan.add_argument("--summary", default=environment.get("GITHUB_STEP_SUMMARY", ""))
    scan.set_defaults(handler=scan_summary)

    notes = commands.add_parser("changelog")
    notes.add_argument("--root", default=".")
    notes.add_argument("--tag", required=True)
    notes.set_defaults(handler=changelog)

    draft = commands.add_parser("draft-free")
    draft.add_argument("--tag", required=True)
    draft.add_argument("--repository", default=environment.get("GITHUB_REPOSITORY", ""))
    draft.add_argument(
        "--github-api",
        default=environment.get("GITHUB_API_URL", "https://api.github.com"),
    )
    draft.add_argument("--github-token", default=environment.get("GITHUB_TOKEN", ""))
    draft.set_defaults(handler=draft_free)

    arguments = parser.parse_args(argv)
    handler: Callable[[argparse.Namespace], int] = arguments.handler
    return handler(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
