"""The package version, and what a build knows of the source it came from."""

import re
import sys
from pathlib import Path

__version__ = "0.0.0"

REPOSITORY = "https://github.com/atabbott/mechanical-librarian"

# What a source that asks its clients to name themselves is told (#2630).
SOURCE_USER_AGENT = f"MechanicalLibrarian/{__version__} (+{REPOSITORY})"

# A released build's version: a tag's Python form, `1.0.0rc1` for the tag
# `v1.0.0-rc.1` (docs/development/release-engineering.md).
_RELEASED = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:rc([1-9][0-9]*))?"
)


def release_tag(version: str | None = None) -> str | None:
    """The release tag ``version``, the running one by default, was built from,
    such as ``v1.0.0-rc.1`` for ``1.0.0rc1``; ``None`` for the pre-stable
    ``0.0.0`` and a development build, which have no tag (#2904). The default
    is read when called, so a test can set ``__version__`` first."""
    version = __version__ if version is None else version
    match = _RELEASED.fullmatch(version)
    if match is None or version == "0.0.0":
        return None
    base = ".".join(match.group(1, 2, 3))
    return f"v{base}" if match[4] is None else f"v{base}-rc.{match[4]}"


def source_commit(prefix: str = sys.prefix) -> str | None:
    """The commit the image was built from, which the ``Dockerfile`` writes;
    ``None`` in a checkout, or in an image built without ``.git`` (#2910)."""
    try:
        value = Path(prefix, "source-commit").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return value if re.fullmatch(r"[0-9a-f]{40}", value) else None


def guide_url(document: str, version: str | None = None) -> str:
    """The repository's ``document``, a path with its heading, as ``version`` has it.

    A released build links to its own tag, so a guide moved on after the
    release cannot misdirect it. A build with no tag links to ``main`` (#2904).
    """
    ref = release_tag(version) or "main"
    return f"{REPOSITORY}/blob/{ref}/{document}"
