"""Serve the review page over seeded books, the way the browser tests ask for them."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import Mock

import uvicorn

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    qualify_provider_observation,
)
from mechanical_librarian.application.owner_search import OwnerSearchService
from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessOperations,
    ReviewerAccessView,
    ReviewerEngineStatus,
    ReviewerLabAccessView,
    ReviewerSpendingView,
)
from mechanical_librarian.application.reviewer_contracts import openrouter_profile
from mechanical_librarian.domain.audio_inspection import (
    AudioChapter,
    AudioEmbeddedCover,
    AudioEvidenceSurface,
)
from mechanical_librarian.domain.cover_evidence import CoverArtifact, CoverSourceState
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FileFacts,
    MetadataReport,
    ProviderQueryKind,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.web import StoreOwnerPassword
from mechanical_librarian.interfaces.web.react_assets import ReactAssetLoader
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    asin_lane_observation,
    chapter_runtime_report,
    corroborated_audiobook_report,
    per_file_audiobook_report,
    set_aside_sidecars,
)
from tests.support.cover_operations import (
    automatic_switch,
    list_switch,
    retained_source,
)
from tests.support.cover_packet_cases import _report as _cover_report
from tests.support.cover_producers import _preview as _cover_preview
from tests.support.cover_producers import _source as _cover_source
from tests.support.metadata_report_doubles import audio_result
from tests.support.ports import ReservedPort
from tests.support.proposal_evidence import _fields as _bibliographic_fields
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import (
    bibliographic_source as _bibliographic_source,
)
from tests.support.question_charges import charged
from tests.support.review_proxy import review_tls_proxy
from tests.support.review_web_doubles import FakeActivityApplication, _seeded_projection
from tests.unit.review_app_fixture import create_transport_test_app


class _BrowserActivityApplication(FakeActivityApplication):
    def __init__(self) -> None:
        super().__init__()
        # Library waits for the consent read, so the first page of a process
        # would otherwise sit on "Loading library…" while this is built (#2215).
        _seeded_projection()

    def wake(self) -> None:
        return None

    def case_changed(self, review_case_id: str | None) -> None:
        return None


def _report():
    return _bibliographic_report(
        current_title="Mistborn <img src=x onerror=alert(1)>",
        providers=(
            _bibliographic_source(
                "catalogue",
                "edition-1",
                titles=("Mistborn: The Final Empire",),
                series="Mistborn",
            ),
        ),
    )


_DEFAULT_SETTINGS_DOCUMENT = OwnerSettingsDocument.model_validate(
    {
        "schema_version": OWNER_SETTINGS_SCHEMA,
        "revision": 1,
        "connections": [{"name": "primary", "endpoint": "https://library.invalid"}],
        "libraries": [
            {
                "name": "ebooks",
                "connection": "primary",
                "library_id": "library",
                "media_kind": "ebook",
            }
        ],
    }
)


def _publish_audiobook(
    repository: Any,
    chapter_runtime: bool = False,
    companion_admission: bool = False,
    sidecars_set_aside: bool = False,
) -> None:
    """Publish one audiobook exactly as preparation does, and stop there.

    The row this leaves behind is the whole point: a `report_only` package
    with no review case, whose evidence the browser could not reach at all
    until the Library row learned to open it.
    """
    inspection = audio_result(
        (
            (ClaimKind.ASIN, "B0CW1KL2QD", "sidecar", None),
            (ClaimKind.CONTRIBUTOR, "Recorded Narrator", "sidecar", "narrator"),
            (ClaimKind.DURATION, "43200.000", "embedded_tag", None),
            (ClaimKind.PERFORMANCE_TYPE, "unabridged", "path", None),
        ),
        # The one-track manifest the double writes must digest to the file the
        # report is bound to, exactly as the composed inspector guarantees.
        content_digest="2" * 64,
        excerpts={"Recorded Narrator": "narrators: Recorded Narrator"},
        chapters=(AudioChapter(1, 0, 1_800_000, "Chapter One"),),
        embedded_cover=AudioEmbeddedCover(True, AudioEvidenceSurface.CONTAINER_STREAM),
    )
    report = MetadataReport.create(
        target=TargetFacts(
            "primary",
            "ebooks",
            "audio-item",
            default_target_fields("Recorded audiobook"),
        ),
        file=FileFacts(0, "1" * 64, "2" * 64, "m4b"),
        local_claims=inspection.claims,
        local_reasons=tuple(
            sorted({f"{claim.basis}_{claim.kind.value}" for claim in inspection.claims})
        ),
        # The recording carries its own ASIN, so the per-ASIN answer keeps the
        # running time it states and the derived media-health section has two
        # sides to compare. Without it the section renders empty and proves
        # only that it exists.
        providers=(
            qualify_provider_observation(
                asin_lane_observation(inspection.claims, duration="72000.000"),
                MetadataLookup(ProviderQueryKind.ASIN, inspection.claims),
            ),
        ),
        # Every reason a file beside the audio is set aside, for Media
        # health to name (#1795).
        audio=replace(inspection.audio, sidecars=set_aside_sidecars())
        if sidecars_set_aside
        else inspection.audio,
    )
    if chapter_runtime:
        base = chapter_runtime_report(chapter_rows_omitted=True)
        report = MetadataReport.create(
            target=report.target,
            file=base.file,
            local_claims=base.local_claims,
            local_reasons=base.local_reasons,
            providers=base.providers,
            audio=base.audio,
        )
    if companion_admission:
        report = _companion_admission(report.target.connection, "audio-item")
    producer = "f" * 64
    repository.request_review_scan("primary", "ebooks", "library", producer, 10)
    discovery = repository.claim_review_pipeline_action(11)
    assert discovery is not None
    entry = CatalogueEntry(
        "primary",
        "ebooks",
        "library",
        "audio-item",
        1,
        "Recorded audiobook",
        ("Example Author",),
        False,
        False,
        "singular-supported",
        report.file.identity,
        "/audio-item.m4b",
        "m4b",
        "audiobooks",
    )
    repository.complete_review_discovery(discovery, 1, "a" * 64, (entry,), 12)
    extraction = repository.claim_review_pipeline_action(13)
    assert extraction is not None
    repository.publish(
        report,
        lambda: True,
        None,
        lambda value, published: value.complete_review_extraction_publication(
            extraction, published.report_id, 14, 0, "evidence_only"
        ),
    )


def _companion_admission(connection: str, item: str) -> MetadataReport:
    """A recording Hardcover lists as an audio edition of the EPUB's book (#1723).

    Its own title differs from the audiobook's, so the owner is told how it
    was found: by the ISBN the EPUB in its folder states.
    """
    from tests.support.companion_recordings import _companion_report

    base = _companion_report()
    return MetadataReport.create(
        target=TargetFacts(connection, "ebooks", item, base.target.fields),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        companion=base.companion,
    )


def _band_admission(item: str) -> MetadataReport:
    """A recording found once the series name in brackets left its title (#1300).

    The work's Series already names that series, so the case offers no Series
    choice and the title card says the name is kept there.
    """
    from mechanical_librarian.domain.metadata_report import TargetSeries
    from tests.support.band_admission import band_report

    base = band_report(target_series=(TargetSeries("Example Saga", "1"),))
    return MetadataReport.create(
        target=TargetFacts("primary", "ebooks", item, base.target.fields),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
    )


def _publish_audiobook_case(
    repository: Any,
    chapter_runtime: bool = False,
    companion_admission: bool = False,
    band_admission: bool = False,
    per_file_chapters: bool = False,
) -> str:
    """Prepare one recording whose work identity is admitted, through to a case.

    This is the F45 outcome the owner actually meets: the same admission the
    runtime corroboration band already made, carried through the same
    evaluator and the same admission an ebook uses (#966).
    """
    report = admitted_audiobook_report(
        connection="primary",
        library="ebooks",
        item="audio-case-item",
        identity="3" * 64,
        content_digest="4" * 64,
    )
    if chapter_runtime:
        base = chapter_runtime_report()
        report = MetadataReport.create(
            target=TargetFacts(
                "primary", "ebooks", "chapter-case-item", base.target.fields
            ),
            file=base.file,
            local_claims=base.local_claims,
            local_reasons=base.local_reasons,
            providers=base.providers,
            audio=base.audio,
        )
    if companion_admission:
        report = _companion_admission("primary", "admission-case-item")
    if band_admission:
        report = _band_admission("band-case-item")
    if per_file_chapters:
        report = per_file_audiobook_report(library="ebooks", item="per-file-case-item")
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    admitted = json.loads(repository.admit_review_case(proposal))
    return cast("str", admitted["review_case_id"])


def _publish_audiobook_tranche_case(repository: Any) -> str:
    """Decide one recording's ASIN under a test-supplied F46 record.

    The caller holds the record open around this whole server, so the
    projection, the decision and the rail all read the same qualified
    envelope (#967).
    """
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )

    report = corroborated_audiobook_report(
        connection="primary",
        library="ebooks",
        item="audio-tranche-item",
        identity="5" * 64,
        content_digest="6" * 64,
    )
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations["asin"] = "automatic"
    profile = MetadataPolicyProfile.create(
        "F46 ASIN tranche", dict(DEFAULT_OPTIONS), destinations
    )
    resolved = resolve_policy(profile, "ebooks")
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        (("ebooks", resolved.resolved_id, resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    repository.activate_qualified_automatic(3)
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish(report, lambda: True)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    outcome = repository.persist_shadow_outcome(case_id, 4)
    assert outcome not in {"inactive", "stale"}, outcome
    return cast("str", case_id)


def _consent_applications(repository: Any, root: Path, libraries: tuple[str, ...]):
    """The activity projection and guarded scheduler over fake services for
    these libraries, so Activity, Library and Policy read the store's consent."""
    from mechanical_librarian.adapters.field_effect_authority import (
        PersistedFieldEffectAuthority,
    )
    from mechanical_librarian.adapters.field_effect_fakes import (
        FakeBackupReadiness,
        FakeCapabilityObserver,
        FakeDependencyCurrentness,
        FakeForwardReevaluation,
        FakeTargetService,
        PrivateCoverRecoveryStore,
    )
    from mechanical_librarian.adapters.field_effect_runtime import (
        PersistedEffectConsent,
    )
    from mechanical_librarian.application.continuous_field_effects import (
        ContinuousGuardedApplication,
    )
    from mechanical_librarian.application.field_effects import (
        GuardedFieldApplication,
    )

    authority = PersistedFieldEffectAuthority(repository)
    capability = FakeCapabilityObserver("c" * 64)
    services = {
        ("primary", library): GuardedFieldApplication(
            repository,
            FakeTargetService(),
            FakeBackupReadiness(),
            capability,
            authority,
            FakeDependencyCurrentness(),
            PersistedEffectConsent(repository),
            PrivateCoverRecoveryStore(root / "recovery", lambda _: b"old"),
            FakeForwardReevaluation(),
            lambda: 1_000,
        )
        for library in libraries
    }
    activity = ContinuousGuardedApplication(
        repository,
        {},
        {},
        authority,
        tuple(services),
        lambda: 1_000,
        lambda *_: None,
        activity_only=True,
    )
    application = ContinuousGuardedApplication(
        repository,
        services,
        {key: capability for key in services},
        authority,
        tuple(services),
        lambda: 1_000,
        lambda *_: None,
    )
    return activity, application


class _NoSourcesConfiguration:
    """The served libraries with no metadata source configured, as this
    harness's settings document has none: Find this book is not offered, and
    the header reads its book link like any other (#1477)."""

    limits = SimpleNamespace(timeout_seconds=30)

    def select(self, connection: str, library: str) -> tuple[Any, ...]:
        selected = LibraryConfiguration(
            library, connection, f"{library}-id", "book", None, ()
        )
        return None, selected, None, ()


def _owner_search(repository: Any) -> OwnerSearchService:
    def never(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("no source is searched in this harness")

    return OwnerSearchService(
        configuration=cast(Any, _NoSourcesConfiguration()),
        works=repository,
        adapter=never,
        pacers={},
        throttling=lambda: {"entries": []},
        fetch_preview=never,
        clock=lambda: 1_000,
        monotonic=time.monotonic,
    )


@contextmanager
def _server(
    *,
    database: Path,
    hash_path: Path,
    certificate: Path,
    key: Path,
    port: ReservedPort,
    transport_mode: str = "direct",
    cover: bool = False,
    configured_cover_reviewer: bool = False,
    sole_cover_timeout: bool = False,
    stale_cover_successor: bool = False,
    stale_cover_same_case: bool = False,
    automatic_fixture: bool = False,
    refusal_fixture: bool = False,
    synopsis_fixture: str | None = None,
    work_review_fixture: bool = False,
    work_route_cover: bool = False,
    work_series_title: bool = False,
    synopsis_destination: str = "automatic",
    ebook_synopsis: bool = False,
    isbn_fixture: bool = False,
    library_identity_fixture: bool = False,
    isbn_destination: str = "automatic",
    series_fixture: str | None = None,
    series_destination: str = "automatic",
    genre_fixture: tuple[str, ...] | None = None,
    genre_destination: str = "automatic",
    genre_current: tuple[str, ...] | None = None,
    genre_others: str = "ask",
    genre_preview: bool = False,
    owner_write: bool = False,
    # The genre work's description stored formatted, with a provider copy
    # offered, and with it written over by the case (#1995).
    formatted_description: Literal["offered", "written"] | None = None,
    owner_recur: bool = False,
    owner_library_change: bool = False,
    owner_readback: list[Callable[..., str]] | None = None,
    language_fixture: tuple[str, ...] | None = None,
    language_current: str | None = None,
    language_audio: bool = False,
    language_destination: str = "automatic",
    language_option: str = "display_name",
    author_fixture: str | None = None,
    author_destination: str = "automatic",
    isbn_title_fixture: str | None = None,
    activity_checks_fixture: bool = False,
    description_fixture: Literal[
        "ready",
        "needs_review",
        "failed",
        "automatic",
        "no_change",
        "no_alternatives",
        "missing_prices",
        "unavailable_model",
        "retry_requested",
        "retry_running",
        "retry_failed",
        "retry_succeeded",
        "repeated",
        "hostile",
        "daily_limit",
    ]
    | None = None,
    long_descriptions: bool = False,
    provider_recovery: bool = False,
    retained_decoration: tuple[str, bool] | None = None,
    retained_component_text: str | None = None,
    cover_shapes: tuple[tuple[int, int], ...] = ((1, 1), (1, 1)),
    cover_duplicate: bool = False,
    put_back: bool = False,
    cover_incumbent_size: tuple[int, int] | None = None,
    cohort: int = 0,
    preparation: bool = False,
    preparation_terminal: bool = False,
    audiobook: bool = False,
    sidecars_set_aside: bool = False,
    audiobook_case: bool = False,
    chapter_runtime: bool = False,
    companion_admission: bool = False,
    band_admission: bool = False,
    per_file_chapters: bool = False,
    audiobook_tranche: bool = False,
    settings_document: OwnerSettingsDocument | None = _DEFAULT_SETTINGS_DOCUMENT,
    on_app: Callable[[Any], None] | None = None,
    owner_password: Literal["file", "store"] | None = None,
    write_consent: Callable[[Any], tuple[str, ...]] | None = None,
    # The generation's clock, with the served lapse of the restore point
    # composed (#2187); by default the clock reads 1,000 and no lapse runs.
    restore_point_lapse_at: int | None = None,
    # A reviewer authority of the test's own, given the composed unconfigured
    # double, for states only a whole view can show (#2278).
    reviewer_double: Callable[[Mock], Any] | None = None,
):
    repository = open_repository(database, create=True, cross_thread=True)
    if (
        description_fixture in {"automatic", "no_change"}
        and settings_document is not None
    ):
        from mechanical_librarian.domain.description_advice import (
            DescriptionAdviceSettings,
        )

        settings_document = settings_document.model_copy(
            update={
                "description_advice": DescriptionAdviceSettings(
                    automatic_application=True
                )
            }
        )
    if library_identity_fixture and settings_document is not None:
        settings_document = settings_document.model_copy(
            update={
                "libraries": [
                    settings_document.libraries[0].model_copy(
                        update={
                            "name": "audio",
                            "media_kind": "audiobook",
                            "display_name": "Listening Room",
                        }
                    )
                ]
            }
        )
    settings = None
    if settings_document is not None:
        connection = sqlite3.connect(database)
        connection.execute(
            "INSERT INTO owner_settings VALUES(1,?,?)",
            (
                settings_document.revision,
                _canonical_json(settings_document.model_dump()),
            ),
        )
        connection.executemany(
            "INSERT INTO owner_setting_secrets(field_id,value) VALUES(?,?)",
            [
                (f"connection.{item.name}.key", f"synthetic-{item.name}-secret")
                for item in settings_document.connections
            ]
            # A store deployment keeps the verifier beside the settings, and
            # Settings can change it there.
            + (
                [("owner.password.verifier", hash_path.read_text(encoding="utf-8"))]
                if owner_password == "store"
                else []
            ),
        )
        connection.commit()
        connection.close()
        settings = OwnerSettingsOperations(
            FileOwnerSettingsRepository(settings_document)
            if owner_password == "file"
            else repository.owner_settings_store()
        )
    store_password = None
    if owner_password == "store":
        store_password = StoreOwnerPassword(repository.owner_settings_store())
        store_password.seed(hash_path.read_text(encoding="utf-8"))
    if audiobook_tranche:
        # The tranche's policy has to reach the automatic posture before any
        # other case exists, because confirmation requires a settled
        # transition.
        _publish_audiobook_tranche_case(repository)
    origin = (
        f"http://review-transport.test:{port.number}"
        if transport_mode == "insecure"
        else f"http://127.0.0.1:{port.number}"
        if transport_mode == "http"
        else f"https://127.0.0.1:{port.number}"
    )
    review_configuration = ReviewWebConfiguration(
        tls_certificate_file=str(certificate) if transport_mode == "direct" else None,
        tls_private_key_file=str(key) if transport_mode == "direct" else None,
        trusted_proxy_ips=("127.0.0.1",) if transport_mode == "proxy" else (),
        canonical_origin=origin,
        owner_password_hash_file=str(hash_path),
    )
    reviewer_access: ReviewerAccessOperations | Mock | None = None
    if configured_cover_reviewer:
        from tests.support.reviewer_access_doubles import _OpenRouter

        assert cover
        reviewer_access = ReviewerAccessOperations(
            repository.reviewer_access_store(),
            openrouter_factory=lambda key, model: _OpenRouter(key, model, []),
        )
        reviewer_access.configure_openrouter(
            expected_revision=1, api_key="synthetic-key", model="synthetic/cover-a"
        )
    cover_considerations = None
    # The verified switch a Put back undoes (#1363).
    switch = None
    if cover:
        # Real pixel dimensions, because containment is a property of the
        # rendered image's intrinsic ratio against its frame and a 1x1 preview
        # would make every ratio assertion vacuously true (#644).
        payloads = tuple(
            _cover_preview(index, width=width, height=height)
            for index, (width, height) in enumerate(cover_shapes, 1)
        )
        if cover_duplicate:
            # Hardcover (index 3) and Open Library (index 4) offer one image,
            # which the comparison merges into a single candidate (#1290).
            payloads = (*payloads[:3], payloads[2], *payloads[4:])
        sources = (
            (
                _cover_source(1, payloads[0], embedded=True),
                replace(
                    _cover_source(2, payloads[1]),
                    state=CoverSourceState.TIMEOUT,
                    artifact=None,
                    timeout_scope="attempted",
                    final_host=None,
                ),
            )
            if sole_cover_timeout
            else tuple(
                _cover_source(index, payload, incumbent=index == 1, embedded=index == 2)
                for index, payload in enumerate(payloads, 1)
            )
        )
        if cover_incumbent_size is not None:
            # The measured rules read the stored size, not the preview's
            # (#1363), so a current cover with a fault is sized here.
            sources = (
                replace(
                    sources[0],
                    artifact=CoverArtifact.create(
                        b"original-1", payloads[0], "image/png", *cover_incumbent_size
                    ),
                ),
                *sources[1:],
            )
        base = _cover_report(sources)
        incumbent = sources[0].artifact
        assert incumbent is not None
        fields = (
            base.target.fields
            if sole_cover_timeout
            else tuple(
                TargetField(
                    field.destination,
                    TargetFieldState.VALUE,
                    incumbent.artifact_id,
                )
                if field.destination is TargetDestination.COVER
                else field
                for field in base.target.fields
            )
        )
        if put_back:
            switch = automatic_switch(
                base.target, _PUT_BACK_ARTIFACT.artifact_id, incumbent.artifact_id
            )
        report = MetadataReport.create(
            target=TargetFacts(
                base.target.connection,
                base.target.library,
                base.target.item,
                fields,
            ),
            file=base.file,
            local_claims=base.local_claims,
            local_reasons=base.local_reasons,
            providers=(
                _bibliographic_source(
                    "catalogue",
                    "edition-1",
                    titles=("Synthetic title revised",),
                    series="Mistborn",
                ),
            )
            if automatic_fixture
            else base.providers,
            cover_sources=(
                (
                    *base.cover_sources,
                    retained_source(switch.plan.plan_id, _PUT_BACK_ARTIFACT),
                )
                if switch is not None
                else base.cover_sources
            ),
        )
        artifacts = CoverArtifactStore(database.parent / "cover-artifacts")
        if put_back:
            # Report assembly stages the retained original it decodes (#1363).
            artifacts.stage_preview(_PUT_BACK_ARTIFACT, _PUT_BACK_PREVIEW)
        for index, (source, payload) in enumerate(
            zip(sources, payloads, strict=True), 1
        ):
            if source.artifact is not None:
                artifacts.stage(source.artifact, f"original-{index}".encode(), payload)
        if configured_cover_reviewer:
            from mechanical_librarian.bootstrap.composition import (
                _compose_cover_considerations,
            )

            assert isinstance(reviewer_access, ReviewerAccessOperations)
            cover_considerations = _compose_cover_considerations(
                repository,
                database.parent / "cover-artifacts",
                review_configuration,
                reviewer_access,
            )
        else:
            cover_considerations = CoverConsiderationService(
                repository,
                read_preview=lambda artifact_id, _variant: (
                    artifacts.read_preview_digest(
                        next(
                            source.artifact.preview_digest
                            for source in sources
                            if source.artifact is not None
                            and source.artifact.artifact_id == artifact_id
                        )
                    )
                ),
                read_preview_digest=artifacts.read_preview_digest,
                require_artifact=artifacts.require_artifact,
                clock=lambda: 1_000,
                bind_policy=repository.bind_current_cover_authority,
                reviewer_dispatch=(
                    reviewer_access.dispatch_cover_observation
                    if reviewer_access
                    else None
                ),
                reviewer_identity=(
                    reviewer_access.current_cover_observation_identity
                    if reviewer_access
                    else None
                ),
                reviewer_revision_current=(
                    reviewer_access.revision_is_current if reviewer_access else None
                ),
                retained_original=repository.retained_cover_original,
                # The retained copy is checked by tests/unit/test_cover_retention.py;
                # here it is taken as present.
                require_retained=lambda _digest: None,
            )
            repository.bind_owner_cover_validation(
                cover_considerations.require_owner_cover
            )
            cover_considerations.update_policy(CoverPolicy())
            # As composition binds it with no provider recovery: a cover's
            # comparison is current while nothing is fetching (#1363).
            repository.bind_cover_consideration_currentness(lambda *_identity: False)
    elif retained_decoration is not None:
        from tests.support.proposal_evidence import retained_decoration_report

        component, keep = retained_decoration
        report = retained_decoration_report(
            component, keep=keep, component_text=retained_component_text
        )
    else:
        report = _report()
    if refusal_fixture:
        from types import SimpleNamespace

        from mechanical_librarian.domain.metadata_policy import (
            human_review_destinations,
        )
        from tests.support.automatic_decisions import _automatic_decisions
        from tests.support.ebook_synopsis import synopsis_report as refusal_report

        report = refusal_report(summaries=("",))
        assert (
            _automatic_decisions(
                SimpleNamespace(repository=repository),
                report,
                "description_fill",
                "safe_plain_text",
                qualified=True,
            )
            == ()
        )
        policy = repository.current_resolved_metadata_policy(report.target.library)
        assert policy is not None
        proposal_set = evaluate_report(
            report, policy.resolved_id, human_review_destinations(policy)
        )
        case_id = ReviewCase.create(proposal_set, report).review_case_id
        for index in range(1, 10):
            base = refusal_report(
                summaries=(
                    "A voyage reveals a hidden city."
                    if index == 9
                    else "294 pages;22 cm",
                )
            )
            other = MetadataReport.create(
                target=replace(base.target, item=f"refusal-{index}"),
                file=base.file,
                local_claims=base.local_claims,
                local_reasons=base.local_reasons,
                providers=base.providers,
            )
            proposal = evaluate_report(
                other, policy.resolved_id, human_review_destinations(policy)
            )
            repository.publish(other, lambda: True)
            repository.publish_proposal(proposal)
            admitted = json.loads(repository.admit_review_case(proposal))[
                "review_case_id"
            ]
            repository.persist_shadow_outcome(admitted, 4)
        transition = repository.metadata_policy_transition()
        assert transition is not None and transition.state == "completed"
    elif library_identity_fixture:
        from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
        from mechanical_librarian.domain.metadata_policy import (
            human_review_destinations,
        )
        from tests.support.audiobook_reports import (
            publish_audiobook_preview,
            synthetic_audiobook_isbn_reason_report,
        )

        report = synthetic_audiobook_isbn_reason_report("conflict")
        case_id, identity_policy = publish_audiobook_preview(
            repository,
            report,
            ("isbn_form",),
            selected_options={"isbn_form": "preserve_exact"},
        )
        proposal_set = evaluate_report(
            report,
            identity_policy.resolved_id,
            human_review_destinations(identity_policy),
        )
        repository.persist_shadow_outcome(case_id, 4)
        sibling = MetadataReport.create(
            target=TargetFacts(
                report.target.connection,
                report.target.library,
                "same-title-sibling",
                tuple(
                    replace(field, value=("Another Author",))
                    if field.destination is TargetDestination.AUTHORS
                    else field
                    for field in report.target.fields
                ),
            ),
            file=report.file,
            local_claims=(),
            local_reasons=report.local_reasons,
            providers=(),
            audio=report.audio,
        )
        repository.publish(sibling, lambda: True)
        sibling_proposal = evaluate_report(
            sibling,
            identity_policy.resolved_id,
            human_review_destinations(identity_policy),
        )
        repository.publish_proposal(sibling_proposal)
        repository.admit_review_case(sibling_proposal)
        entry = CatalogueEntry(
            "primary",
            report.target.library,
            "library",
            "terminal-item",
            1,
            "Retained Terminal Title",
            ("Retained Writer",),
            True,
            False,
            "singular-supported",
            "b" * 64,
            "/synthetic.epub",
            "epub",
            "/media",
        )
        catalogue_path = database.parent / "catalogue.sqlite"
        with closing(open_catalogue(catalogue_path, create=True)) as catalogue:
            catalogue.acquire_refresh()
            generation = catalogue.publish("a" * 64, (entry,))
        repository.bind_library_catalogue(catalogue_path, "a" * 64)
        repository.request_review_scan(
            "primary", report.target.library, "library", "f" * 64, 10
        )
        discovery = repository.claim_review_pipeline_action(11)
        assert discovery is not None
        repository.complete_review_discovery(
            discovery, generation, "a" * 64, (entry,), 12
        )
        action = repository.claim_review_pipeline_action(13)
        assert action is not None
        repository.fail_review_pipeline_action(
            action, "unreadable_media", False, 14, "track_1"
        )
    elif isbn_fixture:
        from mechanical_librarian.domain.metadata_policy import (
            human_review_destinations,
        )
        from tests.support.audiobook_reports import publish_audiobook_preview
        from tests.support.proposal_evidence import _image_unavailable_isbn_report

        report = _image_unavailable_isbn_report(
            review_choice=isbn_destination == "ignore"
        )
        case_id, isbn_policy = publish_audiobook_preview(
            repository,
            report,
            ("tags",),
            selected_options={"isbn_form": "prefer_isbn13", "tags": "fill_empty"},
            selected_destinations={"isbn_form": isbn_destination},
        )
        proposal_set = evaluate_report(
            report, isbn_policy.resolved_id, human_review_destinations(isbn_policy)
        )
        repository.persist_shadow_outcome(case_id, 4)
    elif work_route_cover:
        # A recording-less audiobook whose book Hardcover admits, offering a
        # work cover over a small current one (#1642).
        from mechanical_librarian.domain.proposal_set import (
            audiobook_review_scope,
            work_route_cover_sources,
        )
        from tests.support.hardcover_work_route import (
            audio_edition,
            hardcover_work_report,
            incumbent_cover_source,
            work_cover_source,
        )

        payloads = (
            _cover_preview(1, width=20, height=30),
            _cover_preview(2, width=40, height=60),
        )
        sources = (
            replace(
                incumbent_cover_source(200, 300),
                artifact=CoverArtifact.create(
                    b"incumbent-original", payloads[0], "image/png", 200, 300, None
                ),
            ),
            work_cover_source(500, 750, preview=payloads[1]),
        )
        report = hardcover_work_report(
            editions=(audio_edition(3),), cover_sources=sources
        )
        assert audiobook_review_scope(report) == "work"
        assert work_route_cover_sources(report) == (sources[1],)
        artifacts = CoverArtifactStore(database.parent / "cover-artifacts")
        for source, original, payload in zip(
            sources, (b"incumbent-original", b"work-original-1"), payloads, strict=True
        ):
            assert source.artifact is not None
            artifacts.stage(source.artifact, original, payload)
        cover_considerations = CoverConsiderationService(
            repository,
            read_preview=lambda artifact_id, _variant: artifacts.read_preview_digest(
                next(
                    source.artifact.preview_digest
                    for source in sources
                    if source.artifact is not None
                    and source.artifact.artifact_id == artifact_id
                )
            ),
            read_preview_digest=artifacts.read_preview_digest,
            require_artifact=artifacts.require_artifact,
            clock=lambda: 1_000,
            bind_policy=repository.bind_current_cover_authority,
        )
        repository.bind_owner_cover_validation(cover_considerations.require_owner_cover)
        cover_considerations.update_policy(CoverPolicy())
        repository.publish(report, lambda: True)
        proposal_set = evaluate_report(report)
        repository.publish_proposal(proposal_set)
        case_id = json.loads(repository.admit_review_case(proposal_set))[
            "review_case_id"
        ]
    elif work_review_fixture:
        from mechanical_librarian.domain.proposal_set import audiobook_review_scope
        from tests.support.audiobook_reports import (
            synthetic_audiobook_product_lookup_report,
        )

        report = synthetic_audiobook_product_lookup_report(
            tuple(
                {
                    "asin": f"B00000000{index}",
                    "title": "Synthetic Journey",
                    "authors": [{"name": "Example Author"}],
                    "summary": summary,
                    "genres": [
                        {"type": "genre", "name": genre}
                        for genre in (
                            "Adventure",
                            "Historical Fiction",
                            "Sea Stories",
                            "Exploration",
                        )
                    ],
                    **(
                        {"seriesPrimary": {"name": "Example Saga", "position": "2"}}
                        if work_series_title
                        else {}
                    ),
                }
                for index, summary in enumerate(
                    (
                        "A voyage reveals a hidden city.",
                        "A librarian follows a forgotten expedition across a distant archipelago. "
                        "The letters left behind describe the lives of sailors, the rituals of "
                        "island communities, and a city whose history has been deliberately "
                        "concealed. As storms close the shipping routes, she must decide which "
                        "account to trust and whether the discoveries belong in the archive or "
                        "with the people who preserved them.",
                    ),
                    1,
                )
            ),
            target_title="Synthetic Journey (Unabridged)"
            if work_series_title
            else "Synthetic Journey",
        )
        assert audiobook_review_scope(report) == "work"
        assert (
            len(
                next(
                    result
                    for result in evaluate_report(report).results
                    if result.destination.value == "description"
                ).alternatives
            )
            == 2
        )
        repository.publish(report, lambda: True)
        proposal_set = evaluate_report(report)
        repository.publish_proposal(proposal_set)
        case_id = json.loads(repository.admit_review_case(proposal_set))[
            "review_case_id"
        ]
    elif synopsis_fixture is not None:
        from mechanical_librarian.domain.metadata_policy import (
            human_review_destinations,
        )
        from tests.support.audiobook_reports import publish_audiobook_preview
        from tests.support.audiobook_synopsis import (
            recording_synopsis_report as synopsis_report,
        )

        if ebook_synopsis:
            from tests.support.ebook_synopsis import (
                publish_synopsis_preview,
            )
            from tests.support.ebook_synopsis import (
                synopsis_report as ebook_report,
            )

            report = ebook_report(
                summaries=("(duplicate)", "A voyage reveals a hidden city.")
            )
            case_id, synopsis_policy = publish_synopsis_preview(
                repository, report, synopsis_destination
            )
        else:
            report = synopsis_report(synopsis_fixture)
            case_id, synopsis_policy = publish_audiobook_preview(
                repository,
                report,
                ("tags",),
                selected_options={
                    "description_fill": "replace_safe_plain_text",
                    "tags": "fill_empty",
                },
                selected_destinations={"description_fill": synopsis_destination},
            )
        proposal_set = evaluate_report(
            report,
            synopsis_policy.resolved_id,
            human_review_destinations(synopsis_policy),
        )
        repository.persist_shadow_outcome(case_id, 4)
    elif series_fixture is not None:
        from mechanical_librarian.domain.metadata_policy import (
            human_review_destinations,
        )
        from tests.support.audiobook_reports import publish_audiobook_preview
        from tests.support.same_name_series import same_name_series_report

        report = same_name_series_report(
            "ebook" if series_fixture == "long" else series_fixture,
            ebook_title=("First Journey through the Long Valley " * 6).strip()
            if series_fixture == "long"
            else "First Journey",
        )
        case_id, series_policy = publish_audiobook_preview(
            repository,
            report,
            ("title_layout",),
            selected_options={
                "series": "primary_narrative",
                "title_layout": "preserve",
            },
            selected_destinations={"series": series_destination},
        )
        proposal_set = evaluate_report(
            report, series_policy.resolved_id, human_review_destinations(series_policy)
        )
        repository.persist_shadow_outcome(case_id, 4)
    elif genre_fixture is not None:
        from tests.support.genre_reports import (
            formatted_description_report,
            genre_report,
            publish_genre_case,
        )

        report = (
            formatted_description_report()
            if formatted_description is not None
            else genre_report(genres=genre_fixture, current=genre_current)
        )
        case_id, proposal_set = publish_genre_case(
            repository, report, genre_destination, genre_others, preview=genre_preview
        )
        if formatted_description == "written":
            _seed_description_write(repository, database.parent, report, case_id)
        if owner_write:
            case_id, report = _seed_owner_write(
                repository, database.parent, report, case_id, genre_destination
            )
        if owner_recur:
            # The previous title is chosen again and written, so the work
            # reads as it first did and its first case is current again.
            case_id, report = _seed_owner_write(
                repository,
                database.parent,
                report,
                case_id,
                genre_destination,
                title="Real Tigers",
                at=910,
            )
    elif language_fixture is not None:
        from tests.support.language_reports import (
            language_report,
            publish_language_case,
        )

        report = language_report(
            language_fixture, language_current, audio=language_audio
        )
        case_id, proposal_set = publish_language_case(
            repository, report, language_destination, language_option
        )
    elif author_fixture is not None:
        from tests.support.author_evidence import author_report, publish_author_case

        report = author_report(database.parent / "author-media", author_fixture)
        case_id, proposal_set = publish_author_case(
            repository, report, author_destination
        )
    elif isbn_title_fixture is not None:
        from tests.support.evidence_led_titles import (
            isbn_title_report,
            publish_title_case,
        )

        report = isbn_title_report(
            # One source each: a title two sources state over a third is kept
            # by the written-form rules (#2250), so the conflict is even.
            titles=("Example Title", "Another Work")
            if isbn_title_fixture == "conflict"
            else ("Example Title",),
            failed=isbn_title_fixture == "unavailable",
            current=(
                "A very long local title with repeated source context " * 8
            ).strip()
            if isbn_title_fixture == "long"
            else "Example Title"
            if isbn_title_fixture == "conflict"
            else "Example Series 03 - Example Title",
        )
        case_id, proposal_set = publish_title_case(
            repository,
            report,
            "automatic" if isbn_title_fixture in {"automatic", "conflict"} else "ask",
        )
    elif activity_checks_fixture:
        # One preparation's two kept fields, each scheduled to its no-change
        # result, so every field holds a recorded decision and its check.
        from types import SimpleNamespace

        from mechanical_librarian.adapters.field_effect_authority import (
            PersistedFieldEffectAuthority,
        )
        from mechanical_librarian.application.continuous_field_effects import (
            ContinuousGuardedApplication,
        )
        from mechanical_librarian.application.field_effects import (
            GuardedFieldApplication,
        )
        from tests.support.automatic_decisions import _automatic_decisions
        from tests.support.automatic_no_change import _automatic_no_change_inputs

        report, category, option, _ = _automatic_no_change_inputs("unproposed_isbn")
        case_id = _automatic_decisions(
            SimpleNamespace(repository=repository),
            report,
            category,
            option,
            qualified=True,
            also=(("genres", "fill_empty"),),
        )[0].review_case_id
        lane = (report.target.connection, report.target.library)
        ContinuousGuardedApplication(
            repository,
            {lane: cast(GuardedFieldApplication, SimpleNamespace())},
            {lane: SimpleNamespace()},
            PersistedFieldEffectAuthority(repository),
            (lane,),
            lambda: 10,
            lambda *_: None,
        ).schedule()
    elif description_fixture is not None:
        case_id = ""  # The real description producer below owns case admission.
    elif provider_recovery:
        from tests.support.provider_recovery_rail import publish_provider_failure_case

        # The ISBN stays a question beside the series, so the work has two rows.
        case_id, report, _, proposal_set = publish_provider_failure_case(
            repository, ask=("isbn_form",)
        )
    else:
        repository.publish(report, lambda: True)
        if retained_decoration is not None:
            from mechanical_librarian.domain.metadata_policy import (
                MetadataPolicyProfile,
                human_review_destinations,
                resolve_policy,
            )

            destinations = {
                name: "unsupported" if value == "unsupported" else "ask"
                for name, value in MetadataPolicyProfile.builtin().destinations
            }
            if automatic_fixture:
                destinations.update(
                    title_layout="automatic", subtitle="automatic", series="automatic"
                )
            profile = MetadataPolicyProfile.create(
                "Retained components",
                dict(MetadataPolicyProfile.builtin().options),
                destinations,
            )
            resolved = resolve_policy(profile, report.target.library)
            repository.enter_shadow_preview(1, ())
            repository.create_metadata_policy_draft(profile.canonical_json)
            repository.activate_metadata_policy(
                profile.policy_id,
                MetadataPolicyProfile.builtin().policy_id,
                (
                    (
                        report.target.library,
                        resolved.resolved_id,
                        resolved.canonical_json,
                    ),
                ),
                2,
                expected_active_generation=1,
            )
            if automatic_fixture:
                repository.activate_qualified_automatic(3)
            proposal_set = evaluate_report(
                report, resolved.resolved_id, human_review_destinations(resolved)
            )
        else:
            from mechanical_librarian.domain.metadata_policy import (
                human_review_destinations as _effective_destinations,
            )

            # A fixture that activated a policy of its own (the F46 tranche)
            # leaves a current resolution this report has to be evaluated
            # under, or admission refuses it as changed.
            current_policy = repository.current_resolved_metadata_policy(
                report.target.library
            )
            proposal_set = (
                evaluate_report(report)
                if current_policy is None
                else evaluate_report(
                    report,
                    current_policy.resolved_id,
                    _effective_destinations(current_policy),
                )
            )
        repository.publish_proposal(proposal_set)
        case_id = json.loads(repository.admit_review_case(proposal_set))[
            "review_case_id"
        ]
        if retained_decoration is not None and automatic_fixture:
            repository.persist_shadow_outcome(case_id, 4)
        if switch is not None:
            assert cover_considerations is not None
            _seed_put_back_switch(
                repository, cover_considerations, report, case_id, switch
            )
    if preparation:
        repository.request_review_scan(
            "primary",
            "ebooks",
            "library",
            "f" * 64,
            990,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
        discovery = repository.claim_review_pipeline_action(991)
        assert discovery is not None
        entries = tuple(
            CatalogueEntry(
                "primary",
                "ebooks",
                "library",
                f"preparation-{index:02}",
                1,
                f"Preparation book {index:02}",
                ("Synthetic Author",),
                True,
                False,
                "singular-supported",
                f"{index + 10_000:064x}",
                f"/synthetic/preparation-{index:02}.epub",
                "epub",
                "books",
            )
            for index in range(7)
        )
        repository.complete_review_discovery(discovery, 1, "e" * 64, entries, 992)
        assert repository.claim_review_pipeline_action(993) is not None
        if preparation_terminal:
            repository._connection.execute(
                "UPDATE review_preparation_presentation SET work_stage='projection',"
                "current_work_state='complete',work_outcome='ready',updated_at=1000,"
                "completion_sequence=ordinal+1 "
                "WHERE row_kind='work'"
            )
            repository._connection.execute(
                "UPDATE review_preparation_presentation SET cycle_state='completed',"
                "updated_at=1000 WHERE row_kind='enrollment'"
            )
            repository._connection.execute(
                "UPDATE review_preparation_presentation SET state='completed_clean',"
                "completed_at=1000,updated_at=1000,active_count=0,read=7,"
                "searches_finished=7,compared=7,checked=7,ready=7,failed=0,"
                "completion_count=7 "
                "WHERE row_kind='run'"
            )
            repository._connection.commit()
    # A cohort large enough that a whole-Library projection is measurably
    # slower than one exact-case read. #635's acceptance is about what the
    # next field waits on, and one work cannot tell those two apart.
    for index in range(cohort):
        extra = MetadataReport.create(
            target=TargetFacts(
                "primary",
                "ebooks",
                f"cohort-item-{index:03d}",
                _bibliographic_fields(
                    f"Cohort work {index:03d}",
                    subtitle=TargetField(
                        TargetDestination.SUBTITLE, TargetFieldState.MISSING
                    ),
                    series=TargetField(
                        TargetDestination.SERIES, TargetFieldState.MISSING
                    ),
                ),
            ),
            file=FileFacts(0, f"{index:064x}", f"{index + 5_000:064x}"),
            local_claims=(),
            local_reasons=("no_opening_claims",),
            providers=(
                _bibliographic_source(
                    "catalogue",
                    f"edition-{index}",
                    titles=(),
                    series="Mistborn",
                ),
            ),
        )
        repository.publish(extra, lambda: True)
        if provider_recovery:
            cohort_policy = repository.current_resolved_metadata_policy(
                extra.target.library
            )
            assert cohort_policy is not None
            extra_proposal = evaluate_report(
                extra, cohort_policy.resolved_id, dict(cohort_policy.destinations)
            )
        else:
            extra_proposal = evaluate_report(extra)
        repository.publish_proposal(extra_proposal)
        extra_case = json.loads(repository.admit_review_case(extra_proposal))[
            "review_case_id"
        ]
        if provider_recovery:
            repository.persist_shadow_outcome(extra_case, 3)
    if audiobook:
        _publish_audiobook(
            repository, chapter_runtime, companion_admission, sidecars_set_aside
        )
    if audiobook_case:
        _publish_audiobook_case(
            repository,
            chapter_runtime,
            companion_admission,
            band_admission,
            per_file_chapters,
        )
    listener_port = ReservedPort() if transport_mode == "proxy" else port
    session_store = SQLiteReviewSessionRepository.open(
        database.with_name("review-sessions.sqlite")
    )
    unconfigured_reviewer = Mock(spec=ReviewerAccessOperations)
    unconfigured_reviewer.read.return_value = ReviewerAccessView(
        revision=1,
        mapping=None,
        openrouter_key_configured=False,
        openrouter=ReviewerEngineStatus(engine="openrouter", state="unconfigured"),
    )
    # No service is paused for credit (#2279), and no task is at its daily
    # limit (#2773).
    unconfigured_reviewer.paused_services.return_value = ()
    unconfigured_reviewer.daily_limits.return_value = ()
    # No lab key and no task on a lab, at the same revision (#2056).
    unconfigured_reviewer.read_labs.return_value = (
        ReviewerLabAccessView.model_validate_json(
            json.dumps({**_LABS_WIRE, "revision": 1})
        )
    )
    # No monthly limit is set and nothing was spent (#2278).
    unconfigured_reviewer.spending.return_value = (
        ReviewerSpendingView.model_validate_json(json.dumps(_SPENDING_WIRE))
    )
    if reviewer_access is None:
        reviewer_access = unconfigured_reviewer
        if reviewer_double is not None:
            reviewer_access = reviewer_double(unconfigured_reviewer)
    if description_fixture is not None:
        from types import SimpleNamespace

        from mechanical_librarian.application.contained_reviewer_contract import (
            ContainedReviewRequest,
            canonical_json,
        )
        from mechanical_librarian.application.description_advice import (
            DescriptionAdviceService,
        )
        from mechanical_librarian.domain.description_advice import (
            DescriptionAdviceBinding,
            description_digest,
        )
        from tests.support.automatic_decisions import _automatic_decisions
        from tests.support.automatic_no_change import _automatic_no_change_inputs
        from tests.support.reviewer_access_doubles import _OpenRouter

        report, category, option, _ = _automatic_no_change_inputs(
            "description_preserved"
        )
        if long_descriptions:
            from tests.support.description_advice import _description_candidate

            current_description = (
                (
                    "The local catalogue describes a quiet coastal archive. "
                    "Its keeper records the letters of families separated by the sea. "
                )
                * 9
            ).strip()
            proposed_description = (
                (
                    "The publisher follows a travelling historian through mountain towns. "
                    "Each recovered notebook changes her understanding of the journey. "
                )
                * 10
            ).strip()
            report = MetadataReport.create(
                target=replace(
                    report.target,
                    fields=tuple(
                        replace(field, value=current_description)
                        if field.destination is TargetDestination.DESCRIPTION
                        else field
                        for field in report.target.fields
                    ),
                ),
                file=report.file,
                local_claims=report.local_claims,
                local_reasons=report.local_reasons,
                providers=tuple(
                    replace(
                        provider,
                        candidates=(
                            _description_candidate(
                                "catalogue", "edition-1", "work-1", proposed_description
                            ),
                        ),
                    )
                    for provider in report.providers
                ),
                cover_sources=report.cover_sources,
            )
        if description_fixture == "repeated":
            # Every source repeats the current description (#1905).
            report = MetadataReport.create(
                target=replace(
                    report.target,
                    fields=tuple(
                        replace(field, value="A qualified description.")
                        if field.destination is TargetDestination.DESCRIPTION
                        else field
                        for field in report.target.fields
                    ),
                ),
                file=report.file,
                local_claims=report.local_claims,
                local_reasons=report.local_reasons,
                providers=report.providers,
                cover_sources=report.cover_sources,
            )
        if description_fixture == "no_alternatives":
            report = MetadataReport.create(
                target=report.target,
                file=report.file,
                local_claims=report.local_claims,
                local_reasons=report.local_reasons,
                providers=tuple(
                    replace(
                        provider,
                        candidates=tuple(
                            replace(
                                candidate,
                                claims=tuple(
                                    claim
                                    for claim in candidate.claims
                                    if claim.kind is not ClaimKind.DESCRIPTION
                                ),
                            )
                            for candidate in provider.candidates
                        ),
                    )
                    for provider in report.providers
                ),
                cover_sources=report.cover_sources,
            )
        decisions = _automatic_decisions(
            SimpleNamespace(repository=repository),
            report,
            category,
            option,
            qualified=True,
        )
        deterministic = next(
            value for value in decisions if value.destination == "description"
        )
        case_id = deterministic.review_case_id
        description_model = "synthetic/description-a"
        description_profile = openrouter_profile(description_model)
        description_calls = []
        unavailable = False

        class DescriptionOpenRouter(_OpenRouter):
            def run_description(
                self, profile, instruction, packet, schema, *, charge, sent=None
            ):
                def ask():
                    if sent is not None:
                        sent()
                    return description_runner(profile, instruction, packet, schema, ())

                return charged(charge, ask)

            def probe_description(self):
                from mechanical_librarian.application.reviewer_contracts import (
                    OpenRouterReviewerError,
                )

                if unavailable and description_fixture == "unavailable_model":
                    raise OpenRouterReviewerError("model_unavailable")
                result = super().probe_description()
                return replace(result, prompt_price=None) if unavailable else result

        def description_runner(profile_bytes, instruction, inputs, schema, images):
            description_calls.append("dispatch")
            assert profile_bytes == description_profile and images == ()
            request = ContainedReviewRequest(
                instruction.decode(), inputs.decode(), schema.decode()
            )
            if description_fixture == "failed":
                return "invalid synthetic output"
            if description_fixture == "retry_failed" and len(description_calls) > 1:
                from mechanical_librarian.application.contained_reviewer_contract import (
                    ContainedReviewerError,
                )

                raise ContainedReviewerError("setup")
            text = (
                "Existing description."
                if description_fixture == "no_change"
                else "A synthetic reader explores an old library. Its stories bring distant communities together."
                if description_fixture == "automatic"
                else _HOSTILE_DESCRIPTION
                if description_fixture == "hostile"
                else "A synthetic reader explores an old library.\nIts stories bring distant communities together. <strong>Authored text stays text.</strong>"
            )
            if long_descriptions:
                text = (
                    (
                        "An archivist and a historian uncover the lives behind a scattered collection. "
                        "Their search connects distant communities through stories of memory and belonging. "
                    )
                    * 11
                ).strip()
            if len(description_calls) > 1:
                text = "A new authored description from the explicit retry."
            return canonical_json(
                {
                    "request_sha256": request.digest,
                    "result": {
                        "description": text,
                        "disposition": "needs_review"
                        if description_fixture == "needs_review"
                        else "ready",
                    },
                }
            )

        reviewer_access = ReviewerAccessOperations(
            repository.reviewer_access_store(),
            openrouter_factory=lambda key, model: DescriptionOpenRouter(key, model, []),
        )
        if description_fixture in {"missing_prices", "unavailable_model"}:
            cover_access = reviewer_access.configure_openrouter(
                expected_revision=1, api_key="synthetic-key", model="synthetic/cover-a"
            )
            description_access = reviewer_access.configure_openrouter(
                expected_revision=cover_access.revision,
                api_key="",
                model="synthetic/description-b",
                task="description_rewrite",
            )
            unavailable = True
            unavailable_access = reviewer_access.refresh_openrouter(
                "description_rewrite"
            )
            assert unavailable_access.description is not None
            assert unavailable_access.description.state == "model_unavailable"
            assert unavailable_access.description.reason == "model_unavailable"
            assert unavailable_access.description_metadata is None
            assert unavailable_access.mapping == cover_access.mapping
            assert unavailable_access.revision == description_access.revision + 1
            unavailable = (
                False  # Only a subsequent explicit refresh can recover metadata.
            )
        else:
            reviewer_access.configure_openrouter(
                expected_revision=1,
                api_key="synthetic-key",
                model=description_model,
                task="description_rewrite",
            )
        if description_fixture == "daily_limit":
            today = int(time.time()) // 86_400
            repository._connection.executemany(
                "INSERT INTO reviewer_task_requests(task,day,requests) "
                "VALUES('description_rewrite',?,5000)",
                [(today,), (today + 1,)],
            )
        store = repository.description_advice_store()
        store.bind_identity(
            lambda engine, model: (
                (model, hashlib.sha256(openrouter_profile(model)).hexdigest())
                if engine == "openrouter" and model is not None
                else None
            )
        )
        preferences = store.current_settings()
        binding = DescriptionAdviceBinding(
            review_case_id=case_id,
            report_id=report.report_id,
            proposal_set_id=deterministic.proposal_set_id,
            target_fingerprint=report.target.fingerprint,
            policy_generation=repository._connection.execute(
                "SELECT generation FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()[0],
            access_revision=reviewer_access.read().revision,
            preferences_digest=description_digest(preferences.model_dump()),
        )
        candidate = DescriptionAdviceService(
            store, reviewer_access, store.current_settings, lambda: 1000
        ).prepare(report, binding, lambda: store.binding_is_current(binding))
        if description_fixture in {
            "no_alternatives",
            "missing_prices",
            "unavailable_model",
        }:
            assert candidate is None and description_calls == []
            assert repository._connection.execute(
                "SELECT count(*) FROM description_advice_candidates"
            ).fetchone() == (0,)
            assert repository._connection.execute(
                "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
                "+(SELECT count(*) FROM automatic_description_decisions)"
            ).fetchone() == (0,)
        if candidate is not None and description_fixture.startswith("retry_"):
            selected = store.admit(
                candidate.candidate_id, binding, "human", "a" * 64, 1001
            )
            if description_fixture in {"retry_requested", "retry_running"}:
                attempt = store.begin_attempt(
                    candidate.request_identity,
                    binding,
                    candidate.engine,
                    candidate.model,
                    1002,
                    lambda: store.binding_is_current(binding),
                    retry=True,
                )
                assert attempt is not None
                if description_fixture == "retry_running":
                    assert store.start(
                        attempt[0], 1003, lambda: store.binding_is_current(binding)
                    )
            else:
                DescriptionAdviceService(
                    store, reviewer_access, store.current_settings, lambda: 1002
                ).prepare(
                    report,
                    binding,
                    lambda: store.binding_is_current(binding),
                    retry=True,
                )
            retained = store.read(case_id)
            assert retained["selection"]["decision_id"] == selected.decision_id
            assert (
                retained["selected_advice"]["candidate"]["candidate_id"]
                == candidate.candidate_id
            )
            assert retained["state"] == description_fixture.removeprefix("retry_")
        if candidate is not None and description_fixture in {"automatic", "no_change"}:
            selected = store.admit(
                candidate.candidate_id, binding, "automatic_policy", "e" * 64, 1000
            )
            if description_fixture == "no_change":
                assert repository.record_current_field_effect_no_change(selected, 1001)
            else:
                from mechanical_librarian.adapters.field_effect_authority import (
                    PersistedFieldEffectAuthority,
                )
                from tests.support.description_advice import _guarded_application

                authority = PersistedFieldEffectAuthority(repository)
                snapshot = authority.resolve(selected)
                service, target = _guarded_application(
                    repository, database.parent, authority
                )
                operation = service.plan(
                    selected,
                    connection=snapshot.connection,
                    library=snapshot.library,
                    work_id=snapshot.work_id,
                    destination=snapshot.destination,
                    pre_value=snapshot.pre_value,
                    desired_value=snapshot.decision_value,
                    target_fingerprint=snapshot.target_fingerprint,
                    target_version=snapshot.target_version,
                    dependency_digests=snapshot.dependency_digests,
                    capability_digest="c" * 64,
                )
                assert operation is not None
                target.seed(operation.plan)
                assert service.apply(operation.plan.plan_id).state == "verified"
                assert target.read(operation.plan).value == candidate.output.description
    # Seeds the store's consents and names the libraries the guarded
    # scheduler writes to, so consent is read as the product reads it (#1370).
    consent_libraries = () if write_consent is None else write_consent(repository)
    language_activity = None
    consent_application = None
    if consent_libraries:
        language_activity, consent_application = _consent_applications(
            repository, database.parent, consent_libraries
        )
    elif (
        isbn_fixture
        or isbn_title_fixture is not None
        or synopsis_fixture is not None
        or work_review_fixture
        or work_route_cover
        or language_fixture is not None
        or genre_fixture is not None
        or series_fixture is not None
        or activity_checks_fixture
    ):
        from mechanical_librarian.adapters.field_effect_authority import (
            PersistedFieldEffectAuthority,
        )
        from mechanical_librarian.application.continuous_field_effects import (
            ContinuousGuardedApplication,
        )

        language_activity = ContinuousGuardedApplication(
            repository,
            {},
            {},
            PersistedFieldEffectAuthority(repository),
            ((report.target.connection, report.target.library),),
            lambda: 1_000,
            lambda *_: None,
            activity_only=True,
        )
    field_application = (
        consent_application
        if consent_libraries
        else _BrowserActivityApplication()
        if not isbn_fixture
        and isbn_title_fixture is None
        and synopsis_fixture is None
        and not work_review_fixture
        and not work_route_cover
        and language_fixture is None
        and genre_fixture is None
        and series_fixture is None
        and not activity_checks_fixture
        else None
    )
    app = create_transport_test_app(
        repository,
        review_configuration,
        session_store=session_store,
        clock=lambda: restore_point_lapse_at or 1_000,
        restore_point_lapse=restore_point_lapse_at is not None,
        close_repository=True,
        owner_search=_owner_search(repository),
        policy_libraries=(
            tuple((library, None) for library in consent_libraries)
            or (
                ((report.target.library, None),)
                if refusal_fixture or work_review_fixture or work_route_cover
                else ()
            )
        ),
        field_application=field_application,
        export_projection=field_application
        if isinstance(field_application, _BrowserActivityApplication)
        else None,
        activity_projection=language_activity,
        react_asset_loader=ReactAssetLoader(Path(os.environ["ML_REACT_ASSET_DIR"])),
        cover_considerations=cover_considerations,
        settings=settings,
        reviewer_access=reviewer_access,
        owner_password=store_password,
    )
    if owner_library_change:
        owner_changed = False

        @app.middleware("http")
        async def change_title_before_decision(request, call_next):
            # The library edits the written title just before the decision
            # arrives, so the case the owner answered is now stale.
            nonlocal owner_changed
            if (
                request.method == "POST"
                and request.url.path.endswith("/decisions")
                and not owner_changed
            ):
                owner_changed = True
                current = ReviewCase.create_from_data(
                    json.loads(repository.get_review_case(case_id))["case"]
                )
                _read_back_title(
                    repository, report, current, genre_destination, OWNER_EDIT, 910
                )
            return await call_next(request)

    if owner_readback is not None:
        # The library edits the title while the page is open: read the work
        # back as its successor and announce Library, as a scan does, naming
        # the successor case or not.
        def read_back(title: str, named: bool, **others: str) -> str:
            current = ReviewCase.create_from_data(
                json.loads(repository.get_review_case(case_id))["case"]
            )
            successor_id, _ = _read_back_title(
                repository, report, current, genre_destination, title, 910, **others
            )
            app.state.review_application.updates.publish(
                "library", successor_id if named else None
            )
            return successor_id

        owner_readback.append(read_back)

    stale_cover_published = False
    if stale_cover_successor or stale_cover_same_case:
        if cover_considerations is None:
            raise RuntimeError("stale cover fixture requires cover considerations")

        @app.middleware("http")
        async def publish_cover_successor_before_decision(request, call_next):
            nonlocal stale_cover_published
            if (
                request.method == "POST"
                and request.url.path.endswith("/decisions")
                and not stale_cover_published
            ):
                stale_cover_published = True
                if stale_cover_same_case:
                    cover_considerations.update_policy(
                        CoverPolicy(prefer_minimal_composition=True)
                    )
                    current_case = ReviewCase.create_from_data(
                        json.loads(repository.get_review_case(case_id))["case"]
                    )
                    cover_proposal = next(
                        value
                        for value in current_case.proposals
                        if value["destination"] == "cover"
                    )
                    cover_considerations.ensure(
                        case_id,
                        report.to_json(),
                        cover_proposal,
                    )
                    return await call_next(request)
                successor_report = MetadataReport.create(
                    target=report.target,
                    file=FileFacts(0, "c" * 64, "d" * 64, report.file.format),
                    local_claims=report.local_claims,
                    local_reasons=report.local_reasons,
                    providers=report.providers,
                    cover_sources=report.cover_sources,
                )
                repository.publish(successor_report, lambda: True)
                successor_proposal = evaluate_report(successor_report)
                repository.publish_proposal(successor_proposal)
                successor_case_id = json.loads(
                    repository.admit_review_case(successor_proposal)
                )["review_case_id"]
                successor_case = ReviewCase.create_from_data(
                    json.loads(repository.get_review_case(successor_case_id))["case"]
                )
                cover_proposal = next(
                    value
                    for value in successor_case.proposals
                    if value["destination"] == "cover"
                )
                cover_considerations.ensure(
                    successor_case_id,
                    successor_report.to_json(),
                    cover_proposal,
                )
            return await call_next(request)

    # The composed application, for a cohort that has to announce something the
    # server would announce rather than assert on what it answered.
    if on_app is not None:
        on_app(app)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=listener_port.number,
            log_level="error",
            access_log=False,
            ssl_certfile=str(certificate) if transport_mode == "direct" else None,
            ssl_keyfile=str(key) if transport_mode == "direct" else None,
            proxy_headers=False,
            # Longer than any idle gap a test in this module leaves between
            # requests on one connection, with room to spare. The longest is
            # the 5,500 ms `page.wait_for_timeout` that proves the activity
            # poll has settled; every other gap -- `expect()` retries,
            # `press_sequentially`, viewport changes -- is shorter.
            #
            # It has to exceed them because `route.fetch()` is forwarded by
            # Playwright's Node driver, which keeps its own per-origin
            # keep-alive pool. That pool is not governed by the browser
            # context, is not flushed by `context.close()`, and outlives
            # `page.unroute()`. Under the previous one-second window a pooled
            # socket idled out, uvicorn closed it server-side, and the driver
            # selected that same socket inside the close race, reporting
            # `Route.fetch: socket hang up`. Only the two `route.fetch()`
            # tests ever showed it; the `route.continue_()` test never did,
            # because the browser owns that connection. The container gate's
            # `--cpus=2` widened the window, which is why it failed there
            # while the same commit passed on macOS (#730).
            timeout_keep_alive=30,
        )
    )
    # Everything above -- opening the repository, staging cover artifacts,
    # publishing the report and admitting the case -- ran while the port was
    # still held. It is given up here because uvicorn binds it inside
    # `server.run`, and two live binds on one loopback port is what the
    # operating system exists to refuse.
    listener_port.release()
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not server.started:
        raise RuntimeError("synthetic review server did not start")
    try:
        with (
            review_tls_proxy(
                f"http://127.0.0.1:{listener_port.number}",
                origin,
                port,
                certificate,
                key,
            )
            if transport_mode == "proxy"
            else nullcontext()
        ):
            yield origin, str(case_id)
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=5)
        session_store.close()


OWNER_TITLE = "Real Tigers Revisited"


OWNER_EDIT = "Real Tigers: Library Edition"


_PUT_BACK_ORIGINAL = b"synthetic replaced original"


_PUT_BACK_PREVIEW = _cover_preview(9, width=400, height=600)


_PUT_BACK_ARTIFACT = CoverArtifact.create(
    _PUT_BACK_ORIGINAL, _PUT_BACK_PREVIEW, "image/png", 400, 600
)


def _seed_put_back_switch(
    repository, considerations, report: MetadataReport, case_id: str, switch
) -> None:
    """Record the verified automatic switch whose original is listed (#1363).

    Its write replaced the retained original with the current cover, so the
    work is in Switched and its prepared comparison offers the original back.
    """
    list_switch(
        repository._connection,
        switch,
        _PUT_BACK_ARTIFACT.original_digest,
        len(_PUT_BACK_ORIGINAL),
    )
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    considerations.ensure(
        case_id,
        report.to_json(),
        next(value for value in case.proposals if value["destination"] == "cover"),
    )


def _seed_owner_write(
    repository,
    root: Path,
    report,
    case_id: str,
    destination: str,
    *,
    title: str = OWNER_TITLE,
    at: int = 900,
):
    """Write an owner-entered title through the guarded pipeline over a fake
    library, then read the work back as its successor case (#1285)."""
    from mechanical_librarian.adapters.field_effect_authority import (
        PersistedFieldEffectAuthority,
    )
    from mechanical_librarian.domain.human_decision import HumanDecision
    from tests.support.description_advice import _guarded_application

    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "title"
    )
    decision = HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="title",
        actor="owner",
        outcome="owner_entered",
        selected_value={"kind": "text", "value": title},
        idempotency_key=f"browser-owner-entered-title-{at}",
        occurred_at=at,
        previous=dict(
            repository.previous_field_values(
                report.target.connection, report.target.library, report.target.item
            )
        ).get("title"),
    )
    repository.record_human_decision(decision)
    authority = PersistedFieldEffectAuthority(repository)
    service, target = _guarded_application(repository, root, authority)
    if at == 900:
        repository.grant_field_effect_consents(
            report.target.connection, (report.target.library,), ("title",), 12
        )
    snapshot = authority.resolve(decision)
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination=snapshot.destination,
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest="c" * 64,
    )
    assert operation is not None
    target.seed(operation.plan)
    assert service.apply(operation.plan.plan_id).state == "verified"
    return _read_back_title(repository, report, case, destination, title, at + 5)


