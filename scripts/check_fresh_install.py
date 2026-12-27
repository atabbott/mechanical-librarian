#!/usr/bin/env python3
"""Install a release bundle on this Docker host as a stranger would, and check it.

The check knows nothing about any owner's setup. It tags an image this host
already holds under the release name, assembles the bundle for that digest,
checks and unpacks it in an empty folder, and follows `INSTALL.md` there. It
edits only the bundle's `compose.yaml`, as the notes say, to add one media
folder, and runs the notes' commands as written: the checksum,
`docker compose up -d` and the claim token. A throwaway
Audiobookshelf at the oldest supported version, pinned by digest, serves one
generated EPUB. Setup is completed through the same JSON endpoints the setup
pages call, with no metadata source and no reviewer, so nothing is sent to a
source or an AI service. It then checks that the book was prepared and nothing
was written to Audiobookshelf, that health answers, that the container runs
with the hardening Compose gives it, and that the image carries the licences
the bundle ships, that the `ports` line the notes give for another machine
leaves that one binding, and that the bundle keeps one project and data volume
whatever its folder is called. Everything it creates, except the pulled
Audiobookshelf image, is removed afterwards unless `--keep`, also when stopped
by SIGTERM.

Run it as a user who can run `docker`, with `127.0.0.1:8080` free, on a Docker
host that uses the containerd image store, where an image's ID is its digest.
"""

from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import io
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.assemble_release_bundle import (
    THIRD_PARTY_NOTICES,
    BundleError,
    assemble,
    licence_members,
)
from scripts.qualify_audiobookshelf_field_effect import IMAGES

ROOT: Final = Path(__file__).resolve().parents[1]
CHECK_SCHEMA: Final = "fresh-install-check-v1"
RELEASE_IMAGE_REF: Final = "ghcr.io/atabbott/mechanical-librarian"
# The oldest Audiobookshelf the compatibility page supports, at the digest the
# write qualification pins.
AUDIOBOOKSHELF_VERSION: Final = "2.26.0"
AUDIOBOOKSHELF_IMAGE: Final = IMAGES[AUDIOBOOKSHELF_VERSION]
SERVICE: Final = "mechanical-librarian"
# What an owner's own commands must call the project and its data, in every
# release: another name would start the next release on an empty volume.
PROJECT: Final = "mechanical-librarian"
DATA_VOLUME: Final = "mechanical-librarian-data"
ORIGIN: Final = "http://localhost:8080"
LICENCE_EXPRESSION: Final = "AGPL-3.0-or-later AND OFL-1.1"
# Where the image's notices stage puts the third-party notices.
IMAGE_NOTICES: Final = "/opt/mechanical-librarian/licenses"
# The other files the release workflow lists in its signed `SHA256SUMS`, which
# an owner who downloads only the bundle does not have.
RELEASE_MANIFEST_SIBLINGS: Final = (
    "image.txt",
    "build-provenance.json",
    "sbom.spdx.json",
    "image-scan.json",
)
# After those, the FFmpeg source, whose real name carries the pinned version.
FFMPEG_SOURCE: Final = "ffmpeg-0.0.0.tar.xz"
# The commands of INSTALL.md this check runs, word for word; the tests hold
# INSTALL.md to them.
INSTALL_COMMANDS: Final = (
    "sha256sum --ignore-missing -c SHA256SUMS",
    "docker compose up -d",
    "docker compose exec mechanical-librarian cat /data/private/setup-claim-token",
)
# The media folder as this check mounts it: where Mechanical Librarian reads
# it, and the path the throwaway Audiobookshelf reports for it.
MEDIA_MOUNT: Final = {"container_path": "/media/books", "service_path": "/books"}
# The two commented example lines of the bundle's `compose.yaml` that
# INSTALL.md tells an owner to copy for each media folder, as stripped lines.
MOUNT_EXAMPLE: Final = "# ML_MOUNT_BOOKS: /library/books:/media/books"
VOLUME_EXAMPLE: Final = "# - /path/to/books:/media/books:ro"
# The supplied port binding, which the notes' `ports` line replaces.
SUPPLIED_BINDING: Final = '- "127.0.0.1:8080:8443"'
BOOK_TITLE: Final = "A Fresh Install"
BOOK_AUTHOR: Final = "Example Author"
# Fields of the Audiobookshelf item a write could change. Scan bookkeeping
# (`lastScan`, `scanVersion`) moves on Audiobookshelf's own rescans.
WATCHED_ITEM_FIELDS: Final = ("media", "updatedAt", "isMissing", "isInvalid")
_LICENCE_PROBE: Final = (
    "import hashlib, importlib.metadata as m, json, pathlib\n"
    "d = m.distribution('mechanical-librarian')\n"
    "files = {str(p).split('/licenses/', 1)[1]: hashlib.sha256(p.locate()"
    ".read_bytes()).hexdigest() for p in d.files or () if '/licenses/' in str(p)}\n"
    f"for p in sorted(pathlib.Path({IMAGE_NOTICES!r}).iterdir()):\n"
    "    files['LICENSES/' + p.name] = hashlib.sha256(p.read_bytes()).hexdigest()\n"
    "print(json.dumps({'expression': d.metadata['License-Expression'],"
    " 'files': files}))\n"
)


