"""Assemble the review-preparation pipeline from explicit collaborators.

`ReviewPreparationPipeline` advances persisted actions; this decides what each
stage means. Which catalogue entry still qualifies an extraction, which
credential failure is a provider health observation rather than a bare
authentication stop, which admission result is stale, and which advancement owes
an outbox drain are all application decisions that previously lived as closures
inside the composition root.

Everything adapter-shaped arrives as a dependency. The composition root still
opens the catalogue and the repository, constructs the target reader, reads the
secrets, and builds the cover-consideration service; nothing here does.
"""

from __future__ import annotations

import queue
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, cast

from mechanical_librarian.application.batch import (
    BatchSelection,
    batch_fingerprint,
)
from mechanical_librarian.application.batch import (
    catalogue_fingerprint as batch_catalogue_fingerprint,
)
from mechanical_librarian.application.catalogue import (
    CatalogueBusyError,
    CatalogueError,
    CatalogueLibraryError,
    CatalogueReader,
    CatalogueRepository,
    CatalogueStaleError,
    RefreshCurrentCatalogue,
    TargetConnectionError,
)
from mechanical_librarian.application.cover_policy import cover_policy_of
from mechanical_librarian.application.metadata_report import (
    CredentialError,
    CurrentnessError,
    ItemInspectionError,
    ReportStorageError,
    TargetNotFoundError,
    UnsupportedMediaError,
)
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.proposal_sets import (
    ProposalCurrentnessError,
    ProposalEvaluationError,
    ProposalInternalError,
    ProposalMissingInputError,
    ProposalPolicyError,
    ProposalPublicationError,
    ProposalRetainedDataError,
    ProposalSetError,
)
from mechanical_librarian.application.provider_recovery_evidence import (
    ProviderFailureObserver,
    provider_statuses,
    record_provider_answers,
    record_provider_recovery_observations,
)
from mechanical_librarian.application.review_application import (
    ReviewApplicationError,
    prepare_cover_consideration,
)
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineError,
    ReviewPipelineRepository,
    ReviewPreparationPipeline,
    _log_storage_failure,
    audio_inspection_failure_code,
    inspection_failure_code,
    kindle_inspection_failure_code,
)
from mechanical_librarian.domain.audio_inspection import AudioInspectionOutcome
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.epub_inspection import EpubInspectionOutcome
from mechanical_librarian.domain.kindle_inspection import KindleInspectionOutcome
from mechanical_librarian.domain.metadata_report import (
    AUDIO_FILE_FORMATS,
    MetadataReport,
    ProviderStatus,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    work_route_cover_offered,
)
from mechanical_librarian.domain.review_case import (
    ReviewAdmissionResult,
    ReviewAdmissionStaleError,
)

if TYPE_CHECKING:
    import threading

    from mechanical_librarian.application.catalogue import CatalogueEntry
    from mechanical_librarian.application.configuration import (
        ApplicationConfiguration,
        LibraryConfiguration,
    )
    from mechanical_librarian.application.cover_consideration import (
        CoverConsiderationService,
    )
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceStore,
    )
    from mechanical_librarian.application.operations import StageTimer
    from mechanical_librarian.application.review_application import SerializedGate

__all__ = ["ReviewPipelineStages", "ReviewStageRepository"]


class DescriptionPreparation(Protocol):
    """Prepares description advice; reuse_only binds earlier attempts and starts none."""

    def __call__(
        self,
        repository: ReviewPipelineRepository,
        action: PipelineAction,
        *,
        reuse_only: bool = False,
    ) -> None: ...


class ReviewStageRepository(ReviewPipelineRepository, Protocol):
    """``ReviewPipelineRepository`` plus the reads and store the stages also use.

    The pipeline hands every stage callback back exactly the repository the
    composition root's own factory created, so this states the capabilities that
    object always carried rather than restricting it.
    """

    def get(self, report_id: str) -> str: ...

    def read_staged_cover_preparation(
        self, action: PipelineAction
    ) -> tuple[str, str, bool] | None: ...

    def atomic_cover_preparation(self, call: Callable[[], object]) -> object: ...

    def current_cover_consideration_level(self, review_case_id: str) -> str | None: ...

    def cover_answer_due(
        self,
        action: PipelineAction,
        replay_reference: str | None,
        ready_reviewer: tuple[int, str] | None,
        now: int,
    ) -> bool: ...

    def meet_cover_reask(self, action: PipelineAction) -> None: ...

    def review_case_kept(self, review_case_id: str) -> bool: ...

    def description_advice_store(self) -> DescriptionAdviceStore: ...


