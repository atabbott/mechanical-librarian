"""Private composition entry point for one transient EPUB extraction child."""

from __future__ import annotations

import hashlib
import json
import os
import re
import resource
import signal
import sys
import threading
import time
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import cast

from mechanical_librarian.adapters.child_confinement import confine_interpreter
from mechanical_librarian.adapters.evidence_extractors import (
    epub_opening as opening_parser,
)
from mechanical_librarian.adapters.evidence_extractors.epub_local import (
    package_facts as _adapter_package_facts,
)
from mechanical_librarian.adapters.evidence_extractors.epub_local import (
    rear_facts as _adapter_rear_facts,
)
from mechanical_librarian.adapters.evidence_extractors.epub_opening import (
    EpubOpeningExtractor,
)
from mechanical_librarian.adapters.evidence_extractors.epub_package import (
    EpubPackageExtractor,
    _InvalidReferenceSyntax,
    _normalize_member_reference,
    _Rejected,
)
from mechanical_librarian.adapters.evidence_extractors.epub_package import (
    # Re-exported explicitly: the child qualification reaches this binding
    # through this module, and an implicit re-export is typed as an error.
    _SourceIO as _SourceIO,
)
from mechanical_librarian.adapters.evidence_extractors.epub_package_model import (
    EpubCoverFallbackTarget,
    EpubPackageCancellation,
    EpubPackageCapability,
    EpubPackageDeclarationKind,
    EpubPackageField,
    EpubPackageReport,
    EpubPackageRequest,
    EpubPackageSource,
    EpubPackageSourceError,
    epub_resource_identity,
)
from mechanical_librarian.adapters.evidence_extractors.kindle_header import (
    inspect_kindle_descriptor,
)
from mechanical_librarian.domain.cover_evidence import (
    EpubCoverFallback,
    EpubCoverRecovery,
    EpubCoverRecoveryRefusal,
)
from mechanical_librarian.domain.epub_inspection import (
    EpubInspection,
    EpubInspectionFact,
    EpubInspectionOutcome,
    EpubPackageLimits,
)
from mechanical_librarian.domain.epub_opening import (
    EpubOpeningLimits,
    EpubOpeningReport,
)
from mechanical_librarian.domain.epub_source import FileReference
from mechanical_librarian.domain.evidence_bounds import EvidenceValueError
from mechanical_librarian.domain.identifiers import (
    AdapterId,
    ConnectionId,
    ExternalItemId,
    Fingerprint,
    LibraryId,
    SchemaVersion,
    TargetId,
)
from mechanical_librarian.domain.kindle_inspection import KindleInspection

# Room for one snapshot of the largest archive the settings allow (256 MiB)
# and for the interpreter and the parse beside it (#2572).
_ADDRESS_SPACE = 384 * 1024 * 1024
_CPU_SECONDS = 30
_OPEN_FILES = 64
_CONTEXT_LIMIT = 65_536
_STDOUT_LIMIT = 1_048_576


def _apply_limits() -> None:
    # The kernel answers the soft CPU limit with SIGXCPU, which `main` turns
    # into exit 71, and the hard one with SIGKILL, so the hard CPU limit sits
    # two seconds above the soft one for that answer to be written.
    for limit, value, grace in (
        (resource.RLIMIT_CORE, 0, 0),
        (resource.RLIMIT_NOFILE, _OPEN_FILES, 0),
        (resource.RLIMIT_CPU, _CPU_SECONDS, 2),
    ):
        current_soft, current_hard = resource.getrlimit(limit)
        hard = (
            value + grace
            if current_hard == resource.RLIM_INFINITY
            else min(value + grace, current_hard)
        )
        resource.setrlimit(limit, (min(value, hard), hard))
    try:
        current_soft, current_hard = resource.getrlimit(resource.RLIMIT_AS)
        hard = (
            _ADDRESS_SPACE
            if current_hard == resource.RLIM_INFINITY
            else min(_ADDRESS_SPACE, current_hard)
        )
        resource.setrlimit(resource.RLIMIT_AS, (min(_ADDRESS_SPACE, hard), hard))
    except ValueError:
        # Darwin's framework build rejects RLIMIT_AS/DATA/RSS values below its
        # existing shared-library reservations. macOS is therefore a
        # development-only compatibility target for this command; Linux
        # production must fail closed if RLIMIT_AS cannot be installed.
        if sys.platform != "darwin":
            raise
    if sys.platform.startswith("linux"):
        current_soft, current_hard = resource.getrlimit(resource.RLIMIT_NPROC)
        hard = 1 if current_hard == resource.RLIM_INFINITY else min(1, current_hard)
        resource.setrlimit(resource.RLIMIT_NPROC, (hard, hard))