class CheckError(RuntimeError):
    """A fixed, value-free stop: the named step could not go on."""


@dataclass
class Report:
    results: list[dict[str, object]] = field(default_factory=list)
    facts: dict[str, object] = field(default_factory=dict)

    def record(self, name: str, passed: bool, detail: str = "") -> bool:
        self.results.append({"check": name, "passed": passed, "detail": detail})
        return passed

    @property
    def passed(self) -> bool:
        return bool(self.results) and all(r["passed"] for r in self.results)

    def document(self) -> dict[str, object]:
        return {
            "schema": CHECK_SCHEMA,
            "status": "passed" if self.passed else "failed",
            "checks": self.results,
            **self.facts,
        }


# --- the host --------------------------------------------------------------


def run(
    *command: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
    step: str = "command_failed",
) -> str:
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if completed.returncode != 0:
        raise CheckError(step)
    return completed.stdout.strip()


def version_at_least(value: str, minimum: tuple[int, ...]) -> bool:
    match = re.match(r"v?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?", value)
    if match is None:
        return False
    return tuple(int(part or 0) for part in match.groups()) >= minimum


def port_answers(host: str, port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((host, port)) == 0


def release_digest(image: str, tag: str, created: list[str]) -> str:
    """Tag `image` as `tag` under the release name; return the digest it resolves by.

    The tag is added to `created` only once this run has made it, so teardown
    never removes a tag that was already on the host.
    """
    digest = run(
        "docker", "image", "inspect", image, "--format", "{{.Id}}", step="image_missing"
    )
    if re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
        raise CheckError("image_missing")
    run(
        "docker",
        "image",
        "tag",
        image,
        f"{RELEASE_IMAGE_REF}:{tag}",
        step="image_tag_failed",
    )
    created.append(f"{RELEASE_IMAGE_REF}:{tag}")
    # On the containerd image store the ID is the manifest digest, so the
    # bundle's `name@digest` reference resolves to this image without a pull.
    resolved = subprocess.run(
        (
            "docker",
            "image",
            "inspect",
            f"{RELEASE_IMAGE_REF}@{digest}",
            "--format",
            "{{.Id}}",
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    if resolved.returncode != 0 or resolved.stdout.strip() != digest:
        raise CheckError("image_store_not_content_addressed")
    return digest


# --- the install, as INSTALL.md describes it -------------------------------


def release_manifest(bundle_line: str) -> str:
    """`SHA256SUMS` shaped as the release publishes it, around the bundle's line."""
    names = (*RELEASE_MANIFEST_SIBLINGS, FFMPEG_SOURCE)
    siblings = [f"{'0' * 64}  {name}\n" for name in names]
    return "".join(siblings) + bundle_line


def verify_download(archive: Path, project: str) -> None:
    """Run the notes' checksum command and require its `OK` line for `archive`.

    The exit status alone is not enough: macOS's `sha256sum` succeeds silently
    when no listed file is present, and a sibling alone can pass.
    """
    output = run(
        *install_command(INSTALL_COMMANDS[0], project),
        cwd=archive.parent,
        step="checksum_mismatch",
    )
    if output.splitlines().count(f"{archive.name}: OK") != 1:
        raise CheckError("checksum_mismatch")


def install_command(command: str, project: str) -> list[str]:
    """One command of INSTALL.md as this check runs it.

    Compose gets a project of its own so nothing on the host shares its
    containers or volumes. `exec` gets `-T` because no terminal is attached.
    """
    words = shlex.split(command)
    if words[:2] == ["docker", "compose"]:
        words[2:2] = ["--project-name", project]
        if words[4] == "exec":
            words.insert(5, "-T")
    return words


def unpack(archive: Path, target: Path) -> Path:
    """Unpack the bundle into `target` and return its one folder."""
    with tarfile.open(archive, "r:gz") as contents:
        names = contents.getnames()
        contents.extractall(target, filter="data")
    tops = {name.split("/", 1)[0] for name in names}
    if len(tops) != 1:
        raise CheckError("bundle_layout_invalid")
    return target / tops.pop()


def epub(title: str, author: str) -> bytes:
    """A minimal valid EPUB 3, generated so no media is committed."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as book:
        book.writestr(
            "mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED
        )
        book.writestr(
            "META-INF/container.xml",
            "<?xml version='1.0'?><container version='1.0' xmlns='urn:oasis:"
            "names:tc:opendocument:xmlns:container'><rootfiles><rootfile "
            "full-path='OEBPS/content.opf' media-type='application/oebps-"
            "package+xml'/></rootfiles></container>",
        )
        book.writestr(
            "OEBPS/content.opf",
            "<?xml version='1.0'?><package xmlns='http://www.idpf.org/2007/opf'"
            " version='3.0' unique-identifier='book'><metadata xmlns:dc='http:"
            "//purl.org/dc/elements/1.1/'><dc:identifier id='book'>urn:uuid:"
            "8f4d1c2e-0b7a-4f45-9c1e-5d2a6b3c4e5f</dc:identifier><dc:title>"
            f"{title}</dc:title><dc:creator>{author}</dc:creator><dc:language>"
            "en</dc:language><meta property='dcterms:modified'>2026-01-01T00:"
            "00:00Z</meta></metadata><manifest><item id='nav' href='nav.xhtml'"
            " media-type='application/xhtml+xml' properties='nav'/><item id="
            "'text' href='text.xhtml' media-type='application/xhtml+xml'/>"
            "</manifest><spine><itemref idref='text'/></spine></package>",
        )
        book.writestr(
            "OEBPS/nav.xhtml",
            "<?xml version='1.0'?><html xmlns='http://www.w3.org/1999/xhtml' "
            "xmlns:epub='http://www.idpf.org/2007/ops'><head><title>Contents"
            "</title></head><body><nav epub:type='toc'><ol><li><a href='text."
            "xhtml'>Text</a></li></ol></nav></body></html>",
        )
        book.writestr(
            "OEBPS/text.xhtml",
            "<?xml version='1.0'?><html xmlns='http://www.w3.org/1999/xhtml'>"
            "<head><title>Text</title></head><body><p>Generated for the fresh "
            "install check.</p></body></html>",
        )
    return buffer.getvalue()


def write_media(media: Path) -> None:
    """The one book, readable by the container's UID 65532 whatever the umask."""
    folder = media / BOOK_AUTHOR / BOOK_TITLE
    folder.mkdir(parents=True)
    book = folder / "book.epub"
    book.write_bytes(epub(BOOK_TITLE, BOOK_AUTHOR))
    book.chmod(0o644)
    for directory in (media, media / BOOK_AUTHOR, folder):
        directory.chmod(0o755)


def replace_line(text: str, stripped: str, replacement: str, step: str) -> str:
    """Swap the one line of `text` that reads `stripped`, keeping its indent."""
    lines = text.splitlines(keepends=True)
    found = [index for index, line in enumerate(lines) if line.strip() == stripped]
    if len(found) != 1:
        raise CheckError(step)
    line = lines[found[0]]
    indent = line[: len(line) - len(line.lstrip())]
    lines[found[0]] = f"{indent}{replacement}\n"
    return "".join(lines)


def add_media_folder(compose: Path, media: Path) -> None:
    """Install step 2: give `compose.yaml` the media folder's two lines.

    An owner copies the two commented examples; the check replaces them with
    its own folder, and stops if the file no longer carries either example.
    """
    text = compose.read_text(encoding="utf-8")
    mapping_line = (
        f"ML_MOUNT_BOOKS: {MEDIA_MOUNT['service_path']}:{MEDIA_MOUNT['container_path']}"
    )
    volume_line = f"- {media}:{MEDIA_MOUNT['container_path']}:ro"
    for example, line in ((MOUNT_EXAMPLE, mapping_line), (VOLUME_EXAMPLE, volume_line)):
        text = replace_line(text, example, line, "media_examples_missing")
    compose.write_text(text, encoding="utf-8")


def override(media: Path) -> dict[str, object]:
    """The check's own `compose.override.yaml`: the throwaway Audiobookshelf.

    It is the check's harness, not an install step, and gives Mechanical
    Librarian nothing. Compose reads JSON as YAML, so the file needs no YAML
    writer.
    """
    return {
        "services": {
            "audiobookshelf": {
                "image": AUDIOBOOKSHELF_IMAGE,
                "ports": ["127.0.0.1::80"],
                "volumes": [
                    f"{media}:{MEDIA_MOUNT['service_path']}:ro",
                    "audiobookshelf-config:/config",
                    "audiobookshelf-metadata:/metadata",
                ],
            },
        },
        "volumes": {"audiobookshelf-config": {}, "audiobookshelf-metadata": {}},
    }


# --- HTTP ------------------------------------------------------------------


class Http:
    """A cookie-keeping client that never goes through a proxy."""

    def __init__(self, base: str) -> None:
        self.base = base
        self.cookies = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.cookies),
        )

    def call(
        self,
        method: str,
        path: str,
        payload: object | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, object]:
        body = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            self.base + path,
            data=body,
            method=method,
            headers={"Accept": "application/json", **(headers or {})},
        )
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(request, timeout=30) as response:
                status, raw = response.status, response.read(4_194_304)
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read(65_536)
        try:
            return status, json.loads(raw) if raw else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return status, raw.decode("utf-8", "replace")


