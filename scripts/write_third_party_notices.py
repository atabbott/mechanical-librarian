#!/usr/bin/env python3
"""Write the third-party notices and component inventory the image ships.

The container build runs this in its `notices` stage, on the same base image
as the shipped stage, and copies the two files it writes into
`/opt/mechanical-librarian/licenses/`. It reads only what the build already
holds or can verify by hash: the installed Python environments, the browser
bundle's notice list from the frontend build, the pinned FFmpeg source's
licence, the Debian package database, the CPython source release the base
image records (`PYTHON_SHA256`), and the Rust crate archives pydantic-core's
own SBOM names with their SHA-256. Every component must come with a licence
text or a reviewed reason why none is needed; anything else stops the build.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import platform
import re
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.request
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from email.parser import HeaderParser
from pathlib import Path

INVENTORY_SCHEMA = "third-party-inventory-v1"
BROWSER_SCHEMA = "browser-bundle-notices-v1"
NOTICES_NAME = "THIRD-PARTY-NOTICES.txt"
INVENTORY_NAME = "third-party-inventory.json"
PRODUCT_DISTRIBUTION = "mechanical-librarian"
LICENCE_NAME = re.compile(
    r"(licen[cs]e|copying|notice|copyright|unlicense)([-._].*)?", re.IGNORECASE
)
SECTIONS = {
    "ffmpeg": "FFmpeg",
    "font": "Typeface",
    "browser": "Browser interface packages",
    "python": "Python packages",
    "bundled": "Code built into Python packages",
    "interpreter": "Python interpreter",
    "debian": "Debian packages",
}
SECTION_INTROS = {
    "ffmpeg": "The image runs FFmpeg's ffprobe to read audiobook files.",
    "font": "The browser interface serves the Inter typeface.",
    "browser": (
        "These npm packages are compiled into the browser interface's JavaScript."
    ),
    "python": (
        "These Python packages are installed in the image: the application's "
        "runtime dependencies, and pip from the base image."
    ),
    "bundled": (
        "These components are compiled into the Python packages above. "
        "Pillow's own licence, above, carries the texts of the libraries it "
        "bundles. Components marked as not in the image are named by a "
        "package's own bill of materials but are only used to build it or are "
        "built only for other platforms."
    ),
    "interpreter": (
        "The Python interpreter comes from the official python image. The "
        "texts below are from its source release, verified by the SHA-256 "
        "the image records."
    ),
    "debian": (
        "The base image is Debian 12. Each package's copyright and licence "
        "file is in the image at the path given. Debian publishes the source "
        "of every package version at the address given."
    ),
}
INTRO = """\
This file lists every third-party component in the Mechanical Librarian
container image and in its browser interface, with the licence text of each.
It is generated when the image is built, and the build fails if a component
has no licence text. third-party-inventory.json, in the same folder, lists
the same components with the name, version and licence of each and where its
licence text came from. Mechanical Librarian itself is licensed under
AGPL-3.0-or-later. Its licence and the licence of the Inter typeface
(OFL-1.1) are in the installed package's metadata, not in this file.
"""

# Distributions that ship compiled code, and how the code compiled into them
# is accounted for. A new native distribution stops the build until it is
# reviewed and added here.
NATIVE_DISTRIBUTIONS = {
    "argon2-cffi-bindings": "supplement",
    "cffi": "supplement",
    "pillow": "vendored-libraries",
    "pydantic-core": "cargo-sbom",
}
# (component, licence, vendored text) for code a wheel links statically
# without carrying its notice. Evidence: `cffistatic_ffi_call` in
# `_cffi_backend`, and `argon2_hash` in `_argon2_cffi_bindings/_ffi`.
SUPPLEMENTS = {
    "argon2-cffi-bindings": ("libargon2", "CC0-1.0 OR Apache-2.0", "libargon2.txt"),
    "cffi": ("libffi", "MIT", "libffi.txt"),
}
# Libraries auditwheel vendors into `<package>.libs/`, by file stem, and the
# heading in that package's licence file that carries each one's notice.
VENDORED_LIBRARY_HEADINGS = {
    "libXau": "XAU",
    "libavif": "LIBAVIF",
    "libbrotlicommon": "BROTLI",
    "libbrotlidec": "BROTLI",
    "libfreetype": "FREETYPE2",
    "libharfbuzz": "HARFBUZZ",
    "libjpeg": "LIBJPEG",
    "liblcms2": "LCMS2",
    "liblzma": "LIBLZMA",
    "libopenjp2": "OPENJPEG",
    "libpng16": "LIBPNG",
    "libsharpyuv": "LIBWEBP",
    "libtiff": "LIBTIFF",
    "libwebp": "LIBWEBP",
    "libwebpdemux": "LIBWEBP",
    "libwebpmux": "LIBWEBP",
    "libxcb": "XCB",
    "libzstd": "ZSTD",
}
VENDORED_LIBRARY = re.compile(r"(?P<stem>.+?)-[0-9a-f]{8}\.so(?:\.(?P<version>.+))?")
# Crates in pydantic-core's SBOM that are only compiled for other targets and
# ship no licence file of their own.
CRATES_NOT_BUILT_FOR_LINUX = {
    "r-efi": "built only for UEFI targets",
    "wit-bindgen-rt": "built only for WebAssembly targets",
}
# Each package in CPython's `Misc/sbom.spdx.json`, whose licence fields say
# NOASSERTION: its licence, and the source file or `Doc/license.rst` section
# that carries its notice (None: not built on Linux).
INCORPORATED_SECTION = "Licenses and Acknowledgements for Incorporated Software"
CPYTHON_SBOM_NOTICES: dict[str, tuple[str, str | None]] = {
    "expat": ("MIT", "Modules/expat/COPYING"),
    "hacl-star": ("MIT", "Modules/_hacl/Hacl_Hash_SHA2.c"),
    "macholib": ("MIT", None),
    "mpdecimal": ("BSD-2-Clause", "libmpdec"),
}
SNAPSHOT_URL = "https://snapshot.debian.org/package/{source}/{version}/"


class NoticeError(RuntimeError):
    """A component cannot be accounted for; the message names it."""


@dataclass(frozen=True)
class Text:
    name: str
    text: str


@dataclass(frozen=True)
class Component:
    section: str
    name: str
    version: str
    licence: str
    text_from: str
    texts: tuple[Text, ...] = ()
    details: tuple[str, ...] = ()
    in_image: bool = True
    reason: str = ""


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def fetch(url: str, sha256: str, *, attempts: int = 3) -> bytes:
    """Download `url` and refuse it unless its SHA-256 is `sha256`."""
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                data: bytes = response.read()
            break
        except OSError as error:
            if attempt == attempts - 1:
                raise NoticeError(f"cannot download {url}: {error}") from error
            time.sleep(2**attempt)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise NoticeError(f"{url} does not match its SHA-256 {sha256}")
    return data


def archive_members(data: bytes, root: str) -> dict[str, bytes]:
    """Read the regular files directly under `root` in a tar archive."""
    members: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            parts = member.name.split("/")
            if not member.isfile() or len(parts) != 2 or parts[0] != root:
                continue
            extracted = archive.extractfile(member)
            if extracted is not None:
                members[parts[1]] = extracted.read()
    return members


def archive_file(archive: tarfile.TarFile, name: str) -> str:
    try:
        member = archive.getmember(name)
    except KeyError as error:
        raise NoticeError(f"CPython source has no {name}") from error
    extracted = archive.extractfile(member) if member.isfile() else None
    if extracted is None:
        raise NoticeError(f"CPython source {name} is not a regular file")
    return extracted.read().decode("utf-8")


def licence_texts(files: Iterable[tuple[str, bytes]]) -> tuple[Text, ...]:
    return tuple(
        Text(name, data.decode("utf-8", errors="replace"))
        for name, data in sorted(files)
        if LICENCE_NAME.fullmatch(name)
    )


# --- FFmpeg ---------------------------------------------------------------


def ffmpeg_component(directory: Path, ffprobe: Path) -> Component:
    source = json.loads((directory / "source.json").read_text(encoding="utf-8"))
    version, url, sha256 = source["version"], source["url"], source["sha256"]

    def run(flag: str) -> str:
        completed = subprocess.run(
            [str(ffprobe), "-hide_banner", flag],
            check=True,
            capture_output=True,
            text=True,
        )
        return completed.stdout.strip()

    banner = subprocess.run(
        [str(ffprobe), "-version"], check=True, capture_output=True, text=True
    ).stdout.splitlines()[0]
    if not banner.startswith(f"ffprobe version {version} "):
        raise NoticeError(f"ffprobe reports {banner!r}, not FFmpeg {version}")
    statement = run("-L")
    configuration = run("-buildconf")
    words = " ".join(statement.split())
    if "GNU Lesser General Public License" not in words or (
        "version 2.1 of the License" not in words
    ):
        raise NoticeError("ffprobe is not licensed under LGPL-2.1-or-later")
    flags = set(configuration.split())
    for flag in ("--enable-gpl", "--enable-nonfree", "--enable-version3"):
        if flag in flags:
            raise NoticeError(f"ffprobe was configured with {flag}")
    text = (directory / "COPYING.LGPLv2.1").read_text(encoding="utf-8")
    return Component(
        section="ffmpeg",
        name="FFmpeg (ffprobe)",
        version=version,
        licence="LGPL-2.1-or-later",
        text_from=f"COPYING.LGPLv2.1 in the FFmpeg {version} source release",
        texts=(Text("COPYING.LGPLv2.1", text),),
        details=(
            f"Built from the FFmpeg {version} source release: {url}",
            f"SHA-256 of that archive: {sha256}",
            "Build configuration, as ffprobe -buildconf reports it:",
            *(f"  {line.strip()}" for line in configuration.splitlines()[1:]),
            "",
            statement,
        ),
    )


# --- Typeface and browser bundle -------------------------------------------


def font_component(path: Path) -> Component:
    text = path.read_text(encoding="utf-8")
    found = re.search(r"@fontsource-variable/inter\s+(\S+)", text)
    if found is None:
        raise NoticeError(f"{path.name} names no @fontsource-variable/inter version")
    return Component(
        section="font",
        name="Inter",
        version=found[1],
        licence="OFL-1.1",
        text_from="LICENSES/Inter-OFL-1.1.txt",
        texts=(Text(path.name, text),),
    )


def browser_components(path: Path) -> list[Component]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema") != BROWSER_SCHEMA:
        raise NoticeError(f"{path.name} is not a {BROWSER_SCHEMA} document")
    components = []
    for package in document["packages"]:
        files = tuple(Text(item["name"], item["text"]) for item in package["files"])
        if not files:
            raise NoticeError(f"browser package {package['name']} has no licence")
        components.append(
            Component(
                section="browser",
                name=package["name"],
                version=package["version"],
                licence=package["license"],
                text_from="the npm package's licence files",
                texts=files,
            )
        )
    return components


# --- Python distributions --------------------------------------------------


@dataclass(frozen=True)
class Distribution:
    name: str
    version: str
    licence: str
    site: Path
    info: Path
    record: tuple[str, ...]

    @property
    def native(self) -> bool:
        return any(re.search(r"\.so(\.|$)", path) for path in self.record)


def distributions(site: Path) -> Iterator[Distribution]:
    for info in sorted(site.glob("*.dist-info")):
        metadata = HeaderParser().parsestr(
            (info / "METADATA").read_text(encoding="utf-8")
        )
        licence = metadata.get("License-Expression") or metadata.get("License")
        record = (info / "RECORD").read_text(encoding="utf-8").splitlines()
        yield Distribution(
            name=canonical(metadata["Name"]),
            version=metadata["Version"],
            licence=(licence or "not declared").strip(),
            site=site,
            info=info,
            record=tuple(line.rsplit(",", 2)[0] for line in record if line),
        )


def distribution_texts(distribution: Distribution) -> tuple[Text, ...]:
    licences = distribution.info / "licenses"
    if licences.is_dir():
        paths = sorted(path for path in licences.rglob("*") if path.is_file())
        texts = tuple(
            Text(
                path.relative_to(licences).as_posix(),
                path.read_text(encoding="utf-8", errors="replace"),
            )
            for path in paths
        )
    else:
        texts = licence_texts(
            (path.name, path.read_bytes())
            for path in distribution.info.iterdir()
            if path.is_file()
        )
    if not texts:
        raise NoticeError(
            f"Python package {distribution.name} {distribution.version} "
            "has no licence file"
        )
    return texts


def vendored_libraries(
    distribution: Distribution, texts: tuple[Text, ...]
) -> list[Component]:
    headings = {line.strip() for text in texts for line in text.text.splitlines()}
    components = []
    for path in distribution.record:
        directory, _, file = path.rpartition("/")
        if not directory.endswith(".libs") or "/" in directory:
            continue
        matched = VENDORED_LIBRARY.fullmatch(file)
        stem = matched["stem"] if matched else file
        heading = VENDORED_LIBRARY_HEADINGS.get(stem)
        if heading is None or heading not in headings:
            raise NoticeError(
                f"{distribution.name} vendors {file}, and its licence has no "
                "reviewed section for it"
            )
        components.append(
            Component(
                section="bundled",
                name=f"{stem} (in {distribution.name})",
                version=(matched["version"] or "") if matched else "",
                licence=f"given in {distribution.name}'s licence",
                text_from=f"{distribution.name}'s licence, section {heading}",
            )
        )
    return components


def supplement(distribution: Distribution, texts_directory: Path) -> Component:
    component, licence, file = SUPPLEMENTS[distribution.name]
    return Component(
        section="bundled",
        name=f"{component} (in {distribution.name})",
        version="",
        licence=licence,
        text_from=f"scripts/third_party_notice_texts/{file}",
        texts=(Text(file, (texts_directory / file).read_text(encoding="utf-8")),),
    )


def cargo_components(distribution: Distribution, crates_url: str) -> list[Component]:
    sboms = sorted((distribution.info / "sboms").glob("*.json"))
    if not sboms:
        raise NoticeError(f"{distribution.name} has no SBOM to list its crates")
    components = []
    for sbom in sboms:
        document = json.loads(sbom.read_text(encoding="utf-8"))
        for entry in document.get("components", []):
            components.append(crate_component(distribution, entry, crates_url))
    return components


def crate_component(
    distribution: Distribution, entry: dict[str, object], crates_url: str
) -> Component:
    name, version = str(entry.get("name")), str(entry.get("version"))
    if not str(entry.get("purl", "")).startswith("pkg:cargo/"):
        raise NoticeError(f"{distribution.name} SBOM lists non-crate {name} {version}")
    licences = entry.get("licenses") or []
    licence = "not declared"
    if isinstance(licences, list) and licences:
        first = licences[0]
        if isinstance(first, dict):
            declared = first.get("expression") or first.get("license", {})
            if isinstance(declared, dict):
                declared = declared.get("id") or declared.get("name")
            licence = str(declared)
    owner = f"in {distribution.name}"
    if entry.get("scope") == "excluded":
        return Component(
            section="bundled",
            name=f"{name} ({owner})",
            version=version,
            licence=licence,
            text_from="",
            in_image=False,
            reason=f"used only to build {distribution.name}",
        )
    hashes = entry.get("hashes") or []
    sha256 = next(
        (
            item["content"]
            for item in hashes
            if isinstance(item, dict) and item.get("alg") == "SHA-256"
        ),
        None,
    )
    if not isinstance(sha256, str):
        raise NoticeError(f"crate {name} {version} has no SHA-256 in the SBOM")
    data = fetch(f"{crates_url}/{name}/{name}-{version}.crate", sha256)
    files = archive_members(data, f"{name}-{version}")
    manifest = tomllib.loads(files.get("Cargo.toml", b"").decode("utf-8"))
    library = manifest.get("lib", {})
    proc_macro = library.get("proc-macro") or library.get("proc_macro")
    texts = licence_texts(files.items())
    if proc_macro:
        reason = "a compile-time macro; none of its code is in the binary"
    else:
        reason = CRATES_NOT_BUILT_FOR_LINUX.get(name, "")
    if not texts and not reason:
        raise NoticeError(f"crate {name} {version} has no licence file")
    return Component(
        section="bundled",
        name=f"{name} ({owner})",
        version=version,
        licence=licence,
        text_from="" if reason else f"the {name} {version} crate archive",
        texts=() if reason else texts,
        in_image=not reason,
        reason=reason,
    )


def python_components(
    sites: Iterable[Path], texts_directory: Path, crates_url: str
) -> list[Component]:
    components = []
    for site in sites:
        for distribution in distributions(site):
            if distribution.name == PRODUCT_DISTRIBUTION:
                continue
            texts = distribution_texts(distribution)
            components.append(
                Component(
                    section="python",
                    name=distribution.name,
                    version=distribution.version,
                    licence=distribution.licence,
                    text_from=f"{distribution.info.name} in {site}",
                    texts=texts,
                )
            )
            if not distribution.native:
                continue
            handling = NATIVE_DISTRIBUTIONS.get(distribution.name)
            if handling == "vendored-libraries":
                components.extend(vendored_libraries(distribution, texts))
            elif handling == "cargo-sbom":
                components.extend(cargo_components(distribution, crates_url))
            elif handling == "supplement":
                components.append(supplement(distribution, texts_directory))
            else:
                raise NoticeError(
                    f"Python package {distribution.name} ships compiled code "
                    "that no reviewed notice accounts for"
                )
    return components


# --- CPython ----------------------------------------------------------------


def hacl_notice(source: str) -> str:
    found = re.match(r"\s*/\*(.*?)\*/", source, re.DOTALL)
    if found is None or "MIT License" not in found[1]:
        raise NoticeError("HACL* source carries no MIT licence header")
    lines = (re.sub(r"^\s*\* ?", "", line) for line in found[1].splitlines())
    return "\n".join(lines).strip() + "\n"


def cpython_components(url: str, sha256: str, version: str) -> list[Component]:
    if platform.python_version() != version:
        raise NoticeError(
            f"the interpreter is {platform.python_version()}, not {version}"
        )
    root = f"Python-{version}"
    with tarfile.open(fileobj=io.BytesIO(fetch(url, sha256))) as archive:
        licence = archive_file(archive, f"{root}/LICENSE")
        documentation = archive_file(archive, f"{root}/Doc/license.rst")
        sbom = json.loads(archive_file(archive, f"{root}/Misc/sbom.spdx.json"))
        sources = {
            path: archive_file(archive, f"{root}/{path}")
            for _, path in CPYTHON_SBOM_NOTICES.values()
            if path is not None and "/" in path
        }
    start = documentation.find(INCORPORATED_SECTION)
    if start < 0:
        raise NoticeError(f"CPython {version} license.rst has no incorporated list")
    incorporated = documentation[start:]
    components = [
        Component(
            section="interpreter",
            name="CPython",
            version=version,
            licence="PSF-2.0",
            text_from=f"LICENSE and Doc/license.rst in Python-{version}.tar.xz",
            texts=(
                Text("LICENSE", licence),
                Text("Doc/license.rst (incorporated software)", incorporated),
            ),
            details=(f"Source release: {url}", f"SHA-256: {sha256}"),
        )
    ]
    for package in sorted(sbom["packages"], key=lambda item: item["name"]):
        name = package["name"]
        if name not in CPYTHON_SBOM_NOTICES:
            raise NoticeError(f"CPython incorporates {name}, which has no notice")
        licence_id, notice = CPYTHON_SBOM_NOTICES[name]
        incorporated_component = Component(
            section="interpreter",
            name=f"{name} (in CPython)",
            version=str(package.get("versionInfo", "")),
            licence=licence_id,
            text_from="",
        )
        if notice is None:
            components.append(
                replace(
                    incorporated_component,
                    in_image=False,
                    reason="used only on macOS",
                )
            )
        elif "/" not in notice:
            if f"\n{notice}\n" not in incorporated:
                raise NoticeError(f"CPython license.rst has no {notice} section")
            components.append(
                replace(
                    incorporated_component,
                    text_from=f"section {notice} of the CPython text",
                )
            )
        else:
            text = sources[notice]
            if notice.endswith(".c"):
                text = hacl_notice(text)
            components.append(
                replace(
                    incorporated_component,
                    text_from=f"{notice} in Python-{version}.tar.xz",
                    texts=(Text(notice.rsplit("/", 1)[1], text),),
                )
            )
    return components


# --- Debian ---------------------------------------------------------------


def debian_components(root: Path) -> list[Component]:
    status = (root / "var/lib/dpkg/status").read_text(encoding="utf-8")
    components = []
    for paragraph in status.strip().split("\n\n"):
        fields = HeaderParser().parsestr(paragraph)
        if not str(fields.get("Status", "")).endswith(" installed"):
            continue
        package, version = fields["Package"], fields["Version"]
        source, _, source_version = str(fields.get("Source") or package).partition(" ")
        source_version = source_version.strip("()") or version
        copyright_path = f"/usr/share/doc/{package}/copyright"
        if not (root / copyright_path.lstrip("/")).exists():
            raise NoticeError(f"Debian package {package} has no {copyright_path}")
        components.append(
            Component(
                section="debian",
                name=package,
                version=version,
                licence="given in its copyright file",
                text_from=copyright_path,
                details=(
                    "Source: "
                    + SNAPSHOT_URL.format(source=source, version=source_version),
                ),
            )
        )
    return components


# --- Output ---------------------------------------------------------------


def ordered(components: Iterable[Component]) -> list[Component]:
    order = list(SECTIONS)
    return sorted(
        components,
        key=lambda item: (order.index(item.section), item.name, item.version),
    )


def render_notices(components: list[Component]) -> str:
    rule = "=" * 78
    lines = ["THIRD-PARTY NOTICES", "", INTRO.rstrip("\n"), "", "Contents", ""]
    sections = [key for key in SECTIONS if any(c.section == key for c in components)]
    for number, key in enumerate(sections, 1):
        lines.append(f"  {number}. {SECTIONS[key]}")
    printed: dict[str, str] = {}
    for number, key in enumerate(sections, 1):
        lines += ["", rule, f"{number}. {SECTIONS[key]}", rule, "", SECTION_INTROS[key]]
        for component in (c for c in components if c.section == key):
            title = f"{component.name} {component.version}".strip()
            lines += ["", "-" * 78, title, f"Licence: {component.licence}"]
            if not component.in_image:
                lines.append(f"Not in the image: {component.reason}.")
                continue
            if component.text_from and not component.texts:
                lines.append(f"Licence text: {component.text_from}.")
            if component.details:
                lines += ["", *component.details]
            for text in component.texts:
                digest = hashlib.sha256(text.text.encode("utf-8")).hexdigest()
                if digest in printed:
                    lines += ["", f"[{text.name}: same text as {printed[digest]}]"]
                    continue
                printed[digest] = f"{text.name} of {title}"
                lines += ["", f"[{text.name}]", "", text.text.rstrip("\n")]
    return "\n".join(lines) + "\n"


def render_inventory(components: list[Component]) -> str:
    entries = []
    for component in components:
        entry: dict[str, object] = {
            "section": component.section,
            "name": component.name,
            "version": component.version,
            "licence": component.licence,
            "in_image": component.in_image,
        }
        if component.in_image:
            entry["licence_text_from"] = component.text_from
            entry["licence_files"] = [text.name for text in component.texts]
        else:
            entry["reason"] = component.reason
        entries.append(entry)
    document = {"schema": INVENTORY_SCHEMA, "components": entries}
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def write(output: Path, components: Iterable[Component]) -> None:
    if output.exists():
        raise NoticeError(f"{output} already exists")
    items = ordered(components)
    output.mkdir(mode=0o755, parents=True)
    for name, content in (
        (NOTICES_NAME, render_notices(items)),
        (INVENTORY_NAME, render_inventory(items)),
    ):
        path = output / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o644)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--site-packages", type=Path, action="append", required=True)
    parser.add_argument("--browser-notices", type=Path, required=True)
    parser.add_argument("--font-licence", type=Path, required=True)
    parser.add_argument("--ffmpeg-dir", type=Path, required=True)
    parser.add_argument("--ffprobe", type=Path, required=True)
    parser.add_argument("--supplement-texts", type=Path, required=True)
    parser.add_argument("--crates-url", default="https://static.crates.io/crates")
    parser.add_argument("--cpython-source-url", required=True)
    parser.add_argument("--cpython-sha256", required=True)
    parser.add_argument("--cpython-version", required=True)
    parser.add_argument("--root", type=Path, default=Path("/"))
    options = parser.parse_args(arguments)
    try:
        write(
            options.output,
            [
                ffmpeg_component(options.ffmpeg_dir, options.ffprobe),
                font_component(options.font_licence),
                *browser_components(options.browser_notices),
                *python_components(
                    options.site_packages, options.supplement_texts, options.crates_url
                ),
                *cpython_components(
                    options.cpython_source_url,
                    options.cpython_sha256,
                    options.cpython_version,
                ),
                *debian_components(options.root),
            ],
        )
    except NoticeError as error:
        print(f"third-party notices: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