def _closed_object(value: object, keys: set[str]) -> dict[str, object]:
    if type(value) is not dict or set(value) != keys:
        raise ValueError("invalid child context")
    return value


def _read_context() -> dict[str, object]:
    value = sys.stdin.buffer.read(_CONTEXT_LIMIT + 1)
    if len(value) > _CONTEXT_LIMIT:
        raise ValueError("invalid child context")
    decoded = json.loads(value)
    if type(decoded) is not dict:
        raise ValueError("invalid child context")
    expected = {
        "child_seconds",
        "expected_source",
        "limits",
        "logical_identity",
        "capability",
    }
    legacy = expected - {"capability"}
    if frozenset(decoded) == frozenset(legacy):
        decoded["capability"] = "opening"
    elif frozenset(decoded) != frozenset(expected):
        raise ValueError("invalid child context")
    return decoded


def _limits(value: object) -> EpubPackageLimits:
    item = _closed_object(value, {"profile", *EpubPackageLimits.HARD_CAPS})
    if item["profile"] != "epub-package-limits-v1":
        raise ValueError("invalid child context")
    return EpubPackageLimits(
        **cast(
            "dict[str, int]",
            {name: item[name] for name in EpubPackageLimits.HARD_CAPS},
        )
    )


def _opening_limits(value: object) -> EpubOpeningLimits:
    item = _closed_object(
        value,
        {"package", "profile", *EpubOpeningLimits.HARD_CAPS},
    )
    if item["profile"] != "epub-opening-limits-v1":
        raise ValueError("invalid child context")
    return EpubOpeningLimits(
        package=_limits(item["package"]),
        **cast(
            "dict[str, int]",
            {name: item[name] for name in EpubOpeningLimits.HARD_CAPS},
        ),
    )


def _fingerprint(value: object) -> Fingerprint:
    item = _closed_object(value, {"algorithm", "digest", "schema"})
    return Fingerprint(
        cast(str, item["algorithm"]),
        SchemaVersion(cast(str, item["schema"])),
        cast(str, item["digest"]),
    )


def _parent_watch(descriptor: int, done: threading.Event) -> None:
    try:
        while os.read(descriptor, 1):
            pass
    except OSError:
        pass
    finally:
        os.close(descriptor)
    if not done.is_set():
        os._exit(70)


def _install_parent_guard(
    descriptor: int, done: threading.Event, expected_parent: int
) -> None:
    if sys.platform.startswith("linux"):
        import ctypes

        if os.getppid() != expected_parent:
            os._exit(70)
        library = ctypes.CDLL(None, use_errno=True)
        if library.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "could not install parent-death signal")
        if os.getppid() != expected_parent:
            os._exit(70)
        os.close(descriptor)
        return
    watcher = threading.Thread(
        target=_parent_watch, args=(descriptor, done), daemon=True
    )
    watcher.start()


def _write_report(report: EpubInspection | KindleInspection) -> None:
    payload = (report.to_json() + "\n").encode("utf-8")
    if len(payload) > _STDOUT_LIMIT:
        raise ValueError("child report exceeded protocol")
    offset = 0
    while offset < len(payload):
        offset += os.write(1, payload[offset:])


