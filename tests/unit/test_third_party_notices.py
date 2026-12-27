from __future__ import annotations

import hashlib
import http.client
import io
import json
import platform
import re
import tarfile
from pathlib import Path
from typing import Literal

import pytest
from scripts import write_third_party_notices as notices

ROOT = Path(__file__).parents[2]
MIT = "MIT License\n\nCopyright (c) Example Authors\n"
APACHE = "Apache License\nVersion 2.0, January 2004\n"
RUSTC = "1" * 40
STD_LOCK = """
version = 4

[[package]]
name = "std"
version = "0.0.0"
dependencies = ["core", "compiler_builtins", "gimli", "rand"]

[[package]]
name = "core"
version = "0.0.0"

[[package]]
name = "compiler_builtins"
version = "0.1.160"

[[package]]
name = "gimli"
version = "0.34.0"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "rand"
version = "0.9.5"
source = "registry+https://github.com/rust-lang/crates.io-index"
"""


def _dist(
    site: Path,
    name: str,
    *,
    version: str = "1.0",
    licence: str | None = "MIT",
    licences: dict[str, str] | None = None,
    legacy: dict[str, str] | None = None,
    record: tuple[str, ...] = (),
) -> Path:
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    header = f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n"
    if licence is not None:
        header += f"License-Expression: {licence}\n"
    (info / "METADATA").write_text(header + "\nlong description\n")
    lines = [f"{name}/__init__.py,sha256=x,1", *(f"{path},," for path in record)]
    (info / "RECORD").write_text("\n".join(lines) + "\n")
    for relative, text in (licences or {}).items():
        path = info / "licenses" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for file, text in (legacy or {}).items():
        (info / file).write_text(text)
    return info


