"""The release bundle and the fresh-install check that installs it."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest
import scripts.assemble_release_bundle as bundle
import scripts.check_fresh_install as check

ROOT = Path(__file__).parents[2]
DIGEST = "sha256:" + "ab" * 32
REF = "ghcr.io/atabbott/mechanical-librarian"
NOTICES = "Third-party notices\n\nreact 19.3.1\n"
INVENTORY = {"schema": "third-party-inventory-v1", "components": [{"name": "react"}]}


def _write_notices(directory: Path, inventory: object = INVENTORY) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "THIRD-PARTY-NOTICES.txt").write_text(NOTICES, encoding="utf-8")
    (directory / "third-party-inventory.json").write_text(
        json.dumps(inventory), encoding="utf-8"
    )
    return directory


# The image's notices, as the release workflow copies them out; set per test.
IMAGE_NOTICES = Path()


@pytest.fixture(autouse=True)
def _image_notices(tmp_path_factory: pytest.TempPathFactory) -> None:
    global IMAGE_NOTICES
    IMAGE_NOTICES = _write_notices(tmp_path_factory.mktemp("image-notices"))


def _assemble(output: Path, *, version: str = "1.0.0-rc.1", root: Path = ROOT):
    return bundle.assemble(
        version=version,
        image_ref=REF,
        image_digest=DIGEST,
        output=output,
        licences_from=IMAGE_NOTICES,
        root=root,
    )


def _members(archive: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(archive, "r:gz") as contents:
        return {entry.name: entry for entry in contents.getmembers()}


def _read(archive: Path, name: str) -> str:
    with tarfile.open(archive, "r:gz") as contents:
        member = contents.extractfile(name)
        assert member is not None
        return member.read().decode("utf-8")


@pytest.fixture(autouse=True)
def _fixed_epoch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1798000000")


def test_bundle_is_reproducible_and_its_checksum_line_is_sha256sum_format(
    tmp_path: Path,
) -> None:
    first = _assemble(tmp_path / "first")
    second = _assemble(tmp_path / "second")
    assert first.archive.read_bytes() == second.archive.read_bytes()
    digest = hashlib.sha256(first.archive.read_bytes()).hexdigest()
    assert first.sha256 == digest
    assert first.archive.name == "mechanical-librarian-1.0.0-rc.1-bundle.tar.gz"
    assert first.checksums.read_text(encoding="utf-8") == (
        f"{digest}  mechanical-librarian-1.0.0-rc.1-bundle.tar.gz\n"
    )


def test_bundle_holds_one_folder_of_root_owned_plain_files(tmp_path: Path) -> None:
    built = _assemble(tmp_path)
    members = _members(built.archive)
    top = "mechanical-librarian-1.0.0-rc.1"
    assert set(members) == {
        top,
        f"{top}/LICENSES",
        f"{top}/INSTALL.md",
        f"{top}/LICENSE",
        f"{top}/LICENSES/Inter-OFL-1.1.txt",
        f"{top}/LICENSES/THIRD-PARTY-NOTICES.txt",
        f"{top}/LICENSES/third-party-inventory.json",
        f"{top}/compose.yaml",
    }
    assert built.members == (
        "INSTALL.md",
        "LICENSE",
        "LICENSES/Inter-OFL-1.1.txt",
        "LICENSES/THIRD-PARTY-NOTICES.txt",
        "LICENSES/third-party-inventory.json",
        "compose.yaml",
    )
    assert _read(built.archive, f"{top}/LICENSES/THIRD-PARTY-NOTICES.txt") == NOTICES
    assert (
        json.loads(_read(built.archive, f"{top}/LICENSES/third-party-inventory.json"))
        == INVENTORY
    )
    for entry in members.values():
        assert (entry.uid, entry.gid, entry.uname, entry.gname) == (0, 0, "", "")
        assert entry.mtime == 1798000000
        assert entry.mode == (0o755 if entry.isdir() else 0o644)
        assert entry.isdir() or entry.isfile()
    for name in ("LICENSE", "LICENSES/Inter-OFL-1.1.txt"):
        assert _read(built.archive, f"{top}/{name}") == (ROOT / name).read_text(
            encoding="utf-8"
        )


def test_bundle_compose_is_the_repository_compose_running_the_digest(
    tmp_path: Path,
) -> None:
    built = _assemble(tmp_path)
    shipped = _read(built.archive, "mechanical-librarian-1.0.0-rc.1/compose.yaml")
    header, body = shipped.split("\n", 1)
    assert header.startswith("# Mechanical Librarian 1.0.0-rc.1.")
    assert f"    image: {REF}@{DIGEST}\n" in body
    assert "build:" not in body
    # One project name for every release: the folder's would change with it.
    assert body.startswith("name: mechanical-librarian\n")
    # Every other line, the hardening included, is the repository's own.
    restored = body.removeprefix(bundle.COMPOSE_PROJECT_LINE).replace(
        f"    image: {REF}@{DIGEST}\n", bundle.COMPOSE_BUILD_BLOCK
    )
    assert restored == (ROOT / "compose.yaml").read_text(encoding="utf-8")


def test_install_notes_are_rendered_for_the_release(tmp_path: Path) -> None:
    built = _assemble(tmp_path)
    notes = _read(built.archive, "mechanical-librarian-1.0.0-rc.1/INSTALL.md")
    assert "{{" not in notes
    assert notes.startswith("# Install Mechanical Librarian 1.0.0-rc.1\n")
    assert f"`{REF}@{DIGEST}`" in notes
    assert (
        "holds\n`mechanical-librarian-1.0.0-rc.1-bundle.tar.gz` and `SHA256SUMS`"
        in notes
    )
    for link in re.findall(r"https://github\.com/[^)\s]+", notes):
        assert "/blob/v1.0.0-rc.1/docs/" in link
        path, _, anchor = link.split("/blob/v1.0.0-rc.1/", 1)[1].partition("#")
        assert (ROOT / path).is_file(), path
        if anchor:
            assert anchor in _heading_anchors(ROOT / path), link


def _heading_anchors(document: Path) -> set[str]:
    """The anchors GitHub gives a document's headings."""
    headings = re.findall(
        r"^#{1,6} (.+)$", document.read_text(encoding="utf-8"), flags=re.MULTILINE
    )
    return {
        re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        for heading in headings
    }


