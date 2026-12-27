"""What `.github/workflows/release.yml` may do, and when (ADR-0116 decision 6).

The workflow is the one place in the repository with write authority, so this
binds each scope to the jobs that publish, each publishing job to the
maintainer's variable and to this repository, and the build to a read-only job
that restores no cache. The script it runs has its own tests
(`test_release_checks.py`); the workflow-wide hardening floor (pinned actions,
withheld checkout credentials, the write-scope register) is
`test_security_scanning_contract.py`.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest
from scripts.check_fresh_install import IMAGE_NOTICES, RELEASE_MANIFEST_SIBLINGS

from tests.support.workflows import step_commands, workflow_steps

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
GATE = ROOT / ".github" / "workflows" / "public-gate.yml"
SOURCE = WORKFLOW.read_text(encoding="utf-8")
PRODUCT = "github.repository == 'atabbott/mechanical-librarian'"
VARIABLE = "vars.RELEASE_PUBLISH == 'true'"
IDENTITY = (
    "https://github.com/atabbott/mechanical-librarian/.github/workflows/"
    "release.yml@refs/tags/$TAG"
)
ISSUER = "--certificate-oidc-issuer https://token.actions.githubusercontent.com"


def jobs(source: str) -> dict[str, str]:
    """Each job's own text, keyed by its id."""

    body = source.split("\njobs:\n", 1)[1]
    found: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in body.splitlines():
        match = re.fullmatch(r"  ([a-z][a-z0-9-]*):", line)
        if match:
            current = found.setdefault(match[1], [])
            continue
        if current is not None:
            current.append(line)
    return {name: "\n".join(lines) for name, lines in found.items()}


JOBS = jobs(SOURCE)


def shell_commands(body: str) -> tuple[str, ...]:
    """A step's commands with backslash continuations joined into one."""

    joined: list[str] = []
    pending = ""
    for line in step_commands(body):
        if line.endswith("\\"):
            pending += line[:-1]
            continue
        joined.append(pending + line)
        pending = ""
    return tuple(joined)


def job_permissions(text: str) -> dict[str, str]:
    block = re.search(r"^    permissions:\n((?:      .*\n|\s*\n)+)", text + "\n", re.M)
    assert block is not None
    declared: dict[str, str] = {}
    for line in block[1].splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            scope, _, value = stripped.partition(":")
            declared[scope.strip()] = value.strip()
    return declared


def test_the_triggers_are_a_tag_a_published_release_and_by_hand() -> None:
    triggers = re.search(r"^on:\n((?:[ \t].*\n|\n)*)", SOURCE, re.M)
    assert triggers is not None
    block = triggers[1]
    assert block.startswith(
        '  push:\n    tags: ["v*"]\n  release:\n    types: [published]\n'
        "  workflow_dispatch:\n"
    )
    assert "pull_request" not in SOURCE
    assert "schedule:" not in SOURCE
    assert "branches:" not in SOURCE
    assert "options: [dry-run, move-latest]\n        default: dry-run\n" in block
    assert len(re.findall(r"^[\"']?on[\"']?\s*:", SOURCE, re.M)) == 1


def test_no_running_run_is_ever_cancelled() -> None:
    # Keyed by kind as well as ref, so a rollback never queues behind a dry
    # run of the same branch.
    assert (
        "  group: release-${{ github.event_name }}-${{ inputs.action || 'tag' }}"
        "-${{ github.ref }}\n  cancel-in-progress: false\n"
    ) in SOURCE
    assert "cancel-in-progress: true" not in SOURCE


def test_no_tool_is_restored_from_the_actions_cache() -> None:
    # The Actions cache is written by every workflow on `main`; a binary
    # restored from it would run with the release jobs' credentials.
    setups = re.findall(
        r"uses: docker/setup-buildx-action@[0-9a-f]{40} # v[0-9.]+\n"
        r"((?:        .*\n)+)",
        SOURCE,
    )
    assert len(setups) == len(JOBS)
    for block in setups:
        assert "          version: v0.39.1\n" in block
        assert "          cache-binary: false\n" in block
    assert SOURCE.count("uses: docker/setup-buildx-action@") == len(JOBS)


