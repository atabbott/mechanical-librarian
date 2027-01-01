"""The SHA-256 of one size-tied file on a media mount (#1344, ADR-0121).

The file is opened as `local_media` opens any media file: component by
component below the mount, without following a link, read-only. It is read
only while it is the regular file the walk saw, by device, inode, size and
modification time, and it must be the same file, change time included, when
the read ends. Bytes are read a MiB at a time and never kept. No error leaves
here with a system message, which could hold a file's name.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable

from mechanical_librarian.adapters.evidence_extractors.local_media import (
    LocalMediaChangedError,
    LocalMediaError,
    LocalMediaStoppedError,
    descriptor_identity,
    open_local_media,
    sha256_descriptor,
    validate_relative_reference,
)
from mechanical_librarian.application.same_file import (
    FileChangedError,
    FileUnreadableError,
    HashStoppedError,
    NameRefusedError,
)
from mechanical_librarian.domain.file_census import CensusFile
from mechanical_librarian.domain.same_file import END_SAMPLE, HashPart


def hash_census_file(
    container_path: str,
    file: CensusFile,
    *,
    part: HashPart,
    stopped: Callable[[], bool],
) -> str:
    """The SHA-256 of the file's first and last MiB together, or of its
    whole bytes."""
    try:
        reference = file.path.decode("utf-8")
        validate_relative_reference(reference)
    except (UnicodeDecodeError, LocalMediaError):
        raise NameRefusedError from None
    try:
        opened = open_local_media(container_path, reference)
    except LocalMediaError:
        raise FileUnreadableError(opened=False) from None
    try:
        if opened.identity[:4] != (file.device, file.inode, file.size, file.mtime_ns):
            raise FileChangedError(opened=False)
        try:
            if part == "ends":
                value = _ends(opened.descriptor, file.size, stopped)
            else:
                value = sha256_descriptor(
                    opened.descriptor, file.size, maximum=file.size, stopped=stopped
                )
            after = descriptor_identity(opened.descriptor)
        except LocalMediaStoppedError:
            raise HashStoppedError from None
        except LocalMediaChangedError:
            raise FileChangedError from None
        except LocalMediaError:
            raise FileUnreadableError from None
        if after != opened.identity:
            raise FileChangedError
        return value
    finally:
        os.close(opened.descriptor)


def _ends(descriptor: int, size: int, stopped: Callable[[], bool]) -> str:
    digest = hashlib.sha256()
    for offset in (0, size - END_SAMPLE):
        if stopped():
            raise LocalMediaStoppedError("local media read was stopped")
        try:
            value = os.pread(descriptor, END_SAMPLE, offset)
        except OSError:
            raise LocalMediaError("local media source read failed") from None
        if len(value) != END_SAMPLE:
            raise LocalMediaChangedError("local media source changed while reading")
        digest.update(value)
    return digest.hexdigest()


__all__ = ["hash_census_file"]