def test_the_check_runs_exactly_the_commands_of_the_install_notes() -> None:
    notes = (ROOT / bundle.INSTALL_SOURCE).read_text(encoding="utf-8")
    assert set(re.findall(r"```([^\n]*)\n", notes)) <= {"text", "yaml", ""}
    blocks = re.findall(r"```text\n(.*?)```", notes, flags=re.DOTALL)
    commands = tuple(
        line.strip() for block in blocks for line in block.splitlines() if line.strip()
    )
    assert commands == check.INSTALL_COMMANDS
    assert f"Audiobookshelf server, {check.AUDIOBOOKSHELF_VERSION} or later" in notes


def test_the_install_notes_name_no_file_to_edit_but_the_compose_file() -> None:
    notes = (ROOT / bundle.INSTALL_SOURCE).read_text(encoding="utf-8")
    for absent in ("review-bootstrap", "compose.override", "chown", "chmod", "sudo"):
        assert absent not in notes, absent
    assert "!override" not in notes


@pytest.mark.parametrize(
    "version",
    ["1.0", "v1.0.0", "01.0.0", "1.0.0-rc.0", "1.0.0-beta.1", "1.0.0-rc.1 "],
    ids=["two_parts", "prefixed", "leading_zero", "rc_zero", "beta", "space"],
)
def test_a_malformed_version_is_refused(tmp_path: Path, version: str) -> None:
    with pytest.raises(bundle.BundleError, match="version_invalid"):
        _assemble(tmp_path, version=version)
    assert not tmp_path.joinpath("SHA256SUMS").exists()


@pytest.mark.parametrize(
    ("image_ref", "image_digest", "refusal"),
    [
        (REF + ":1.0.0", DIGEST, "image_ref_invalid"),
        ("GHCR.io/Atabbott/ML", DIGEST, "image_ref_invalid"),
        (REF, "sha256:" + "AB" * 32, "image_digest_invalid"),
        (REF, "sha512:" + "ab" * 64, "image_digest_invalid"),
        (REF, "sha256:" + "ab" * 31, "image_digest_invalid"),
    ],
    ids=["tagged", "upper_case_path", "upper_hex", "sha512", "short"],
)
def test_a_malformed_image_is_refused(
    tmp_path: Path, image_ref: str, image_digest: str, refusal: str
) -> None:
    with pytest.raises(bundle.BundleError, match=refusal):
        bundle.assemble(
            version="1.0.0",
            image_ref=image_ref,
            image_digest=image_digest,
            output=tmp_path,
            licences_from=IMAGE_NOTICES,
        )


