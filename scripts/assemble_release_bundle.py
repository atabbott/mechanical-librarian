#!/usr/bin/env python3
"""Assemble the release bundle: what someone downloads to install a release.

The bundle runs the published image by digest. Its Compose file is this
repository's `compose.yaml` with the source build replaced by that image and a
fixed project name, so it carries exactly the same hardening, and it is the one
file an owner edits to install. The rest is the install notes, the licences and the image's
third-party notices, which `--licences-from` names (the image's
`/opt/mechanical-librarian/licenses`, copied out). The tarball is
reproducible: the same inputs and `SOURCE_DATE_EPOCH` (else the commit time of
`HEAD`) give the same bytes with the same Python and zlib, so its `SHA256SUMS`
line can be checked against a rebuild on the release toolchain.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
BUNDLE_SCHEMA: Final = "release-bundle-v1"

# A release is `X.Y.Z`, a candidate `X.Y.Z-rc.N`; no leading zeros.
_NUMBER: Final = r"(?:0|[1-9][0-9]*)"
VERSION_PATTERN: Final = re.compile(
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-rc\.(?:[1-9][0-9]*))?"
)
# A repository name as Docker reads it, with an optional registry host and no
# tag or digest of its own: the digest is given separately.
_COMPONENT: Final = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_HOST: Final = (
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*(?::[0-9]{1,5})?"
)
IMAGE_REF_PATTERN: Final = re.compile(rf"(?:{_HOST}/)?{_COMPONENT}(?:/{_COMPONENT})*")
DIGEST_PATTERN: Final = re.compile(r"sha256:[0-9a-f]{64}")

# Compose names a project after its folder, and a bundle's folder carries its
# version, so without this line the next release would start beside the old one
# on an empty data volume. A clone in a folder of this name shares it, so a move
# from a source build to a release keeps its data.
COMPOSE_PROJECT_LINE: Final = "name: mechanical-librarian\n"
# The one block of `compose.yaml` the bundle replaces. Everything else in the
# file, including every hardening setting, is carried unchanged.
COMPOSE_BUILD_BLOCK: Final = (
    "    build:\n      context: .\n    image: mechanical-librarian:local\n"
)
INSTALL_SOURCE: Final = Path("release/INSTALL.md")
LICENCE_SOURCES: Final = (Path("LICENSE"), Path("LICENSES/Inter-OFL-1.1.txt"))
# What the image's notices stage writes (scripts/write_third_party_notices.py),
# shipped under LICENSES/.
THIRD_PARTY_NOTICES: Final = ("THIRD-PARTY-NOTICES.txt", "third-party-inventory.json")
INVENTORY_SCHEMA: Final = "third-party-inventory-v1"
CHECKSUMS_NAME: Final = "SHA256SUMS"


class BundleError(RuntimeError):
    """A fixed, value-free refusal to assemble the bundle."""


@dataclass(frozen=True)
class Bundle:
    archive: Path
    checksums: Path
    sha256: str
    members: tuple[str, ...]

    def summary(self, version: str, image: str) -> dict[str, object]:
        return {
            "schema": BUNDLE_SCHEMA,
            "version": version,
            "image": image,
            "archive": str(self.archive),
            "archive_sha256": self.sha256,
            "archive_bytes": self.archive.stat().st_size,
            "checksums": str(self.checksums),
            "members": list(self.members),
        }


def archive_name(version: str) -> str:
    return f"mechanical-librarian-{version}-bundle.tar.gz"


def image_reference(image_ref: str, image_digest: str) -> str:
    if IMAGE_REF_PATTERN.fullmatch(image_ref) is None:
        raise BundleError("image_ref_invalid")
    if DIGEST_PATTERN.fullmatch(image_digest) is None:
        raise BundleError("image_digest_invalid")
    return f"{image_ref}@{image_digest}"


def release_compose(source: str, version: str, image: str) -> str:
    """Return `compose.yaml` running `image` instead of building from source."""
    if source.count(COMPOSE_BUILD_BLOCK) != 1 or re.search(r"^name:", source, re.M):
        raise BundleError("compose_source_changed")
    replaced = source.replace(COMPOSE_BUILD_BLOCK, f"    image: {image}\n")
    return (
        f"# Mechanical Librarian {version}. Installing it is described in"
        " INSTALL.md beside this file.\n" + COMPOSE_PROJECT_LINE + replaced
    )


def install_notes(source: str, version: str, image: str) -> str:
    rendered = source.replace("{{version}}", version).replace("{{image}}", image)
    if "{{" in rendered or rendered == source:
        raise BundleError("install_notes_invalid")
    return rendered


def source_date_epoch(root: Path) -> int:
    value = os.environ.get("SOURCE_DATE_EPOCH")
    if value is None:
        completed = subprocess.run(
            ("git", "log", "-1", "--format=%ct", "HEAD"),
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        value = completed.stdout.strip() if completed.returncode == 0 else ""
    # USTAR holds an mtime of at most eleven octal digits.
    if re.fullmatch(r"[0-9]{1,12}", value) is None or int(value) > 0o77777777777:
        raise BundleError("source_date_epoch_invalid")
    return int(value)


def licence_members() -> tuple[str, ...]:
    """Every licence file the bundle ships, by its name in the bundle."""
    return (
        *(licence.as_posix() for licence in LICENCE_SOURCES),
        *(f"LICENSES/{name}" for name in THIRD_PARTY_NOTICES),
    )


def third_party_notices(directory: Path) -> dict[str, bytes]:
    """The image's notices as bundle members; refuse a missing or foreign set."""
    try:
        files = {
            f"LICENSES/{name}": (directory / name).read_bytes()
            for name in THIRD_PARTY_NOTICES
        }
        inventory = json.loads(files["LICENSES/third-party-inventory.json"])
    except (OSError, ValueError) as error:
        raise BundleError("third_party_notices_unreadable") from error
    if (
        not isinstance(inventory, dict)
        or inventory.get("schema") != INVENTORY_SCHEMA
        or not inventory.get("components")
        or not files["LICENSES/THIRD-PARTY-NOTICES.txt"].strip()
    ):
        raise BundleError("third_party_notices_invalid")
    return files