def test_the_jobs_are_exactly_build_and_the_four_that_publish() -> None:
    assert list(JOBS) == ["build", "publish", "tag", "latest", "move-latest"]


@pytest.mark.parametrize(
    ("job", "expected"),
    (
        ("build", {"contents": "read", "actions": "read", "packages": "read"}),
        (
            "publish",
            {
                "contents": "write",
                "packages": "write",
                "id-token": "write",
                "attestations": "write",
            },
        ),
        ("tag", {"contents": "read", "packages": "write"}),
        ("latest", {"contents": "read", "packages": "write"}),
        ("move-latest", {"contents": "read", "packages": "write"}),
    ),
    ids=("build", "publish", "tag", "latest", "move_latest"),
)
def test_each_job_holds_exactly_its_own_scopes(
    job: str, expected: dict[str, str]
) -> None:
    assert job_permissions(JOBS[job]) == expected


@pytest.mark.parametrize(
    "job",
    ("publish", "tag", "latest", "move-latest"),
    ids=("publish", "tag", "latest", "move_latest"),
)
def test_every_job_that_writes_needs_this_repository_and_the_variable(job: str) -> None:
    condition = re.search(r"^    if: >-\n((?:      .*\n)+)", JOBS[job] + "\n", re.M)
    assert condition is not None
    assert PRODUCT in condition[1]
    assert VARIABLE in condition[1]
    # No clause may be joined with `||`, which would let one alone pass.
    assert "||" not in condition[1]
    # The `release` environment is where the maintainer can require approval.
    assert "    environment: release\n" in JOBS[job]


@pytest.mark.parametrize(
    ("job", "clauses"),
    (
        ("tag", ("github.event_name == 'release'",)),
        (
            "latest",
            (
                "github.event_name == 'release'",
                "needs.tag.outputs.final == 'true'",
            ),
        ),
        (
            "move-latest",
            (
                "github.event_name == 'workflow_dispatch'",
                "inputs.action == 'move-latest'",
            ),
        ),
    ),
    ids=("tag", "latest", "move_latest"),
)
def test_each_registry_job_runs_only_for_its_own_event(
    job: str, clauses: tuple[str, ...]
) -> None:
    condition = re.search(r"^    if: >-\n((?:      .*\n)+)", JOBS[job] + "\n", re.M)
    assert condition is not None
    for clause in clauses:
        assert clause in condition[1]


def test_publishing_needs_a_pushed_tag_and_a_build_without_refusals() -> None:
    condition = re.search(
        r"^    if: >-\n((?:      .*\n)+)", JOBS["publish"] + "\n", re.M
    )
    assert condition is not None
    assert "needs.build.outputs.publish == 'true'" in condition[1]
    assert "github.event_name == 'push'" in condition[1]
    assert "startsWith(github.ref, 'refs/tags/v')" in condition[1]
    assert "    needs: build\n" in JOBS["publish"]


def test_every_step_fails_on_a_failure_anywhere_in_a_pipeline() -> None:
    assert "\ndefaults:\n  run:\n    shell: bash\n" in SOURCE
    assert "    shell:" not in SOURCE.split("\njobs:\n", 1)[1]


def test_an_empty_scan_counts_only_when_osv_answered() -> None:
    # osv-scanner reports nothing when it cannot reach OSV.
    names = [name for name, _ in workflow_steps("jobs:\n  build:\n" + JOBS["build"])]
    scan = names.index("Scan the image")
    check = names.index("Check the scan's advisory lookup answered")
    assert scan < check < names.index("Summarise the scan")
    assert "https://api.osv.dev/v1/query" in JOBS["build"]