def _tar(files: dict[str, bytes], mode: Literal["w:gz", "w:xz"]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


def _crate(
    mirror: Path,
    name: str,
    version: str,
    *,
    files: dict[str, str] | None = None,
    proc_macro: bool = False,
) -> str:
    manifest = f'[package]\nname = "{name}"\nversion = "{version}"\n'
    if proc_macro:
        manifest += "\n[lib]\nproc-macro = true\n"
    contents = {f"{name}-{version}/Cargo.toml": manifest.encode()}
    contents[f"{name}-{version}/src/lib.rs"] = b"// code\n"
    for file, text in (files if files is not None else {"LICENSE-MIT": MIT}).items():
        contents[f"{name}-{version}/{file}"] = text.encode()
    data = _tar(contents, "w:gz")
    path = mirror / name / f"{name}-{version}.crate"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _sbom_entry(
    name: str, version: str, sha256: str | None, *, scope: str = "required"
) -> dict[str, object]:
    entry: dict[str, object] = {
        "type": "library",
        "name": name,
        "version": version,
        "scope": scope,
        "purl": f"pkg:cargo/{name}@{version}",
        "licenses": [{"expression": "MIT OR Apache-2.0"}],
    }
    if sha256 is not None:
        entry["hashes"] = [{"alg": "SHA-256", "content": sha256}]
    return entry


def _cargo_dist(
    site: Path,
    entries: list[dict[str, object]],
    *,
    linked: tuple[str, ...] = (),
    rustc: str = RUSTC,
) -> None:
    binary = "pydantic_core/_pydantic_core.cpython-315-x86_64-linux-gnu.so"
    info = _dist(site, "pydantic-core", licences={"LICENSE": MIT}, record=(binary,))
    (info / "sboms").mkdir()
    (info / "sboms" / "crates.cdx.json").write_text(
        json.dumps({"bomFormat": "CycloneDX", "components": entries})
    )
    strings = [f"/rustc/{rustc}/library/core/src/lib.rs"]
    strings += [f"/cargo/registry/0123/{crate}/src/lib.rs" for crate in linked]
    (site / binary).parent.mkdir(parents=True)
    (site / binary).write_bytes(b"\x7fELF\0" + "\0".join(strings).encode())


@pytest.fixture(autouse=True)
def _rust_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reviewed toolchain whose `rust-src` archive is in the test mirror."""
    root, library = "rust-src-9.9.9", "rust-src-9.9.9/" + notices.RUST_LIBRARY
    builtins = f"{library}/compiler-builtins"
    files = {
        f"{root}/COPYRIGHT": b"Rust copyright\n",
        f"{root}/LICENSE-APACHE": APACHE.encode(),
        f"{root}/LICENSE-MIT": b"Rust MIT\n",
        f"{root}/git-commit-hash": RUSTC.encode(),
        f"{library}/Cargo.lock": STD_LOCK.encode(),
        f"{builtins}/LICENSE.txt": b"builtins licence\n",
        f"{builtins}/libm/LICENSE.txt": b"musl copyright\n",
        f"{builtins}/compiler-builtins/Cargo.toml": (
            b'[package]\nname = "compiler_builtins"\nlicense = "MIT AND Apache-2.0"\n'
        ),
        f"{library}/vendor/gimli-0.34.0/Cargo.toml": (
            b'[package]\nname = "gimli"\nlicense = "MIT OR Apache-2.0"\n'
        ),
        f"{library}/vendor/gimli-0.34.0/LICENSE-MIT": b"gimli MIT\n",
        f"{library}/vendor/gimli-0.34.0/src/LICENSE": b"nested\n",
        f"{library}/vendor/rand-0.9.5/Cargo.toml": (
            b'[package]\nname = "rand"\nlicense = "MIT OR Apache-2.0"\n'
        ),
    }
    data = _tar(files, "w:xz")
    mirror = tmp_path / "mirror"
    mirror.mkdir(exist_ok=True)
    (mirror / "rust-src-9.9.9.tar.xz").write_bytes(data)
    toolchains = {RUSTC: ("9.9.9", hashlib.sha256(data).hexdigest())}
    monkeypatch.setattr(notices, "RUST_TOOLCHAINS", toolchains)


def _texts(tmp_path: Path) -> Path:
    directory = tmp_path / "texts"
    directory.mkdir()
    (directory / "libffi.txt").write_text("libffi notice\n")
    (directory / "libargon2.txt").write_text("libargon2 notice\n")
    (directory / "virtualenv.txt").write_text("virtualenv notice\n")
    return directory


def _python(
    tmp_path: Path, site: Path, mirror: Path | None = None
) -> list[notices.Component]:
    crates = (mirror or tmp_path / "mirror").as_uri()
    return notices.python_components([site], _texts(tmp_path), crates, crates)


def test_pure_distributions_carry_every_licence_file(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _dist(
        site,
        "Pure_Pkg",
        licences={"LICENSE": MIT, "vendor/thing/LICENSE.txt": APACHE},
    )
    _dist(site, "legacy", licence=None, legacy={"LICENSE.txt": MIT, "AUTHORS": "x"})
    _dist(site, "mechanical-librarian", licences={"LICENSE": "AGPL"})
    components = notices.ordered(_python(tmp_path, site))
    assert [(c.name, c.licence) for c in components] == [
        ("legacy", "not declared"),
        ("pure-pkg", "MIT"),
    ]
    assert [t.name for t in components[0].texts] == ["LICENSE.txt"]
    assert [t.name for t in components[1].texts] == [
        "LICENSE",
        "vendor/thing/LICENSE.txt",
    ]


def test_distribution_without_licence_stops_the_build(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _dist(site, "bare", legacy={"README": "x"})
    with pytest.raises(notices.NoticeError, match="bare 1.0 has no licence file"):
        _python(tmp_path, site)


def test_unreviewed_native_distribution_stops_the_build(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _dist(
        site,
        "fastcodec",
        licences={"LICENSE": MIT},
        record=("fastcodec/_speed.cpython-315-x86_64-linux-gnu.so",),
    )
    with pytest.raises(notices.NoticeError, match="fastcodec ships compiled code"):
        _python(tmp_path, site)


def test_vendored_libraries_need_a_section_in_the_licence(tmp_path: Path) -> None:
    site = tmp_path / "site"
    record = (
        "PIL/_imaging.cpython-315-x86_64-linux-gnu.so",
        "pillow.libs/libjpeg-6dc8d115.so.62.4.0",
        "pillow.libs/libwebpmux-8fb1c9f6.so.3.1.2",
    )
    text = "Pillow licence\n\n----\n\nLIBJPEG\n\njpeg text\n\n----\n\nLIBWEBP\n\nx\n"
    _dist(site, "pillow", licence="MIT-CMU", licences={"LICENSE": text}, record=record)
    components = _python(tmp_path, site)
    assert [(c.name, c.text_from, c.details) for c in components[1:]] == [
        (
            "libjpeg (in pillow)",
            "pillow's licence, section LIBJPEG",
            ("In the image: pillow.libs/libjpeg-6dc8d115.so.62.4.0",),
        ),
        (
            "libwebpmux (in pillow)",
            "pillow's licence, section LIBWEBP",
            ("In the image: pillow.libs/libwebpmux-8fb1c9f6.so.3.1.2",),
        ),
    ]


@pytest.mark.parametrize(
    ("library", "licence"),
    [
        ("libnew-0123abcd.so.1", "LIBJPEG\n"),
        ("libjpeg-6dc8d115.so.62.4.0", "no headings here\n"),
    ],
    ids=["unreviewed_library", "missing_heading"],
)
def test_vendored_library_without_notice_stops_the_build(
    tmp_path: Path, library: str, licence: str
) -> None:
    site = tmp_path / "site"
    record = ("PIL/_imaging.so", f"pillow.libs/{library}")
    _dist(site, "pillow", licences={"LICENSE": licence}, record=record)
    with pytest.raises(notices.NoticeError, match=re.escape(library)):
        _python(tmp_path, site)


def test_static_supplements_are_added_for_reviewed_bindings(tmp_path: Path) -> None:
    site = tmp_path / "site"
    for name in ("cffi", "argon2-cffi-bindings"):
        _dist(site, name, licences={"LICENSE": MIT}, record=(f"{name}/_x.abi3.so",))
    bundled = [c for c in _python(tmp_path, site) if c.section == "bundled"]
    assert [(c.name, c.licence, c.texts[0].text) for c in bundled] == [
        (
            "libargon2 (in argon2-cffi-bindings)",
            "CC0-1.0 OR Apache-2.0",
            "libargon2 notice\n",
        ),
        ("libffi (in cffi)", "MIT", "libffi notice\n"),
    ]


def test_crates_come_from_the_sbom_with_their_own_licence_files(tmp_path: Path) -> None:
    site, mirror = tmp_path / "site", tmp_path / "mirror"
    entries = [
        _sbom_entry(
            "serde",
            "1.0.0",
            _crate(
                mirror,
                "serde",
                "1.0.0",
                files={"LICENSE-MIT": MIT, "LICENSE-APACHE": APACHE},
            ),
        ),
        _sbom_entry(
            "serde_derive",
            "1.0.0",
            _crate(mirror, "serde_derive", "1.0.0", proc_macro=True),
        ),
        _sbom_entry(
            "r-efi", "5.2.0", _crate(mirror, "r-efi", "5.2.0", files={"AUTHORS": "x"})
        ),
        _sbom_entry("autocfg", "1.3.0", None, scope="excluded"),
    ]
    _cargo_dist(site, entries, linked=("serde-1.0.0", "gimli-0.34.0"))
    crates = {
        c.name: c for c in _python(tmp_path, site, mirror) if c.section == "bundled"
    }
    serde = crates["serde (in pydantic-core)"]
    assert serde.in_image and [t.name for t in serde.texts] == [
        "LICENSE-APACHE",
        "LICENSE-MIT",
    ]
    assert serde.licence == "MIT OR Apache-2.0"
    assert not crates["serde_derive (in pydantic-core)"].in_image
    assert "compile-time macro" in crates["serde_derive (in pydantic-core)"].reason
    assert crates["r-efi (in pydantic-core)"].reason == "built only for UEFI targets"
    assert (
        crates["autocfg (in pydantic-core)"].reason
        == "used only to build pydantic-core"
    )


def test_crate_without_licence_file_stops_the_build(tmp_path: Path) -> None:
    site, mirror = tmp_path / "site", tmp_path / "mirror"
    sha = _crate(mirror, "bare", "0.1.0", files={"README.md": "x"})
    _cargo_dist(site, [_sbom_entry("bare", "0.1.0", sha)])
    with pytest.raises(notices.NoticeError, match="crate bare 0.1.0 has no licence"):
        _python(tmp_path, site, mirror)


def test_crate_archive_must_match_the_sbom_hash(tmp_path: Path) -> None:
    site, mirror = tmp_path / "site", tmp_path / "mirror"
    _crate(mirror, "serde", "1.0.0")
    _cargo_dist(site, [_sbom_entry("serde", "1.0.0", "0" * 64)])
    with pytest.raises(notices.NoticeError, match="does not match its SHA-256"):
        _python(tmp_path, site, mirror)


def test_crate_licence_files_only_from_the_archive_root(tmp_path: Path) -> None:
    data = _tar(
        {
            "c-1/LICENSE": b"root",
            "c-1/vendor/LICENSE": b"nested",
            "other-1/LICENSE": b"other",
        },
        "w:gz",
    )
    assert notices.archive_members(data, "c-1") == {"LICENSE": b"root"}


def test_rust_standard_library_comes_from_the_reviewed_toolchain(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    _cargo_dist(site, [], linked=("gimli-0.34.0",))
    crates = {c.name: c for c in _python(tmp_path, site) if c.section == "bundled"}
    std = crates["Rust standard library (in pydantic-core)"]
    assert (std.version, std.licence) == ("9.9.9", "MIT OR Apache-2.0")
    assert [t.name for t in std.texts] == ["COPYRIGHT", "LICENSE-APACHE", "LICENSE-MIT"]
    owner = "in pydantic-core's Rust standard library"
    builtins = crates[f"compiler_builtins ({owner})"]
    assert builtins.licence == "MIT AND Apache-2.0"
    # libm's musl-derived maths is compiled in by path and carries its notices.
    assert [(t.name, t.text) for t in builtins.texts] == [
        ("compiler-builtins/LICENSE.txt", "builtins licence\n"),
        ("compiler-builtins/libm/LICENSE.txt", "musl copyright\n"),
    ]
    gimli = crates[f"gimli ({owner})"]
    assert gimli.in_image and [t.text for t in gimli.texts] == ["gimli MIT\n"]
    rand = crates[f"rand ({owner})"]
    assert not rand.in_image
    assert rand.reason == "used only by the standard library's tests"
    assert rand.licence == "MIT OR Apache-2.0"
    # Path crates under the Rust project's own licence need no entry of their own.
    assert f"core ({owner})" not in crates


@pytest.mark.parametrize(
    ("rustc", "linked", "message"),
    [
        ("2" * 40, (), "not a reviewed toolchain"),
        (f"{RUSTC}/library/std/x.rs /rustc/{'3' * 40}", (), "names 2 Rust toolchains"),
        (RUSTC, ("tokio-1.0.0",), "crate tokio 1.0.0, which neither its SBOM"),
        (RUSTC, ("rand-0.9.5",), "crate rand 0.9.5, which neither its SBOM"),
    ],
    ids=[
        "unreviewed_toolchain",
        "two_toolchains",
        "unlisted_crate",
        "crate_listed_as_not_linked",
    ],
)
def test_rust_code_nothing_accounts_for_stops_the_build(
    tmp_path: Path, rustc: str, linked: tuple[str, ...], message: str
) -> None:
    site = tmp_path / "site"
    _cargo_dist(site, [], linked=linked, rustc=rustc)
    with pytest.raises(notices.NoticeError, match=re.escape(message)):
        _python(tmp_path, site)


def test_unreviewed_standard_library_path_crate_stops_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = dict(notices.RUST_STD_PATH_CRATES)
    del reviewed["core"]
    monkeypatch.setattr(notices, "RUST_STD_PATH_CRATES", reviewed)
    site = tmp_path / "site"
    _cargo_dist(site, [])
    with pytest.raises(notices.NoticeError, match="unreviewed core"):
        _python(tmp_path, site)


def test_every_native_distribution_is_checked_for_vendored_libraries(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    record = ("cffi/_x.abi3.so", "cffi.libs/libssl-0123abcd.so.3")
    _dist(site, "cffi", licences={"LICENSE": MIT}, record=record)
    with pytest.raises(notices.NoticeError, match="cffi vendors libssl-0123abcd"):
        _python(tmp_path, site)


def test_an_installed_executable_counts_as_compiled_code(tmp_path: Path) -> None:
    site = tmp_path / "lib" / "python3.15" / "site-packages"
    _dist(site, "fasttool", licences={"LICENSE": MIT}, record=("../../../bin/tool",))
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "tool").write_bytes(b"\x7fELF\2\1")
    with pytest.raises(notices.NoticeError, match="fasttool ships compiled code"):
        _python(tmp_path, site)


def _venv(tmp_path: Path) -> tuple[Path, Path]:
    environment = tmp_path / "venv"
    site = environment / "lib" / "python3.15" / "site-packages"
    _dist(site, "shared-one", licences={"LICENSE": MIT}, record=("shared_one/x.py",))
    (site / "shared_one").mkdir()
    (site / "shared_one" / "x.py").write_text("")
    (site / "shared_one" / "__pycache__").mkdir()
    (site / "shared_one" / "__pycache__" / "x.cpython-315.pyc").write_bytes(b"")
    (site / "_virtualenv.py").write_text("")
    (site / "_virtualenv.pth").write_text("import _virtualenv")
    (environment / "bin").mkdir()
    (environment / "bin" / "activate").write_text("")
    (environment / "bin" / "python").symlink_to("/usr/local/bin/python3")
    (environment / "lib64").symlink_to("lib")
    (environment / "pyvenv.cfg").write_text("home = /usr/local/bin\nuv = 0.12.23\n")
    return environment, site


def test_virtualenv_files_get_virtualenvs_notice(tmp_path: Path) -> None:
    environment, site = _venv(tmp_path)
    system = tmp_path / "system"
    system.mkdir()
    (system / "README.txt").write_text("")
    (component,) = notices.virtualenv_components(
        environment, [site, system], _texts(tmp_path)
    )
    assert (component.name, component.version, component.licence) == (
        "virtualenv scripts (written by uv)",
        "0.12.23",
        "MIT",
    )
    assert component.texts[0].text == "virtualenv notice\n"
    assert component.details == (
        "In the image: bin/activate",
        "In the image: lib/python3.15/site-packages/_virtualenv.pth",
        "In the image: lib/python3.15/site-packages/_virtualenv.py",
    )


@pytest.mark.parametrize(
    "stray",
    ["lib/python3.15/site-packages/vendored.py", "bin/helper", "share/x/data.bin"],
)
def test_file_no_package_owns_stops_the_build(tmp_path: Path, stray: str) -> None:
    environment, site = _venv(tmp_path)
    path = environment / stray
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    with pytest.raises(notices.NoticeError, match=re.escape(stray)):
        notices.virtualenv_components(environment, [site], _texts(tmp_path))


def test_file_no_package_owns_in_another_site_stops_the_build(tmp_path: Path) -> None:
    environment, site = _venv(tmp_path)
    system = tmp_path / "system"
    system.mkdir()
    (system / "README.txt").write_text("")
    (system / "sitecustomize.py").write_text("")
    with pytest.raises(notices.NoticeError, match="system/sitecustomize.py"):
        notices.virtualenv_components(environment, [site, system], _texts(tmp_path))


def test_record_paths_are_read_as_csv(tmp_path: Path) -> None:
    site = tmp_path / "site"
    info = _dist(site, "commas", licences={"LICENSE": MIT})
    (info / "RECORD").write_text('"commas/a,b.py",sha256=x,1\n')
    (distribution,) = notices.distributions(site)
    assert distribution.record == ("commas/a,b.py",)


def test_sbom_licences_without_an_identifier_read_as_not_declared() -> None:
    assert notices._sbom_licence([{"license": {"url": "x"}}]) == "not declared"
    assert notices._sbom_licence(None) == "not declared"
    assert (
        notices._sbom_licence([{"license": {"id": "MIT"}}, {"expression": "Zlib"}])
        == "(MIT) AND (Zlib)"
    )


def test_licence_file_that_is_not_utf8_stops_the_build(tmp_path: Path) -> None:
    site = tmp_path / "site"
    info = _dist(site, "latin", licences={"LICENSE": MIT})
    (info / "licenses" / "LICENSE").write_bytes(b"Copyright \xa9 Someone\n")
    with pytest.raises(notices.NoticeError, match="is not UTF-8"):
        _python(tmp_path, site)


def test_empty_licence_file_stops_the_build(tmp_path: Path) -> None:
    site = tmp_path / "site"
    info = _dist(site, "hollow", licences={"LICENSE": MIT})
    (info / "licenses" / "LICENSE").write_text(" \n\t\n")
    with pytest.raises(notices.NoticeError, match="licence file .*LICENSE is empty"):
        _python(tmp_path, site)


def test_browser_package_with_an_empty_licence_stops_the_build(tmp_path: Path) -> None:
    path = _browser(tmp_path)
    document = json.loads(path.read_text())
    document["packages"][0]["files"][0]["text"] = "\n"
    path.write_text(json.dumps(document))
    with pytest.raises(notices.NoticeError, match="licence file LICENSE is empty"):
        notices.browser_components(path)


def test_download_is_retried_then_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def cut(url: str, timeout: int) -> object:
        calls.append(url)
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(notices.urllib.request, "urlopen", cut)
    monkeypatch.setattr(notices.time, "sleep", lambda seconds: None)
    with pytest.raises(notices.NoticeError, match="cannot download https://x/y"):
        notices.fetch("https://x/y", "0" * 64)
    assert len(calls) == notices.FETCH_ATTEMPTS


LGPL_STATEMENT = (
    "ffprobe is free software; you can redistribute it and/or modify it "
    "under the terms of the GNU Lesser General Public License as published "
    "by the Free Software Foundation; either version 2.1 of the License, or "
    "(at your option) any later version."
)


def _ffprobe(
    tmp_path: Path,
    *,
    version: str = "9.0.2",
    gpl: bool = False,
    statement: str = LGPL_STATEMENT,
) -> Path:
    flags = "--disable-everything --enable-ffprobe" + (" --enable-gpl" if gpl else "")
    script = tmp_path / "ffprobe"
    script.write_text(
        "#!/bin/sh\n"
        'case "$1$2" in\n'
        f'  -version) echo "ffprobe version {version} Copyright (c) 2007-2026";;\n'
        f'  -hide_banner-L) echo "{statement}";;\n'
        f'  -hide_banner-buildconf) printf "  configuration:\\n    {flags.replace(" ", "\\n    ")}\\n";;\n'
        "esac\n"
    )
    script.chmod(0o755)
    directory = tmp_path / "ffmpeg"
    directory.mkdir()
    (directory / "COPYING.LGPLv2.1").write_text("GNU LESSER GENERAL PUBLIC LICENSE\n")
    (directory / "LICENSE.md").write_text("# License\n")
    (directory / "IJG-notice.txt").write_text("Independent JPEG Group\n")
    (directory / "source.json").write_text(
        json.dumps(
            {
                "version": "9.0.2",
                "url": "https://ffmpeg.org/releases/ffmpeg-9.0.2.tar.xz",
                "sha256": "a" * 64,
            }
        )
    )
    return script


def test_ffmpeg_notice_names_its_source_and_configuration(tmp_path: Path) -> None:
    component = notices.ffmpeg_component(tmp_path / "ffmpeg", _ffprobe(tmp_path))
    assert component.licence == "LGPL-2.1-or-later"
    assert "SHA-256 of that archive: " + "a" * 64 in component.details
    assert any(
        "release carries that archive" in line and line.endswith("ffmpeg-9.0.2.tar.xz.")
        for line in component.details
    )
    assert "  --enable-ffprobe" in component.details
    assert [t.name for t in component.texts] == [
        "COPYING.LGPLv2.1",
        "LICENSE.md",
        "IJG-notice.txt",
    ]
    assert "based in part on the work of the Independent JPEG" in component.details[0]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"gpl": True}, "configured with --enable-gpl"),
        ({"version": "8.0"}, "not FFmpeg 9.0.2"),
        (
            {"statement": LGPL_STATEMENT.replace("version 2.1", "version 3")},
            "not licensed under LGPL-2.1-or-later",
        ),
    ],
    ids=["gpl_build", "other_version", "other_licence"],
)
def test_ffmpeg_outside_the_lgpl_pin_stops_the_build(
    tmp_path: Path, options: dict[str, object], message: str
) -> None:
    ffprobe = _ffprobe(tmp_path, **options)  # type: ignore[arg-type]
    with pytest.raises(notices.NoticeError, match=message):
        notices.ffmpeg_component(tmp_path / "ffmpeg", ffprobe)


def _cpython(tmp_path: Path, packages: list[str]) -> tuple[str, str, str]:
    version = platform.python_version()
    root = f"Python-{version}"
    documentation = (
        "History\n\nLicenses and Acknowledgements for Incorporated Software\n"
        "=====\n\nlibmpdec\n--------\n\nmpdecimal text\n"
    )
    hacl = "/* MIT License\n *\n * Copyright (c) HACL* Contributors\n */\n\nint x;\n"
    sbom = {"packages": [{"name": n, "versionInfo": "1"} for n in packages]}
    data = _tar(
        {
            f"{root}/LICENSE": b"PSF licence\n",
            f"{root}/Doc/license.rst": documentation.encode(),
            f"{root}/Misc/sbom.spdx.json": json.dumps(sbom).encode(),
            f"{root}/Modules/expat/COPYING": b"expat licence\n",
            f"{root}/Modules/_hacl/Hacl_Hash_SHA2.c": hacl.encode(),
        },
        "w:xz",
    )
    path = tmp_path / f"{root}.tar.xz"
    path.write_bytes(data)
    return path.as_uri(), hashlib.sha256(data).hexdigest(), version


def test_cpython_incorporated_software_comes_from_its_source(tmp_path: Path) -> None:
    url, sha, version = _cpython(
        tmp_path, ["expat", "hacl-star", "macholib", "mpdecimal"]
    )
    components = {c.name: c for c in notices.cpython_components(url, sha, version)}
    texts = components["CPython"].texts
    assert texts[1].text.startswith("Licenses and Acknowledgements")
    assert "History" not in texts[1].text
    assert components["expat (in CPython)"].texts[0].text == "expat licence\n"
    hacl = components["hacl-star (in CPython)"].texts[0].text
    assert hacl == "MIT License\n\nCopyright (c) HACL* Contributors\n"
    assert (
        components["mpdecimal (in CPython)"].text_from
        == "section libmpdec of the CPython text"
    )
    assert not components["macholib (in CPython)"].in_image


@pytest.mark.parametrize(
    ("packages", "version_offset", "message"),
    [
        (["expat", "zstd"], False, "incorporates zstd, which has no notice"),
        (["expat"], True, "the interpreter is"),
    ],
    ids=["unmapped_package", "other_interpreter"],
)
def test_cpython_mismatch_stops_the_build(
    tmp_path: Path, packages: list[str], version_offset: bool, message: str
) -> None:
    url, sha, version = _cpython(tmp_path, packages)
    with pytest.raises(notices.NoticeError, match=message):
        notices.cpython_components(
            url, sha, version + ".1" if version_offset else version
        )


def _dpkg(root: Path, *, missing: str | None = None) -> None:
    status = root / "var/lib/dpkg/status"
    status.parent.mkdir(parents=True)
    status.write_text(
        "Package: bash\nStatus: install ok installed\nVersion: 5.2.15-2+b13\n"
        "Source: bash (5.2.15-2)\n\n"
        "Package: libc6\nStatus: install ok installed\nVersion: 2.36-9\n"
        "Source: glibc\n\n"
        "Package: gone\nStatus: deinstall ok config-files\nVersion: 1\n"
    )
    for package in ("bash", "libc6"):
        if package != missing:
            path = root / "usr/share/doc" / package / "copyright"
            path.parent.mkdir(parents=True)
            path.write_text("copyright\n")


def test_debian_packages_name_their_copyright_file_and_source(tmp_path: Path) -> None:
    _dpkg(tmp_path)
    components = notices.debian_components(tmp_path)
    assert [(c.name, c.version) for c in components] == [
        ("bash", "5.2.15-2+b13"),
        ("libc6", "2.36-9"),
    ]
    assert components[0].details[0] == (
        "Source: https://snapshot.debian.org/package/bash/5.2.15-2/"
    )
    assert components[1].details[0].endswith("/package/glibc/2.36-9/")


def test_debian_package_without_copyright_stops_the_build(tmp_path: Path) -> None:
    _dpkg(tmp_path, missing="libc6")
    with pytest.raises(notices.NoticeError, match="libc6 has no"):
        notices.debian_components(tmp_path)


def _browser(tmp_path: Path) -> Path:
    path = tmp_path / "browser.json"
    path.write_text(
        json.dumps(
            {
                "schema": "browser-bundle-notices-v1",
                "packages": [
                    {
                        "name": "react",
                        "version": "19.3.1",
                        "license": "MIT",
                        "files": [{"name": "LICENSE", "text": MIT}],
                    }
                ],
            }
        )
    )
    return path


def _arguments(tmp_path: Path, output: Path) -> list[str]:
    environment = tmp_path / "venv"
    site = environment / "lib" / "python3.15" / "site-packages"
    if not site.exists():
        _venv(tmp_path)
        _dist(site, "shared-two", licences={"LICENSE": MIT})
        _dpkg(tmp_path / "root")
        _ffprobe(tmp_path)
        (tmp_path / "Inter-OFL-1.1.txt").write_text(
            "copied from @fontsource-variable/inter 5.3.0\nSIL OPEN FONT LICENSE\n"
        )
        _texts(tmp_path)
    url, sha, version = _cpython(tmp_path, ["expat"])
    return [
        "--output",
        str(output),
        "--virtualenv",
        str(environment),
        "--site-packages",
        str(site),
        "--browser-notices",
        str(_browser(tmp_path)),
        "--font-licence",
        str(tmp_path / "Inter-OFL-1.1.txt"),
        "--ffmpeg-dir",
        str(tmp_path / "ffmpeg"),
        "--ffprobe",
        str(tmp_path / "ffprobe"),
        "--supplement-texts",
        str(tmp_path / "texts"),
        "--crates-url",
        (tmp_path / "mirror").as_uri(),
        "--rust-dist-url",
        (tmp_path / "mirror").as_uri(),
        "--cpython-source-url",
        url,
        "--cpython-sha256",
        sha,
        "--cpython-version",
        version,
        "--root",
        str(tmp_path / "root"),
    ]


def test_writes_both_files_deterministically(tmp_path: Path) -> None:
    first, second = tmp_path / "out-1", tmp_path / "out-2"
    assert notices.main(_arguments(tmp_path, first)) == 0
    assert notices.main(_arguments(tmp_path, second)) == 0
    assert sorted(path.name for path in first.iterdir()) == [
        "THIRD-PARTY-NOTICES.txt",
        "third-party-inventory.json",
    ]
    for name in ("THIRD-PARTY-NOTICES.txt", "third-party-inventory.json"):
        assert (first / name).read_bytes() == (second / name).read_bytes()
        assert (first / name).stat().st_mode & 0o777 == 0o644
    text = (first / "THIRD-PARTY-NOTICES.txt").read_text()
    sections = re.findall(r"^\d\. (.+)$", text, re.M)
    expected = [v for k, v in notices.SECTIONS.items() if k != "bundled"]
    assert sections == expected
    # Identical texts print once; later components point back to the first.
    assert text.count("Copyright (c) Example Authors") == 1
    assert "[LICENSE: same text as LICENSE of react 19.3.1]" in text
    inventory = json.loads((first / "third-party-inventory.json").read_text())
    assert inventory["schema"] == "third-party-inventory-v1"
    names = [entry["name"] for entry in inventory["components"]]
    assert names[:3] == ["FFmpeg (ffprobe)", "Inter", "react"]
    assert names[-2:] == ["bash", "libc6"]


def test_existing_output_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    assert notices.main(_arguments(tmp_path, output)) == 1
    assert "already exists" in capsys.readouterr().err


def test_dockerfile_notices_stage_reads_the_shipped_base() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    stages = re.split(r"^(?=FROM )", dockerfile, flags=re.M)
    notices_stage = next(
        s for s in stages if s.split("\n", 1)[0].endswith(" AS notices")
    )
    final = stages[-1]
    base = (
        notices_stage.split("\n", 1)[0]
        .removeprefix("FROM ")
        .removesuffix(" AS notices")
    )
    assert final.split("\n", 1)[0] == f"FROM {base}"
    assert "COPY --from=notices /licenses /opt/mechanical-librarian/licenses\n" in final
    assert "apt-get" not in final
    assert dockerfile.count("ARG FFMPEG_VERSION=") == 1
    assert '--cpython-sha256 "${PYTHON_SHA256}"' in notices_stage
    assert "--virtualenv /opt/mechanical-librarian \\\n" in notices_stage
