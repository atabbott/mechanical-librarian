"""An audiobook whose linked recording runs minutes off its files (#2220).

The owner linked it from a search, so preparation keeps it past the tight band.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from mechanical_librarian.adapters.persistence.metadata_policy import (
    cover_aware_qualified_policy_options,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.metadata_report import (
    AudioInspectionResult,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkScope,
    OwnerLinkTarget,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support import owner_link_preparation as prep
from tests.support.audiobook_providers import payload
from tests.support.cover_producers import _preview, adapter_cover_value
from tests.support.metadata_report_doubles import (
    audio_result,
)
from tests.support.owner_link_audiobooks import (
    AUDIO_AUTHOR,
    AUDIO_TITLE,
    _audio_report,
    _DescriptorObserver,
)
from tests.support.owner_link_audiobooks import _audnexus as _captured_audnexus

ASIN = payload("audible_search")["products"][0]["asin"]
STATED = 58_200  # 970 minutes, in every source's copy of the recording.
CLOSE = STATED - 230
LINK = OwnerLinkTarget(OwnerLinkScope.RECORDING, "audible_catalog", ASIN, "A")
SUBTITLE = "A Drowned Moon Story"
_D = TargetDestination
_EMPTY = dict.fromkeys(set(_D) - {_D.TITLE, _D.AUTHORS, _D.COVER})
# An item already named as the record is, which a search may match itself.
_NAMED = _EMPTY | {_D.TITLE: AUDIO_TITLE, _D.AUTHORS: (AUDIO_AUTHOR,)}


def _local(
    seconds: int | None, *facts: tuple[ClaimKind, str, str, str | None]
) -> AudioInspectionResult:
    duration = (
        ()
        if seconds is None
        else ((ClaimKind.DURATION, f"{seconds}.000", "embedded_tag", None),)
    )
    return audio_result((*duration, *facts))


def _audible(
    change: Callable[[dict[str, Any]], object] = lambda _: None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Audible's search and product answers, with a subtitle the capture lacks."""
    body = payload("audible_search")
    product = body["products"][0]
    product["subtitle"] = SUBTITLE
    body |= {"products": [product], "total_results": 1}
    change(product)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/products"):
            return prep._json(body)
        return prep._json({"product": product})

    return handle


def _report(
    path: Path,
    seconds: int | None = CLOSE,
    *facts: tuple[ClaimKind, str, str, str | None],
    link: OwnerLinkTarget | None = LINK,
    **changes: Any,
) -> MetadataReport:
    path.mkdir(mode=0o700, exist_ok=True)
    options: dict[str, Any] = {
        "current": _EMPTY,
        "audible": _audible(),
        "audio": _local(seconds, *facts),
    } | changes
    return _audio_report(path, link=link, **options)


def _profile(destination: str) -> MetadataPolicyProfile:
    """Every category a record qualifies at one destination, the others at Ask."""
    options = dict(DEFAULT_OPTIONS) | {
        "genres": "fill_empty",
        "tags": "fill_empty",
        "explicit": "adult_product",
        "date_precision": "full_date",
    }
    qualified = cover_aware_qualified_policy_options()
    return MetadataPolicyProfile.create(
        "Everything",
        options,
        {
            key: destination if f"{key}:{value}" in qualified else "ask"
            for key, value in options.items()
        },
    )


def _case(
    path: Path, report: MetadataReport, covers: Any = None
) -> tuple[set[str], dict[str, tuple[str, str]], dict[str, dict[str, Any]]]:
    """The same, and each field as its case's page reads it."""
    path.mkdir(mode=0o700)
    profile = _profile("automatic")
    resolved = resolve_policy(profile, report.target.library)
    with closing(open_repository(path / "state.sqlite3")) as repository:
        repository.enter_shadow_preview(1, ())
        repository.create_metadata_policy_draft(profile.canonical_json)
        repository.activate_metadata_policy(
            profile.policy_id,
            MetadataPolicyProfile.builtin().policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            2,
            expected_active_generation=1,
        )
        repository.activate_qualified_automatic(3)
        proposal = evaluate_report(
            report, resolved.resolved_id, human_review_destinations(resolved)
        )
        repository.publish(report, lambda: True)
        repository.publish_proposal(proposal)
        case = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        if case is None:
            return set(), {}, {}
        outcomes = json.loads(repository.persist_shadow_outcome(case, 4))["outcomes"]
        decided = {
            json.loads(raw)["destination"]
            for raw in repository.get_review_case_decisions(case)
        }
        fields = InspectCurrentReviewCase(repository, covers).run(case)["fields"]
    return (
        decided,
        {
            value["destination"]: (value["disposition"], value["reason_code"])
            for value in outcomes
        },
        {value["destination"]: value for value in fields},
    )


def _recreated(report: MetadataReport, **changes: Any) -> MetadataReport:
    values = {
        name: getattr(report, name)
        for name in inspect.signature(MetadataReport.create).parameters
        if hasattr(report, name)
    }
    return MetadataReport.create(**values | changes)


def _audnexus(minutes: int) -> Callable[[httpx.Request], httpx.Response]:
    """Audnexus's copy of whichever ASIN it is asked, at its own running time."""
    book = _captured_audnexus

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chapters"):
            return book(request)
        body = json.loads(book(request).content)
        return prep._json(body | {"runtimeLengthMin": minutes})

    return handle