def test_the_build_runs_for_a_tag_or_a_dry_run_by_hand_only() -> None:
    assert (
        JOBS["build"]
        .lstrip("\n")
        .startswith(
            "    if: github.event_name == 'push' || inputs.action == 'dry-run'\n"
        )
    )


def test_the_build_restores_no_cache_and_builds_one_platform() -> None:
    build = JOBS["build"]
    assert "cache-from" not in SOURCE
    assert "cache-to" not in SOURCE
    assert "save-cache" not in SOURCE
    assert "enable-cache: false" in build
    (image,) = [
        body
        for name, body in workflow_steps(SOURCE)
        if name == "Build the release image"
    ]
    assert SOURCE.count("buildx build ") == 1
    assert "build-push-action" not in SOURCE
    assert image.count(" --no-cache ") == 1
    assert re.findall(r"--platform (\S+)", SOURCE) == ["linux/amd64"]
    assert "--provenance=false" in image
    assert "--sbom=false" in image
    assert '"${labels[@]}" ' in image
    assert "SOURCE_DATE_EPOCH: " in image
    assert image.count("rewrite-timestamp=true") == 2
    assert " --push" not in SOURCE
    assert " --load" not in SOURCE
    # The archive's own digest is held against the one Buildx reported.
    assert """test "$digest" = "$(jq -r '."containerimage.digest"'""" in build


def test_no_build_metadata_travels_through_an_environment_variable() -> None:
    """Linux refuses a variable over 128 KiB, and the provenance is larger."""
    assert "outputs.metadata" not in SOURCE
    assert '--metadata-file "$RUNNER_TEMP/build-metadata.json"' in JOBS["build"]


def test_the_build_signs_in_nowhere_and_signs_only_offline() -> None:
    build = JOBS["build"]
    assert "login-action" not in build
    assert "docker login" not in SOURCE
    commands = [
        command
        for _, body in workflow_steps("jobs:\n  build:\n" + build)
        for command in shell_commands(body)
    ]
    signing = [
        command
        for command in commands
        if re.match(r"cosign (sign|verify)(-blob)? ", command)
    ]
    assert len(signing) == 4
    for command in signing:
        assert "--key " in command
        if command.startswith("cosign sign"):
            assert '--signing-config "$rehearsal/offline-signing.json"' in command
        else:
            assert "--insecure-ignore-tlog" in command
    # The rehearsal's every image reference is the runner's own registry.
    assert "target=localhost:5000/mechanical-librarian" in commands
    assert [c for c in commands if c.startswith("target=")] == [
        "target=localhost:5000/mechanical-librarian"
    ]
    for command in commands:
        if "imagetools" in command or re.match(r"cosign (sign|verify) ", command):
            assert '"$target' in command
            assert "$IMAGE" not in command


def test_publishing_pushes_by_digest_and_tags_only_once_released() -> None:
    publish = JOBS["publish"]
    assert '--tag "$IMAGE@$DIGEST"' in publish
    assert ":$VERSION" not in publish
    assert ":latest" not in publish
    # The version job writes the version tag only, so no wait for `latest`
    # can cost a release its own tag.
    tag = JOBS["tag"]
    assert '--tag "$IMAGE:$VERSION" "$IMAGE@$DIGEST"' in tag
    assert ":latest" not in tag
    # A version tag that already names another digest is never moved, and a
    # registry error reading it is not taken for an absent tag.
    assert 'elif ! grep -q ": not found$" "$RUNNER_TEMP/inspect.err"; then' in tag
    # The check runs before the write.
    assert tag.index('if [ "$existing" != "\\"$DIGEST\\"" ]; then') < tag.index(
        '--tag "$IMAGE:$VERSION" "$IMAGE@$DIGEST"'
    )
    assert 'inspect "$IMAGE:$VERSION"' in tag
    for job in ("latest", "move-latest"):
        assert '--tag "$IMAGE:latest" "$IMAGE@$DIGEST"' in JOBS[job]
        assert 'inspect "$IMAGE:latest"' in JOBS[job]