def wait_until(
    probe: Callable[[], object], seconds: float, step: str, interval: float = 2
) -> object:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            value = probe()
        except (OSError, urllib.error.URLError, CheckError):
            value = None
        if value:
            return value
        time.sleep(interval)
    raise CheckError(step)


def mapping(value: object, step: str) -> dict[str, object]:
    if type(value) is not dict:
        raise CheckError(step)
    return value


# --- the throwaway Audiobookshelf ------------------------------------------


@dataclass(frozen=True)
class Library:
    library_id: str
    item_id: str
    api_key: str


def prepare_audiobookshelf(abs_http: Http) -> Library:
    """Make a first-run server with one library holding the generated book."""

    def initialised() -> bool:
        status, body = abs_http.call("GET", "/status")
        return (
            status == 200 and mapping(body, "abs_status").get("app") == "audiobookshelf"
        )

    wait_until(initialised, 120, "audiobookshelf_unready")
    password = uuid.uuid4().hex
    status, _ = abs_http.call(
        "POST", "/init", {"newRoot": {"username": "root", "password": password}}
    )
    if status != 200:
        raise CheckError("audiobookshelf_init_failed")
    status, body = abs_http.call(
        "POST",
        "/login",
        {"username": "root", "password": password},
        headers={"x-return-tokens": "true"},
    )
    user = mapping(mapping(body, "abs_login").get("user"), "abs_login")
    token = {"Authorization": f"Bearer {user['accessToken']}"}
    status, body = abs_http.call(
        "POST",
        "/api/libraries",
        {
            "name": "Books",
            "mediaType": "book",
            "folders": [{"fullPath": MEDIA_MOUNT["service_path"]}],
        },
        headers=token,
    )
    library_id = str(mapping(body, "abs_library").get("id"))
    abs_http.call("POST", f"/api/libraries/{library_id}/scan", headers=token)

    def scanned() -> str | None:
        _, page = abs_http.call(
            "GET", f"/api/libraries/{library_id}/items", headers=token
        )
        items = mapping(page, "abs_items").get("results")
        return str(items[0]["id"]) if type(items) is list and len(items) == 1 else None

    item_id = str(wait_until(scanned, 120, "audiobookshelf_scan_failed"))
    status, body = abs_http.call(
        "POST",
        "/api/api-keys",
        {
            "name": "fresh-install-check",
            "userId": user["id"],
            "isActive": True,
            "expiresIn": 7200,
        },
        headers=token,
    )
    key = mapping(mapping(body, "abs_api_key").get("apiKey"), "abs_api_key")
    return Library(library_id, item_id, str(key["apiKey"]))