def _beside_another_listing(
    path: Path, *facts: tuple[ClaimKind, str, str, str | None], **changes: Any
) -> MetadataReport:
    """The files' own ASIN names another listing, inside their tight band.

    That listing admits a recording by itself.
    """
    own = (ClaimKind.ASIN, "B0SYNE7P2K", "embedded_tag", None)

    def handle(request: httpx.Request) -> httpx.Response:
        body = payload("audible_search")
        product = body["products"][0]
        product["subtitle"] = SUBTITLE
        other = product | {"asin": "B0SYNE7P2K", "runtime_length_min": CLOSE // 60}
        if request.url.path.endswith("/products"):
            return prep._json(body | {"products": [other], "total_results": 1})
        linked = request.url.path.endswith(ASIN)
        return prep._json({"product": product if linked else other})

    options: dict[str, Any] = {"audible": handle, "current": _NAMED} | changes
    return _report(path, CLOSE, own, *facts, **options)


class _Covers(_DescriptorObserver):
    """Retrieves one cover for each descriptor a source's record states."""

    def observe(self, *args: Any, **keywords: Any) -> tuple[CoverSource, ...]:
        super().observe(*args, **keywords)
        return tuple(
            CoverSource(
                value.source_id,
                value.kind,
                CoverSourceState.RETRIEVED,
                CoverArtifact.create(
                    b"cover-%d" % index, _preview(51 + index), "image/png", 640, 640
                ),
                provenance=value.provenance,
            )
            for index, value in enumerate(self.descriptors)
        )


def _own_cover_beside(path: Path, size: tuple[int, int] | None) -> MetadataReport:
    """The other listing's cover is confirmed, the linked one's is not, and the
    book's current cover, if it has one, has this size."""
    orchard, own = _captured_audnexus, _audnexus(CLOSE // 60)

    def audnexus(request: httpx.Request) -> httpx.Response:
        return (own if "B0SYNE7P2K" in request.url.path else orchard)(request)

    report = _beside_another_listing(path, cover_observer=_Covers(), audnexus=audnexus)
    return report if size is None else _with_current_cover(report, size)


def unadmitted_own_asin(path: Path, size: tuple[int, int] | None) -> MetadataReport:
    """Files that state no running time beside their own ASIN, whose Audible
    product has a cover, and whose current cover, if any, has this size (#2239).

    Nothing admits the recording, and the owner linked nothing."""
    own = (ClaimKind.ASIN, ASIN, "embedded_tag", None)
    report = _report(
        path, None, own, link=None, current=_NAMED, cover_observer=_Covers()
    )
    return report if size is None else _with_current_cover(report, size)


def _with_current_cover(
    report: MetadataReport, size: tuple[int, int]
) -> MetadataReport:
    """The report, with the book's current cover at this size."""
    current = CoverSource(
        cover_source_id(CoverSourceKind.ABS, "current"),
        CoverSourceKind.ABS,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(b"current", _preview(54), "image/png", *size),
    )
    fields = tuple(
        replace(field, state=TargetFieldState.VALUE, value=adapter_cover_value())
        if field.destination is _D.COVER
        else field
        for field in report.target.fields
    )
    return _recreated(
        report,
        target=replace(report.target, fields=fields),
        cover_sources=tuple(
            sorted((*report.cover_sources, current), key=lambda value: value.source_id)
        ),
    )


@contextmanager
def cover_library(
    root: Path, report: MetadataReport, link: OwnerLinkTarget | None = LINK
) -> Iterator[Any]:
    """The work's real cover comparison, stored with cover order on Automatic."""
    root.mkdir(mode=0o700)
    path = prep._store(root)
    if link is not None:
        prep._link(path, "audio", "audiobook", link)
    payloads = {
        hashlib.sha256(value).hexdigest(): value
        for value in map(_preview, range(51, 55))
    }
    digests = {
        source.artifact.artifact_id: source.artifact.preview_digest
        for source in report.cover_sources
        if source.artifact is not None
    }
    resolved = resolve_policy(_profile("automatic"), report.target.library)
    with closing(open_repository(path, cross_thread=True)) as store:
        service = CoverConsiderationService(
            store,
            read_preview=lambda artifact, _variant: payloads[digests[artifact]],
            read_preview_digest=payloads.__getitem__,
            require_artifact=lambda *_: None,
            clock=lambda: 10,
            policy=CoverPolicy(current_protection="unprotected"),
            bind_policy=store.bind_current_cover_authority,
            provider_fetching=lambda _report: False,
        )
        store.bind_cover_consideration_currentness(lambda *_: False)
        store.bind_owner_cover_validation(service.require_owner_cover)
        store.enter_shadow_preview(1, ())
        store.create_metadata_policy_draft(_profile("automatic").canonical_json)
        store.activate_metadata_policy(
            _profile("automatic").policy_id,
            MetadataPolicyProfile.builtin().policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            2,
            expected_active_generation=1,
        )
        store.activate_qualified_automatic(3)
        proposals = evaluate_report(
            report, resolved.resolved_id, human_review_destinations(resolved)
        )
        store.publish(report, lambda: True)
        store.publish_proposal(proposals)
        case_id = json.loads(store.admit_review_case(proposals))["review_case_id"]
        case = ReviewCase.create_from_data(
            json.loads(store.get_review_case(case_id))["case"]
        )
        proposal = next(row for row in case.proposals if row["destination"] == "cover")
        comparison = service.ensure(case_id, report.to_json(), proposal)
        service.refresh_authority()
        yield SimpleNamespace(
            repository=store,
            service=service,
            case=case,
            proposal_id=proposal["proposal_id"],
            comparison=comparison,
        )


_LINK_ALONE = "Only the book you linked supports this value, so it is left to you."