@pytest.mark.parametrize(
    "job", ("latest", "move-latest"), ids=("latest", "move_latest")
)
def test_every_move_of_latest_waits_its_turn_in_one_group(job: str) -> None:
    # One group across refs: two finals, or a final and a rollback, never
    # write `latest` at once, and none is cancelled to make way.
    assert (
        "    concurrency:\n      group: release-latest\n"
        "      cancel-in-progress: false\n"
    ) in JOBS[job]
    assert SOURCE.count("group: release-latest\n") == 2


def test_latest_moves_only_to_the_newest_published_final() -> None:
    # A patch to the previous line (ADR-0116 decision 10), or an older final
    # that finishes late, must not move owners back; only `move-latest`
    # points `latest` at an older final. The check runs inside the group.
    latest = JOBS["latest"]
    assert "    needs: tag\n" in latest
    assert "select(.draft == false and .prerelease == false) | .tag_name" in latest
    assert "| sort -V | tail -n 1" in latest
    # The list is fetched on its own line, so a failed call stops the step
    # instead of leaving this tag as the only final it knows of.
    assert 'published="$(\n            gh api --paginate' in latest
    assert "grep -E '^v[0-9]+\\.[0-9]+\\.[0-9]+$'" in latest
    assert 'if [ "$newest" = "$TAG" ]; then move=true; fi' in latest
    names = [name for name, _ in workflow_steps("jobs:\n  latest:\n" + latest)]
    assert names[0] == "Check this is the newest published final"
    for name, body in workflow_steps("jobs:\n  latest:\n" + latest)[1:]:
        assert "if: steps.newest.outputs.move == 'true'" in body, name


def test_publishing_signs_keylessly_and_tagging_checks_that_signature() -> None:
    publish = JOBS["publish"]
    assert 'run: cosign sign --yes "$IMAGE@$DIGEST"' in publish
    assert (
        "cosign sign-blob --yes --bundle SHA256SUMS.sigstore.json SHA256SUMS" in publish
    )
    assert "--key" not in publish
    assert publish.count("uses: actions/attest@") == 3
    assert publish.count("push-to-registry: true") == 2
    assert "sbom-path: ${{ runner.temp }}/release/sbom.spdx.json" in publish
    assert "sha256sum --check --strict SHA256SUMS" in publish
    tag = JOBS["tag"]
    assert f'--certificate-identity "{IDENTITY}"' in tag
    assert ISSUER in tag
    move = JOBS["move-latest"]
    assert f'--certificate-identity "{IDENTITY.replace("$TAG", "v$VERSION")}"' in move
    assert ISSUER in move
    # Only a tag push of this repository's own workflow file signs.
    for job in (tag, move):
        assert (
            "--certificate-github-workflow-repository atabbott/mechanical-librarian\n"
            "          --certificate-github-workflow-trigger push\n"
        ) in job
    # Only a published final: not a draft, not a candidate.
    assert "--jq '[.draft, .prerelease] | tostring')\" = '[false,false]'" in move
    assert "(-rc" not in move
    # The signing identity is this file itself, so no reusable workflow signs.
    assert "workflow_call" not in SOURCE
    assert not re.search(r"^\s+uses: \./", SOURCE, re.M)


def test_the_release_opens_only_a_draft() -> None:
    (body,) = [
        body
        for name, body in workflow_steps(SOURCE)
        if name == "Open the draft Release"
    ]
    commands = shell_commands(body)
    assert any(
        command.startswith("flags=(--draft --verify-tag") for command in commands
    )
    assert 'gh release create "$TAG" "${flags[@]}" "${files[@]}"' in commands
    # It runs outside the checkout, where gh cannot find the repository itself.
    assert "GH_REPO: ${{ github.repository }}" in body