class ReviewPipelineStages:
    """The nine stage decisions, and the pipeline they are assembled into."""

    def __init__(
        self,
        *,
        configuration: ApplicationConfiguration,
        catalogue: Callable[[bool], CatalogueRepository],
        catalogue_reader: CatalogueReader,
        probe_connection: Callable[[str, tuple[LibraryConfiguration, ...]], None],
        connections: frozenset[str],
        repository_factory: Callable[[], ReviewPipelineRepository],
        recover_artifacts: Callable[[], None],
        generate_report: Callable[
            [PipelineAction, bool, ReviewPipelineRepository], str
        ],
        create_proposal_set: Callable[[str, ReviewPipelineRepository], str],
        admit_review_case: Callable[[str, ReviewPipelineRepository, int], str],
        cover_considerations: Callable[
            [ReviewPipelineRepository], CoverConsiderationService
        ],
        recovery_observer: ProviderFailureObserver,
        drain_outbox: Callable[[ReviewPipelineRepository], None],
        discovery_lock: threading.Lock,
        clock: Callable[[], int],
        google_burst_remaining: Callable[[], int | None] | None = None,
        retry_after_remaining: Callable[[str, str], int | None] | None = None,
        admit_description: Callable[[ReviewPipelineRepository, PipelineAction], None]
        | None = None,
        prepare_description: DescriptionPreparation | None = None,
        observation_repository_factory: Callable[[], ReviewPipelineRepository]
        | None = None,
        cover_observation_ready: Callable[[], tuple[int, str] | None] | None = None,
    ) -> None:
        self._google_burst_remaining = google_burst_remaining
        self._retry_after_remaining = retry_after_remaining
        self._cover_observation_ready = cover_observation_ready
        self._prepare_description = prepare_description
        self._admit_description = admit_description
        self._configuration = configuration
        self._catalogue = catalogue
        self._catalogue_reader = catalogue_reader
        self._probe_connection = probe_connection
        self._connections = connections
        self._repository_factory = repository_factory
        self._observation_repository_factory = observation_repository_factory
        self._recover_artifacts = recover_artifacts
        self._generate_report = generate_report
        self._create_proposal_set = create_proposal_set
        self._admit_review_case = admit_review_case
        self._cover_considerations = cover_considerations
        self._recovery_observer = recovery_observer
        self._drain_outbox = drain_outbox
        self._discovery_lock = discovery_lock
        self._clock = clock
        # A scan reuses only catalogue entries read since these stages' first
        # scan, so the first scan after a start, an upgrade or a settings save
        # reads every item, even one an outgoing generation read (#2373).
        self._catalogue_reads_valid_from: int | None = None
        # Items whose fresh read disagreed with their catalogue entry. A
        # track reorder changes no list row, so the rescan that follows reads
        # them again rather than handing back the same entry (#2373). Kept in
        # memory: after a start nothing read earlier is reused anyway. A queue,
        # so a work's read adds to it without waiting on a lock.
        self._catalogue_reads_doubted: queue.SimpleQueue[tuple[str, str, str]] = (
            queue.SimpleQueue()
        )

    def pipeline(
        self,
        timing: StageTimer | None = None,
        *,
        first_boot: bool = False,
        admission: OperationAdmission | None = None,
    ) -> ReviewPreparationPipeline:
        """Assemble the one pipeline these stages advance."""
        return ReviewPreparationPipeline(
            admission=admission,
            repository_factory=self._repository_factory,
            observation_repository_factory=self._observation_repository_factory,
            libraries=tuple(
                (
                    library.connection,
                    library.name,
                    library.library_id,
                    batch_fingerprint(
                        self._configuration,
                        (
                            BatchSelection(
                                library.connection,
                                library.name,
                                library.library_id,
                                "producer",
                                None,
                                "producer",
                                False,
                            ),
                        ),
                    ),
                )
                for library in self._configuration.libraries
            ),
            discover=self.discover,
            extract=self.extract,
            providers=self.providers,
            propose=self.propose,
            admit=self.admit,
            first_boot=first_boot,
            cover_policy_reference=(
                None
                if self._configuration.review is None
                else cover_policy_of(self._configuration.review).reference
            ),
            cover_comparison=self.cover_comparison,
            project=self.project,
            before_projection=self.prepare_advice,
            after_advance=self.after_advance,
            check_connection=self.check_connection,
            timing=timing,
        )

    def cover_comparison(
        self, repository: ReviewPipelineRepository
    ) -> tuple[str, tuple[int, str] | None] | None:
        """The live cover replay reference and the ready reviewer's access
        revision and service, which discovery holds each current cover
        against (#2289).

        Reading them composes the cover service over ``repository`` and reads
        reviewer access, either of which may fail: a reviewer save between
        the two reads, a closed store. This is a last resort over both, and
        it narrows no further, because discovery must not fail for it: a
        failure leaves discovery the cover policy test alone, and the next
        discovery reads them again.
        """
        if self._configuration.review is None or self._cover_observation_ready is None:
            return None
        try:
            replay = self._cover_considerations(repository).replay_reference
            return replay, self._cover_observation_ready()
        except Exception:  # noqa: BLE001 - see the docstring
            return None

    def discover(
        self, connection: str, library: str
    ) -> tuple[int, str, tuple[CatalogueEntry, ...]]:
        with self._discovery_lock:
            repository = self._catalogue(True)
            try:
                service = RefreshCurrentCatalogue(self._catalogue_reader, repository)
                now = self._clock()
                if self._catalogue_reads_valid_from is None:
                    self._catalogue_reads_valid_from = now
                # Taken out before the read and put back only if it fails, so
                # a doubt raised while the read runs is kept for the next one.
                doubted = self._take_doubts(connection, library)
                try:
                    service.refresh_library(
                        self._configuration,
                        connection,
                        library,
                        now=now,
                        valid_from=self._catalogue_reads_valid_from,
                        read_again=frozenset(doubted),
                    )
                except BaseException:
                    for item in doubted:
                        self._catalogue_reads_doubted.put((connection, library, item))
                    raise
                snapshot = repository.snapshot(
                    batch_catalogue_fingerprint(self._configuration)
                )
                return snapshot.generation, snapshot.fingerprint, snapshot.entries
            except TargetConnectionError:
                raise
            except CatalogueLibraryError as error:
                # The library itself could not be read; its reason is kept
                # and shown (#2013).
                raise ReviewPipelineError(error.code) from error
            except CatalogueError as error:
                raise ReviewPipelineError("catalogue_unavailable") from error
            finally:
                repository.close()

    def _take_doubts(self, connection: str, library: str) -> set[str]:
        """Take the doubted items of one library out, leaving the others."""
        taken: set[str] = set()
        others: list[tuple[str, str, str]] = []
        while True:
            try:
                key = self._catalogue_reads_doubted.get_nowait()
            except queue.Empty:
                break
            if key[:2] == (connection, library):
                taken.add(key[2])
            else:
                others.append(key)
        for key in others:
            self._catalogue_reads_doubted.put(key)
        return taken

    def extract(
        self,
        pipeline_repository: ReviewPipelineRepository,
        action: PipelineAction,
        claim_next: bool,
    ) -> tuple[str, bool]:
        self._require_eligible_entry(action)
        self._recover_artifacts()
        try:
            serialized = self._generate_report(action, claim_next, pipeline_repository)
        except UnsupportedMediaError as error:
            raise ReviewPipelineError("unsupported_media") from error
        except CredentialError as error:
            raise self._credential_failure(error, action) from error
        except (CurrentnessError, TargetNotFoundError) as error:
            if action.item_id is not None:
                self._catalogue_reads_doubted.put(
                    (action.connection, action.library, action.item_id)
                )
            raise ReviewPipelineError("stale") from error
        except ReportStorageError as error:
            # A briefly busy application database retries the work later; any
            # other storage failure is lasting (#2024).
            code = "transient" if error.busy else "persistence"
            _log_storage_failure(action, code, "reports", error)
            raise ReviewPipelineError(code) from error
        except ItemInspectionError as error:
            if type(error.outcome) is EpubInspectionOutcome:
                raise ReviewPipelineError(
                    inspection_failure_code(error.outcome),
                    root="encrypted"
                    if error.outcome is EpubInspectionOutcome.ENCRYPTED
                    else None,
                ) from error
            if type(error.outcome) is KindleInspectionOutcome:
                raise ReviewPipelineError(
                    kindle_inspection_failure_code(error.outcome)
                ) from error
            if type(error.outcome) is AudioInspectionOutcome:
                # A composed item that stopped on one track says which one:
                # "a file could not be read" is not actionable across a
                # hundred of them, and the ordinal is the whole difference.
                track = getattr(error, "track", None)
                raise ReviewPipelineError(
                    audio_inspection_failure_code(error.outcome),
                    root=None if track is None else f"track_{track}",
                ) from error
            raise ReviewPipelineError("unknown") from error
        value = MetadataReport.from_json(serialized)
        if value.file.format in AUDIO_FILE_FORMATS:
            # An audiobook now dispatches providers while its report is built,
            # but its preparation still ends terminally in the transaction that
            # published it, so the `providers` stage never runs for it. The
            # observations it produced are recorded here instead, which is the
            # first moment they exist and the last one before the work closes.
            self._record_recovery(value)
        else:
            # An ebook goes on to its proposal, and its failures reach recovery
            # with its package. Only here are its answers known (#2676).
            self._record_answers(value)
        return value.report_id, True

    def _record_recovery(self, value: MetadataReport) -> None:
        record_provider_recovery_observations(
            self._recovery_observer,
            value,
            adapters={
                provider.name: provider.adapter
                for provider in self._configuration.providers
            },
            scope=value.target.library,
            generation=self._configuration.provider_recovery_generation,
            now=self._clock(),
            google_burst_remaining=self._google_burst_remaining,
            retry_after_remaining=self._retry_after_remaining,
        )
        self._record_answers(value)

    def _record_answers(self, value: MetadataReport) -> None:
        record_provider_answers(
            self._recovery_observer,
            value,
            adapters={
                provider.name: provider.adapter
                for provider in self._configuration.providers
            },
            generation=self._configuration.provider_recovery_generation,
            now=self._clock(),
        )

    def _require_eligible_entry(self, action: PipelineAction) -> None:
        try:
            catalogue = self._catalogue(False)
            try:
                entry = catalogue.latest_entry(
                    action.catalogue_fingerprint or "",
                    (
                        action.connection,
                        action.library,
                        action.library_id,
                        action.item_id or "",
                    ),
                )
            finally:
                catalogue.close()
        except CatalogueStaleError as error:
            raise ReviewPipelineError("stale") from error
        except CatalogueError as error:
            # Busy waits for the stage's ordinary retry; anything else means
            # the catalogue cannot be read and will not recover alone (#2024).
            code = (
                "transient" if isinstance(error, CatalogueBusyError) else "persistence"
            )
            _log_storage_failure(action, code, "catalogue", error)
            raise ReviewPipelineError(code) from error
        if (
            entry is None
            or entry.file_identity != action.file_identity
            or entry.source_fingerprint != action.source_fingerprint
            or not entry.eligible
        ):
            raise ReviewPipelineError("stale")

    def _credential_failure(
        self, error: CredentialError, action: PipelineAction
    ) -> ReviewPipelineError:
        """Record a named provider's credential failure as durable health first."""
        if error.provider is None:
            return ReviewPipelineError("authentication")
        provider = next(
            (
                value
                for value in self._configuration.providers
                if value.name == error.provider
            ),
            None,
        )
        if provider is None:
            return ReviewPipelineError("configuration")
        self._recovery_observer.observe_failure(
            connection=provider.name,
            adapter=provider.adapter,
            scope=action.library,
            generation=self._configuration.provider_recovery_generation,
            failure="authentication",
            now=self._clock(),
        )
        return ReviewPipelineError("authentication", root=error.provider)

    def providers(
        self, pipeline_repository: ReviewPipelineRepository, report_id: str
    ) -> tuple[ProviderStatus, ...]:
        value = MetadataReport.from_json(
            cast("ReviewStageRepository", pipeline_repository).get(report_id)
        )
        self._record_recovery(value)
        return provider_statuses(value)

    def propose(
        self, pipeline_repository: ReviewPipelineRepository, report_id: str
    ) -> str:
        try:
            serialized = self._create_proposal_set(report_id, pipeline_repository)
        except TargetConnectionError:
            raise
        except ProposalCurrentnessError as error:
            raise ReviewPipelineError("stale") from error
        except ProposalMissingInputError as error:
            raise ReviewPipelineError("missing_required_input") from error
        except ProposalRetainedDataError as error:
            raise ReviewPipelineError("malformed_retained_data") from error
        except (
            ProposalPolicyError,
            ProposalEvaluationError,
            ProposalPublicationError,
            ProposalInternalError,
        ) as error:
            raise ReviewPipelineError("internal_failure") from error
        except ProposalSetError as error:
            raise ReviewPipelineError("unknown") from error
        except Exception as error:
            raise ReviewPipelineError("unknown") from error
        return ProposalSet.from_json(serialized).proposal_set_id

    def admit(
        self, pipeline_repository: ReviewPipelineRepository, proposal_set_id: str
    ) -> tuple[str, str | None]:
        result = ReviewAdmissionResult.from_json(
            # Only the pipeline supplies the time, which keeps a recently
            # written work's case open (#1523).
            self._admit_review_case(proposal_set_id, pipeline_repository, self._clock())
        )
        if result.status == "stale":
            raise ReviewPipelineError("stale")
        return result.status, result.review_case_id

    def project(
        self,
        pipeline_repository: ReviewPipelineRepository,
        action: PipelineAction | str,
    ) -> str:
        try:
            # The case is reconciled to Book matching's configured level first,
            # from stored data only, whatever the posture (#1355, S10); a
            # failure fails the projection, so the case stays gated.
            if type(action) is str:
                if (
                    pipeline_repository.reconcile_case_level(action, self._clock())
                    == "refill"
                ):
                    return "stale"
                outcome = pipeline_repository.persist_shadow_outcome(
                    action, self._clock()
                )
                return "stale" if outcome == "stale" else "complete"
            # The branch above already returned for an exact ``str``; mypy keeps
            # ``str`` in the union here only because a ``str`` subclass would
            # fail that exact test, which this seam never supplies.
            staged = cast("PipelineAction", action)
            if staged.review_case_id is None:
                raise ReviewPipelineError("state")
            if (
                pipeline_repository.reconcile_case_level(
                    staged.review_case_id, self._clock()
                )
                == "refill"
            ):
                return "stale"
            outcome = pipeline_repository.persist_shadow_outcome(
                staged.review_case_id, self._clock(), staged_action=staged
            )
            if outcome == "stale":
                return "stale"
            return "complete"
        except Exception as error:
            # Projection spans the untyped pipeline repository, the shadow
            # outcome write, and the staged-action narrowing above, none of
            # which declares what it raises. Every one of them means the same
            # thing to the pipeline -- this package was not projected -- and
            # ``projection`` is not retryable, so nothing is retried on a fault
            # this layer cannot name.
            raise ReviewPipelineError("projection") from error

    def prepare_advice(
        self, repository: ReviewPipelineRepository, action: PipelineAction
    ) -> None:
        # A case kept only because its work was just written has nothing to
        # decide, so it spends no model request on a cover or description
        # (#1523). Its shadow outcome and level are projected as for any case.
        # A description request for a case with nothing to advise is removed,
        # since no preparation could serve it (#2062).
        stage_repository = cast("ReviewStageRepository", repository)
        if action.review_case_id is not None and stage_repository.review_case_kept(
            action.review_case_id
        ):
            stage_repository.description_advice_store().discard_pending(
                action.review_case_id
            )
            return
        if action.report_id is not None:
            report = MetadataReport.from_json(stage_repository.get(action.report_id))
            if report.audio is not None and not admitted_audiobook_identity(report):
                # The work route may offer a cover, never description advice
                # (#1642).
                if action.review_case_id is not None:
                    stage_repository.description_advice_store().discard_pending(
                        action.review_case_id
                    )
                if work_route_cover_offered(report):
                    self.prepare_cover(repository, action)
                return
        # A projection that finds the case's cover comparison made under
        # another Book matching level is a matching check (#1355). Description
        # advice does not depend on the level, so it reuses any earlier
        # attempt and starts none: a matching check makes no model request.
        # A request it leaves waiting asks for the library's next scan,
        # whose ordinary projection serves it (#2062).
        matching_check = self._matching_check(repository, action)
        self.prepare_cover(repository, action)
        if self._prepare_description is not None:
            self._prepare_description(repository, action, reuse_only=matching_check)

    def _matching_check(
        self, repository: ReviewPipelineRepository, action: PipelineAction
    ) -> bool:
        review = self._configuration.review
        if action.review_case_id is None or review is None:
            return False
        level = cast(
            "ReviewStageRepository", repository
        ).current_cover_consideration_level(action.review_case_id)
        return level is not None and level != review.work_identity.value

    def prepare_cover(
        self, pipeline_repository: ReviewPipelineRepository, action: PipelineAction
    ) -> None:
        if action.review_case_id is None:
            return
        try:

            def snapshot() -> tuple[str, str, bool] | None:
                return cast(
                    "ReviewStageRepository", pipeline_repository
                ).read_staged_cover_preparation(action)

            if snapshot() is None:
                return
            considerations = self._cover_considerations(pipeline_repository)
            repository = cast("ReviewStageRepository", pipeline_repository)
            # A failed answer is asked again only when it is due, or the
            # owner's Scan now or Retry asked for it: a Resume, a matching
            # check or a failed projection's retry pays for no question.
            reask_failed = repository.cover_answer_due(
                action,
                considerations.replay_reference,
                None
                if self._cover_observation_ready is None
                else self._cover_observation_ready(),
                self._clock(),
            )
            prepare_cover_consideration(
                None,
                considerations,
                action.review_case_id,
                serialized=lambda call: call(),
                snapshot=snapshot,
                # The adapter's gate is not written generically, so it cannot
                # structurally satisfy the return-type-preserving protocol.
                finalize=cast("SerializedGate", repository.atomic_cover_preparation),
                reask_failed=reask_failed,
                # A dispatch that got no answer and whose comparison was then
                # not recorded, as a reviewer save or a busy store leaves it,
                # still meets the owner's request (#2292).
                dispatch_fault=lambda: repository.meet_cover_reask(action),
            )
        except ReviewAdmissionStaleError as error:
            raise ReviewPipelineError("stale") from error
        except ReviewApplicationError as error:
            raise ReviewPipelineError(error.code) from error
        except ReviewPipelineError:
            raise
        except Exception as error:
            # Last resort over the rest of the cover stage. Staleness and the
            # application's own codes are carried through above, so what remains
            # is the staged read, the consideration-service factory, the durable
            # gate, and a preparation that reaches the repository through the
            # service's own handle inside that gate. None of those is separable
            # from here. The factory the composition root binds writes through
            # the repository while it builds the service, and the operation the
            # gate runs both projects and persists, so a failure either raises
            # has no attributable side. ``persistence`` is the code this stage
            # answers with for that remainder rather than a finding about which
            # of them failed. It must still raise: an unprepared cover cannot be
            # advanced past.
            raise ReviewPipelineError("persistence") from error

    def after_advance(
        self,
        pipeline_repository: ReviewPipelineRepository,
        action: PipelineAction,
        output_id: str | None,
    ) -> None:
        """Drain the durable cutover outbox after every final advancement."""
        if (
            not (
                action.stage == "projection"
                or (action.stage == "admission" and output_id is None)
            )
            or action.report_id is None
        ):
            return
        self._drain_outbox(pipeline_repository)
        if self._admit_description is not None:
            self._admit_description(pipeline_repository, action)

    def check_connection(self, connection: str) -> None:
        if connection not in self._connections:
            raise ReviewPipelineError("library")
        self._probe_connection(
            connection,
            tuple(
                value
                for value in self._configuration.libraries
                if value.connection == connection
            ),
        )