def item_state(abs_http: Http, library: Library) -> str:
    """A digest of the item fields a write could change."""
    status, body = abs_http.call(
        "GET",
        f"/api/items/{library.item_id}",
        headers={"Authorization": f"Bearer {library.api_key}"},
    )
    item = mapping(body if status == 200 else None, "abs_item_unreadable")
    watched = {name: item.get(name) for name in WATCHED_ITEM_FIELDS}
    encoded = json.dumps(watched, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


# --- setup, through the endpoints the setup pages call ---------------------


def library_name(display: str) -> str:
    """The setup page's own name for a library (`escapeName` in its script)."""
    name = re.sub(r"[^a-z0-9_-]+", "-", display, flags=re.IGNORECASE | re.ASCII)
    return name.strip("-").lower()[:64] or "library"


def complete_setup(ml: Http, claim_token: str, library: Library) -> int:
    """Claim, connect, choose the library, skip sources and AI, then start.

    Returns the number of steps taken, the start included.
    """
    origin = {"Origin": ORIGIN}
    status, body = ml.call("GET", "/api/setup/claim", headers=origin)
    claim = mapping(body if status == 200 else None, "setup_claim_refused")
    password = uuid.uuid4().hex
    status, body = ml.call(
        "POST",
        "/api/setup/session",
        {
            "password": password,
            "confirmation": password,
            "expected_revision": claim["revision"],
            "claim_token": claim_token,
        },
        headers={**origin, "x-setup-nonce": str(claim["nonce"])},
    )
    if status != 200:
        raise CheckError("setup_claim_refused")
    taken: list[str] = []
    name = ""
    while True:
        status, body = ml.call("GET", "/api/setup/state", headers=origin)
        state = mapping(body if status == 200 else None, "setup_state_unreadable")
        revision, step = state["revision"], state["next_step"]
        write = {**origin, "x-csrf-token": str(state["csrf_token"])}
        # A step offered again was not accepted; asking again cannot help.
        if step in taken:
            raise CheckError(f"setup_{step}_not_accepted")
        taken.append(str(step))
        if step == "connect":
            payload: dict[str, object] = {
                "name": "audiobookshelf",
                "endpoint": "http://audiobookshelf",
                "key": library.api_key,
            }
        elif step == "libraries":
            _, found = ml.call(
                "GET",
                f"/api/setup/libraries?expected_revision={revision}",
                headers={**origin, "Content-Type": "application/json"},
            )
            candidates = mapping(found, "setup_libraries_unreadable")["libraries"]
            match = [c for c in candidates if c["library_id"] == library.library_id]
            if len(match) != 1:
                raise CheckError("setup_library_missing")
            name = library_name(str(match[0]["name"]))
            payload = {
                "libraries": [
                    {
                        "name": name,
                        "library_id": library.library_id,
                        "media_kind": "book",
                    }
                ]
            }
        elif step == "mounts":
            payload = {"service_paths": {name: MEDIA_MOUNT["service_path"]}}
        elif step == "providers":
            # No metadata source, so nothing is looked up off this host.
            payload = {"providers": []}
        elif step == "reviewer":
            payload = {"outcome": "skipped"}
        elif step == "kick_off":
            status, _ = ml.call(
                "POST",
                "/api/setup/kick-off",
                {"expected_revision": revision},
                headers=write,
            )
            if status != 202:
                raise CheckError("setup_start_refused")
            return len(taken)
        else:
            raise CheckError("setup_step_unknown")
        path = {
            "connect": "connect",
            "libraries": "libraries",
            "mounts": "mounts",
            "providers": "providers",
            "reviewer": "reviewer",
        }[str(step)]
        status, _ = ml.call(
            "POST",
            f"/api/setup/{path}",
            {"expected_revision": revision, **payload},
            headers=write,
        )
        if status != 200:
            raise CheckError(f"setup_{path}_refused")


# --- the checks after setup ------------------------------------------------


def check_prepared(ml: Http, report: Report) -> None:
    def prepared() -> dict[str, object] | None:
        status, body = ml.call("GET", "/api/v1/library/progress")
        if status != 200:
            return None
        totals = mapping(mapping(body, "progress").get("totals"), "progress")
        _, preparation = ml.call("GET", "/api/v1/review-preparation")
        active = mapping(preparation, "preparation").get("active")
        return totals if totals.get("all") == 1 and active is False else None

    totals = mapping(wait_until(prepared, 300, "book_not_prepared", 5), "progress")
    report.facts["library_counts"] = totals
    # `all` also counts a work whose preparation failed for good.
    report.record(
        "book_prepared",
        totals.get("preparation_failed") == 0,
        f"{totals.get('preparation_failed')} of 1 failed, preparation idle",
    )


def check_report_only(ml: Http, report: Report, before: str, after: str) -> None:
    report.record(
        "audiobookshelf_item_unchanged",
        before == after,
        "item digest before setup and after preparation",
    )
    status, activity = ml.call("GET", "/api/v1/activity")
    consented = mapping(activity if status == 200 else None, "activity_unreadable").get(
        "consented_libraries"
    )
    report.record(
        "no_library_consented",
        consented == [],
        "Activity lists no library with writes turned on",
    )
    status, consent = ml.call("GET", "/api/v1/activity/consent-state")
    destinations = [
        destination.get("consented")
        for capability in mapping(
            consent if status == 200 else None, "consent_state_unreadable"
        ).get("capabilities")
        or []
        for destination in capability.get("destinations") or []
    ]
    report.record(
        "no_field_consented",
        bool(destinations) and not any(destinations),
        f"{len(destinations)} destinations, none consented",
    )


def check_health(ml: Http, container: str, report: Report) -> None:
    # Ready, and `ok` from the owner signal while nothing waits on the owner.
    for path, word in (("/health/ready", "ready"), ("/health/owner", "ok")):
        status, body = ml.call("GET", path)
        answer = body.strip() if type(body) is str else ""
        report.record(
            "health_" + path.rsplit("/", 1)[1],
            (status, answer) == (200, word),
            f"{path} {status} {answer}",
        )

    def healthy() -> bool:
        return (
            run("docker", "inspect", container, "--format", "{{.State.Health.Status}}")
            == "healthy"
        )

    try:
        wait_until(healthy, 180, "container_unhealthy", 5)
        report.record("container_healthy", True, "Docker health check")
    except CheckError:
        report.record("container_healthy", False, "Docker health check")


def check_hardening(container: str, digest: str, report: Report) -> None:
    raw = run("docker", "inspect", container, step="container_missing")
    inspected = json.loads(raw)[0]
    config, host = inspected["Config"], inspected["HostConfig"]
    report.record(
        "runs_release_digest", inspected["Image"] == digest, inspected["Image"]
    )
    report.record(
        "non_root_user", config.get("User") == "65532:65532", str(config.get("User"))
    )
    report.record("read_only_root", host.get("ReadonlyRootfs") is True)
    report.record("capabilities_dropped", host.get("CapDrop") == ["ALL"])
    report.record(
        "no_new_privileges", "no-new-privileges:true" in (host.get("SecurityOpt") or [])
    )
    bindings = (host.get("PortBindings") or {}).get("8443/tcp") or []
    report.record(
        "loopback_port_only",
        [(b.get("HostIp"), b.get("HostPort")) for b in bindings]
        == [("127.0.0.1", "8080")],
    )


def check_licences(compose: list[str], install: Path, report: Report) -> None:
    probe = run(
        *compose,
        "exec",
        "-T",
        SERVICE,
        "/opt/mechanical-librarian/bin/python",
        "-c",
        _LICENCE_PROBE,
        cwd=install,
        step="licence_probe_failed",
    )
    found = json.loads(probe)
    report.record(
        "licence_expression",
        found["expression"] == LICENCE_EXPRESSION,
        str(found["expression"]),
    )
    shipped = {
        name: hashlib.sha256((install / name).read_bytes()).hexdigest()
        for name in licence_members()
    }
    inventory = json.loads(
        (install / "LICENSES/third-party-inventory.json").read_text(encoding="utf-8")
    )
    report.facts["third_party_components"] = len(inventory["components"])
    report.record(
        "image_carries_bundle_licences",
        found["files"] == shipped,
        ", ".join(sorted(found["files"])),
    )


def check_port_edit(install: Path, project: str, report: Report) -> None:
    """Make the notes' own `ports` edit and require it to be the only binding."""
    notes = (install / "INSTALL.md").read_text(encoding="utf-8")
    bindings_given = [
        line.strip()
        for block in re.findall(r"```yaml\n(.*?)```", notes, flags=re.DOTALL)
        if "ports:" in block
        for line in block.splitlines()
        if line.strip().startswith('- "')
    ]
    if len(bindings_given) != 1:
        raise CheckError("port_edit_missing")
    edited = replace_line(
        (install / "compose.yaml").read_text(encoding="utf-8"),
        SUPPLIED_BINDING,
        bindings_given[0],
        "port_edit_missing",
    )
    edited_file = install.parent / "port-edit.yaml"
    edited_file.write_text(edited, encoding="utf-8")
    merged = json.loads(
        run(
            "docker",
            "compose",
            "--project-name",
            project,
            "-f",
            str(edited_file),
            "config",
            "--format",
            "json",
            cwd=install,
            step="port_edit_invalid",
        )
    )
    ports = merged["services"][SERVICE].get("ports") or []
    bindings = [(port.get("host_ip"), port.get("published")) for port in ports]
    report.record(
        "port_edit_leaves_one_binding",
        bindings == [("192.0.2.10", "8080")],
        str(bindings),
    )


# --- the run ---------------------------------------------------------------


def check_project_name(install: Path, report: Report) -> None:
    """Require the project and volume every release's bundle must share.

    The install itself runs under a throwaway project name, so that it never
    touches a real one on this host. This reads the names the owner's own
    command would use, and starts nothing.
    """
    merged = json.loads(
        run(
            "docker",
            "compose",
            "config",
            "--format",
            "json",
            cwd=install,
            env={k: v for k, v in os.environ.items() if k != "COMPOSE_PROJECT_NAME"},
            step="project_name_unreadable",
        )
    )
    volumes = merged.get("volumes") or {}
    names = [merged.get("name"), (volumes.get(DATA_VOLUME) or {}).get("name")]
    report.record(
        "project_name_fixed",
        names == [PROJECT, f"{PROJECT}_{DATA_VOLUME}"],
        ", ".join(str(name) for name in names),
    )


def preflight(report: Report) -> None:
    engine = run(
        "docker",
        "version",
        "--format",
        "{{.Server.Version}}",
        step="docker_unavailable",
    )
    compose = run("docker", "compose", "version", "--short", step="compose_unavailable")
    report.facts["docker_engine"] = engine
    report.facts["docker_compose"] = compose
    report.record("docker_engine_supported", version_at_least(engine, (25, 0)), engine)
    report.record(
        "docker_compose_supported", version_at_least(compose, (2, 24, 4)), compose
    )
    if port_answers("127.0.0.1", 8080):
        raise CheckError("port_8080_in_use")


def image_notices(image: str, target: Path, project: str) -> Path:
    """Copy the image's third-party notices out, as the release workflow does."""
    container = f"{project}-notices"
    run("docker", "create", "--name", container, image, step="image_notices_missing")
    try:
        target.mkdir(parents=True)
        for name in THIRD_PARTY_NOTICES:
            run(
                "docker",
                "cp",
                f"{container}:{IMAGE_NOTICES}/{name}",
                str(target / name),
                step="image_notices_missing",
            )
    finally:
        subprocess.run(
            ("docker", "rm", "-f", container), check=False, capture_output=True
        )
    return target


def install_and_check(
    image: str, version: str, work: Path, report: Report, keep: bool
) -> None:
    checksum, start, claim = INSTALL_COMMANDS
    project = f"ml-fresh-install-{uuid.uuid4().hex[:8]}"
    report.facts["compose_project"] = project
    compose = ["docker", "compose", "--project-name", project]
    install: Path | None = None
    tags: list[str] = []
    try:
        digest = release_digest(image, project, tags)
        report.facts["image"] = f"{RELEASE_IMAGE_REF}@{digest}"
        bundle = assemble(
            version=version,
            image_ref=RELEASE_IMAGE_REF,
            image_digest=digest,
            output=work / "download",
            licences_from=image_notices(
                f"{RELEASE_IMAGE_REF}@{digest}", work / "notices", project
            ),
        )
        report.facts["bundle_sha256"] = bundle.sha256
        # Check against the release's whole manifest, as an owner would.
        bundle.checksums.write_text(
            release_manifest(bundle.checksums.read_text(encoding="utf-8")),
            encoding="utf-8",
        )
        verify_download(bundle.archive, project)
        install = unpack(bundle.archive, work / "install")
        report.record("bundle_checked_and_unpacked", True, install.name)
        check_port_edit(install, project, report)
        check_project_name(install, report)
        media = work / "media"
        write_media(media)
        add_media_folder(install / "compose.yaml", media)
        # The throwaway Audiobookshelf is the check's own, not an install step.
        (install / "compose.override.yaml").write_text(
            json.dumps(override(media), indent=2) + "\n", encoding="utf-8"
        )
        run(
            *install_command(start, project),
            cwd=install,
            timeout=600,
            step="compose_up_failed",
        )
        report.record("compose_up", True, start)
        abs_port = run(
            *compose,
            "port",
            "audiobookshelf",
            "80",
            cwd=install,
            step="audiobookshelf_port_missing",
        ).rsplit(":", 1)[1]
        abs_http = Http(f"http://127.0.0.1:{abs_port}")
        library = prepare_audiobookshelf(abs_http)
        before = item_state(abs_http, library)
        report.facts["audiobookshelf"] = AUDIOBOOKSHELF_IMAGE
        ml = Http(ORIGIN)
        wait_until(
            lambda: ml.call("GET", "/health/ready")[0] == 200, 180, "setup_unready"
        )
        claim_token = run(
            *install_command(claim, project), cwd=install, step="claim_token_unreadable"
        )
        report.record("claim_token_readable", bool(claim_token))
        steps = complete_setup(ml, claim_token, library)
        report.record("setup_completed", True, f"{steps} setup steps")
        check_prepared(ml, report)
        check_report_only(ml, report, before, item_state(abs_http, library))
        container = run(
            *compose, "ps", "-q", SERVICE, cwd=install, step="container_missing"
        )
        check_health(ml, container, report)
        check_hardening(container, digest, report)
        check_licences(compose, install, report)
    finally:
        if not keep:
            try:
                if install is not None:
                    subprocess.run(
                        [*compose, "down", "-v", "--remove-orphans"],
                        cwd=install,
                        check=False,
                        capture_output=True,
                        timeout=900,
                    )
            finally:
                for tag in tags:
                    subprocess.run(
                        ("docker", "image", "rm", tag),
                        check=False,
                        capture_output=True,
                    )


def source_revision() -> dict[str, object]:
    """Tie the verdict to the checkout the check and the bundle came from."""
    head = subprocess.run(
        ("git", "rev-parse", "HEAD"),
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    status = subprocess.run(
        ("git", "status", "--porcelain"),
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    return {
        "source_sha": head.stdout.strip() if head.returncode == 0 else None,
        "source_dirty": bool(status.stdout.strip()) if status.returncode == 0 else None,
    }


def _terminated(signum: int, frame: object) -> None:
    # Unwinds through the teardown in `install_and_check` into a verdict.
    raise CheckError("terminated")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--image", required=True, help="an image this host holds, such as a local build"
    )
    parser.add_argument(
        "--version", default="0.0.0-rc.1", help="the version to assemble the bundle as"
    )
    parser.add_argument("--output", type=Path, help="also write the verdict here")
    parser.add_argument(
        "--keep",
        action="store_true",
        help="leave the containers, volumes and files in place",
    )
    arguments = parser.parse_args(argv)
    report = Report(facts=source_revision())
    previous = signal.signal(signal.SIGTERM, _terminated)
    work = Path(tempfile.mkdtemp(prefix="ml-fresh-install-"))
    started = time.monotonic()
    try:
        preflight(report)
        install_and_check(
            arguments.image, arguments.version, work, report, arguments.keep
        )
    except (CheckError, BundleError) as error:
        report.record("stopped", False, str(error))
    except Exception as error:
        # Anything else still ends in a verdict, named by its type only.
        report.record("stopped", False, type(error).__name__)
    finally:
        signal.signal(signal.SIGTERM, previous)
        report.facts["seconds"] = round(time.monotonic() - started)
        if not arguments.keep:
            shutil.rmtree(work, ignore_errors=True)
        else:
            report.facts["kept"] = str(work)
    document = json.dumps(report.document(), sort_keys=True, indent=2)
    if arguments.output is not None:
        arguments.output.write_text(document + "\n", encoding="utf-8")
    print(document)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