def test_every_gh_command_names_its_repository() -> None:
    # gh reads the repository from git, and these steps run outside a checkout
    # or before one; GITHUB_REPOSITORY alone does not tell it.
    for name, body in workflow_steps(SOURCE):
        for command in shell_commands(body):
            if re.search(r"(^|[\s($])gh (release|api) ", command):
                assert (
                    '--repo "$REPOSITORY"' in command
                    or "repos/$REPOSITORY/" in command
                    or "GH_REPO: ${{ github.repository }}" in body
                ), (name, command)
    assert "--latest" not in SOURCE
    assert "gh release edit" not in SOURCE


def test_no_expression_is_expanded_inside_a_shell_command() -> None:
    # Values reach the shell through `env:`, never by text substitution, so a
    # tag name or input cannot become a command.
    for name, body in workflow_steps(SOURCE):
        for command in step_commands(body):
            assert "${{" not in command, (name, command)


def test_the_scanner_is_the_gates_and_reads_its_register() -> None:
    pin = r"ghcr\.io/google/osv-scanner:v[0-9.]+@sha256:[0-9a-f]{64}"
    (release,) = re.findall(pin, SOURCE)
    assert set(re.findall(pin, GATE.read_text(encoding="utf-8"))) == {release}
    assert "--config=osv-scanner.toml" in SOURCE
    assert 'if [ "$status" -ne 0 ] && [ "$status" -ne 1 ]; then' in SOURCE
    assert "scripts/release_checks.py scan-summary --scan" in SOURCE


@pytest.mark.parametrize(
    "pattern",
    (
        r'python-version: "([0-9.]+)"',
        r'\n          version: "([0-9.]+)"',
        r"version: (v[0-9.]+)\n",
    ),
    ids=("python", "uv", "buildx"),
)
def test_the_toolchain_pins_are_the_gates(pattern: str) -> None:
    ours = set(re.findall(pattern, SOURCE))
    assert len(ours) == 1
    assert ours <= set(re.findall(pattern, GATE.read_text(encoding="utf-8")))


def test_every_image_the_workflow_runs_is_pinned_by_digest() -> None:
    images = re.findall(
        r"(?:ghcr\.io|docker\.io)/[a-z0-9./-]+:[^\s@]+(@sha256:[0-9a-f]{64})?", SOURCE
    )
    assert len(images) == 3
    assert all(digest for digest in images)


def test_every_run_builds_the_bundle_as_its_script_asks() -> None:
    (body,) = [
        body
        for name, body in workflow_steps(SOURCE)
        if name == "Build the release bundle"
    ]
    script = (ROOT / "scripts" / "assemble_release_bundle.py").read_text("utf-8")
    # Every option of the script is required, so a new one must be passed here.
    options = re.findall(r'parser\.add_argument\(\s*"(--[a-z-]+)"', script)
    assert script.count("required=True") == len(options) > 0
    given = body[body.index("scripts/assemble_release_bundle.py") :]
    assert sorted(re.findall(r" (--[a-z-]+) ", given)) == sorted(options)
    # The notices come out of the image this run built, not from a registry.
    assert 'docker load --input "$RUNNER_TEMP/image.docker.tar"' in body
    assert "--pull never" in body
    assert f"release-image:{IMAGE_NOTICES} " in body
    # The versioned archive is checksummed by name, and publishing refuses to
    # sign or draft without it.
    (sums,) = [
        body for name, body in workflow_steps(SOURCE) if name == "Write the checksums"
    ]
    assert '"mechanical-librarian-$VERSION-bundle.tar.gz" > SHA256SUMS' in sums
    assert "*-bundle" not in SOURCE
    publish = JOBS["publish"]
    assert (
        'grep -Eq "^[0-9a-f]{64}  mechanical-librarian-$VERSION-bundle\\.tar\\.gz\\$"'
        " SHA256SUMS"
    ) in publish
    assert publish.index("mechanical-librarian-$VERSION-bundle") < publish.index(
        "cosign sign"
    )
    assert '"mechanical-librarian-$VERSION-bundle.tar.gz")' in publish