def test_a_local_registry_reference_is_accepted() -> None:
    assert bundle.image_reference("localhost:5000/atabbott/ml", DIGEST) == (
        f"localhost:5000/atabbott/ml@{DIGEST}"
    )


def test_an_existing_output_is_never_overwritten(tmp_path: Path) -> None:
    _assemble(tmp_path)
    archive = tmp_path / "mechanical-librarian-1.0.0-rc.1-bundle.tar.gz"
    before = archive.read_bytes()
    with pytest.raises(bundle.BundleError, match="output_exists"):
        _assemble(tmp_path)
    assert archive.read_bytes() == before


def test_a_changed_compose_build_block_stops_assembly(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for name in (
        "compose.yaml",
        "LICENSE",
        "LICENSES/Inter-OFL-1.1.txt",
        "release/INSTALL.md",
    ):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, root / name)
    compose = root / "compose.yaml"
    compose.write_text(
        compose.read_text(encoding="utf-8").replace("context: .", "context: ./x"),
        encoding="utf-8",
    )
    with pytest.raises(bundle.BundleError, match="compose_source_changed"):
        _assemble(tmp_path / "out", root=root)


def test_a_compose_source_that_names_its_own_project_is_refused() -> None:
    source = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    with pytest.raises(bundle.BundleError, match="compose_source_changed"):
        bundle.release_compose("name: another\n" + source, "1.0.0", f"{REF}@{DIGEST}")


@pytest.mark.parametrize(
    "epoch", ["8589934592", "99999999999", "-1", "1e9", ""], ids=str
)
def test_a_source_date_a_tarball_cannot_hold_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, epoch: str
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", epoch)
    with pytest.raises(bundle.BundleError, match="source_date_epoch_invalid"):
        _assemble(tmp_path)


def test_the_largest_source_date_a_tarball_holds_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", str(0o77777777777))
    with tarfile.open(_assemble(tmp_path).archive) as contents:
        assert {member.mtime for member in contents} == {0o77777777777}


