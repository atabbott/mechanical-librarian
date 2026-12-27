"""Prepare one audiobook through the composed pipeline with fake providers."""

from __future__ import annotations

import io
from collections.abc import Callable, Mapping
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    MediaMountConfiguration,
    ProviderConnectionConfiguration,
    ReviewWebConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    AudioInspectionResult,
    CoverRedirects,
    MetadataLookup,
    MetadataProvider,
    ProviderCoverDescriptor,
    ProviderLaneResult,
    ProviderResult,
    TargetFile,
    TargetSnapshot,
    provider_observation,
    qualify_provider_lane,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain import metadata_report
from mechanical_librarian.domain.audio_inspection import (
    AudioEmbeddedCover,
    AudioTrackDigest,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverProvenance,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.metadata_report import (
    AudioFacts,
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    ProviderCandidate,
    ProviderChapterStructure,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
    default_target_fields,
)

_ITEM = "item-audio"


_FILE_IDENTITY = f"{10:064x}"


_CONTENT_DIGEST = f"{20:064x}"


_ASIN = "B0SYNE7P1K"


_PRODUCER = "f" * 64


# The container's own running time, and the whole minute a provider states for
# the same recording. Forty-four seconds apart, which is inside the band.
_LOCAL_DURATION = "58244.201"


_PROVIDER_DURATION = "58200.000"


def _target_fields() -> tuple[TargetField, ...]:
    populated = TargetField(
        TargetDestination.AUTHORS, TargetFieldState.VALUE, ("Corin Halloway",)
    )
    return tuple(
        populated if field.destination is TargetDestination.AUTHORS else field
        for field in default_target_fields("Ember Tide Protocol")
    )


def _snapshot() -> TargetSnapshot:
    return TargetSnapshot(
        "audiobook",
        "Ember Tide Protocol",
        (TargetFile(_FILE_IDENTITY, "book.m4b", "m4b"),),
        fields=_target_fields(),
    )


class _TargetReader:
    def __init__(self, **_kwargs) -> None:
        pass

    def read(self, _item: str) -> TargetSnapshot:
        return _snapshot()


def _local_claim(
    kind: ClaimKind, value: str, occurrence: int, *, role: str | None = None
) -> LocalClaim:
    return LocalClaim.create(
        kind=kind,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        basis="embedded_tag",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        role=role,
        occurrence=occurrence,
    )


def _audio_result() -> AudioInspectionResult:
    return AudioInspectionResult(
        _CONTENT_DIGEST,
        (
            _local_claim(ClaimKind.ASIN, _ASIN, 1),
            _local_claim(ClaimKind.DURATION, _LOCAL_DURATION, 2),
        ),
        AudioFacts(
            embedded_cover=AudioEmbeddedCover(False),
            tracks=(
                AudioTrackDigest(1, _FILE_IDENTITY, _CONTENT_DIGEST, "m4b", "book.m4b"),
            ),
        ),
    )


class _AudioInspector:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def inspect(
        self, _mount, _tracks, _maximum_bytes, *, association
    ) -> AudioInspectionResult:
        return _audio_result()

    def unchanged(
        self,
        _mount,
        _relative_paths,
        expected_digest,
        _maximum_bytes,
        expected_sidecars=(),
        expected_tracks=(),
        *,
        own_file_names=None,
    ) -> bool:
        return expected_digest == _CONTENT_DIGEST and not expected_sidecars


def _enrichment_candidate(
    provider: str,
    local_claims: tuple[LocalClaim, ...],
    duration: str = _PROVIDER_DURATION,
) -> ProviderCandidate:
    """One resolved product, with the chapter vector the ASIN lane enriches."""
    identity = "audnexus-book-" + _ASIN
    specifications: tuple[tuple[ClaimKind, str, ClaimScope, str | None], ...] = (
        (ClaimKind.ASIN, _ASIN, ClaimScope.EDITION, None),
        (ClaimKind.TITLE, "Ember Tide Protocol", ClaimScope.WORK, None),
        (ClaimKind.CREATOR, "Corin Halloway", ClaimScope.WORK, "author"),
        (ClaimKind.CONTRIBUTOR, "Ilsa Brandt", ClaimScope.WORK, "narrator"),
        (ClaimKind.DURATION, duration, ClaimScope.EDITION, None),
    )
    claims = tuple(
        ProviderClaim.create(
            provider=provider,
            candidate=identity,
            kind=kind,
            value=value,
            state=FieldState.VALID,
            scope=scope,
            applicability="not_applicable",
            role=role,
            raw_order=order,
        )
        for order, (kind, value, scope, role) in enumerate(specifications)
    )
    chapters = ProviderChapterStructure(2, 58_200, (29_100, 29_100), False)
    evidence = tuple(
        sorted(
            (
                ProviderEvidence(
                    ProviderEvidenceKind.EDITION_WORK_RELATION,
                    "unresolved",
                    ClaimScope.EDITION,
                ),
                ProviderEvidence(
                    ProviderEvidenceKind.ASIN_MARKETPLACE, "us", ClaimScope.EDITION
                ),
                ProviderEvidence(
                    ProviderEvidenceKind.CHAPTER_STRUCTURE,
                    str(chapters.runtime_seconds),
                    ClaimScope.EDITION,
                    chapters=chapters,
                ),
            ),
            key=lambda value: (value.scope.value, value.kind.value, value.value),
        )
    )
    del local_claims
    return ProviderCandidate(identity, "unresolved", claims, evidence)


class _FakeAudiobookProvider:
    """One adapter double that answers the lane kinds its authority admits."""

    def __init__(
        self,
        name: str,
        authority: str,
        calls: list[tuple[str, ProviderQueryKind]],
        *,
        status: ProviderStatus = ProviderStatus.CANDIDATES,
        lane_kinds: frozenset[ProviderQueryKind] = frozenset({ProviderQueryKind.ASIN}),
        cover_kind: CoverSourceKind | None = None,
        cover_url: str | None = None,
        duration: str = _PROVIDER_DURATION,
    ) -> None:
        self.name = name
        self.authority = authority
        self.calls = calls
        self.status = status
        self.lane_kinds = lane_kinds
        self.duration = duration
        self.cover_descriptors: tuple[ProviderCoverDescriptor, ...] = (
            ()
            if cover_kind is None
            else (
                ProviderCoverDescriptor(
                    name,
                    cover_kind,
                    cover_source_id(cover_kind, f"{name}:product:{_ASIN}"),
                    cover_url,
                    CoverProvenance(
                        name,
                        CoverDesignation.EXACT_EDITION,
                        "unresolved",
                        "audnexus-book-" + _ASIN,
                    ),
                    None,
                    CoverRedirects.NONE,
                    None,
                    None if cover_url is not None else CoverSourceState.UNSAFE_REMOTE,
                ),
            )
        )

    def observe(self, plan, *, deadline=None):
        del deadline
        lanes = tuple(lane for lane in plan.lanes if lane.kind in self.lane_kinds)
        for lane in lanes:
            self.calls.append((self.authority, lane.kind))
        if not lanes:
            # Invoked, with nothing it could be asked: the same shape the real
            # store adapter states for a plan carrying no work lane.
            self.calls.append((self.authority, ProviderQueryKind.NONE))
            return ProviderResult(
                metadata_report.ProviderObservation(
                    self.name,
                    ProviderStatus.INSUFFICIENT_INPUT,
                    authority=self.authority,
                ),
                cover_descriptors=self.cover_descriptors,
            )
        if self.status is not ProviderStatus.CANDIDATES:
            self.calls.append((self.authority, ProviderQueryKind.NONE))
            return ProviderResult(
                provider_observation(
                    self.name,
                    tuple(ProviderLaneResult(lane, self.status) for lane in lanes),
                    authority=self.authority,
                ),
                cover_descriptors=self.cover_descriptors,
            )
        return ProviderResult(
            provider_observation(
                self.name,
                tuple(self._answered(lane, plan) for lane in lanes),
                authority=self.authority,
            ),
            cover_descriptors=self.cover_descriptors,
        )

    def _answered(self, lane, plan) -> ProviderLaneResult:
        """Answer one lane the way the real adapters do.

        An ASIN lane's answer is qualified with `qualify_provider_lane`, as
        the Audible, Audnexus and AudioSilo adapters do, so the lane carries
        how it admitted each recording (#1723). A WORK lane's value is its
        title basis, which `provider_observation` reads off the lane.
        """
        candidates = (
            _enrichment_candidate(self.name, plan.local_claims, self.duration),
        )
        if lane.kind is not ProviderQueryKind.ASIN:
            return ProviderLaneResult(lane, ProviderStatus.CANDIDATES, candidates)
        qualified = qualify_provider_lane(
            metadata_report.ProviderObservation(
                self.name,
                ProviderStatus.CANDIDATES,
                candidates=candidates,
                query_kind=ProviderQueryKind.ASIN,
                authority=self.authority,
            ),
            MetadataLookup(
                lane.kind,
                plan.local_claims,
                None,
                (),
                audio=plan.audio,
                companion=plan.companion,
                companion_linked_asins=plan.companion_linked_asins,
                work_title=plan.work_title,
                work_authors=plan.work_authors,
                recording_corroboration=plan.recording_corroboration,
                corroborated_rule=plan.corroborated_rule,
                library_languages=plan.library_languages,
                requested_asin=lane.canonical_asin,
            ),
        )
        observation = qualified.observation
        return ProviderLaneResult(
            lane,
            observation.status,
            observation.candidates,
            refused_products=observation.refused_products,
            diagnostics=qualified.diagnostics,
            admission_bases=qualified.admission_bases,
        )


def _configuration(
    covers: bool = False, store_covers: bool = True
) -> ApplicationConfiguration:
    """Audible's covers follow `covers`; the store's are on unless said.

    The store is asked about an audiobook only while its covers are on
    (#1779), so a fixture that expects it asked keeps them on.
    """
    return ApplicationConfiguration(
        (
            TargetConnectionConfiguration(
                "primary", "https://example.invalid", "/run/target-token"
            ),
        ),
        (
            LibraryConfiguration(
                "fiction",
                "primary",
                "lib-1",
                "audiobook",
                "audiobooks",
                ("audible", "books", "enrichment", "inventaire", "silo", "store"),
            ),
        ),
        (MediaMountConfiguration("audiobooks", "/container", "/service", True),),
        (
            ProviderConnectionConfiguration(
                "audible", True, covers, None, "audible_catalog", marketplaces=("uk",)
            ),
            # Google Books and Inventaire are connected and enabled, and outside
            # the audiobook dispatch set (#1247): `_run` fails the test if either
            # is ever built.
            ProviderConnectionConfiguration("books", True, False, None, "google_books"),
            ProviderConnectionConfiguration(
                "enrichment", True, False, None, "audnexus"
            ),
            ProviderConnectionConfiguration(
                "inventaire", True, False, None, "inventaire"
            ),
            ProviderConnectionConfiguration("silo", True, False, None, "audiosilo"),
            ProviderConnectionConfiguration(
                "store", True, store_covers, None, "itunes_search"
            ),
        ),
        provider_recovery_generation=1,
        review=ReviewWebConfiguration(
            "https://review.example.invalid",
            "/run/owner-password",
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
        ),
    )


def _catalogue_entry() -> CatalogueEntry:
    return CatalogueEntry(
        "primary",
        "fiction",
        "lib-1",
        _ITEM,
        1,
        "Ember Tide Protocol",
        ("Corin Halloway",),
        False,
        False,
        "singular-supported",
        _FILE_IDENTITY,
        f"/{_ITEM}.m4b",
        "m4b",
        "audiobooks",
    )


def _run(
    root: Path,
    providers: Mapping[str, MetadataProvider | Callable[[], MetadataProvider]],
    *,
    covers: bool = False,
    store_covers: bool = True,
) -> tuple[str, object]:
    """Publish one audiobook report through the real composition seam."""
    database = root / "reports.sqlite"
    configuration = _configuration(covers, store_covers)
    composition.CoverArtifactStore(root / "artifacts", create=True)
    repository = open_repository(database)
    repository.request_review_scan("primary", "fiction", "lib-1", _PRODUCER, 10)
    discovery = repository.claim_review_pipeline_action(11)
    assert discovery is not None
    repository.complete_review_discovery(
        discovery, 1, "a" * 64, (_catalogue_entry(),), 12
    )
    extraction = repository.claim_review_pipeline_action(13)
    assert extraction is not None

    def adapter(authority: str):
        value = providers[authority]
        return lambda name, *_args, **_kwargs: value() if callable(value) else value

    def never_dispatched(*_args: object, **_kwargs: object) -> object:
        pytest.fail("an excluded provider was built for an audiobook")

    with (
        patch.object(composition, "AudiobookshelfItemReader", _TargetReader),
        patch.object(composition, "IsolatedAudioInspector", _AudioInspector),
        patch.object(composition, "audible_catalog_client", return_value=object()),
        patch.object(composition, "audnexus_client", return_value=object()),
        patch.object(composition, "audiosilo_client", return_value=object()),
        patch.object(composition, "itunes_search_client", return_value=object()),
        patch.object(composition, "google_books_client", side_effect=never_dispatched),
        patch.object(composition, "inventaire_client", side_effect=never_dispatched),
        patch.object(
            composition, "GoogleBooksMetadataProvider", side_effect=never_dispatched
        ),
        patch.object(
            composition, "InventaireMetadataProvider", side_effect=never_dispatched
        ),
        patch.object(
            composition,
            "AudibleCatalogMetadataProvider",
            side_effect=adapter("audible_catalog"),
        ),
        patch.object(
            composition,
            "AudnexusMetadataProvider",
            side_effect=adapter("audnexus"),
        ),
        patch.object(
            composition,
            "AudioSiloMetadataProvider",
            side_effect=adapter("audiosilo"),
        ),
        patch.object(
            composition,
            "ITunesSearchMetadataProvider",
            side_effect=adapter("itunes_search"),
        ),
    ):
        serialized = composition.run_metadata_report_loaded(
            configuration,
            database,
            root / "artifacts",
            "primary",
            "fiction",
            _ITEM,
            0,
            expected_file_identity=_FILE_IDENTITY,
            review_action=extraction,
            pipeline_repository=repository,
            recover_artifacts=False,
        )
    return serialized, repository


@pytest.fixture
def calls() -> list[tuple[str, ProviderQueryKind]]:
    return []


def _design(seed: int, size: tuple[int, int] = (240, 360)) -> Image.Image:
    """One decodable cover whose brightness varies, so its hash is not flat."""
    image = Image.new("RGB", size)
    image.putdata(
        [
            ((index + seed) % 251, (index * 7) % 241, (index * 13 + seed) % 239)
            for index in range(size[0] * size[1])
        ]
    )
    return image


def _art(image: Image.Image, size: tuple[int, int] | None = None) -> bytes:
    output = io.BytesIO()
    scaled = image if size is None else image.resize(size, Image.Resampling.LANCZOS)
    scaled.save(output, "JPEG", quality=90)
    return output.getvalue()