FFMPEG_ARCHIVE = b"an FFmpeg release"


@pytest.mark.parametrize(
    ("sha256", "passes", "output"),
    [
        pytest.param(
            hashlib.sha256(FFMPEG_ARCHIVE).hexdigest(),
            True,
            "archive=ffmpeg-9.9.9.tar.xz\n",
            id="the-archive-the-image-is-built-from",
        ),
        pytest.param("0" * 64, False, "", id="another-file"),
    ],
)
def test_the_ffmpeg_source_step_accepts_only_the_pinned_archive(
    tmp_path: Path, sha256: str, passes: bool, output: str
) -> None:
    (step,) = [
        body for name, body in workflow_steps(SOURCE) if name == "Add the FFmpeg source"
    ]
    # Run the step as written, with a stand-in for the download alone.
    script = textwrap.dedent(step[step.index("run: |\n") + len("run: |\n") :])
    tools, workspace, release = (
        tmp_path / name for name in ("tools", "workspace", "release")
    )
    for folder in (tools, workspace, release):
        folder.mkdir()
    (tools / "curl").write_text(
        "#!/bin/sh\n"
        'echo "$@" > "$CALLED"\n'
        'while [ "$1" != --output ]; do shift; done\n'
        f"printf %s '{FFMPEG_ARCHIVE.decode()}' > \"$2\"\n"
    )
    (tools / "curl").chmod(0o755)
    (workspace / "Dockerfile").write_text(
        f"ARG FFMPEG_VERSION=9.9.9\nARG FFMPEG_SHA256={sha256}\n"
    )
    written = tmp_path / "output"
    written.touch()
    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=release,
        env={
            "PATH": f"{tools}:{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(workspace),
            "GITHUB_OUTPUT": str(written),
            "CALLED": str(tmp_path / "called"),
        },
        capture_output=True,
        check=False,
    )
    assert (completed.returncode == 0) is passes
    assert written.read_text() == output
    # Either way it was this archive that was fetched, under its own name.
    called = (tmp_path / "called").read_text()
    assert "https://ffmpeg.org/releases/ffmpeg-9.9.9.tar.xz" in called
    assert (release / "ffmpeg-9.9.9.tar.xz").read_bytes() == FFMPEG_ARCHIVE


@pytest.mark.parametrize(
    "pin",
    [r"^ARG FFMPEG_VERSION=[0-9.]+$", r"^ARG FFMPEG_SHA256=[0-9a-f]{64}$"],
    ids=["version", "sha256"],
)
def test_the_dockerfile_names_each_ffmpeg_pin_once_as_the_step_reads_it(
    pin: str,
) -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert len(re.findall(pin, dockerfile, re.MULTILINE)) == 1


def test_the_ffmpeg_source_is_checksummed_and_attached() -> None:
    (sums,) = [
        body for name, body in workflow_steps(SOURCE) if name == "Write the checksums"
    ]
    assert '"$FFMPEG_SOURCE" "mechanical-librarian-$VERSION-bundle' in sums
    publish = JOBS["publish"]
    required = 'grep -Eq "^[0-9a-f]{64}  ${FFMPEG_SOURCE:?}\\$" SHA256SUMS'
    assert publish.index(required) < publish.index("cosign sign")
    (files,) = re.findall(r"^ *files=\((.*)\)$", publish, re.M)
    assert '"$FFMPEG_SOURCE"' in files


def test_the_checksums_keep_the_order_the_install_check_reads() -> None:
    # scripts/check_fresh_install.py (RELEASE_MANIFEST_SIBLINGS) rebuilds
    # SHA256SUMS in this shape; renaming or reordering breaks it.
    assert f"sha256sum -- {' '.join(RELEASE_MANIFEST_SIBLINGS)} \\\n" in SOURCE