def _seed_description_write(repository, root: Path, report, case_id: str) -> None:
    """Accept the offered description and write it as its copy over the
    description the case read, through the guarded pipeline (#1995)."""
    from mechanical_librarian.adapters.field_effect_authority import (
        PersistedFieldEffectAuthority,
    )
    from mechanical_librarian.domain.human_decision import HumanDecision
    from tests.support.description_advice import _guarded_application

    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "description"
    )
    decision = HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="description",
        actor="owner",
        outcome="accept",
        selected_value={"kind": "text", "value": "A qualified description."},
        idempotency_key="browser-formatted-description-write",
        occurred_at=900,
    )
    repository.record_human_decision(decision)
    authority = PersistedFieldEffectAuthority(repository)
    service, target = _guarded_application(repository, root, authority)
    repository.grant_field_effect_consents(
        report.target.connection, (report.target.library,), ("description",), 12
    )
    snapshot = authority.resolve(decision)
    assert snapshot.decision_form is not None
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination=snapshot.destination,
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest="c" * 64,
    )
    assert operation is not None
    assert operation.plan.desired_form == snapshot.decision_form
    target.seed(operation.plan)
    assert service.apply(operation.plan.plan_id).state == "verified"


def _read_back_title(
    repository,
    report,
    case: ReviewCase,
    destination: str,
    title: str,
    at: int,
    **others: str,
):
    """Publish the work as the library now reads it, with this title and any
    other field values named, under the policy `publish_genre_case` activated,
    and admit its successor case."""
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )
    from tests.support.owner_values import rewritten

    successor = rewritten(report, title=title, **others)
    repository.publish(successor, lambda: True, report.report_id)
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    } | {"genres": destination}
    resolved = resolve_policy(
        MetadataPolicyProfile.create(
            "Genre evidence",
            dict(DEFAULT_OPTIONS) | {"genres": "fill_empty"},
            destinations,
        ),
        report.target.library,
    )
    assert (
        resolved.resolved_id
        == json.loads(repository.get_proposal(case.proposal_set_id))[
            "resolved_policy_id"
        ]
    )
    successor_proposal = evaluate_report(
        successor, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish_proposal(successor_proposal)
    admitted = json.loads(repository.admit_review_case(successor_proposal))
    assert admitted["status"] == "superseded", admitted
    repository.persist_shadow_outcome(admitted["review_case_id"], at)
    return admitted["review_case_id"], successor


# The labs view as the server answers it, from the shared wire fixture.
_LABS_WIRE = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "frontend/tests/wire/get-reviewer-access-labs.200.json"
    ).read_text(encoding="utf-8")
)["body"]
_SPENDING_WIRE = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "frontend/tests/wire/get-reviewer-spending.200.json"
    ).read_text(encoding="utf-8")
)["body"]


# Adviser text that mixes formatting with an event-handler image and a refused
# element: the whole description is shown as written, and nothing in it runs.
_HOSTILE_IMAGE = "https://description-hostile.invalid/pixel.png"


_HOSTILE_DESCRIPTION = (
    "A synthetic reader explores an old library. <b>Bold words</b> "
    f'<img src="{_HOSTILE_IMAGE}" onerror="window.__mlDescriptionHostile = 1">'
    "<script>window.__mlDescriptionHostile = 2</script>"
)