def test_the_command_prints_one_summary_line_or_a_fixed_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = [
        "--image-ref",
        REF,
        "--image-digest",
        DIGEST,
        "--licences-from",
        str(IMAGE_NOTICES),
        "--output",
    ]
    assert bundle.main(["--version", "1.0.0", *arguments, str(tmp_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["schema"] == "release-bundle-v1"
    assert summary["image"] == f"{REF}@{DIGEST}"
    assert (
        summary["archive_sha256"]
        == hashlib.sha256(Path(summary["archive"]).read_bytes()).hexdigest()
    )
    assert bundle.main(["--version", "1.0.0", *arguments, str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "release bundle refused: output_exists\n"


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ("missing", "third_party_notices_unreadable"),
        ("not_json", "third_party_notices_unreadable"),
        ("other_schema", "third_party_notices_invalid"),
        ("no_components", "third_party_notices_invalid"),
        ("blank_notices", "third_party_notices_invalid"),
    ],
)
def test_a_missing_or_foreign_set_of_notices_stops_assembly(
    tmp_path: Path, change: str, refusal: str
) -> None:
    notices = _write_notices(tmp_path / "notices")
    inventory = notices / "third-party-inventory.json"
    if change == "missing":
        inventory.unlink()
    elif change == "not_json":
        inventory.write_text("{", encoding="utf-8")
    elif change == "other_schema":
        _write_notices(notices, {**INVENTORY, "schema": "other"})
    elif change == "no_components":
        _write_notices(notices, {**INVENTORY, "components": []})
    else:
        (notices / "THIRD-PARTY-NOTICES.txt").write_text(" \n", encoding="utf-8")
    with pytest.raises(bundle.BundleError, match=refusal):
        bundle.assemble(
            version="1.0.0",
            image_ref=REF,
            image_digest=DIGEST,
            output=tmp_path / "out",
            licences_from=notices,
        )
    assert not (tmp_path / "out").exists()


def test_the_bundle_ships_the_files_the_notices_stage_writes() -> None:
    import scripts.write_third_party_notices as notices

    assert bundle.INVENTORY_SCHEMA == notices.INVENTORY_SCHEMA
    stage = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY --from=notices /licenses /opt/mechanical-librarian/licenses" in stage
    assert check.IMAGE_NOTICES == "/opt/mechanical-librarian/licenses"
    for name in bundle.THIRD_PARTY_NOTICES:
        assert name in (ROOT / "scripts/write_third_party_notices.py").read_text(
            encoding="utf-8"
        )


# --- the fresh-install check ------------------------------------------------


def test_the_check_uses_the_oldest_supported_audiobookshelf_by_digest() -> None:
    compatibility = (ROOT / "docs/reference/compatibility.md").read_text(
        encoding="utf-8"
    )
    assert f"| Audiobookshelf | {check.AUDIOBOOKSHELF_VERSION} or later" in (
        compatibility
    )
    assert re.fullmatch(
        rf"ghcr\.io/advplyr/audiobookshelf:{re.escape(check.AUDIOBOOKSHELF_VERSION)}"
        r"@sha256:[0-9a-f]{64}",
        check.AUDIOBOOKSHELF_IMAGE,
    )


def _release_download(tmp_path: Path) -> bundle.Bundle:
    """A download folder holding the bundle and the release's whole manifest."""
    built = _assemble(tmp_path / "download")
    built.checksums.write_text(
        check.release_manifest(built.checksums.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    return built


def test_the_release_manifest_lists_the_bundle_once_among_the_release_files(
    tmp_path: Path,
) -> None:
    built = _release_download(tmp_path)
    names = [
        line.split("  ", 1)[1]
        for line in built.checksums.read_text(encoding="utf-8").splitlines()
    ]
    assert names == [
        *check.RELEASE_MANIFEST_SIBLINGS,
        check.FFMPEG_SOURCE,
        built.archive.name,
    ]


def test_the_checksum_command_passes_on_the_release_manifest_with_only_the_bundle(
    tmp_path: Path,
) -> None:
    built = _release_download(tmp_path)
    command = check.install_command(check.INSTALL_COMMANDS[0], "p")
    assert check.run(*command, cwd=built.archive.parent) == (
        f"{built.archive.name}: OK"
    )
    check.verify_download(built.archive, "p")
    install = check.unpack(built.archive, tmp_path / "install")
    assert install.name == "mechanical-librarian-1.0.0-rc.1"
    assert (install / "compose.yaml").is_file()


def test_the_checksum_command_refuses_a_changed_archive(tmp_path: Path) -> None:
    built = _release_download(tmp_path)
    built.archive.write_bytes(built.archive.read_bytes() + b"\0")
    with pytest.raises(check.CheckError, match="checksum_mismatch"):
        check.verify_download(built.archive, "p")


def test_the_checksum_command_refuses_a_manifest_without_the_bundle(
    tmp_path: Path,
) -> None:
    built = _assemble(tmp_path / "download")
    built.checksums.write_text(check.release_manifest(""), encoding="utf-8")
    with pytest.raises(check.CheckError, match="checksum_mismatch"):
        check.verify_download(built.archive, "p")


@pytest.mark.parametrize(
    "output",
    ["", "image.txt: OK", "other-bundle.tar.gz: OK", "{name}: OK\n{name}: OK"],
    ids=["silent_success", "sibling_only", "other_name", "twice"],
)
def test_a_download_passes_only_on_one_ok_line_for_its_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    # macOS's sha256sum exits 0 with no output when nothing listed is present.
    built = _release_download(tmp_path)
    monkeypatch.setattr(
        check, "run", lambda *command, **options: output.format(name=built.archive.name)
    )
    with pytest.raises(check.CheckError, match="checksum_mismatch"):
        check.verify_download(built.archive, "p")


def test_the_checksum_command_refuses_a_second_bundle_line_that_differs(
    tmp_path: Path,
) -> None:
    built = _release_download(tmp_path)
    with built.checksums.open("a", encoding="utf-8") as manifest:
        manifest.write(f"{'0' * 64}  {built.archive.name}\n")
    with pytest.raises(check.CheckError, match="checksum_mismatch"):
        check.verify_download(built.archive, "p")


def test_a_run_that_stops_before_tagging_removes_no_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def missing(*command: str, **options: object) -> str:
        calls.append(command)
        raise check.CheckError(str(options.get("step")))

    def recorded(command: tuple[str, ...], **options: object) -> object:
        calls.append(tuple(command))
        return None

    monkeypatch.setattr(check, "run", missing)
    monkeypatch.setattr(check.subprocess, "run", recorded)
    with pytest.raises(check.CheckError, match="image_missing"):
        check.install_and_check("typo:1", "1.0.0", tmp_path, check.Report(), False)
    assert calls == [("docker", "image", "inspect", "typo:1", "--format", "{{.Id}}")]


def test_a_run_removes_only_the_tag_it_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[str] = []

    def docker(*command: str, **options: object) -> str:
        if command[:3] == ("docker", "image", "inspect"):
            return DIGEST
        if command[:3] == ("docker", "image", "tag"):
            return ""
        raise check.CheckError("stop_here")

    class Completed:
        returncode = 0
        stdout = DIGEST

    def subprocess_run(command: tuple[str, ...], **options: object) -> Completed:
        if tuple(command[:3]) == ("docker", "image", "rm"):
            removed.append(command[3])
        return Completed()

    monkeypatch.setattr(check, "run", docker)
    monkeypatch.setattr(check.subprocess, "run", subprocess_run)
    report = check.Report()
    with pytest.raises(check.CheckError, match="stop_here"):
        check.install_and_check("local:1", "1.0.0", tmp_path, report, False)
    project = report.facts["compose_project"]
    assert removed == [f"{check.RELEASE_IMAGE_REF}:{project}"]


def test_install_commands_run_in_a_project_of_their_own() -> None:
    commands = [check.install_command(c, "p") for c in check.INSTALL_COMMANDS]
    assert commands == [
        ["sha256sum", "--ignore-missing", "-c", "SHA256SUMS"],
        ["docker", "compose", "--project-name", "p", "up", "-d"],
        [
            "docker",
            "compose",
            "--project-name",
            "p",
            "exec",
            "-T",
            "mechanical-librarian",
            "cat",
            "/data/private/setup-claim-token",
        ],
    ]


def test_the_generated_book_is_readable_by_the_container_whatever_the_umask(
    tmp_path: Path,
) -> None:
    previous = os.umask(0o077)
    try:
        check.write_media(tmp_path / "media")
    finally:
        os.umask(previous)
    (book,) = (tmp_path / "media").rglob("*.epub")
    assert stat.S_IMODE(book.stat().st_mode) == 0o644
    folder = book.parent
    while folder != tmp_path:
        assert stat.S_IMODE(folder.stat().st_mode) == 0o755
        folder = folder.parent


def test_the_notes_address_for_another_machine_matches_its_binding() -> None:
    notes = (ROOT / bundle.INSTALL_SOURCE).read_text(encoding="utf-8")
    (block,) = [
        block
        for block in re.findall(r"```yaml\n(.*?)```", notes, flags=re.DOTALL)
        if "ports:" in block
    ]
    (binding,) = re.findall(r'- "([0-9.]+):([0-9]+):8443"', block)
    (origin,) = re.findall(r"ML_ORIGIN: (\S+)", block)
    assert origin == f"http://{binding[0]}:{binding[1]}"


def test_the_generated_book_is_an_epub_with_its_title_and_author(
    tmp_path: Path,
) -> None:
    check.write_media(tmp_path)
    (path,) = tmp_path.rglob("*.epub")
    assert path.relative_to(tmp_path).parts[:2] == (
        check.BOOK_AUTHOR,
        check.BOOK_TITLE,
    )
    with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as book:
        first = book.infolist()[0]
        assert (first.filename, first.compress_type) == ("mimetype", zipfile.ZIP_STORED)
        assert book.read("mimetype") == b"application/epub+zip"
        package = book.read("OEBPS/content.opf").decode()
    assert f"<dc:title>{check.BOOK_TITLE}</dc:title>" in package
    assert f"<dc:creator>{check.BOOK_AUTHOR}</dc:creator>" in package


def _bundle_compose() -> str:
    return bundle.release_compose(
        (ROOT / "compose.yaml").read_text(encoding="utf-8"), "1.0.0", f"{REF}@{DIGEST}"
    )


def test_the_media_is_mounted_read_only_in_both_containers(tmp_path: Path) -> None:
    compose = tmp_path / "compose.yaml"
    compose.write_text(_bundle_compose(), encoding="utf-8")
    check.add_media_folder(compose, tmp_path / "media")
    assert f"      - {tmp_path}/media:/media/books:ro\n" in compose.read_text(
        encoding="utf-8"
    )
    services = check.override(tmp_path / "media")["services"]
    assert isinstance(services, dict)
    # The override is the check's own server only; the install is compose.yaml.
    assert set(services) == {"audiobookshelf"}
    assert f"{tmp_path}/media:/books:ro" in services["audiobookshelf"]["volumes"]
    assert services["audiobookshelf"]["image"] == check.AUDIOBOOKSHELF_IMAGE
    # The test server is reached only from this host.
    assert services["audiobookshelf"]["ports"] == ["127.0.0.1::80"]


def test_the_compose_file_gains_only_the_media_folders_two_lines(
    tmp_path: Path,
) -> None:
    compose = tmp_path / "compose.yaml"
    compose.write_text(_bundle_compose(), encoding="utf-8")
    before = compose.read_text(encoding="utf-8").splitlines()
    check.add_media_folder(compose, tmp_path / "media")
    after = compose.read_text(encoding="utf-8").splitlines()
    assert len(after) == len(before)
    changed = [(old, new) for old, new in zip(before, after, strict=True) if old != new]
    assert changed == [
        (
            f"      {check.MOUNT_EXAMPLE}",
            "      ML_MOUNT_BOOKS: /books:/media/books",
        ),
        (
            f"      {check.VOLUME_EXAMPLE}",
            f"      - {tmp_path}/media:/media/books:ro",
        ),
    ]
    assert f"      ML_ORIGIN: {check.ORIGIN}" in after


@pytest.mark.parametrize(
    "example", [check.MOUNT_EXAMPLE, check.VOLUME_EXAMPLE], ids=["mount", "volume"]
)
@pytest.mark.parametrize("damage", ["removed", "twice"])
def test_a_compose_file_without_one_of_each_example_line_stops_the_check(
    tmp_path: Path, example: str, damage: str
) -> None:
    line = f"      {example}\n"
    compose = tmp_path / "compose.yaml"
    damaged = _bundle_compose().replace(line, "" if damage == "removed" else line * 2)
    compose.write_text(damaged, encoding="utf-8")
    with pytest.raises(check.CheckError, match="media_examples_missing"):
        check.add_media_folder(compose, tmp_path / "media")
    # A refused edit leaves the file as it was.
    assert compose.read_text(encoding="utf-8") == damaged


def test_the_install_notes_show_the_lines_the_compose_examples_stand_for() -> None:
    notes = (ROOT / bundle.INSTALL_SOURCE).read_text(encoding="utf-8")
    # The notes show each example line filled in, at the same container path.
    assert f"     {check.MOUNT_EXAMPLE.removeprefix('# ')}\n" in notes
    assert "     - /srv/media/books:/media/books:ro\n" in notes
    assert check.VOLUME_EXAMPLE.endswith(":/media/books:ro")


@pytest.mark.parametrize(
    ("display", "name"),
    [
        ("Books", "books"),
        ("My Audio Books!", "my-audio-books"),
        ("--Ünïcode--", "n-code"),
        ("!!!", "library"),
    ],
    ids=["plain", "spaces", "non_ascii", "nothing_left"],
)
def test_library_names_follow_the_setup_page(display: str, name: str) -> None:
    assert check.library_name(display) == name


def test_the_setup_page_names_libraries_the_same_way() -> None:
    page = (
        ROOT / "src/mechanical_librarian/interfaces/web/setup_frontend.py"
    ).read_text(encoding="utf-8")
    assert (
        "const escapeName=value=>String(value).replace(/[^a-z0-9_-]+/gi,'-')"
        ".replace(/^-+|-+$/g,'').toLowerCase().slice(0,64)||'library';"
    ) in page


class _FakeAudiobookshelf:
    def __init__(self, item: dict[str, object]) -> None:
        self.item = item

    def call(self, method: str, path: str, *_: object, **__: object):
        assert (method, path) == ("GET", "/api/items/item-1")
        return 200, json.loads(json.dumps(self.item))


def test_the_item_digest_moves_with_any_field_a_write_could_change() -> None:
    item: dict[str, object] = {
        "media": {"metadata": {"title": check.BOOK_TITLE}, "coverPath": None},
        "updatedAt": 1,
        "isMissing": False,
        "isInvalid": False,
        "lastScan": 1,
    }
    server = _FakeAudiobookshelf(item)
    library = check.Library("library-1", "item-1", "key")
    before = check.item_state(server, library)  # type: ignore[arg-type]
    item["lastScan"] = 2
    assert check.item_state(server, library) == before  # type: ignore[arg-type]
    item["media"] = {"metadata": {"title": "Changed"}, "coverPath": None}
    assert check.item_state(server, library) != before  # type: ignore[arg-type]


def test_a_report_passes_only_when_every_check_ran_and_passed() -> None:
    report = check.Report()
    assert not report.passed
    report.record("one", True)
    assert report.passed
    report.record("two", False, "why")
    assert not report.passed
    assert report.document()["status"] == "failed"


@pytest.mark.parametrize(
    ("value", "minimum", "supported"),
    [
        ("29.10.2", (25, 0), True),
        ("25.0.0", (25, 0), True),
        ("24.9.9", (25, 0), False),
        ("v2.24.4", (2, 24, 4), True),
        ("2.24.3-desktop.1", (2, 24, 4), False),
        ("2.25", (2, 24, 4), True),
        ("5.8.1", (2, 24, 4), True),
        ("unknown", (2, 24, 4), False),
    ],
    ids=[
        "new",
        "exact",
        "old",
        "prefixed",
        "old_desktop",
        "no_patch",
        "major",
        "unreadable",
    ],
)
def test_engine_and_compose_versions_are_compared_by_number(
    value: str, minimum: tuple[int, ...], supported: bool
) -> None:
    assert check.version_at_least(value, minimum) is supported


def _inspected(**changes: object) -> str:
    container: dict[str, dict[str, object] | str] = {
        "Image": DIGEST,
        "Config": {"User": "65532:65532"},
        "HostConfig": {
            "ReadonlyRootfs": True,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "PortBindings": {"8443/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]},
        },
    }
    host = container["HostConfig"]
    assert isinstance(host, dict)
    host.update(changes)
    return json.dumps([container])


@pytest.mark.parametrize(
    ("changes", "failed"),
    [
        ({}, set()),
        ({"ReadonlyRootfs": False}, {"read_only_root"}),
        ({"CapDrop": ["NET_RAW"]}, {"capabilities_dropped"}),
        ({"SecurityOpt": None}, {"no_new_privileges"}),
        (
            {
                "PortBindings": {
                    "8443/tcp": [
                        {"HostIp": "127.0.0.1", "HostPort": "8080"},
                        {"HostIp": "0.0.0.0", "HostPort": "8080"},
                    ]
                }
            },
            {"loopback_port_only"},
        ),
    ],
    ids=["hardened", "writable_root", "capabilities", "privileges", "second_binding"],
)
def test_hardening_fails_on_each_missing_protection(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object], failed: set[str]
) -> None:
    monkeypatch.setattr(check, "run", lambda *command, **options: _inspected(**changes))
    report = check.Report()
    check.check_hardening("container", DIGEST, report)
    assert {result["check"] for result in report.results if not result["passed"]} == (
        failed
    )
    assert len(report.results) == 6


def _install_folder(tmp_path: Path) -> Path:
    install = tmp_path / "install"
    install.mkdir()
    shutil.copy(ROOT / bundle.INSTALL_SOURCE, install / "INSTALL.md")
    (install / "compose.yaml").write_text(_bundle_compose(), encoding="utf-8")
    return install


def test_the_check_makes_the_notes_own_port_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install_folder(tmp_path)
    supplied = (install / "compose.yaml").read_text(encoding="utf-8")
    edited: list[str] = []

    def compose_config(*command: str, **options: object) -> str:
        assert command[-5:-3] == ("-f", str(tmp_path / "port-edit.yaml"))
        assert command[-3:] == ("config", "--format", "json")
        edited.append((tmp_path / "port-edit.yaml").read_text(encoding="utf-8"))
        return json.dumps(
            {
                "services": {
                    check.SERVICE: {
                        "ports": [{"host_ip": "192.0.2.10", "published": "8080"}]
                    }
                }
            }
        )

    monkeypatch.setattr(check, "run", compose_config)
    report = check.Report()
    check.check_port_edit(install, "project", report)
    # Only the binding changed, and the install's own file is untouched.
    assert edited == [
        supplied.replace('- "127.0.0.1:8080:8443"', '- "192.0.2.10:8080:8443"')
    ]
    assert edited[0] != supplied
    assert (install / "compose.yaml").read_text(encoding="utf-8") == supplied
    assert report.passed


def test_a_port_edit_that_keeps_the_supplied_binding_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install_folder(tmp_path)
    both = {
        "services": {
            check.SERVICE: {
                "ports": [
                    {"host_ip": "127.0.0.1", "published": "8080"},
                    {"host_ip": "192.0.2.10", "published": "8080"},
                ]
            }
        }
    }
    monkeypatch.setattr(check, "run", lambda *command, **options: json.dumps(both))
    report = check.Report()
    check.check_port_edit(install, "project", report)
    assert not report.passed


@pytest.mark.parametrize(
    ("name", "volume", "passed"),
    [
        (
            "mechanical-librarian",
            "mechanical-librarian_mechanical-librarian-data",
            True,
        ),
        (
            "mechanical-librarian-100",
            "mechanical-librarian-100_mechanical-librarian-data",
            False,
        ),
        ("mechanical-librarian", "elsewhere", False),
        ("mechanical-librarian", None, False),
    ],
)
def test_the_check_requires_the_project_and_volume_every_release_shares(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    volume: str | None,
    passed: bool,
) -> None:
    install = _install_folder(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "set-on-this-host")

    def compose_config(*command: str, **options: object) -> str:
        # The owner's own command: in the folder, with no name given to it.
        assert command == ("docker", "compose", "config", "--format", "json")
        assert options["cwd"] == install
        env = options["env"]
        assert isinstance(env, dict)
        assert "COMPOSE_PROJECT_NAME" not in env
        assert "PATH" in env
        volumes = {} if volume is None else {check.DATA_VOLUME: {"name": volume}}
        return json.dumps({"name": name, "volumes": volumes})

    monkeypatch.setattr(check, "run", compose_config)
    report = check.Report()
    check.check_project_name(install, report)
    assert report.passed is passed


@pytest.mark.parametrize("missing", ["notes", "compose"])
def test_a_port_instruction_the_check_cannot_follow_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    install = _install_folder(tmp_path)
    name, old = {
        "notes": ("INSTALL.md", '- "192.0.2.10:8080:8443"'),
        "compose": ("compose.yaml", check.SUPPLIED_BINDING),
    }[missing]
    target = install / name
    target.write_text(
        target.read_text(encoding="utf-8").replace(old, ""), encoding="utf-8"
    )
    monkeypatch.setattr(check, "run", lambda *command, **options: pytest.fail("ran"))
    with pytest.raises(check.CheckError, match="port_edit_missing"):
        check.check_port_edit(install, "project", check.Report())


def test_the_image_notices_are_copied_out_and_the_container_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []

    def docker(*command: str, **options: object) -> str:
        calls.append(command)
        if command[:2] == ("docker", "cp"):
            Path(command[3]).write_text("copied", encoding="utf-8")
        return ""

    removed: list[tuple[str, ...]] = []
    monkeypatch.setattr(check, "run", docker)
    monkeypatch.setattr(
        check.subprocess, "run", lambda command, **options: removed.append(command)
    )
    target = check.image_notices(f"{REF}@{DIGEST}", tmp_path / "notices", "p")
    assert calls == [
        ("docker", "create", "--name", "p-notices", f"{REF}@{DIGEST}"),
        *(
            (
                "docker",
                "cp",
                f"p-notices:/opt/mechanical-librarian/licenses/{name}",
                str(target / name),
            )
            for name in bundle.THIRD_PARTY_NOTICES
        ),
    ]
    assert sorted(path.name for path in target.iterdir()) == sorted(
        bundle.THIRD_PARTY_NOTICES
    )
    assert removed == [("docker", "rm", "-f", "p-notices")]


@pytest.mark.parametrize("tampered", [None, "LICENSES/THIRD-PARTY-NOTICES.txt"])
def test_the_image_must_carry_every_licence_the_bundle_ships(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tampered: str | None
) -> None:
    install = check.unpack(_assemble(tmp_path / "download").archive, tmp_path / "i")
    files = {
        name: hashlib.sha256((install / name).read_bytes()).hexdigest()
        for name in bundle.licence_members()
    }
    if tampered:
        files[tampered] = "0" * 64
    probe = json.dumps({"expression": check.LICENCE_EXPRESSION, "files": files})
    monkeypatch.setattr(check, "run", lambda *command, **options: probe)
    report = check.Report()
    check.check_licences([], install, report)
    assert report.passed is (tampered is None)
    assert report.facts["third_party_components"] == 1


def test_a_refused_bundle_stops_the_check_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(check, "preflight", lambda report: None)

    def refused(*arguments: object) -> None:
        raise bundle.BundleError("version_invalid")

    monkeypatch.setattr(check, "install_and_check", refused)
    assert check.main(["--image", "local", "--output", str(tmp_path / "v.json")]) == 1
    verdict = json.loads((tmp_path / "v.json").read_text(encoding="utf-8"))
    assert {"check": "stopped", "passed": False, "detail": "version_invalid"} in (
        verdict["checks"]
    )