def _write_cover(value: dict[str, object], data: bytes | None, descriptor: int) -> None:
    payload = (json.dumps(value, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > _STDOUT_LIMIT:
        raise ValueError("child cover exceeded protocol")
    os.write(1, payload)
    if data is not None:
        offset = 0
        while offset < len(data):
            written = os.write(descriptor, data[offset:])
            if written <= 0:
                raise OSError("cover pipe write failed")
            offset += written


_COVER_IMAGE_MEDIA = frozenset(
    {"image/gif", "image/jpeg", "image/png", "image/svg+xml", "image/webp"}
)
_COVER_WRAPPER_MEDIA = frozenset({"application/xhtml+xml", "text/html"})
_REFERENCE_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _member_index(archive: zipfile.ZipFile) -> dict[str, list[str]]:
    """Map each resource identity to its archive file members, hashed once."""
    index: dict[str, list[str]] = {}
    for info in archive.infolist():
        if not info.is_dir():
            index.setdefault(epub_resource_identity(info.filename), []).append(
                info.filename
            )
    return index


def _wrapper_image(
    archive: zipfile.ZipFile,
    package_request: EpubPackageRequest,
    limits: EpubOpeningLimits,
    report: EpubPackageReport,
    wrapper: EpubCoverFallbackTarget,
    members: dict[str, list[str]],
) -> str | EpubCoverRecoveryRefusal:
    """Read the one wrapper and return the single local image it names."""
    names = members.get(cast(str, wrapper.resource_identity), [])
    if len(names) != 1:
        return EpubCoverRecoveryRefusal.WRAPPER_UNREADABLE
    try:
        references = opening_parser.cover_wrapper_references(
            archive,
            package_request,
            limits,
            names[0],
            cast(str, wrapper.media_type),
            opening_parser.CoverWrapperUsage(),
        )
    except opening_parser.CoverWrapperRefused as refused:
        return refused.refusal
    manifest: dict[str, list[str]] = {}
    for declaration in report.declarations:
        if (
            declaration.kind is EpubPackageDeclarationKind.MANIFEST_ITEM
            and declaration.resource_identity is not None
        ):
            manifest.setdefault(declaration.resource_identity, []).append(
                cast(str, declaration.media_type)
            )
    images: list[str] = []
    for reference in references:
        if reference.startswith("#") or _REFERENCE_SCHEME.match(reference):
            return EpubCoverRecoveryRefusal.WRAPPER_EXTERNAL_REFERENCE
        try:
            identity = epub_resource_identity(
                _normalize_member_reference(names[0], reference)
            )
        except (_Rejected, _InvalidReferenceSyntax, EvidenceValueError):
            return EpubCoverRecoveryRefusal.WRAPPER_OUTSIDE_PACKAGE
        media = manifest.get(identity, [])
        if identity == wrapper.resource_identity or any(
            value in _COVER_WRAPPER_MEDIA for value in media
        ):
            return EpubCoverRecoveryRefusal.WRAPPER_NESTED
        if (
            len(media) != 1
            or media[0] not in _COVER_IMAGE_MEDIA
            or len(members.get(identity, [])) != 1
        ):
            return EpubCoverRecoveryRefusal.WRAPPER_NOT_MANIFEST_IMAGE
        images.append(identity)
    if not images:
        return EpubCoverRecoveryRefusal.WRAPPER_NO_IMAGE
    if len(set(images)) != 1:
        return EpubCoverRecoveryRefusal.WRAPPER_MULTIPLE_IMAGES
    return images[0]


def _cover_recovery(
    archive: zipfile.ZipFile,
    package_request: EpubPackageRequest,
    limits: EpubOpeningLimits,
    report: EpubPackageReport,
) -> EpubCoverRecovery:
    """Resolve the package's cover fallbacks into shadow evidence only.

    Non-resolving declarations are skipped; any ambiguity among the ones that
    resolve refuses the whole recovery. At most one wrapper is read, never one
    the package declares encrypted, and no image bytes are read for the
    recovered cover, so an encrypted image is refused rather than recovered.
    """
    resolving = [
        item for item in report.cover_fallbacks if item.resource_identity is not None
    ]
    fallbacks = tuple(
        value
        for value in EpubCoverFallback
        if any(item.fallback is value for item in resolving)
    )

    def refused(refusal: EpubCoverRecoveryRefusal) -> EpubCoverRecovery:
        return EpubCoverRecovery(fallbacks, refusal)

    if not resolving:
        return refused(EpubCoverRecoveryRefusal.UNRESOLVED)
    if any(
        item.media_type not in _COVER_IMAGE_MEDIA | _COVER_WRAPPER_MEDIA
        for item in resolving
    ):
        return refused(EpubCoverRecoveryRefusal.UNSUPPORTED_TARGET)
    wrappers = {
        item.resource_identity: item
        for item in resolving
        if item.media_type in _COVER_WRAPPER_MEDIA
    }
    if len(wrappers) > 1:
        return refused(EpubCoverRecoveryRefusal.MULTIPLE_WRAPPERS)
    encrypted = {
        item.resource_identity
        for item in report.declarations
        if item.kind is EpubPackageDeclarationKind.ENCRYPTION
    }
    images: dict[str | None, str] = {}
    for wrapper_identity, wrapper in wrappers.items():
        if wrapper_identity in encrypted:
            return refused(EpubCoverRecoveryRefusal.WRAPPER_UNREADABLE)
        try:
            image = _wrapper_image(
                archive,
                package_request,
                limits,
                report,
                wrapper,
                _member_index(archive),
            )
        except (OSError, LookupError, ValueError, RecursionError, zipfile.BadZipFile):
            # A wrapper failure stays a closed refusal; it never turns the
            # package's absent cover into a child failure.
            return refused(EpubCoverRecoveryRefusal.WRAPPER_UNREADABLE)
        if isinstance(image, EpubCoverRecoveryRefusal):
            return refused(image)
        images[wrapper_identity] = image
    agreed = {
        images.get(item.resource_identity, item.resource_identity) for item in resolving
    }
    if len(agreed) != 1:
        return refused(EpubCoverRecoveryRefusal.CONTRADICTORY_DECLARATION)
    if agreed & encrypted:
        return refused(EpubCoverRecoveryRefusal.UNSUPPORTED_TARGET)
    return EpubCoverRecovery(fallbacks)


def _selected_cover(
    package_request: EpubPackageRequest,
    limits: EpubOpeningLimits,
) -> tuple[dict[str, object], bytes | None]:
    try:
        rejected = EpubPackageExtractor().preflight(package_request)
        if rejected is not None:
            return {"state": "invalid_declaration"}, None
        archive_class = zipfile.ZipFile
        with archive_class(_SourceIO(package_request), "r", allowZip64=True) as archive:
            report = EpubPackageExtractor().extract(package_request, archive)
            if not report.succeeded:
                return {"state": "invalid_declaration"}, None
            values = [
                item.raw_value
                for item in report.observations
                if item.field is EpubPackageField.COVER
            ]
            if not values:
                if not report.cover_fallbacks:
                    return {"state": "absent"}, None
                return {
                    "state": "absent",
                    "recovery": _cover_recovery(
                        archive, package_request, limits, report
                    ).to_data(),
                }, None
            if len(values) != 1:
                return {"state": "invalid_declaration"}, None
            media = [
                item.media_type
                for item in report.declarations
                if item.kind is EpubPackageDeclarationKind.MANIFEST_ITEM
                and item.resource_identity == values[0]
            ]
            names = _member_index(archive).get(values[0], [])
            if len(media) != 1 or len(names) != 1:
                return {"state": "invalid_declaration"}, None
            encrypted = {
                item.resource_identity
                for item in report.declarations
                if item.kind is EpubPackageDeclarationKind.ENCRYPTION
            }
            if values[0] in encrypted:
                return {"state": "unsupported_format"}, None
            if media[0] not in {"image/jpeg", "image/png", "image/webp"}:
                return {"state": "unsupported_format"}, None
            with archive.open(names[0]) as member:
                data = member.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024:
                return {"state": "oversized"}, None
            return {
                "state": "declared",
                "media_type": media[0],
                "length": len(data),
                "identity": values[0],
            }, data
    except (OSError, ValueError, zipfile.BadZipFile):
        return {"state": "invalid_declaration"}, None


def _inspect_bundle(
    request: EpubPackageRequest,
    package_request: EpubPackageRequest,
    limits: EpubOpeningLimits,
) -> tuple[EpubPackageReport | None, EpubOpeningReport, tuple[EpubInspectionFact, ...]]:
    try:
        rejected = EpubPackageExtractor().preflight(package_request)
        if rejected is not None:
            return (
                EpubPackageReport(
                    rejected, EpubPackageCapability.PACKAGE, package_request.limits
                ),
                EpubOpeningReport(rejected, limits),
                (),
            )
        with zipfile.ZipFile(
            _SourceIO(package_request), "r", allowZip64=True
        ) as archive:
            package_report = EpubPackageExtractor().extract(package_request, archive)
            opening_report, selection = EpubOpeningExtractor().extract_with_selection(
                request, limits, package_report, archive
            )
            try:
                rear_facts = (
                    _adapter_rear_facts(
                        request, package_report, opening_report, archive, selection
                    )
                    if selection is not None
                    else ()
                )
            # ``rejected`` is rebound by this handler, but mypy keeps the ``None``
            # narrowing left behind by the outer preflight result, so each use
            # restates the handler's own exception type through a no-op cast.
            except opening_parser._AggregateRejected as rejected:
                if (
                    cast("opening_parser._AggregateRejected", rejected).outcome
                    is not EpubInspectionOutcome.RESOURCE_LIMIT
                    or not opening_report.outcome.succeeded
                ):
                    raise
                return (
                    package_report,
                    replace(
                        opening_report,
                        warnings=(
                            *opening_report.warnings[: limits.warnings - 1],
                            "rear_resource_limit",
                        ),
                    ),
                    tuple(
                        fact
                        for fact in cast(
                            "opening_parser._AggregateRejected", rejected
                        ).partial_facts
                        if type(fact) is EpubInspectionFact
                    ),
                )
            return package_report, opening_report, rear_facts
    except _Rejected as rejected:
        return (
            None,
            EpubOpeningReport(rejected.outcome, limits),
            (),
        )
    except opening_parser._AggregateRejected as rejected:
        return (
            None,
            EpubOpeningReport(rejected.outcome, limits),
            (),
        )
    except EpubPackageSourceError:
        return (
            None,
            EpubOpeningReport(EpubInspectionOutcome.UNAVAILABLE_SOURCE, limits),
            (),
        )
    except zipfile.BadZipFile:
        return (
            None,
            EpubOpeningReport(EpubInspectionOutcome.UNSUPPORTED_FORMAT, limits),
            (),
        )
    except (OSError, ValueError):
        return (
            None,
            EpubOpeningReport(EpubInspectionOutcome.INTEGRITY_FAILURE, limits),
            (),
        )


def _package_facts(
    report: EpubPackageReport, source: Fingerprint
) -> tuple[EpubInspectionFact, ...]:
    return _adapter_package_facts(report, source)


def _inspection(
    package_report: EpubPackageReport,
    opening_report: EpubOpeningReport,
    rear_facts: tuple[EpubInspectionFact, ...] = (),
) -> EpubInspection:
    opening = EpubInspection.from_opening_report(opening_report)
    source = package_report.source_fingerprint or opening.source
    if source is None:
        return EpubInspection(opening.outcome, None)
    if not package_report.succeeded:
        return EpubInspection(package_report.outcome, source)
    if opening.outcome not in {
        EpubInspectionOutcome.SUCCESS,
        EpubInspectionOutcome.NO_APPLICABLE_EVIDENCE,
    }:
        return EpubInspection(opening.outcome, source)
    facts = (*_package_facts(package_report, source), *opening.facts, *rear_facts)
    outcome = (
        EpubInspectionOutcome.SUCCESS
        if facts
        else EpubInspectionOutcome.NO_APPLICABLE_EVIDENCE
    )
    return EpubInspection(
        outcome,
        source,
        facts,
        opening.rear_resource_limit,
    )


# The archive is held once, in one buffer filled in place and handed out as a
# read-only view: a buffer grown read by read and then copied would hold it
# twice, and the address-space limit would refuse a book far inside the
# archive limit (#2572).
def _snapshot_source(descriptor: int, maximum: int) -> memoryview:
    information = os.fstat(descriptor)
    if (
        type(maximum) is not int
        or maximum < 0
        or information.st_size < 0
        or information.st_size > maximum
    ):
        raise ValueError("source snapshot exceeds its limit")
    view, offset = memoryview(bytearray(information.st_size)), 0
    while offset < information.st_size:
        amount = min(1_048_576, information.st_size - offset)
        if os.preadv(descriptor, [view[offset : offset + amount]], offset) != amount:
            raise ValueError("source changed while snapshotting")
        offset += amount
    return view.toreadonly()


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) not in {3, 4}:
        return 70
    source_descriptor = int(arguments[0])
    control_descriptor = int(arguments[1])
    expected_parent = int(arguments[2])
    done = threading.Event()
    limits = EpubOpeningLimits()
    sys.dont_write_bytecode = True
    try:
        # First, while this is the only thread: Landlock binds the calling
        # thread and the threads it starts later, never one already running.
        confine_interpreter()
        _install_parent_guard(control_descriptor, done, expected_parent)
        _apply_limits()
        signal.signal(signal.SIGXCPU, lambda *_arguments: os._exit(71))
        context = _read_context()
        capability = context.get("capability", "opening")
        # A Kindle header is read in this child's limits through the same
        # descriptor, with three positional reads and no snapshot (#751).
        if capability == "kindle_header":
            _write_report(inspect_kindle_descriptor(source_descriptor, context))
            return 0
        if capability not in {"opening", "cover"}:
            raise ValueError("invalid child context")
        limits = _opening_limits(context["limits"])
        package_limits = limits.package
        expected = _fingerprint(context["expected_source"])
        child_seconds = context["child_seconds"]
        logical_identity = context["logical_identity"]
        if (
            type(child_seconds) is not float
            or not 0 < child_seconds <= float(limits.wall_seconds)
            or type(logical_identity) is not str
            or len(logical_identity) != 64
            or any(
                character not in "0123456789abcdef" for character in logical_identity
            )
        ):
            raise ValueError("invalid child context")
        snapshot = _snapshot_source(
            source_descriptor,
            package_limits.source_archive_bytes,
        )
        if hashlib.sha256(snapshot).hexdigest() != expected.digest:
            _write_report(EpubInspection(EpubInspectionOutcome.INTEGRITY_FAILURE, None))
            return 0
        request = EpubPackageRequest(
            TargetId(
                AdapterId("local-epub"),
                ConnectionId("local"),
                LibraryId("local"),
                ExternalItemId(logical_identity),
            ),
            FileReference("local", f"{logical_identity}.epub"),
            EpubPackageSource(
                len(snapshot),
                lambda offset, size: bytes(snapshot[offset : offset + size]),
            ),
            expected,
            EpubPackageCapability.OPENING_MATTER,
            package_limits,
            datetime.now(timezone.utc) + timedelta(seconds=child_seconds),
            time.monotonic() + child_seconds,
            EpubPackageCancellation("epub-child", lambda: False),
        )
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
        if capability == "cover":
            if len(arguments) != 4:
                raise ValueError("cover descriptor is unavailable")
            result, data = _selected_cover(package_request, limits)
            _write_cover(result, data, int(arguments[3]))
            return 0
        bundle = _inspect_bundle(request, package_request, limits)
        package_report, opening_report = bundle[:2]
        rear_facts = bundle[2] if len(bundle) == 3 else ()
        if package_report is None:
            _write_report(EpubInspection(opening_report.outcome, None))
        else:
            _write_report(_inspection(package_report, opening_report, rear_facts))
        return 0
    except MemoryError:
        try:
            _write_report(EpubInspection(EpubInspectionOutcome.RESOURCE_LIMIT, None))
            return 0
        except BaseException:
            return 70
    except BaseException:
        try:
            _write_report(EpubInspection(EpubInspectionOutcome.INTERNAL_FAILURE, None))
            return 0
        except BaseException:
            return 70
    finally:
        done.set()
        try:
            os.close(source_descriptor)
        except OSError:
            pass
        if len(arguments) == 4:
            try:
                os.close(int(arguments[3]))
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
