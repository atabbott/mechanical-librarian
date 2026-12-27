"""Run the EPUB opening extractor over in-memory EPUB bytes."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone

from mechanical_librarian.adapters.evidence_extractors.epub_opening import (
    EpubOpeningExtractor,
)
from mechanical_librarian.adapters.evidence_extractors.epub_package import (
    EpubPackageExtractor,
)
from mechanical_librarian.adapters.evidence_extractors.epub_package_model import (
    EpubPackageCancellation,
    EpubPackageCapability,
    EpubPackageRequest,
    EpubPackageSource,
)
from mechanical_librarian.domain.epub_opening import (
    EpubOpeningLimits,
    EpubOpeningReport,
)
from mechanical_librarian.domain.epub_source import FileReference
from mechanical_librarian.domain.identifiers import (
    AdapterId,
    ConnectionId,
    ExternalItemId,
    Fingerprint,
    LibraryId,
    SchemaVersion,
    TargetId,
)


def _request(
    value: bytes, limits: EpubOpeningLimits | None = None
) -> EpubPackageRequest:
    selected = EpubOpeningLimits() if limits is None else limits
    source = Fingerprint(
        "sha256", SchemaVersion("source-v1"), hashlib.sha256(value).hexdigest()
    )
    return EpubPackageRequest(
        TargetId(
            AdapterId("local-epub"),
            ConnectionId("local"),
            LibraryId("local"),
            ExternalItemId("0" * 64),
        ),
        FileReference("local", "0.epub"),
        EpubPackageSource(
            len(value), lambda offset, size: value[offset : offset + size]
        ),
        source,
        EpubPackageCapability.OPENING_MATTER,
        selected.package,
        datetime.now(timezone.utc) + timedelta(seconds=30),
        time.monotonic() + 30.0,
        EpubPackageCancellation("opening-test", lambda: False),
    )


def _extract(
    value: bytes, limits: EpubOpeningLimits | None = None
) -> EpubOpeningReport:
    selected = EpubOpeningLimits() if limits is None else limits
    request = _request(value, selected)
    package_request = EpubPackageRequest(
        request.target,
        request.file,
        request.source,
        request.expected_source,
        EpubPackageCapability.PACKAGE,
        request.limits,
        request.deadline,
        request.monotonic_deadline,
        request.cancellation,
    )
    package = EpubPackageExtractor().extract(package_request)
    return EpubOpeningExtractor().extract(request, selected, package)