def bundle_files(
    root: Path, version: str, image: str, licences_from: Path
) -> dict[str, bytes]:
    """Name every bundle member, relative to the bundle directory, with its bytes."""
    notices = third_party_notices(licences_from)
    try:
        compose = (root / "compose.yaml").read_text(encoding="utf-8")
        install = (root / INSTALL_SOURCE).read_text(encoding="utf-8")
        files = {
            "compose.yaml": release_compose(compose, version, image).encode(),
            "INSTALL.md": install_notes(install, version, image).encode(),
        }
        for licence in LICENCE_SOURCES:
            files[licence.as_posix()] = (root / licence).read_bytes()
    except (OSError, UnicodeDecodeError) as error:
        raise BundleError("bundle_source_unreadable") from error
    return files | notices


def _tar_entry(name: str, mtime: int, *, size: int = 0, mode: int) -> tarfile.TarInfo:
    entry = tarfile.TarInfo(name)
    entry.size = size
    entry.mtime = mtime
    entry.mode = mode
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = ""
    return entry


def archive_bytes(directory: str, files: dict[str, bytes], mtime: int) -> bytes:
    """Return the gzipped tarball, identical for identical inputs."""
    names = sorted(files)
    folders = sorted(
        {
            "/".join(name.split("/")[:depth])
            for name in names
            for depth in range(1, name.count("/") + 1)
        }
    )
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        root = _tar_entry(directory, mtime, mode=0o755)
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        for folder in folders:
            entry = _tar_entry(f"{directory}/{folder}", mtime, mode=0o755)
            entry.type = tarfile.DIRTYPE
            archive.addfile(entry)
        for name in names:
            content = files[name]
            entry = _tar_entry(
                f"{directory}/{name}", mtime, size=len(content), mode=0o644
            )
            archive.addfile(entry, io.BytesIO(content))
    compressed = io.BytesIO()
    with gzip.GzipFile(
        filename="", mode="wb", fileobj=compressed, mtime=0, compresslevel=9
    ) as stream:
        stream.write(raw.getvalue())
    return compressed.getvalue()


def assemble(
    *,
    version: str,
    image_ref: str,
    image_digest: str,
    output: Path,
    licences_from: Path,
    root: Path = ROOT,
) -> Bundle:
    if VERSION_PATTERN.fullmatch(version) is None:
        raise BundleError("version_invalid")
    image = image_reference(image_ref, image_digest)
    archive_path = output / archive_name(version)
    checksums_path = output / CHECKSUMS_NAME
    if archive_path.exists() or checksums_path.exists():
        raise BundleError("output_exists")
    files = bundle_files(root, version, image, licences_from)
    content = archive_bytes(
        f"mechanical-librarian-{version}", files, source_date_epoch(root)
    )
    digest = hashlib.sha256(content).hexdigest()
    try:
        output.mkdir(parents=True, exist_ok=True)
        archive_path.write_bytes(content)
        # `sha256sum -c SHA256SUMS` reads this line as written.
        checksums_path.write_text(f"{digest}  {archive_path.name}\n", encoding="utf-8")
    except OSError as error:
        raise BundleError("output_unwritable") from error
    return Bundle(
        archive=archive_path,
        checksums=checksums_path,
        sha256=digest,
        members=tuple(sorted(files)),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", required=True, help="X.Y.Z or X.Y.Z-rc.N")
    parser.add_argument(
        "--image-ref",
        required=True,
        help="repository the image is published to, without tag or digest",
    )
    parser.add_argument("--image-digest", required=True, help="sha256:<64 hex>")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--licences-from",
        required=True,
        type=Path,
        help="the image's /opt/mechanical-librarian/licenses, copied out",
    )
    arguments = parser.parse_args(argv)
    try:
        bundle = assemble(
            version=arguments.version,
            image_ref=arguments.image_ref,
            image_digest=arguments.image_digest,
            output=arguments.output,
            licences_from=arguments.licences_from,
        )
    except BundleError as error:
        sys.stderr.write(f"release bundle refused: {error}\n")
        return 1
    image = image_reference(arguments.image_ref, arguments.image_digest)
    print(
        json.dumps(
            bundle.summary(arguments.version, image),
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
