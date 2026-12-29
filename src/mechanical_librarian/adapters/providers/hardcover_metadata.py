"""One-request, closed-envelope Hardcover metadata observation."""

from __future__ import annotations

import json
import math
import random
import re
import time
import unicodedata
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Callable, cast
from urllib.parse import urlsplit

import httpx

from mechanical_librarian.adapters.providers.response_reuse import (
    ProviderResponseReuse,
)
from mechanical_librarian.adapters.providers.retry_safety import (
    IN_REQUEST_RETRY_AFTER_SECONDS,
    ProviderFailure,
    ProviderRequestPacer,
    _DiscoveryRequestLedger,
    hold_spent_quota,
    retry_after_seconds,
)
from mechanical_librarian.adapters.providers.sdk import (
    BoundedProviderSession,
    ProviderClocks,
    ProviderResponseFacts,
    SchemaRejections,
    observed_result,
    owner_search_page,
    provider_bounds,
    provider_client_lifetime,
    run_owner_search,
)
from mechanical_librarian.adapters.providers.sdk import (
    edition_applicability as _edition_applicability,
)
from mechanical_librarian.adapters.providers.sdk import (
    usable_isbn_claims as _usable_isbn_claims,
)
from mechanical_librarian.adapters.providers.visible_text import (
    StatedMembers,
    claim_text,
    stated_description,
    trimmed_text,
)
from mechanical_librarian.application.failure_diagnostics import (
    provider_attempt_diagnostics,
)
from mechanical_librarian.application.metadata_report import (
    OWNER_LINK_MERGED_DIAGNOSTIC,
    CoverRedirects,
    MetadataDiscoveryPlan,
    MetadataLookup,
    ProviderCoverDescriptor,
    ProviderLaneResult,
    ProviderResult,
    identifier_suppresses_discovery,
    merge_provider_cover_descriptors,
    owner_link_lane_diagnostics,
    provider_discovery_lane_order,
    provider_isbn_applicability,
    provider_observation,
    qualify_provider_observation,
    record_lookup_permitted,
    record_read_key,
    refit_companion_books,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    RUNTIME_BAND_TIGHT_SECONDS,
    local_claim_runtime_seconds,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverContext,
    CoverContextField,
    CoverDesignation,
    CoverProvenance,
    CoverSourceKind,
    CoverSourceState,
    CoverTruncationReason,
    cover_source_id,
)
from mechanical_librarian.domain.cover_rules import COVER_FLOOR_SHORT_EDGE
from mechanical_librarian.domain.epub_inspection import DateEvent, DatePrecision
from mechanical_librarian.domain.evidence_bounds import (
    SPELLING_MARKS,
    EvidenceValueError,
    validate_role_projection,
    without_spelling_marks,
)
from mechanical_librarian.domain.failure_diagnostics import (
    MAX_DIAGNOSTIC_COUNT,
    FailureCategory,
    FailureComponent,
    FailureDiagnostic,
    FailureStage,
)
from mechanical_librarian.domain.field_outcomes import language_outcomes_compatible
from mechanical_librarian.domain.metadata_report import (
    MAX_AUDIO_EDITIONS,
    MAX_CANDIDATES,
    MAX_CONTRIBUTIONS,
    MAX_DESCRIPTION_CHARACTERS,
    MAX_GENRE_VOTES,
    MAX_SCALAR_CHARACTERS,
    MAX_SERIES,
    MAX_TAGS,
    ClaimKind,
    ClaimScope,
    DateLinkConfidence,
    EditionEnrichmentOverflow,
    FieldState,
    LocalClaim,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderIdentityBinding,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    canonical_asin,
    canonical_json,
    comma_inverted_name,
    companion_isbn_books,
    comparison_links,
    finalize_candidate_comparisons,
    isbn_family,
    normalize_date_value,
    provider_candidate_work_identity_admission,
    spelled_another_way,
    title_key,
    validate_observed_title,
)
from mechanical_librarian.domain.owner_link import (
    OWNER_SEARCH_PAGE,
    OwnerSearchAnswer,
    OwnerSearchCover,
    OwnerSearchQuery,
    OwnerSearchRecord,
    owner_search_failure,
)
from mechanical_librarian.domain.work_identity import (
    WorkDispatchLineage,
    WorkDispatchRung,
    WorkQuery,
    hardcover_query_spellings,
    narrowing_work_query,
    work_query_ladder,
)

HARDCOVER_URL = "https://api.hardcover.app/v1/graphql"
HARDCOVER_SCHEMA_COMMIT = "1c5bdbd3244e02b03ccc658a792793e39cba17a8"
MAX_RESPONSE_BYTES = 262_144
MAX_AGGREGATE_RESPONSE_BYTES = 2_097_152
MAX_GRAPHQL_ERRORS = 8
MAX_GRAPHQL_ERROR_MESSAGE_CHARACTERS = 2_048
_MAX_ATTEMPTS_PER_QUERY = 3
_MAX_ATTEMPTS_PER_OBSERVATION = 27
_MAX_TAG_ROWS = (MAX_CANDIDATES + 1) * (MAX_TAGS + 1)
_ISBN_QUERY = (
    "query MetadataEvidenceByIsbn($isbns:[String!]!){editions(where:{_or:["
    f"{{isbn_13:{{_in:$isbns}}}},{{isbn_10:{{_in:$isbns}}}}]}},order_by:{{id:asc}},limit:{MAX_CANDIDATES + 1})"
    "{id book_id isbn_10 isbn_13 asin title subtitle release_date image{url} publisher{id name parent_id} language{id code2 code3 language} contributions(order_by:{id:asc},limit:17){id contribution author{id name}}} "
    "books:books(where:{editions:{_or:[{isbn_13:{_in:$isbns}},{isbn_10:{_in:$isbns}}]}},order_by:{id:asc},limit:6)"
    '{id title description release_date image{url} contributions(order_by:{id:asc},limit:17){id contribution author{id name}} book_series(order_by:{id:asc},limit:17){id position series{id name}} taggings(order_by:{id:asc},limit:33){id tag_id} users_count genre_votes:cached_tags(path:"$.Genre")} '
    f"tags:tags(where:{{taggings:{{book:{{editions:{{_or:[{{isbn_13:{{_in:$isbns}}}},{{isbn_10:{{_in:$isbns}}}}]}}}}}}}},order_by:{{id:asc}},limit:{_MAX_TAG_ROWS + 1})"
    "{id tag tag_category{id category}}}"
)
# The members an ISBN answer's edition row is read with.
_EDITION_ROW_KEYS = (
    "id",
    "book_id",
    "isbn_10",
    "isbn_13",
    "asin",
    "title",
    "subtitle",
    "release_date",
    "image",
    "publisher",
    "language",
    "contributions",
)
# The books-first search both media's WORK lanes send (#1380, ADR-0056): one
# constant document whose only inputs are the rung's spelling lists. It reads
# the members the edition search read for books, plus `canonical_id` and
# `compilation`, and asks for ten books and a sentinel.
_BOOKS_LIMIT = 11
_MAX_BOOK_TAG_ROWS = _BOOKS_LIMIT * (MAX_TAGS + 1)
_MAX_REQUEST_BODY_BYTES = 16_384
_BOOK_FIELDS = '{id title canonical_id compilation description release_date image{url} contributions(order_by:{id:asc},limit:17){id contribution author{id name}} book_series(order_by:{id:asc},limit:17){id position series{id name}} taggings(order_by:{id:asc},limit:33){id tag_id} users_count genre_votes:cached_tags(path:"$.Genre")} '
_BOOKS_QUERY = (
    "query BooksByTitleAuthor($titles:[String!]!,$authors:[String!]!){"
    f"books(where:{{title:{{_in:$titles}},contributions:{{author:{{name:{{_in:$authors}}}}}}}},order_by:{{id:asc}},limit:{_BOOKS_LIMIT})"
    + _BOOK_FIELDS
    + f"tags:tags(where:{{taggings:{{book:{{title:{{_in:$titles}},contributions:{{author:{{name:{{_in:$authors}}}}}}}}}}}},order_by:{{id:asc}},limit:{_MAX_BOOK_TAG_ROWS + 1})"
    "{id tag tag_category{id category}}}"
)
# An owner's work link reads its one book by id (#1477, ADR-0104): the same
# constant projection as the books-first search, whose only input is the id.
_BOOK_BY_ID_QUERY = (
    "query BookById($id:Int!){"
    "books(where:{id:{_eq:$id}},order_by:{id:asc},limit:2)"
    + _BOOK_FIELDS
    + f"tags:tags(where:{{taggings:{{book:{{id:{{_eq:$id}}}}}}}},order_by:{{id:asc}},limit:{_MAX_BOOK_TAG_ROWS + 1})"
    "{id tag tag_category{id category}}}"
)


def _projection(kind: ProviderQueryKind) -> str:
    """The constant query document one lane kind sends."""
    if kind is ProviderQueryKind.ISBN:
        return _ISBN_QUERY
    if kind in {ProviderQueryKind.LINK, ProviderQueryKind.RECORD}:
        return _BOOK_BY_ID_QUERY
    return _BOOKS_QUERY


_QUERY = _ISBN_QUERY
# One accepted book's edition list is read in at most two pages of 100, for at
# most two books an observation: its audio-format editions (#962, ADR-0089) and
# an ebook's edition covers (#1380, ADR-0056).
_EDITION_PAGE = 100
_EDITION_PAGES = 2
_EDITION_BOOKS = 2
_AUDIO_READING_FORMAT = 2
_MAX_AUDIO_SECONDS = 604_800
# The audio editions' projection is closed: edition id, book id, ASIN, audio
# runtime, the stated cover and language, and the credited people.
_AUDIO_EDITION_KEYS = frozenset(
    {"id", "book_id", "asin", "audio_seconds", "image", "language", "contributions"}
)
_AUDIO_EDITIONS_QUERY = (
    "query AudioEditions($book:Int!,$offset:Int!){"
    f"editions(where:{{book_id:{{_eq:$book}},reading_format_id:{{_eq:{_AUDIO_READING_FORMAT}}}}},"
    f"order_by:{{id:asc}},limit:{_EDITION_PAGE},offset:$offset)"
    "{id book_id asin audio_seconds image{url width height} language{code2 code3} "
    "contributions(order_by:{id:asc},limit:17){id contribution author{id name}}}}"
)
_EDITION_COVER_KEYS = frozenset({"id", "book_id", "image", "language"})
_EDITION_COVERS_QUERY = (
    "query EditionCovers($book:Int!,$offset:Int!){"
    f"editions(where:{{book_id:{{_eq:$book}}}},order_by:{{id:asc}},limit:{_EDITION_PAGE},offset:$offset)"
    "{id book_id image{url width height} language{code2 code3}}}"
)


def _top_level_fields(document: str) -> int:
    """Count a constant query document's top-level fields.

    Hardcover counts each top-level field of a request against its rate
    limits, aliases separately (Getting Started, Rate Limits). Arguments in
    parentheses are skipped, and a name followed by `:` is an alias, so only
    the field it names counts.
    """
    braces = parens = count = 0
    index = 0
    while index < len(document):
        character = document[index]
        if character == "(":
            parens += 1
        elif character == ")":
            parens -= 1
        elif parens:
            pass
        elif character == "{":
            braces += 1
        elif character == "}":
            braces -= 1
        elif braces == 1 and (character.isalpha() or character == "_"):
            end = index
            while end < len(document) and (
                document[end].isalnum() or document[end] == "_"
            ):
                end += 1
            if not document[end:].lstrip().startswith(":"):
                count += 1
            index = end
            continue
        index += 1
    if braces or parens or not count:
        raise ValueError("query document is malformed")
    return count


# What each constant document costs on Hardcover's per-minute limit and the
# shared pacer: one per top-level field.
_PACING_COST = {
    document: _top_level_fields(document)
    for document in (
        _ISBN_QUERY,
        _BOOKS_QUERY,
        _BOOK_BY_ID_QUERY,
        _AUDIO_EDITIONS_QUERY,
        _EDITION_COVERS_QUERY,
    )
}
# Every Hardcover cover is served from this one host, on port 443, with no
# redirect (`docs/architecture/security.md` › Provider cover admission).
_HARDCOVER_ASSET_HOST = "assets.hardcover.app"
_HARDCOVER_WORK = re.compile(r"hardcover-work-[0-9]{10}")
# The stated sizes an edition cover must have before it is fetched (#1380):
# within the decoded artifact's bounds, at least the election floor on its
# short side, and the shape of its medium. These acquisition bands are
# narrower than ADR-0093's election bands, which judge decoded pixels.
_MAX_STATED_EDGE = 8_192
_MAX_STATED_PIXELS = 16_777_216


class _OptionalRejections:
    """One bounded, payload-free count for optional projection rejections."""

    def __init__(self) -> None:
        self.count = 0

    def reject(self) -> None:
        self.count = min(MAX_DIAGNOSTIC_COUNT, self.count + 1)


class HardcoverPacer(ProviderRequestPacer):
    """Hardcover's shared request pacer, with a second one for its asset host.

    API requests start at most once a second on the inherited clock, and a
    request of n top-level fields holds the next start for n seconds:
    Hardcover counts each field against its 60 a minute (#2300). Cover
    fetches from `assets.hardcover.app` keep their own one-second clock, so a
    gallery of edition covers never crowds the API (#1380).
    """

    def __init__(
        self,
        minimum_interval_seconds: float = 1.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(minimum_interval_seconds, clock=clock, sleep=sleep)
        self._assets = ProviderRequestPacer(1.0, clock=clock, sleep=sleep)

    def asset_wait(self, deadline: float | None = None) -> bool:
        return self._assets.wait(deadline)

    def owner_search_cost(self, lane: str) -> int:
        """The price of the one document an owner search in `lane` sends."""
        return _PACING_COST[_BOOKS_QUERY if lane == "title_authors" else _ISBN_QUERY]


class HardcoverMetadataProvider(SchemaRejections):
    def __init__(
        self,
        name: str,
        client: httpx.Client,
        maximum_bytes: int,
        timeout_seconds: float = 5.0,
        *,
        pacer: HardcoverPacer | None = None,
        responses: ProviderResponseReuse | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        bounds = provider_bounds(
            # Clamp only a value the bounds will accept; anything else reaches
            # them unchanged and is refused there.
            min(maximum_bytes, MAX_RESPONSE_BYTES)
            if type(maximum_bytes) is int
            else maximum_bytes,
            timeout_seconds,
            attempts_per_request=_MAX_ATTEMPTS_PER_QUERY,
            attempts_per_observation=_MAX_ATTEMPTS_PER_OBSERVATION,
            aggregate_multiple=9,
            aggregate_ceiling_bytes=MAX_AGGREGATE_RESPONSE_BYTES,
        )
        self._name, self._client = name, client
        self._pacer = pacer
        self._session = BoundedProviderSession(
            name,
            client,
            bounds,
            _DiscoveryRequestLedger("hardcover", HARDCOVER_SCHEMA_COMMIT),
            pacer=pacer,
            clocks=ProviderClocks(clock, wall_clock, sleep, jitter),
            responses=responses,
            name_response_failures=True,
            refuse_empty_success=True,
        )
        self._called = False
        self._schema_rejections = 0
        self._optional_rejections = _OptionalRejections()
        self._cover_descriptors: tuple[ProviderCoverDescriptor, ...] = ()
        self._compilation_books: frozenset[int] = frozenset()
        self._asset_wait = None if pacer is None else pacer.asset_wait

    # The response budget is the session's own state.  It stays readable and
    # settable under its adapter-local name so a caller can position an
    # observation at the bound without reaching past the adapter.
    @property
    def _remaining_response_bytes(self) -> int:
        return self._session.remaining_response_bytes

    @_remaining_response_bytes.setter
    def _remaining_response_bytes(self, value: int) -> None:
        self._session.remaining_response_bytes = value

    def observe(
        self,
        plan: MetadataDiscoveryPlan | MetadataLookup,
        *,
        deadline: float | None = None,
    ) -> ProviderResult:
        return observed_result(
            lambda: self._observe(plan, deadline=deadline),
            self._session,
            lambda: self._cover_descriptors,
        )

    def _observe(
        self,
        plan: MetadataDiscoveryPlan | MetadataLookup,
        *,
        deadline: float | None = None,
    ) -> ProviderObservation:
        self._schema_rejections = 0
        self._optional_rejections = _OptionalRejections()
        if self._called:
            return ProviderObservation(
                self._name,
                ProviderStatus.UNAVAILABLE,
                query_kind=(
                    plan.kind
                    if type(plan) is MetadataLookup
                    else ProviderQueryKind.DISCOVERY
                ),
            )
        self._called = True
        if type(plan) is MetadataLookup:
            ledger = _DiscoveryRequestLedger("hardcover", HARDCOVER_SCHEMA_COMMIT)
            projection = _projection(plan.kind)
            ledger.register(
                kind=plan.kind.value,
                matched_family=plan.matched_family,
                title=plan.title,
                authors=plan.authors,
                projection=projection,
            )
            self._session.ledger = ledger
            with provider_client_lifetime(self._client):
                value, _ = ledger.resolve(
                    kind=plan.kind.value,
                    matched_family=plan.matched_family,
                    title=plan.title,
                    authors=plan.authors,
                    projection=projection,
                    execute=lambda: self._observe_kind(plan, deadline=deadline),
                )
                return replace(value, request_accounting=ledger.accounting())
        if type(plan) is not MetadataDiscoveryPlan:
            raise ValueError("provider lookup is invalid")
        if plan.overflow:
            self._client.close()
            return ProviderObservation(self._name, ProviderStatus.QUERY_LIMIT_EXCEEDED)
        # Only ISBN and work lanes are served here: an ASIN lane names a product
        # this provider has no lookup for, so a plan made only of ASIN lanes
        # names nothing it can be asked and sends no request (#1306).
        served = replace(
            plan,
            lanes=tuple(
                lane
                for lane in plan.lanes
                if lane.kind
                in {
                    ProviderQueryKind.ISBN,
                    ProviderQueryKind.WORK,
                    ProviderQueryKind.LINK,
                    ProviderQueryKind.RECORD,
                }
            ),
        )
        if not served.lanes:
            self._client.close()
            return ProviderObservation(self._name, ProviderStatus.INSUFFICIENT_INPUT)
        results: list[ProviderLaneResult] = []
        ledger = _DiscoveryRequestLedger("hardcover", HARDCOVER_SCHEMA_COMMIT)
        for lane in served.lanes:
            ledger.register(
                kind=lane.kind.value,
                matched_family=lane.matched_family,
                title=lane.title,
                authors=lane.authors,
                projection=_projection(lane.kind),
            )
        self._session.ledger = ledger
        descriptors: tuple[ProviderCoverDescriptor, ...] = ()
        fan_out = _EditionCoverFanOut()
        with provider_client_lifetime(self._client):
            for lane in provider_discovery_lane_order(served):
                if identifier_suppresses_discovery(served, results, lane) or (
                    lane.kind is ProviderQueryKind.RECORD
                    and not record_lookup_permitted(served, results)
                ):
                    ledger.suppress(
                        kind=lane.kind.value,
                        matched_family=lane.matched_family,
                        title=lane.title,
                        authors=lane.authors,
                        projection=_projection(lane.kind),
                    )
                    continue
                self._cover_descriptors = ()
                self._compilation_books = frozenset()
                lookup = MetadataLookup(
                    lane.kind,
                    plan.local_claims,
                    lane.title,
                    lane.authors,
                    lane.matched_family,
                    audio=plan.audio,
                    work_title=plan.work_title,
                    work_authors=plan.work_authors,
                    companion=plan.companion,
                    owner_link=plan.owner_link,
                    companion_linked_asins=plan.companion_linked_asins,
                    carried_record=(
                        plan.carried_record
                        if lane.kind is ProviderQueryKind.RECORD
                        else None
                    ),
                )
                attempts_before = len(self._session.attempt_records)
                incomplete_causes_before = len(self._session.incomplete_causes)
                physical, _replayed = ledger.resolve(
                    kind=lookup.kind.value,
                    matched_family=lookup.matched_family,
                    title=lookup.title,
                    authors=lookup.authors,
                    projection=_projection(lookup.kind),
                    execute=lambda: self._observe_kind(lookup, deadline=deadline),  # noqa: B023 - `ledger.resolve` calls `execute` before it returns, so the lambda only ever sees this lane's lookup
                )
                observation = qualify_provider_observation(physical, lookup)
                audio_editions, audio_covers = self._audio_editions(
                    observation, lookup, served.library_languages, deadline=deadline
                )
                if lookup.kind is ProviderQueryKind.ISBN and lookup.audio is not None:
                    observation, audio_editions = _companion_isbn_answer(
                        observation, audio_editions, lookup
                    )
                self._edition_covers(
                    observation, lookup, served, fan_out, audio_covers, deadline
                )
                attempts = self._session.attempt_records[attempts_before:]
                diagnostics = owner_link_lane_diagnostics(
                    observation,
                    # A lane the quota hold stopped sent nothing, so it states
                    # no rate limit of its own beside the exact daily evidence
                    # of the lane that met it (#2652).
                    ()
                    if not attempts
                    and observation.status is ProviderStatus.RATE_LIMITED
                    else provider_attempt_diagnostics(
                        attempts,
                        status=observation.status.value,
                        incomplete_causes=self._session.incomplete_causes[
                            incomplete_causes_before:
                        ],
                    ),
                )
                results.append(
                    ProviderLaneResult(
                        lane,
                        observation.status,
                        observation.candidates,
                        observation.accessed_at,
                        observation.edition_enrichment_overflow,
                        diagnostics,
                        observation.dispatch_lineage,
                        observation.transformation_lineage,
                        audio_editions=audio_editions,
                        identity_refused_candidates=(
                            observation.identity_refused_candidates
                        ),
                    )
                )
                merged = merge_provider_cover_descriptors(
                    descriptors,
                    (
                        self._cover_descriptors
                        if observation.status is ProviderStatus.CANDIDATES
                        else ()
                    ),
                )
                if merged is not None:
                    descriptors = merged
        self._cover_descriptors = (
            merge_provider_cover_descriptors(
                descriptors,
                _listed_edition_descriptors(
                    self._name, fan_out, descriptors, self._asset_wait
                ),
            )
            or descriptors
        )
        return provider_observation(
            self._name,
            refit_companion_books(tuple(results), plan),
            diagnostics=self._schema_diagnostics(),
            request_accounting=ledger.accounting(),
        )

    def _observe_kind(
        self, lookup: MetadataLookup, *, deadline: float | None
    ) -> ProviderObservation:
        """A key lookup, an owner link's (#1477) or a carried record's
        (#1353), or any other lane's lookup."""
        if lookup.kind in {ProviderQueryKind.LINK, ProviderQueryKind.RECORD}:
            return self._observe_link(lookup, deadline=deadline)
        return self._observe_lookup(lookup, deadline=deadline)

    def _observe_lookup(
        self,
        lookup: MetadataLookup,
        *,
        deadline: float | None,
        _shaped: WorkQuery | None = None,
    ) -> ProviderObservation:
        if lookup.kind is ProviderQueryKind.WORK and _shaped is None:
            return self._observe_work_ladder(lookup, deadline=deadline)
        # The companion ISBN lane (#1468) asks with the companion's ISBN; it
        # is read for the query alone and never compared.
        local_claims = lookup.local_claims
        usable = _usable_isbn_claims(lookup)
        references: tuple[str, ...] = ()
        if lookup.kind is ProviderQueryKind.ISBN:
            if not usable:
                return ProviderObservation(
                    self._name,
                    ProviderStatus.INSUFFICIENT_INPUT,
                    query_kind=lookup.kind,
                )
            references = tuple(sorted(claim.reference for claim in usable))
            body: dict[str, object] = {
                "operationName": "MetadataEvidenceByIsbn",
                "query": _ISBN_QUERY,
                "variables": {
                    "isbns": sorted(
                        {
                            claim.canonical
                            for claim in usable
                            if claim.canonical is not None
                        }
                    )
                },
            }
        elif lookup.kind is ProviderQueryKind.WORK and _shaped is not None:
            titles, authors = hardcover_query_spellings(_shaped)
            body = {
                "operationName": "BooksByTitleAuthor",
                "query": _BOOKS_QUERY,
                "variables": {
                    "titles": list(titles),
                    "authors": (
                        [_shaped.authors[0]]
                        if _shaped.candidate_limit_narrowing_retry
                        else list(authors)
                    ),
                },
            }
        else:
            return ProviderObservation(
                self._name,
                ProviderStatus.INSUFFICIENT_INPUT,
                query_kind=lookup.kind,
            )

        def result(
            status: ProviderStatus,
            candidates: tuple[ProviderCandidate, ...] = (),
            edition_enrichment_overflow: EditionEnrichmentOverflow | None = None,
        ) -> ProviderObservation:
            return ProviderObservation(
                self._name,
                status,
                references,
                candidates,
                lookup.kind,
                accessed_at=self._session.accessed_at,
                diagnostics=self._schema_diagnostics(),
                edition_enrichment_overflow=edition_enrichment_overflow,
                dispatch_lineage=(
                    WorkDispatchLineage.from_query(_shaped)
                    if status
                    in {
                        ProviderStatus.CANDIDATES,
                        ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
                    }
                    and _shaped is not None
                    else None
                ),
            )

        # A body over the cap is never sent (#1380): only hostile input reaches
        # it, and the rung says so rather than claiming no book matched.
        if len(canonical_json(body).encode()) > _MAX_REQUEST_BODY_BYTES:
            return result(ProviderStatus.QUERY_LIMIT_EXCEEDED)
        try:
            payload = self._request(
                body,
                deadline=deadline,
                query_retry=(
                    _shaped is not None
                    and (
                        _shaped.rung is not WorkDispatchRung.NORMALIZED
                        or _shaped.candidate_limit_narrowing_retry
                    )
                ),
            )
        except ProviderFailure as error:
            return result(error.status)
        try:
            if _has_graphql_errors(payload):
                self._session.mark_response_attempt("provider_declared_error")
                return result(ProviderStatus.UNAVAILABLE)
            # A WORK lane searches books on both media (#1380). An audiobook
            # also keeps only the books on its companion ISBN lane, where the
            # ebook edition the ISBN names is never this recording's (#1468).
            books_query = lookup.kind is ProviderQueryKind.WORK
            work_only = books_query or (
                lookup.audio is not None and lookup.kind is ProviderQueryKind.ISBN
            )
            overflow = (
                None
                if work_only
                else _parse_edition_enrichment_overflow(payload, self._name)
            )
            if overflow is not None:
                self._session.mark_response_attempt("candidate_limit_exceeded")
                return result(
                    ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
                    edition_enrichment_overflow=overflow,
                )
            shaped = _shaped
            candidates = _parse_candidates(
                payload,
                self._name,
                local_claims,
                self._optional_rejections,
                work_only=work_only,
                required_family=(
                    lookup.matched_family
                    if work_only and lookup.kind is ProviderQueryKind.ISBN
                    else None
                ),
                books_query=books_query,
                first_publication=lookup.audio is not None,
                admits=(
                    None
                    if shaped is None
                    else lambda candidate: (
                        (
                            admission := provider_candidate_work_identity_admission(
                                candidate,
                                lookup.title or "",
                                lookup.authors,
                                WorkDispatchLineage.from_query(shaped),
                                audiobook=lookup.audio is not None,
                            )
                        ).admitted
                        and not spelled_another_way(admission.transformation)
                    )
                ),
            )
            self._reject_schema_members(
                _optional_projection_rejections(payload, books_query=books_query)
            )
            compilations = (
                _compilation_book_ids(payload) if books_query else frozenset()
            )
            if (
                lookup.kind is ProviderQueryKind.ISBN
                and lookup.matched_family is not None
                and not work_only
            ):
                if any(
                    lookup.matched_family
                    not in {
                        family
                        for claim in candidate.claims
                        if claim.kind is ClaimKind.ISBN
                        and claim.value is not None
                        and (family := isbn_family(claim.value)) is not None
                    }
                    for candidate in candidates
                ):
                    return result(ProviderStatus.MALFORMED)
        except _CandidateLimit:
            self._session.mark_response_attempt("candidate_limit_exceeded")
            return result(ProviderStatus.CANDIDATE_LIMIT_EXCEEDED)
        except (
            ValueError,
            TypeError,
            UnicodeError,
            RecursionError,
            json.JSONDecodeError,
        ):
            self._session.mark_response_attempt("response_malformed")
            return result(ProviderStatus.MALFORMED)
        self._compilation_books = compilations
        self._cover_descriptors = _kept_cover_descriptors(
            payload,
            self._name,
            lookup.kind,
            candidates,
            books_query=books_query,
            wait=self._asset_wait,
        )
        observation = result(
            ProviderStatus.CANDIDATES if candidates else ProviderStatus.NO_MATCH,
            candidates,
        )
        return observation

    def _observe_link(
        self, lookup: MetadataLookup, *, deadline: float | None
    ) -> ProviderObservation:
        """Read the one book an owner's work link, or a carried record, names
        (#1477, ADR-0104; #1353, ADR-0111).

        No book is `missing`. A book whose `canonical_id` names another book
        was merged into it: the pointer is never followed, and the lane says
        so with an identity diagnostic. Otherwise the book is read exactly as
        the books-first search reads one, and kept only when it is the linked
        book itself.
        """
        key, expected = record_read_key(lookup)
        book = int(key)

        def result(
            status: ProviderStatus,
            candidates: tuple[ProviderCandidate, ...] = (),
            diagnostics: tuple[FailureDiagnostic, ...] = (),
        ) -> ProviderObservation:
            return ProviderObservation(
                self._name,
                status,
                (),
                candidates,
                lookup.kind,
                accessed_at=self._session.accessed_at,
                diagnostics=(*self._schema_diagnostics(), *diagnostics),
            )

        body: dict[str, object] = {
            "operationName": "BookById",
            "query": _BOOK_BY_ID_QUERY,
            "variables": {"id": book},
        }
        try:
            payload = self._request(body, deadline=deadline)
        except ProviderFailure as error:
            return result(error.status)
        try:
            if _has_graphql_errors(payload):
                self._session.mark_response_attempt("provider_declared_error")
                return result(ProviderStatus.UNAVAILABLE)
            canonical = _linked_book_canonical(payload, book)
            if canonical is None:
                return result(ProviderStatus.NO_MATCH)
            if canonical != book:
                return result(
                    ProviderStatus.NO_MATCH,
                    diagnostics=(OWNER_LINK_MERGED_DIAGNOSTIC,),
                )
            candidates = tuple(
                candidate
                for candidate in _parse_candidates(
                    payload,
                    self._name,
                    lookup.local_claims,
                    self._optional_rejections,
                    work_only=True,
                    books_query=True,
                    first_publication=lookup.audio is not None,
                )
                if expected in {candidate.identity, candidate.work_identity}
            )
            self._reject_schema_members(
                _optional_projection_rejections(payload, books_query=True)
            )
        except _CandidateLimit:
            self._session.mark_response_attempt("candidate_limit_exceeded")
            return result(ProviderStatus.CANDIDATE_LIMIT_EXCEEDED)
        except (
            ValueError,
            TypeError,
            UnicodeError,
            RecursionError,
            json.JSONDecodeError,
        ):
            self._session.mark_response_attempt("response_malformed")
            return result(ProviderStatus.MALFORMED)
        self._cover_descriptors = _kept_cover_descriptors(
            payload,
            self._name,
            ProviderQueryKind.WORK,
            candidates,
            books_query=True,
            wait=self._asset_wait,
        )
        return result(
            ProviderStatus.CANDIDATES if candidates else ProviderStatus.NO_MATCH,
            candidates,
        )

    def _observe_work_ladder(
        self, lookup: MetadataLookup, *, deadline: float | None
    ) -> ProviderObservation:
        """Walk a WORK lane's rungs until one finds books or fails."""
        if lookup.title is None or not lookup.authors:
            return ProviderObservation(
                self._name,
                ProviderStatus.INSUFFICIENT_INPUT,
                query_kind=lookup.kind,
            )
        last = ProviderObservation(
            self._name,
            ProviderStatus.NO_MATCH,
            query_kind=lookup.kind,
        )
        work_queries = work_query_ladder(
            lookup.title, lookup.authors, audiobook=lookup.audio is not None
        )
        if not work_queries:
            return ProviderObservation(
                self._name,
                ProviderStatus.INSUFFICIENT_INPUT,
                query_kind=lookup.kind,
            )
        for work_query in work_queries:
            last = self._observe_lookup(lookup, deadline=deadline, _shaped=work_query)
            if lookup.audio is not None:
                # The bounded book set is the complete work-only response;
                # neither overflow nor dissent authorizes a narrowing retry.
                return last
            if last.status is ProviderStatus.CANDIDATES:
                return last
            if last.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED:
                # The retry asks for the first stored author alone, so it
                # is not sent when that is the list the rung just sent
                # (#1380).
                if hardcover_query_spellings(work_query)[1] == (work_query.authors[0],):
                    return last
                return self._observe_lookup(
                    lookup,
                    deadline=deadline,
                    _shaped=narrowing_work_query(work_query),
                )
            if last.status is not ProviderStatus.NO_MATCH:
                return last
        return last

    def _audio_editions(
        self,
        observation: ProviderObservation,
        lookup: MetadataLookup,
        library_languages: tuple[str, ...],
        *,
        deadline: float | None,
    ) -> tuple[tuple[ProviderCandidate, ...], tuple[_ListedCover, ...]]:
        """Read the admitted books' audio editions that witness this recording.

        Only an audiobook WORK lane, or its companion ISBN lane (#1468), whose
        qualified answer admitted one or two Hardcover books asks, and only when the recording states one running
        time. An edition is kept when it credits a narrator and its runtime is
        inside the tight band of the recording's (#962, ADR-0089). Any failed
        or malformed page ends the fan-out with no editions: the admitted work
        stands, and a failed read is never a statement that no edition exists.
        Every returned row may also offer its square cover (#1380); a refused
        fan-out offers none.
        """
        local_runtime = local_claim_runtime_seconds(lookup.local_claims)
        books = tuple(
            candidate
            for candidate in observation.candidates
            if candidate.identity == candidate.work_identity
            and candidate.identity.startswith("hardcover-work-")
        )
        if (
            lookup.kind
            not in {
                ProviderQueryKind.WORK,
                ProviderQueryKind.ISBN,
                ProviderQueryKind.LINK,
                ProviderQueryKind.RECORD,
            }
            or lookup.audio is None
            or observation.status is not ProviderStatus.CANDIDATES
            or local_runtime is None
            or not books
            or len(books) > _EDITION_BOOKS
            or len(books) != len(observation.candidates)
        ):
            return (), ()
        editions: list[ProviderCandidate] = []
        covers: list[_ListedCover] = []
        for book in books:
            rows = self._edition_rows(
                int(book.identity.removeprefix("hardcover-work-")),
                operation="AudioEditions",
                query=_AUDIO_EDITIONS_QUERY,
                detail="audio-editions",
                keys=_AUDIO_EDITION_KEYS,
                deadline=deadline,
            )
            if not isinstance(rows, tuple):
                # More rows than the bounded pages hold is no fair sample,
                # and a witness over only the other book would judge a
                # recording this one may contradict.
                return (), ()
            for row in rows:
                edition = _audio_edition(
                    self._name, book.identity, row, lookup.local_claims, local_runtime
                )
                if edition is not None:
                    editions.append(edition)
                cover = _listed_edition_cover(
                    book.identity,
                    row,
                    audio=True,
                    library_languages=library_languages,
                    rejected=self._optional_rejections,
                )
                if cover is not None:
                    covers.append(cover)
        if len(editions) > MAX_AUDIO_EDITIONS:
            return (), ()
        return tuple(sorted(editions, key=lambda value: value.identity)), tuple(covers)

    def _edition_covers(
        self,
        observation: ProviderObservation,
        lookup: MetadataLookup,
        plan: MetadataDiscoveryPlan,
        fan_out: _EditionCoverFanOut,
        audio_covers: tuple[_ListedCover, ...],
        deadline: float | None,
    ) -> None:
        """Read the covers of the books a lane accepted (#1380, ADR-0056).

        An audiobook lane's audio-edition covers are kept only for the books
        its qualified answer still holds. An ebook ISBN or WORK lane whose
        qualified answer accepted Hardcover books asks for each book's edition
        list, when the library lists languages. Two books an observation, in
        lane order and then book id order, each once; a WORK-lane compilation
        is skipped. A failed or malformed page ends the fan-out as incomplete:
        books read before it keep their covers, and the lane keeps its status
        and candidates.
        """
        kept_books = {candidate.identity for candidate in observation.candidates}
        fan_out.covers.extend(
            cover for cover in audio_covers if cover.book_identity in kept_books
        )
        library_languages = plan.library_languages
        if (
            lookup.audio is not None
            or lookup.kind
            not in {
                ProviderQueryKind.ISBN,
                ProviderQueryKind.WORK,
                ProviderQueryKind.LINK,
                ProviderQueryKind.RECORD,
            }
            or observation.status is not ProviderStatus.CANDIDATES
            or not library_languages
            or fan_out.stopped
        ):
            return
        books = sorted(
            {
                int(candidate.work_identity.removeprefix("hardcover-work-"))
                for candidate in observation.candidates
                if _HARDCOVER_WORK.fullmatch(candidate.work_identity)
            }
            - self._compilation_books
            - set(fan_out.books)
        )
        for book_id in books:
            if len(fan_out.books) == _EDITION_BOOKS:
                fan_out.truncations.add(CoverTruncationReason.EDITION_LIMIT)
                return
            fan_out.books.append(book_id)
            rows = self._edition_rows(
                book_id,
                operation="EditionCovers",
                query=_EDITION_COVERS_QUERY,
                detail="editions",
                keys=_EDITION_COVER_KEYS,
                deadline=deadline,
            )
            if rows is _EditionStop.FULL:
                fan_out.truncations.add(CoverTruncationReason.EDITION_LIMIT)
                continue
            if rows is _EditionStop.FAILED:
                fan_out.truncations.add(CoverTruncationReason.EDITION_FETCH_INCOMPLETE)
                fan_out.stopped = True
                return
            for row in rows:
                cover = _listed_edition_cover(
                    f"hardcover-work-{book_id:010d}",
                    row,
                    audio=False,
                    library_languages=library_languages,
                    rejected=self._optional_rejections,
                )
                if cover is not None:
                    fan_out.covers.append(cover)

    def _edition_rows(
        self,
        book_id: int,
        *,
        operation: str,
        query: str,
        detail: str,
        keys: frozenset[str],
        deadline: float | None,
    ) -> tuple[dict[str, Any], ...] | _EditionStop:
        """Read one book's edition list in at most two pages of 100.

        A page shorter than 100 ends the list. Two full pages are `FULL`: no
        prefix is a fair sample. A failed or malformed page, a row naming
        another book, or an edition id repeated across the pages is `FAILED`.
        Each page is one ledger detail request.
        """
        rows: list[dict[str, Any]] = []
        attempts = self._session.attempt_count
        for page in range(_EDITION_PAGES):
            offset = page * _EDITION_PAGE

            def execute(offset: int = offset) -> _EditionPage:
                try:
                    payload = self._request(
                        {
                            "operationName": operation,
                            "query": query,
                            "variables": {"book": book_id, "offset": offset},
                        },
                        deadline=deadline,
                    )
                except ProviderFailure as error:
                    return _EditionPage((), error.status)
                try:
                    if _has_graphql_errors(payload):
                        self._session.mark_response_attempt("provider_declared_error")
                        return _EditionPage((), ProviderStatus.UNAVAILABLE)
                    return _EditionPage(
                        _parse_edition_rows(payload, book_id, keys), None
                    )
                except (
                    ValueError,
                    TypeError,
                    UnicodeError,
                    RecursionError,
                    json.JSONDecodeError,
                ):
                    self._session.mark_response_attempt("response_malformed")
                    return _EditionPage((), ProviderStatus.MALFORMED)

            value, _replayed = self._session.ledger.resolve_detail(
                f"{detail}/{book_id}/{offset}", execute=execute
            )
            if value.status is not None:
                return _EditionStop.FAILED
            rows.extend(value.rows)
            if len(value.rows) < _EDITION_PAGE:
                break
        else:
            return _EditionStop.FULL
        if len({row["id"] for row in rows}) != len(rows):
            # The list moved between the two requests. Each page read clean,
            # so neither is marked, but neither is kept for reuse either.
            self._session.refuse_answers_after(attempts)
            return _EditionStop.FAILED
        return tuple(rows)

    def owner_search(
        self, query: OwnerSearchQuery, *, deadline: float
    ) -> OwnerSearchAnswer:
        """One owner search with an unchanged document, one attempt (#1477 S8).

        A title search sends the books-first document with the first rung's
        title spellings and the owner's own author names; an ISBN search
        sends the edition document, whose books keep their constant limit of
        six (five cards and a sentinel). A book merged into another, whose
        `canonical_id` names a different book, is dropped.
        """
        session = self._session.owner_search(
            _DiscoveryRequestLedger("hardcover", HARDCOVER_SCHEMA_COMMIT)
        )

        def search() -> OwnerSearchAnswer:
            body: dict[str, object]
            if query.lane == "title_authors":
                ladder = work_query_ladder(query.title or "", query.authors)
                if not ladder:
                    return OwnerSearchAnswer()
                titles, _ = hardcover_query_spellings(ladder[0])
                body = {
                    "operationName": "BooksByTitleAuthor",
                    "query": _BOOKS_QUERY,
                    "variables": {
                        "titles": list(titles),
                        "authors": [
                            without_spelling_marks(value) for value in query.authors
                        ],
                    },
                }
            else:
                body = {
                    "operationName": "MetadataEvidenceByIsbn",
                    "query": _ISBN_QUERY,
                    "variables": {"isbns": [query.isbn]},
                }
            if len(canonical_json(body).encode()) > _MAX_REQUEST_BODY_BYTES:
                return owner_search_failure("query_limit_exceeded", "")
            # The search service's one wait reserved the document's price
            # (HardcoverPacer.owner_search_cost).
            payload = self._request(body, deadline=deadline, session=session)
            if _has_graphql_errors(payload):
                raise ProviderFailure(ProviderStatus.UNAVAILABLE)
            return _owner_search_answer(self._name, payload, query.isbn)

        return run_owner_search(session, search)

    def _schema_diagnostics(self) -> tuple[FailureDiagnostic, ...]:
        count = min(
            MAX_DIAGNOSTIC_COUNT,
            self._schema_rejections + self._optional_rejections.count,
        )
        return (
            ()
            if not count
            else (
                FailureDiagnostic(
                    FailureCategory.SCHEMA_CONSTRUCTION,
                    FailureComponent.PROVIDER,
                    FailureStage.SCHEMA,
                    count=count,
                ),
            )
        )

    def _request(
        self,
        body: dict[str, object],
        *,
        deadline: float | None,
        query_retry: bool = False,
        session: BoundedProviderSession | None = None,
    ) -> bytes:
        return (session or self._session).request(
            HARDCOVER_URL,
            method="POST",
            content=canonical_json(body).encode(),
            pacing_cost=_PACING_COST[cast(str, body["query"])],
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
            },
            deadline=deadline,
            query_retry=query_retry,
            classify=self._classify,
            read=_raw,
        )

    def _classify(self, facts: ProviderResponseFacts) -> ProviderFailure:
        failure = _classify(facts)
        hold_spent_quota(self._pacer, failure)
        return failure


def _classify(facts: ProviderResponseFacts) -> ProviderFailure:
    """Map Hardcover's non-success statuses; the session owns 503."""
    if facts.status_code == 401:
        return ProviderFailure(ProviderStatus.AUTHENTICATION, category="http_401")
    if facts.status_code == 403:
        return ProviderFailure(ProviderStatus.AUTHORIZATION, category="http_403")
    if facts.status_code == 429:
        throttle = _hardcover_throttle(facts.headers, now=facts.now)
        if throttle is None:
            # A generic 429 is retried only within a minute; a longer
            # `Retry-After` ends the request and is recorded for recovery.
            delay = retry_after_seconds(facts.headers.get("retry-after"), now=facts.now)
            return ProviderFailure(
                ProviderStatus.RATE_LIMITED,
                category="http_429",
                retryable=delay is not None and delay <= IN_REQUEST_RETRY_AFTER_SECONDS,
                retry_after=delay,
            )
        category, delay = throttle
        return ProviderFailure(
            ProviderStatus.RATE_LIMITED,
            category=category,
            retryable=delay is not None,
            retry_after=delay,
        )
    if facts.status_code in {500, 502, 504}:
        return ProviderFailure(
            ProviderStatus.UNAVAILABLE,
            category=f"http_{facts.status_code}",
            retryable=True,
        )
    return ProviderFailure(ProviderStatus.UNAVAILABLE, category="http_other")


@dataclass(frozen=True, slots=True)
class _EditionPage:
    rows: tuple[dict[str, Any], ...]
    status: ProviderStatus | None


class _EditionStop(Enum):
    """Why one book's edition list was not read to its end."""

    FULL = "full"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class _ListedCover:
    """One edition row that passed the stated-size, shape and language filter.

    The stated size orders the edition covers and is never persisted.
    """

    book_identity: str
    edition_id: int
    url: str
    width: int
    height: int
    language: str


@dataclass(slots=True)
class _EditionCoverFanOut:
    """One observation's edition covers, gathered across its lanes (#1380)."""

    books: list[int] = field(default_factory=list)
    covers: list[_ListedCover] = field(default_factory=list)
    truncations: set[CoverTruncationReason] = field(default_factory=set)
    stopped: bool = False


def _parse_edition_rows(
    payload: bytes, book_id: int, keys: frozenset[str]
) -> tuple[dict[str, Any], ...]:
    """Read one page of a book's editions, refusing any foreign row."""
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    data = _closed(_closed(source, {"data"})["data"], {"editions"})
    rows, overflow = _bounded_list(data["editions"], _EDITION_PAGE, set(keys))
    if overflow:
        raise ValueError("provider editions overflow")
    for row in rows:
        _identifier(row["id"])
        if _identifier(row["book_id"]) != book_id:
            raise ValueError("provider edition names another book")
    return tuple(rows)


def _listed_edition_cover(
    book_identity: str,
    row: dict[str, Any],
    *,
    audio: bool,
    library_languages: tuple[str, ...],
    rejected: _OptionalRejections,
) -> _ListedCover | None:
    """One edition row's cover, or ``None``, decided before any descriptor.

    The cover must be on the asset host, state an exact integer size inside
    the decoded artifact's bounds with a short side of at least the election
    floor, have its medium's shape (an ebook portrait, height 1.2 to 2 times
    the width; an audiobook square, long side at most 1.05 times the short),
    and state a language in the class of one of the library's. An off-host or
    malformed image is counted as an optional rejection.
    """
    image = _optional_closed(row["image"], {"url", "width", "height"}, rejected)
    language = _optional_closed(row["language"], {"code2", "code3"}, rejected)
    if image is None or language is None:
        return None
    url, _state = _cover_url_text(image["url"], rejected)
    width, height = image["width"], image["height"]
    if (
        url is None
        or type(width) is not int
        or type(height) is not int
        or not 1 <= width <= _MAX_STATED_EDGE
        or not 1 <= height <= _MAX_STATED_EDGE
        or width * height > _MAX_STATED_PIXELS
        or min(width, height) < COVER_FLOOR_SHORT_EDGE
        or (
            100 * max(width, height) > 105 * min(width, height)
            if audio
            else not 6 * width <= 5 * height <= 10 * width
        )
    ):
        return None
    stated = _stated_language(language)
    if stated is None or not any(
        language_outcomes_compatible(stated, value) for value in library_languages
    ):
        return None
    return _ListedCover(book_identity, row["id"], url, width, height, stated)


def _stated_language(language: dict[str, Any]) -> str | None:
    """An edition's language: its `code2`, else its `code3`."""
    for key in ("code2", "code3"):
        try:
            return _text(language.get(key), MAX_SCALAR_CHARACTERS)
        except ValueError:
            continue
    return None


def _listed_edition_descriptors(
    provider: str,
    fan_out: _EditionCoverFanOut,
    built: tuple[ProviderCoverDescriptor, ...],
    wait: Callable[[float | None], bool] | None,
) -> tuple[ProviderCoverDescriptor, ...]:
    """The observation's listed-edition descriptors and its truncation rows.

    A cover whose URL another Hardcover descriptor already holds is skipped,
    and identical URLs keep the lowest edition id. The rest are ordered by
    stated short side, then stated area, both descending, then edition id;
    that order rides to the observer and is never persisted.
    """
    taken = {value.url for value in built if value.url is not None}
    by_url: dict[str, _ListedCover] = {}
    for cover in sorted(fan_out.covers, key=lambda value: value.edition_id):
        if cover.url not in taken:
            by_url.setdefault(cover.url, cover)
    ordered = sorted(
        by_url.values(),
        key=lambda value: (
            -min(value.width, value.height),
            -value.width * value.height,
            value.edition_id,
        ),
    )
    listed = tuple(
        ProviderCoverDescriptor(
            provider,
            CoverSourceKind.HARDCOVER,
            cover_source_id(
                CoverSourceKind.HARDCOVER, f"{provider}:listed:{cover.edition_id}"
            ),
            cover.url,
            CoverProvenance(
                provider,
                CoverDesignation.LISTED_EDITION,
                cover.book_identity,
                f"hardcover-edition-{cover.edition_id:010d}",
                (CoverContext(CoverContextField.LANGUAGE, cover.language),),
            ),
            wait=wait,
            redirects=CoverRedirects.NONE,
            order=index,
        )
        for index, cover in enumerate(ordered)
    )
    truncations = tuple(
        ProviderCoverDescriptor(
            provider,
            CoverSourceKind.HARDCOVER,
            cover_source_id(
                CoverSourceKind.HARDCOVER, f"truncation:{provider}:{reason.value}"
            ),
            None,
            CoverProvenance(
                provider, CoverDesignation.TRUNCATION, truncation_reason=reason
            ),
            terminal_state=CoverSourceState.TRUNCATED,
        )
        for reason in sorted(fan_out.truncations, key=lambda value: value.value)
    )
    return (*listed, *truncations)


def _audio_edition(
    provider: str,
    work_identity: str,
    row: dict[str, Any],
    local: tuple[LocalClaim, ...],
    local_runtime: int,
) -> ProviderCandidate | None:
    """One audio edition that witnesses the recording, or ``None``.

    It needs a stated runtime inside the tight band of the recording's and at
    least one valid narrator credit. Only its ASIN, runtime and narrators are
    kept; nothing else of the row is read.
    """
    seconds = row["audio_seconds"]
    if (
        type(seconds) is not int
        or isinstance(seconds, bool)
        or not 1 <= seconds <= _MAX_AUDIO_SECONDS
        or abs(seconds - local_runtime) > RUNTIME_BAND_TIGHT_SECONDS
    ):
        return None
    identity = f"hardcover-edition-{row['id']:010d}"
    claims: list[ProviderClaim] = []
    # An audio edition's ASIN may be ISBN-shaped: Audible gives some of its own
    # productions an ISBN-10 as their ASIN, which the work-level rule refuses.
    asin = canonical_asin(row["asin"])
    if asin is not None:
        fields: dict[str, Any] = {
            "provider": provider,
            "candidate": identity,
            "kind": ClaimKind.ASIN,
            "value": asin,
            "state": FieldState.VALID,
            "scope": ClaimScope.EDITION,
            "applicability": "not_applicable",
            "raw_order": len(claims),
        }
        bare = ProviderClaim.create(**fields)
        claims.append(
            ProviderClaim.create(**fields, links=comparison_links(bare, local))
        )
    claims.append(
        _claim(
            provider,
            identity,
            ClaimKind.DURATION,
            f"{seconds}.000",
            ClaimScope.EDITION,
            "not_applicable",
            None,
            local,
            len(claims),
        )
    )
    contributions, overflow, _invalid = _optional_bounded_list(
        row["contributions"], MAX_CONTRIBUTIONS, {"id", "contribution", "author"}
    )
    narrators: list[str] = []
    for item in () if overflow else contributions:
        try:
            role = _role(item["contribution"]).casefold()
        except (EvidenceValueError, TypeError):
            continue
        author = _optional_mapping(item["author"])
        if role != "narrator" or author is None:
            continue
        state, name = _field(ClaimKind.CONTRIBUTOR, author.get("name"))
        if state is FieldState.VALID and name is not None and name not in narrators:
            narrators.append(name)
    if not narrators:
        return None
    for name in narrators:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.CONTRIBUTOR,
                name,
                ClaimScope.WORK,
                "not_applicable",
                "narrator",
                local,
                len(claims),
            )
        )
    return finalize_candidate_comparisons(
        ProviderCandidate(identity, work_identity, tuple(claims)), local, provider
    )


def _raw(payload: bytes) -> bytes:
    """Hand the success body to the GraphQL envelope parser unread."""
    return payload


def _hardcover_throttle(
    headers: httpx.Headers, *, now: float
) -> tuple[str, int] | None:
    standing = headers.get("ratelimit")
    if standing is not None:
        entries = _rate_limit_standing(standing)
        if entries is None or "daily" not in entries:
            return None
        daily = entries["daily"]
        if daily["r"] == 0 and 1 <= daily["t"] <= 86_400:
            return "quota_exhausted", daily["t"]
        # Hardcover leaves the plan's own entry out only once the day is spent.
        rate = entries.get("rate")
        if rate is None:
            return None
        if daily["r"] > 0 and rate["r"] == 0 and 1 <= rate["t"] <= 60:
            return "burst_throttled", rate["t"]
        return None
    daily_remaining = _decimal_header(headers.get("x-ratelimit-daily-remaining"))
    rate_remaining = _decimal_header(headers.get("x-ratelimit-remaining"))
    if daily_remaining is None or rate_remaining is None:
        return None
    if daily_remaining == 0:
        delay = _reset_delay(headers.get("x-ratelimit-daily-reset"), now=now)
        return (
            ("quota_exhausted", delay)
            if delay is not None and delay <= 86_400
            else None
        )
    if rate_remaining == 0:
        delay = _reset_delay(headers.get("x-ratelimit-reset"), now=now)
        return ("burst_throttled", delay) if delay is not None and delay <= 60 else None
    return None


def _rate_limit_standing(value: str) -> dict[str, dict[str, int]] | None:
    if type(value) is not str or not 1 <= len(value) <= 512:
        return None
    result: dict[str, dict[str, int]] = {}
    for index, raw_entry in enumerate(value.split(",")):
        parts = tuple(part.strip() for part in raw_entry.split(";"))
        if (
            len(parts) != 3
            or len(parts[0]) < 3
            or parts[0][0] != '"'
            or parts[0][-1] != '"'
        ):
            return None
        label = parts[0][1:-1]
        attributes: dict[str, int] = {}
        for part in parts[1:]:
            key, separator, raw = part.partition("=")
            parsed = _decimal_header(raw)
            if separator != "=" or key not in {"r", "t"} or parsed is None:
                return None
            attributes[key] = parsed
        if set(attributes) != {"r", "t"}:
            return None
        key = "daily" if label == "daily" else "rate" if index == 0 else ""
        if not key or key in result:
            return None
        result[key] = attributes
    return result


def _decimal_header(value: str | None) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if not 1 <= len(stripped) <= 16 or not stripped.isascii() or not stripped.isdigit():
        return None
    parsed = int(stripped)
    return parsed if parsed <= 2_147_483_647 else None


def _reset_delay(value: str | None, *, now: float) -> int | None:
    reset = _decimal_header(value)
    if (
        reset is None
        or type(now) not in {int, float}
        or isinstance(now, bool)
        or not math.isfinite(now)
        or reset <= now
    ):
        return None
    return math.ceil(reset - now)


def _has_graphql_errors(payload: bytes) -> bool:
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    if type(source) is not dict:
        raise ValueError("provider envelope invalid")
    if "errors" not in source:
        _closed(source, {"data"})
        return False
    root = _closed(
        source,
        {"data", "errors"} if "data" in source else {"errors"},
    )
    errors = root["errors"]
    if type(errors) is not list or not errors or len(errors) > MAX_GRAPHQL_ERRORS:
        raise ValueError("provider errors invalid")
    for value in errors:
        error = _closed_subset(
            value,
            {"message"},
            {"message", "locations", "path", "extensions"},
        )
        _text(error["message"], MAX_GRAPHQL_ERROR_MESSAGE_CHARACTERS)
        if "locations" in error:
            locations = error["locations"]
            if type(locations) is not list or len(locations) > MAX_GRAPHQL_ERRORS:
                raise ValueError("provider error locations invalid")
            for raw_location in locations:
                location = _closed(raw_location, {"line", "column"})
                for coordinate in location.values():
                    if (
                        type(coordinate) is not int
                        or isinstance(coordinate, bool)
                        or not 0 < coordinate <= 2_147_483_647
                    ):
                        raise ValueError("provider error location invalid")
        if "path" in error:
            path = error["path"]
            if type(path) is not list or len(path) > 32:
                raise ValueError("provider error path invalid")
            for segment in path:
                if type(segment) is str:
                    _text(segment, MAX_SCALAR_CHARACTERS)
                elif (
                    type(segment) is not int
                    or isinstance(segment, bool)
                    or not 0 <= segment <= 2_147_483_647
                ):
                    raise ValueError("provider error path segment invalid")
        if "extensions" in error:
            extensions = error["extensions"]
            if type(extensions) is not dict or len(extensions) > 8:
                raise ValueError("provider error extensions invalid")
            for key, extension in extensions.items():
                _text(key, 64)
                if type(extension) is str:
                    _text(extension, MAX_SCALAR_CHARACTERS)
                elif extension is not None and type(extension) not in {
                    int,
                    bool,
                }:
                    raise ValueError("provider error extension invalid")
    return True


def _companion_isbn_answer(
    observation: ProviderObservation,
    audio_editions: tuple[ProviderCandidate, ...],
    lookup: MetadataLookup,
) -> tuple[ProviderObservation, tuple[ProviderCandidate, ...]]:
    """Keep only the companion ISBN's books that are this work (#1468)."""
    if observation.status is not ProviderStatus.CANDIDATES:
        return observation, ()
    kept = companion_isbn_books(
        observation.candidates,
        audio_editions,
        lookup.work_title,
        lookup.work_authors,
    )
    works = {candidate.identity for candidate in kept}
    editions = tuple(
        edition for edition in audio_editions if edition.work_identity in works
    )
    if not kept:
        return (
            replace(
                observation,
                status=ProviderStatus.NO_MATCH,
                candidates=(),
            ),
            (),
        )
    return replace(observation, candidates=kept), editions


def _kept_cover_descriptors(
    payload: bytes,
    provider: str,
    kind: ProviderQueryKind,
    candidates: tuple[ProviderCandidate, ...],
    *,
    books_query: bool,
    wait: Callable[[float | None], bool] | None,
) -> tuple[ProviderCoverDescriptor, ...]:
    """An answer's cover descriptors; a book the collapse removed brings none."""
    try:
        kept = {candidate.work_identity for candidate in candidates}
        return tuple(
            descriptor
            for descriptor in _parse_cover_descriptors(
                payload, provider, kind, books_query=books_query, wait=wait
            )
            if not books_query
            or (
                descriptor.provenance is not None
                and descriptor.provenance.work_identity in kept
            )
        )
    except (
        ValueError,
        TypeError,
        UnicodeError,
        RecursionError,
        json.JSONDecodeError,
    ):
        return ()


def _owner_search_answer(
    provider: str, payload: bytes, isbn: str | None
) -> OwnerSearchAnswer:
    """An owner search's books as cards, each named by its book id (S9).

    Each book is read alone, as a books-first search reads one, so a
    malformed book is dropped and counted rather than failing the answer.
    An ISBN search's cards state that ISBN as their edition, and a book
    whose edition of that ISBN the answer lists is projected as that
    edition: its title, publisher, language and cover, joined to the book
    whose id the work-scope link records.
    """
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    books_query = isbn is None
    data = _closed(
        _closed(source, {"data"})["data"],
        {"books", "tags"} if books_query else {"editions", "books", "tags"},
    )
    rejected = _OptionalRejections()
    tags = _index_tags(
        data["tags"], _MAX_BOOK_TAG_ROWS if books_query else _MAX_TAG_ROWS, rejected
    )
    keys = _book_keys(books_query)
    editions = {} if isbn is None else _owner_isbn_editions(data["editions"], isbn)

    def project(raw: object) -> OwnerSearchRecord | None:
        indexed = _index_books([raw], tags, keys, rejected, books_query=books_query)
        ((book_id, book),) = indexed.items()
        canonical = book.get("canonical_id")
        if canonical is not None and canonical != book_id:
            return None
        edition = editions.get(book_id)
        if edition is None:
            (candidate,) = _book_candidates(provider, indexed, (), rejected, False)
            url, _ = _cover_url(book["image"])
        else:
            candidate = _owner_edition_candidate(provider, edition, book, rejected)
            url, _ = _cover_url(edition["image"])
            if url is None:
                url, _ = _cover_url(book["image"])
        return OwnerSearchRecord(
            candidate,
            str(book_id),
            isbn,
            compilation=book.get("compilation") is True,
            cover=None if url is None else OwnerSearchCover(url),
        )

    return owner_search_page(
        data["books"],
        project,
        page=OWNER_SEARCH_PAGE if books_query else MAX_CANDIDATES,
    )


def _owner_isbn_editions(rows: object, isbn: str) -> dict[int, dict[str, Any]]:
    """Each book's first listed edition of the searched ISBN, by book id.

    The edition rows are the answer's own anchors: a row without an edition
    and book id makes the answer unreadable, as it does the metadata lane.
    """
    if type(rows) is not list or len(rows) > MAX_CANDIDATES + 1:
        raise ValueError("provider rows invalid")
    family = isbn_family(isbn)
    found: dict[int, dict[str, Any]] = {}
    for value in rows:
        if type(value) is dict and "image" not in value:
            value = {**value, "image": None}
        row = _anchored_projection(value, {"id", "book_id"}, set(_EDITION_ROW_KEYS))
        row = {key: row.get(key) for key in _EDITION_ROW_KEYS}
        edition_id, book_id = _identifier(row["id"]), _identifier(row["book_id"])
        row["id"] = edition_id
        if family is None or book_id in found:
            continue
        if family in {
            isbn_family(row[key])
            for key in ("isbn_13", "isbn_10")
            if type(row[key]) is str
        }:
            found[book_id] = row
    return found


def _owner_edition_candidate(
    provider: str,
    row: dict[str, Any],
    book: dict[str, Any],
    rejected: _OptionalRejections,
) -> ProviderCandidate:
    """One ISBN card's candidate: the edition's claims, then its book's."""
    book_id = _identifier(book["id"])
    identity = f"hardcover-edition-{row['id']:010d}"
    claims = _edition_claims(provider, identity, row, (), rejected)
    bindings: list[ProviderIdentityBinding] = []
    claims.extend(
        _work_claims(provider, identity, book, (), len(claims), rejected, bindings)
    )
    return finalize_candidate_comparisons(
        ProviderCandidate(
            identity,
            f"hardcover-work-{book_id:010d}",
            tuple(claims),
            _work_evidence(book),
            tuple(
                sorted(
                    bindings,
                    key=lambda value: (
                        value.scope.value,
                        value.role or "",
                        value.source_ordinal,
                        value.identity,
                        value.claim_reference,
                    ),
                )
            ),
        ),
        (),
        provider,
    )


def _linked_book_canonical(payload: bytes, book: int) -> int | None:
    """The book a by-id answer names: itself, the book it was merged into,
    or `None` when there is no such book (#1477)."""
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    data = _closed(_closed(source, {"data"})["data"], {"books", "tags"})
    books = data["books"]
    if type(books) is not list or len(books) > 1:
        raise ValueError("linked book answer is malformed")
    if not books:
        return None
    row = books[0]
    if type(row) is not dict or _identifier(row.get("id")) != book:
        raise ValueError("linked book answer names another book")
    canonical = row.get("canonical_id")
    return book if canonical is None else _identifier(canonical)


def _compilation_book_ids(payload: bytes) -> frozenset[int]:
    """The books a books-first answer marks as compilations (#1380).

    `_parse_candidates` has already read this answer, so its books are
    objects with valid ids; only `compilation: true` marks one.
    """
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    return frozenset(
        book["id"]
        for book in source["data"]["books"]
        if book.get("compilation") is True
    )


def _parse_candidates(
    payload: bytes,
    provider: str,
    local_claims: tuple[LocalClaim, ...],
    rejected: _OptionalRejections | None = None,
    *,
    work_only: bool = False,
    required_family: str | None = None,
    books_query: bool = False,
    first_publication: bool = True,
    admits: Callable[[ProviderCandidate], bool] | None = None,
) -> tuple[ProviderCandidate, ...]:
    """Parse one answer into its candidates.

    `books_query` is the books-first WORK search (#1380): the answer holds
    books alone, ten and a sentinel at most, and a book whose `canonical_id`
    names another book of the answer that `admits` accepts is removed before
    the five-book limit applies. `first_publication` adds a work's first
    publication date, which only an audiobook's book states (#1642).
    """
    rejected = rejected or _OptionalRejections()
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    root = _closed(source, {"data"})
    if books_query:
        data = _closed(root["data"], {"books", "tags"})
        rows, books, tags = [], data["books"], data["tags"]
    else:
        data = _closed(root["data"], {"editions", "books", "tags"})
        rows, books, tags = data["editions"], data["books"], data["tags"]
    if type(rows) is not list or type(books) is not list:
        raise ValueError("provider rows invalid")
    if books_query and len(books) > _BOOKS_LIMIT:
        raise ValueError("provider rows invalid")
    if len(rows) > MAX_CANDIDATES + int(work_only) or len(books) >= (
        _BOOKS_LIMIT if books_query else MAX_CANDIDATES + 1
    ):
        raise _CandidateLimit
    indexed = _index_books(
        books,
        _index_tags(
            tags, _MAX_BOOK_TAG_ROWS if books_query else _MAX_TAG_ROWS, rejected
        ),
        _book_keys(books_query),
        rejected,
        books_query=books_query,
    )
    candidates: list[ProviderCandidate] = []
    used: set[int] = set()
    diagnosed_works: set[int] = set()
    edition_ids: set[int] = set()
    for row_value in rows:
        if type(row_value) is dict and "image" not in row_value:
            row_value = {**row_value, "image": None}
        row = _anchored_projection(
            row_value,
            {"id", "book_id"},
            {
                "id",
                "book_id",
                "isbn_10",
                "isbn_13",
                "asin",
                "title",
                "subtitle",
                "release_date",
                "image",
                "publisher",
                "language",
                "contributions",
            },
        )
        row = {
            key: row.get(key)
            for key in {
                "id",
                "book_id",
                "isbn_10",
                "isbn_13",
                "asin",
                "title",
                "subtitle",
                "release_date",
                "image",
                "publisher",
                "language",
                "contributions",
            }
        }
        edition_id, book_id = _identifier(row["id"]), _identifier(row["book_id"])
        if book_id not in indexed:
            raise ValueError("provider unreferenced work")
        if edition_id in edition_ids:
            raise ValueError("provider edition identity duplicated")
        edition_ids.add(edition_id)
        used.add(book_id)
        # An audiobook's companion ISBN lane keeps only the books (#1468), so
        # each edition row is checked here for the family it was asked for,
        # since no edition candidate is left to check it afterwards.
        if required_family is not None and required_family not in {
            family
            for key in ("isbn_13", "isbn_10")
            if type(row[key]) is str and (family := isbn_family(row[key])) is not None
        }:
            raise ValueError("provider edition family invalid")
        if work_only:
            continue
        _cover_url(row["image"], rejected)
        publisher = _optional_mapping(row["publisher"])
        if publisher is not None and publisher.get("parent_id") is not None:
            try:
                _identifier(publisher["parent_id"])
            except ValueError:
                rejected.reject()
        identity = f"hardcover-edition-{edition_id:010d}"
        work_identity = f"hardcover-work-{book_id:010d}"
        claims = _edition_claims(
            provider,
            identity,
            row,
            local_claims,
            rejected,
        )
        identity_bindings: list[ProviderIdentityBinding] = []
        work_rejections = rejected if book_id not in diagnosed_works else None
        claims.extend(
            _work_claims(
                provider,
                identity,
                indexed[book_id],
                local_claims,
                len(claims),
                work_rejections,
                identity_bindings,
            )
        )
        diagnosed_works.add(book_id)
        candidates.append(
            finalize_candidate_comparisons(
                ProviderCandidate(
                    identity,
                    work_identity,
                    tuple(claims),
                    _work_evidence(indexed[book_id]),
                    tuple(
                        sorted(
                            identity_bindings,
                            key=lambda value: (
                                value.scope.value,
                                value.role or "",
                                value.source_ordinal,
                                value.identity,
                                value.claim_reference,
                            ),
                        )
                    ),
                ),
                local_claims,
                provider,
            )
        )
    if work_only:
        candidates.extend(
            _book_candidates(
                provider, indexed, local_claims, rejected, first_publication
            )
        )
    # Every book must be joined by an edition row, except an audiobook WORK
    # lane's, which keeps books alone; the companion ISBN lane keeps only
    # books its ISBN's edition rows name (#1468).
    if ((not work_only or required_family is not None) and used != set(indexed)) or len(
        {candidate.identity for candidate in candidates}
    ) != len(candidates):
        raise ValueError("provider join invalid")
    if books_query:
        by_identity = {candidate.identity: candidate for candidate in candidates}
        candidates = _collapse_canonical_books(
            {
                book_id: (
                    book["canonical_id"],
                    by_identity[f"hardcover-work-{book_id:010d}"],
                )
                for book_id, book in indexed.items()
            },
            admits or (lambda _candidate: False),
        )
        if len(candidates) > MAX_CANDIDATES:
            raise _CandidateLimit
    return tuple(sorted(candidates, key=lambda candidate: candidate.identity))


def _index_tags(
    tags: object, tag_rows: int, rejected: _OptionalRejections
) -> tuple[dict[int, dict[str, Any]], bool, bool]:
    """Index an answer's taxonomy rows, with whether it is missing or oversized."""
    # Tags are optional enrichment.  A broken taxonomy row or link must not
    # invalidate the edition/work identity and independently valid fields.
    taxonomy_unavailable = False
    taxonomy_oversized = False
    indexed_tags: dict[int, dict[str, Any]] = {}
    ambiguous_tag_ids: set[int] = set()
    if type(tags) is not list:
        taxonomy_unavailable = True
        rejected.reject()
    elif len(tags) > tag_rows:
        taxonomy_oversized = True
        rejected.reject()
    else:
        for raw_tag in tags:
            try:
                tag_id = _identifier(
                    raw_tag.get("id") if type(raw_tag) is dict else None
                )
            except (TypeError, ValueError):
                rejected.reject()
                continue
            try:
                if tag_id in indexed_tags or tag_id in ambiguous_tag_ids:
                    indexed_tags.pop(tag_id, None)
                    ambiguous_tag_ids.add(tag_id)
                    raise ValueError("duplicate tag")
                tag = _closed(raw_tag, {"id", "tag", "tag_category"})
                _text(tag["tag"], MAX_SCALAR_CHARACTERS)
                category = _closed(
                    tag["tag_category"],
                    {"id", "category"},
                )
                _identifier(category["id"])
                _text(category["category"], MAX_SCALAR_CHARACTERS)
            except (TypeError, ValueError):
                indexed_tags.pop(tag_id, None)
                ambiguous_tag_ids.add(tag_id)
                rejected.reject()
                continue
            indexed_tags[tag_id] = tag
    return indexed_tags, taxonomy_unavailable, taxonomy_oversized


def _index_books(
    books: list[Any],
    taxonomy: tuple[dict[int, dict[str, Any]], bool, bool],
    work_keys: set[str],
    rejected: _OptionalRejections,
    *,
    books_query: bool,
) -> dict[int, dict[str, Any]]:
    """Index an answer's books by id, each joined to its own taxonomy."""
    indexed_tags, taxonomy_unavailable, taxonomy_oversized = taxonomy
    indexed: dict[int, dict[str, Any]] = {}
    for raw_book in books:
        # Only the work identity is part of the anchor.  Every other work
        # member is independently projected below.
        book = _anchored_projection(raw_book, {"id"}, work_keys)
        book = {key: book.get(key) for key in work_keys}
        raw_taggings = book["taggings"]
        taggings: list[dict[str, Any]] = []
        book_taxonomy_issue = taxonomy_unavailable
        book_taxonomy_oversized = taxonomy_oversized
        if type(raw_taggings) is not list:
            book_taxonomy_issue = True
            rejected.reject()
        elif len(raw_taggings) > MAX_TAGS:
            book_taxonomy_oversized = True
            rejected.reject()
        else:
            for raw_tagging in raw_taggings:
                try:
                    tagging = _closed(raw_tagging, {"id", "tag_id"})
                    _identifier(tagging["id"])
                    tag_id = _identifier(tagging["tag_id"])
                    tag = indexed_tags[tag_id]
                except (KeyError, TypeError, ValueError):
                    book_taxonomy_issue = True
                    rejected.reject()
                    continue
                taggings.append({"id": tagging["id"], "tag": tag})
        book = {
            **book,
            "taggings": taggings,
            "_taxonomy_issue": book_taxonomy_issue,
            "_taxonomy_oversized": book_taxonomy_oversized,
        }
        book_id = _identifier(book["id"])
        if book_id in indexed:
            raise ValueError("provider work invalid")
        # These optional values are otherwise consumed only by neutral
        # evidence and cover projections. Diagnose them here, once for the
        # source work, rather than once for every joined edition/projection.
        _field(ClaimKind.PUBLICATION_DATE, book["release_date"], rejected)
        _cover_url(book["image"], rejected)
        if books_query:
            book["canonical_id"] = _canonical_book(book["canonical_id"], rejected)
            if (
                book["compilation"] is not None
                and type(book["compilation"]) is not bool
            ):
                rejected.reject()
        indexed[book_id] = book
    if len(indexed) != len(books):
        raise ValueError("provider work invalid")
    return indexed


def _book_candidates(
    provider: str,
    indexed: dict[int, dict[str, Any]],
    local_claims: tuple[LocalClaim, ...],
    rejected: _OptionalRejections,
    first_publication: bool,
) -> list[ProviderCandidate]:
    """One work candidate per book, for a lane that keeps books alone."""
    candidates: list[ProviderCandidate] = []
    for book_id, book in sorted(indexed.items()):
        identity = f"hardcover-work-{book_id:010d}"
        bindings: list[ProviderIdentityBinding] = []
        claims = _work_claims(
            provider, identity, book, local_claims, 0, rejected, bindings
        )
        publication = (
            _work_first_publication_claim(
                provider, identity, book["release_date"], len(claims)
            )
            if first_publication
            else None
        )
        if publication is not None:
            claims.append(publication)
        candidates.append(
            finalize_candidate_comparisons(
                ProviderCandidate(
                    identity,
                    identity,
                    tuple(claims),
                    _work_evidence(book),
                    tuple(
                        sorted(
                            bindings,
                            key=lambda b: (
                                b.scope.value,
                                b.role or "",
                                b.source_ordinal,
                                b.identity,
                                b.claim_reference,
                            ),
                        )
                    ),
                ),
                local_claims,
                provider,
            )
        )
    return candidates


def _book_keys(books_query: bool) -> set[str]:
    keys = {
        "id",
        "title",
        "description",
        "release_date",
        "image",
        "contributions",
        "book_series",
        "taggings",
        "users_count",
        "genre_votes",
    }
    return keys | {"canonical_id", "compilation"} if books_query else keys


def _canonical_book(value: object, rejected: _OptionalRejections) -> int | None:
    """Read a book's `canonical_id`; a malformed one points nowhere."""
    if value is None:
        return None
    try:
        return _identifier(value)
    except ValueError:
        rejected.reject()
        return None


def _collapse_canonical_books(
    books: dict[int, tuple[int | None, ProviderCandidate]],
    admits: Callable[[ProviderCandidate], bool],
) -> list[ProviderCandidate]:
    """Remove each book that is a duplicate of another book in the same answer.

    A book whose `canonical_id` names another book of this answer is removed
    only when that book has no `canonical_id` of its own and `admits` accepts
    it on its own title and authors. One hop, inside the answer: a
    self-reference, a cycle, a chain, a book outside the answer or one that is
    refused leaves the duplicate standing as itself. Nothing is ever fetched,
    and the book that stays keeps only its own values (#1380, ADR-0056).
    """
    return [
        candidate
        for book_id, (canonical, candidate) in sorted(books.items())
        if canonical is None
        or canonical == book_id
        or canonical not in books
        or books[canonical][0] is not None
        or not admits(books[canonical][1])
    ]


def _release_precision(lexical: str) -> DatePrecision:
    """The precision a release date states: January 1 states its year alone.

    Hardcover gives only full dates and mostly uses January 1 where the month
    and day are unknown (#2218).
    """
    normalized, precision = normalize_date_value(lexical)
    if precision is DatePrecision.DAY and normalized.endswith("-01-01"):
        return DatePrecision.YEAR
    return precision


def _release_context(value: object) -> CoverContext:
    """A cover's release date at the precision it states."""
    lexical = _text(value, MAX_SCALAR_CHARACTERS)
    if _release_precision(lexical) is DatePrecision.YEAR:
        lexical = lexical[:4]
    return CoverContext(CoverContextField.PUBLICATION_DATE, lexical)


def _work_first_publication_claim(
    provider: str, identity: str, value: object, raw_order: int
) -> ProviderClaim | None:
    """State an audiobook work's first publication from the book's release date.

    Only an audiobook's work candidate states it, at the precision the date
    states (#1642, #2218, ADR-0061 clause 9); an ebook's book keeps the claims its
    edition rows carried before books-first search (#1380). It comes last, after every claim the work already
    stated, so no earlier claim changes its place.
    """
    if value is None:
        return None
    fields: dict[str, Any] = {
        "provider": provider,
        "candidate": identity,
        "kind": ClaimKind.PUBLICATION_DATE,
        "scope": ClaimScope.WORK,
        "applicability": "not_applicable",
        "raw_order": raw_order,
        "date_event": DateEvent.WORK_FIRST_PUBLICATION,
        "date_confidence": DateLinkConfidence.EXPLICIT,
    }
    try:
        date, _ = normalize_date_value(_text(value, MAX_SCALAR_CHARACTERS))
    except ValueError:
        return ProviderClaim.create(**fields, value=None, state=FieldState.MALFORMED)
    return ProviderClaim.create(
        **fields,
        value=date,
        state=FieldState.VALID,
        date_precision=_release_precision(date),
        date_lexical=date,
    )


def _parse_edition_enrichment_overflow(
    payload: bytes,
    provider: str,
) -> EditionEnrichmentOverflow | None:
    """Retain one work-only witness, never an edition candidate, at the probe cap."""
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    data = _closed(_closed(source, {"data"})["data"], {"editions", "books", "tags"})
    rows, books = data["editions"], data["books"]
    if type(rows) is not list or type(books) is not list:
        raise ValueError("provider rows invalid")
    if len(rows) <= MAX_CANDIDATES:
        return None
    if len(rows) != MAX_CANDIDATES + 1 or len(books) != 1:
        raise _CandidateLimit
    book = _anchored_projection(
        books[0], {"id", "title", "contributions"}, {"id", "title", "contributions"}
    )
    book_id = _identifier(book["id"])
    edition_ids: set[int] = set()
    for value in rows:
        row = _anchored_projection(value, {"id", "book_id"}, {"id", "book_id"})
        edition_id, linked_book_id = _identifier(row["id"]), _identifier(row["book_id"])
        if linked_book_id != book_id or edition_id in edition_ids:
            raise ValueError("provider overflow linkage invalid")
        edition_ids.add(edition_id)
    work_identity = f"hardcover-work-{book_id:010d}"
    title = _claim(
        provider,
        work_identity,
        ClaimKind.TITLE,
        book["title"],
        ClaimScope.WORK,
        "not_applicable",
        None,
        (),
        0,
    )
    contributions = book["contributions"]
    if (
        type(contributions) is not list
        or not contributions
        or len(contributions) > MAX_CONTRIBUTIONS
    ):
        raise ValueError("provider overflow work is incomplete")
    contribution_ids: set[int] = set()
    author_ids: dict[int, str] = {}
    author_names: set[str] = set()
    authors: list[ProviderClaim] = []
    bindings: list[ProviderIdentityBinding] = []
    for raw in contributions:
        contribution = _closed(raw, {"id", "contribution", "author"})
        contribution_id = _identifier(contribution["id"])
        author = _closed(contribution["author"], {"id", "name"})
        author_id = _identifier(author["id"])
        _text(author["name"], MAX_SCALAR_CHARACTERS)
        if contribution_id in contribution_ids:
            raise ValueError("provider overflow authors are contradictory")
        contribution_ids.add(contribution_id)
        # An illustrator or translator names no one the work is by, so it is
        # passed over as `_contributions` does, rather than refused (#1380).
        role = contribution["contribution"]
        if role is not None and _role(role).casefold() != "author":
            continue
        if author_id in author_ids or title_key(author["name"]) in author_names:
            raise ValueError("provider overflow authors are contradictory")
        ordinal = len(authors)
        author_ids[author_id] = author["name"]
        author_names.add(title_key(author["name"]))
        claim = _claim(
            provider,
            work_identity,
            ClaimKind.CREATOR,
            _author_name(author["name"], ()),
            ClaimScope.WORK,
            "not_applicable",
            "author",
            (),
            ordinal,
        )
        if claim.state is not FieldState.VALID:
            raise ValueError("provider overflow work is incomplete")
        authors.append(claim)
        bindings.append(
            ProviderIdentityBinding(
                claim.reference,
                f"hardcover-author-{author_id:010d}",
                ClaimScope.WORK,
                "author",
                ordinal,
            )
        )
    if title.state is not FieldState.VALID or title.value is None:
        raise ValueError("provider overflow work is incomplete")
    if not authors:
        raise ValueError("provider overflow work is incomplete")
    return EditionEnrichmentOverflow(
        work_identity, title.value, tuple(authors), tuple(bindings)
    )


def _parse_cover_descriptors(
    payload: bytes,
    provider: str,
    query_kind: ProviderQueryKind,
    rejected: _OptionalRejections | None = None,
    *,
    books_query: bool = False,
    wait: Callable[[float | None], bool] | None = None,
) -> tuple[ProviderCoverDescriptor, ...]:
    """An answer's exact or related edition and book default covers.

    Every one is fetched from the asset host with no redirect, paced on the
    asset host's own clock when `wait` is given (#1380).
    """
    rejected = rejected or _OptionalRejections()
    source = json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )
    data = _closed(
        _closed(source, {"data"})["data"],
        {"books", "tags"} if books_query else {"editions", "books", "tags"},
    )
    rows = [] if books_query else data["editions"]
    books = data["books"]
    if (
        type(rows) is not list
        or len(rows) > MAX_CANDIDATES
        or type(books) is not list
        or len(books) > (_BOOKS_LIMIT - 1 if books_query else MAX_CANDIDATES)
    ):
        raise ValueError("provider rows invalid")
    descriptors: list[ProviderCoverDescriptor] = []
    for row_value in rows:
        if type(row_value) is dict and "image" not in row_value:
            row_value = {**row_value, "image": None}
        row = _anchored_projection(
            row_value,
            {"id", "book_id"},
            {
                "id",
                "book_id",
                "isbn_10",
                "isbn_13",
                "asin",
                "title",
                "subtitle",
                "release_date",
                "image",
                "publisher",
                "language",
                "contributions",
            },
        )
        row = {
            key: row.get(key)
            for key in {
                "id",
                "book_id",
                "isbn_10",
                "isbn_13",
                "asin",
                "title",
                "subtitle",
                "release_date",
                "image",
                "publisher",
                "language",
                "contributions",
            }
        }
        url, terminal_state = _cover_url(row["image"], rejected)
        edition_id = _identifier(row["id"])
        book_id = _identifier(row["book_id"])
        work_identity = f"hardcover-work-{book_id:010d}"
        edition_identity = f"hardcover-edition-{edition_id:010d}"
        descriptors.append(
            ProviderCoverDescriptor(
                provider,
                CoverSourceKind.HARDCOVER,
                cover_source_id(
                    CoverSourceKind.HARDCOVER,
                    f"{provider}:edition:{edition_id}",
                ),
                url,
                CoverProvenance(
                    provider,
                    (
                        CoverDesignation.EXACT_EDITION
                        if query_kind is ProviderQueryKind.ISBN
                        else CoverDesignation.RELATED_EDITION
                    ),
                    work_identity,
                    edition_identity,
                    _edition_cover_context(row, rejected),
                ),
                wait=wait,
                redirects=CoverRedirects.NONE,
                terminal_state=terminal_state,
            )
        )
    work_keys = _book_keys(books_query)
    for raw_book in books:
        book = _anchored_projection(raw_book, {"id"}, work_keys)
        book = {key: book.get(key) for key in work_keys}
        book_id = _identifier(book["id"])
        url, terminal_state = _cover_url(book["image"], rejected)
        descriptors.append(
            ProviderCoverDescriptor(
                provider,
                CoverSourceKind.HARDCOVER,
                cover_source_id(
                    CoverSourceKind.HARDCOVER,
                    f"{provider}:work:{book_id}:default",
                ),
                url,
                CoverProvenance(
                    provider,
                    CoverDesignation.DEFAULT,
                    f"hardcover-work-{book_id:010d}",
                    context=_work_cover_context(book, rejected),
                ),
                wait=wait,
                redirects=CoverRedirects.NONE,
                terminal_state=terminal_state,
            )
        )
    return tuple(descriptors)


def _cover_url(
    value: object, rejected: _OptionalRejections | None = None
) -> tuple[str | None, CoverSourceState | None]:
    try:
        image = _closed_or_none(value, {"url"})
    except (TypeError, ValueError):
        if rejected:
            rejected.reject()
        return None, CoverSourceState.UNSAFE_REMOTE
    if image is None:
        return None, None
    return _cover_url_text(image["url"], rejected)


def _cover_url_text(
    url: object, rejected: _OptionalRejections | None = None
) -> tuple[str | None, CoverSourceState | None]:
    """Admit one Hardcover cover URL: HTTPS on the asset host's port 443.

    Anything else is `unsafe_remote` with no URL, so no socket is opened.
    """
    if type(url) is not str or not url:
        if rejected:
            rejected.reject()
        return None, CoverSourceState.UNSAFE_REMOTE
    if len(url) > 2048:
        if rejected:
            rejected.reject()
        return None, CoverSourceState.OVERSIZED
    try:
        parts = urlsplit(url)
        _ = parts.hostname, parts.port
    except ValueError:
        parts = None
    if (
        parts is None
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in url)
        or "\\" in url
        or parts.scheme != "https"
        or parts.hostname != _HARDCOVER_ASSET_HOST
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or bool(parts.fragment)
    ):
        if rejected:
            rejected.reject()
        return None, CoverSourceState.UNSAFE_REMOTE
    return url, None


def _work_cover_context(
    book: dict[str, Any], rejected: _OptionalRejections | None = None
) -> tuple[CoverContext, ...]:
    if book["release_date"] is None:
        return ()
    try:
        return (_release_context(book["release_date"]),)
    except ValueError:
        if rejected:
            rejected.reject()
        return ()


def _edition_cover_context(
    row: dict[str, Any], rejected: _OptionalRejections | None = None
) -> tuple[CoverContext, ...]:
    values: set[CoverContext] = set()
    for key in ("isbn_10", "isbn_13"):
        if row[key] is not None:
            try:
                values.add(
                    CoverContext(
                        CoverContextField.ISBN, _text(row[key], MAX_SCALAR_CHARACTERS)
                    )
                )
            except ValueError:
                if rejected:
                    rejected.reject()
                pass
    language = _optional_mapping(row["language"], rejected)
    if language is not None:
        for key in ("code2", "code3"):
            try:
                value = _text(language.get(key), MAX_SCALAR_CHARACTERS)
            except ValueError:
                continue
            values.add(CoverContext(CoverContextField.LANGUAGE, value))
            break
    try:
        publisher = _text(
            _optional_member(row["publisher"], "name"), MAX_SCALAR_CHARACTERS
        )
    except ValueError:
        if rejected:
            rejected.reject()
        publisher = None
    if publisher is not None:
        values.add(CoverContext(CoverContextField.PUBLISHER, publisher))
    if row["release_date"] is not None:
        try:
            values.add(_release_context(row["release_date"]))
        except ValueError:
            if rejected:
                rejected.reject()
            pass
    return tuple(sorted(values, key=lambda value: (value.field.value, value.value)))


def _edition_claims(
    provider: str,
    identity: str,
    row: dict[str, Any],
    local: tuple[LocalClaim, ...],
    rejected: _OptionalRejections | None = None,
) -> list[ProviderClaim]:
    claims: list[ProviderClaim] = []
    isbn_applicability = tuple(
        provider_isbn_applicability(row[key], local)
        for key in ("isbn_10", "isbn_13")
        if row[key] is not None
    )
    edition_applicability = _edition_applicability(isbn_applicability)

    def add(
        kind: ClaimKind,
        value: object,
        scope: ClaimScope = ClaimScope.EDITION,
        applicability: str = "not_applicable",
    ) -> None:
        claims.append(
            _claim(
                provider,
                identity,
                kind,
                value,
                scope,
                applicability,
                None,
                local,
                len(claims),
                rejected,
            )
        )

    for key, kind in (
        ("isbn_10", ClaimKind.ISBN),
        ("isbn_13", ClaimKind.ISBN),
        ("asin", ClaimKind.ASIN),
        ("title", ClaimKind.TITLE),
        ("subtitle", ClaimKind.SUBTITLE),
        ("release_date", ClaimKind.PUBLICATION_DATE),
    ):
        add(
            kind,
            row[key],
            ClaimScope.EDITION,
            (
                provider_isbn_applicability(row[key], local)
                if kind is ClaimKind.ISBN
                else edition_applicability
                if kind in {ClaimKind.ASIN, ClaimKind.SUBTITLE}
                else "not_applicable"
            ),
        )
    add(ClaimKind.PUBLISHER, _optional_member(row["publisher"], "name", rejected))
    claims.append(
        _state_claim(
            provider,
            identity,
            ClaimKind.IMPRINT,
            FieldState.UNSUPPORTED,
            ClaimScope.EDITION,
            local,
            len(claims),
        )
    )
    language = _optional_mapping(row["language"], rejected)
    # Code siblings are optional alternatives: a bad code2 cannot discard a
    # valid code3 (or the inverse).
    language_value = None
    if language is not None:
        for key in ("code2", "code3"):
            if language.get(key) is not None:
                state, candidate = _field(
                    ClaimKind.LANGUAGE, language.get(key), rejected
                )
                if state is FieldState.VALID:
                    language_value = candidate
                    break
    add(ClaimKind.LANGUAGE, language_value)
    claims.extend(
        _contributions(
            provider,
            identity,
            row["contributions"],
            ClaimScope.EDITION,
            local,
            len(claims),
            rejected,
        )
    )
    return claims


def _work_claims(
    provider: str,
    identity: str,
    book: dict[str, Any],
    local: tuple[LocalClaim, ...],
    offset: int,
    rejected: _OptionalRejections | None = None,
    identity_bindings: list[ProviderIdentityBinding] | None = None,
) -> list[ProviderClaim]:
    # `series` names the bounded series list and then, inside the loop over
    # that list, the closed per-item series object.
    series: list[dict[str, Any]] | dict[str, Any] | None
    claims = [
        _claim(
            provider,
            identity,
            ClaimKind.TITLE,
            book["title"],
            ClaimScope.WORK,
            "not_applicable",
            None,
            local,
            offset,
            rejected,
        ),
        _claim(
            provider,
            identity,
            ClaimKind.DESCRIPTION,
            book["description"],
            ClaimScope.WORK,
            "not_applicable",
            None,
            local,
            offset + 1,
            rejected,
        ),
    ]
    claims.extend(
        _contributions(
            provider,
            identity,
            book["contributions"],
            ClaimScope.WORK,
            local,
            len(claims) + offset,
            rejected,
            identity_bindings,
        )
    )
    series, series_overflow, series_invalid = _optional_bounded_list(
        book["book_series"], MAX_SERIES, {"id", "position", "series"}, rejected
    )
    if series_overflow:
        claims.extend(
            (
                _state_claim(
                    provider,
                    identity,
                    ClaimKind.SERIES,
                    FieldState.OVERSIZED,
                    ClaimScope.WORK,
                    local,
                    len(claims) + offset,
                ),
                _state_claim(
                    provider,
                    identity,
                    ClaimKind.SERIES_SEQUENCE,
                    FieldState.OVERSIZED,
                    ClaimScope.WORK,
                    local,
                    len(claims) + offset + 1,
                ),
            )
        )
        series = []
    for item in series:
        series = _optional_closed(item["series"], {"id", "name"}, rejected)
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.SERIES,
                None if series is None else series["name"],
                ClaimScope.WORK,
                "not_applicable",
                None,
                local,
                len(claims) + offset,
                rejected,
            )
        )
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.SERIES_SEQUENCE,
                item["position"],
                ClaimScope.WORK,
                "not_applicable",
                None,
                local,
                len(claims) + offset,
                rejected,
            )
        )
    if series_invalid:
        claims.extend(
            _state_claim(
                provider,
                identity,
                kind,
                FieldState.MALFORMED,
                ClaimScope.WORK,
                local,
                len(claims) + offset + index,
            )
            for index, kind in enumerate((ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE))
        )
    claims.extend(
        _genre_vote_claims(
            provider, identity, book, local, len(claims) + offset, rejected
        )
    )
    if book.get("_taxonomy_oversized"):
        claims.append(
            _state_claim(
                provider,
                identity,
                ClaimKind.TAG,
                FieldState.OVERSIZED,
                ClaimScope.WORK,
                local,
                len(claims) + offset,
            )
        )
        return claims
    if book.get("_taxonomy_issue"):
        claims.append(
            _state_claim(
                provider,
                identity,
                ClaimKind.TAG,
                FieldState.MALFORMED,
                ClaimScope.WORK,
                local,
                len(claims) + offset,
            )
        )
    taggings, taggings_overflow, taggings_invalid = _optional_bounded_list(
        book["taggings"], MAX_TAGS, {"id", "tag"}, rejected
    )
    taxonomy: list[tuple[str, str]] = []
    moods: list[str] = []
    seen: set[str] = set()
    malformed_taxonomy = False
    for item in taggings:
        tag = _optional_closed(item["tag"], {"id", "tag", "tag_category"}, rejected)
        if tag is None:
            malformed_taxonomy = True
            continue
        try:
            _identifier(tag["id"])
        except ValueError:
            if rejected:
                rejected.reject()
            malformed_taxonomy = True
            continue
        category = _optional_closed(tag["tag_category"], {"id", "category"}, rejected)
        if category is None:
            malformed_taxonomy = True
            continue
        try:
            _identifier(category["id"])
            name = _text(tag["tag"], MAX_SCALAR_CHARACTERS)
            category_name = _text(category["category"], MAX_SCALAR_CHARACTERS)
        except ValueError:
            if rejected:
                rejected.reject()
            malformed_taxonomy = True
            continue
        taxonomy_identity = " ".join(
            unicodedata.normalize("NFC", f"{category_name}\0{name}").split()
        ).casefold()
        taxonomy.append((category_name, name))
        if taxonomy_identity not in seen:
            seen.add(taxonomy_identity)
            if category_name in {"Mood", "ContentWarning"}:
                moods.append(name)
    if taggings_overflow:
        claims.append(
            _state_claim(
                provider,
                identity,
                ClaimKind.TAG,
                FieldState.OVERSIZED,
                ClaimScope.WORK,
                local,
                len(claims) + offset,
            )
        )
        return claims
    for name in moods:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.TAG,
                name,
                ClaimScope.WORK,
                "not_applicable",
                None,
                local,
                len(claims) + offset,
            )
        )
    if malformed_taxonomy or taggings_invalid:
        claims.append(
            _state_claim(
                provider,
                identity,
                ClaimKind.TAG,
                FieldState.MALFORMED,
                ClaimScope.WORK,
                local,
                len(claims) + offset,
            )
        )
    if not any(claim.kind is ClaimKind.TAG for claim in claims):
        claims.append(
            _state_claim(
                provider,
                identity,
                ClaimKind.TAG,
                FieldState.ABSENT,
                ClaimScope.WORK,
                local,
                len(claims) + offset,
            )
        )
    book["_taxonomy"] = tuple(taxonomy)
    return claims


def _genre_vote_claims(
    provider: str,
    identity: str,
    book: dict[str, Any],
    local: tuple[LocalClaim, ...],
    offset: int,
    rejected: _OptionalRejections | None,
) -> list[ProviderClaim]:
    """A book's genres, each with how many readers voted for it (#1347).

    Hardcover keeps a book's most voted genre names with their counts, so a
    much tagged book is read as fully as any other. One reader votes once for
    a name: a name with more votes than the book has readers is not a count of
    readers, and none of the book's genres is read. Names that differ only in
    how they are written are one name with the votes of both. A name whose
    votes were all taken back is left out.
    """

    def state(value: FieldState) -> list[ProviderClaim]:
        return [
            _state_claim(
                provider,
                identity,
                ClaimKind.GENRE,
                value,
                ClaimScope.WORK,
                local,
                offset,
            )
        ]

    rows, readers = book["genre_votes"], book["users_count"]
    if rows is None:
        return state(FieldState.ABSENT)
    if type(rows) is list and len(rows) > MAX_TAGS:
        if rejected:
            rejected.reject()
        return state(FieldState.OVERSIZED)
    votes: dict[str, tuple[str, int]] = {}
    try:
        if type(rows) is not list or type(readers) is not int:
            raise ValueError("provider genre votes invalid")
        for row in rows:
            if type(row) is not dict or row.get("category") != "Genre":
                raise ValueError("provider genre votes invalid")
            name, count = _text(row.get("tag"), MAX_SCALAR_CHARACTERS), row.get("count")
            if type(count) is not int or not 0 <= count <= readers:
                raise ValueError("provider genre votes invalid")
            key = " ".join(unicodedata.normalize("NFC", name).split()).casefold()
            stated, counted = votes.get(key, (name, 0))
            if count:
                votes[key] = (stated, counted + count)
        if any(count > MAX_GENRE_VOTES for _, count in votes.values()):
            raise ValueError("provider genre votes invalid")
    except ValueError:
        if rejected:
            rejected.reject()
        return state(FieldState.MALFORMED)
    if not votes:
        return state(FieldState.ABSENT)
    claims = [
        _claim(
            provider,
            identity,
            ClaimKind.GENRE,
            name,
            ClaimScope.WORK,
            "not_applicable",
            None,
            local,
            offset + index,
        )
        for index, (name, _) in enumerate(votes.values())
    ]
    return [
        replace(claim, votes=count) if claim.state is FieldState.VALID else claim
        for claim, (_, count) in zip(claims, votes.values(), strict=True)
    ]


def _work_evidence(book: dict[str, Any]) -> tuple[ProviderEvidence, ...]:
    evidence: list[ProviderEvidence] = []
    for taxonomy_type, value in book.get("_taxonomy", ()):
        evidence.append(
            ProviderEvidence(
                ProviderEvidenceKind.TAXONOMY,
                value,
                ClaimScope.WORK,
                taxonomy_type=taxonomy_type,
            )
        )
    release_date = book["release_date"]
    if release_date is not None:
        try:
            value = _text(release_date, MAX_SCALAR_CHARACTERS)
            precision = _release_precision(value)
        except ValueError:
            # Work release dates are optional supporting evidence.  Their
            # malformed lexical form cannot safely enter evidence and cannot
            # invalidate an independently anchored edition/work candidate.
            pass
        else:
            evidence.append(
                ProviderEvidence(
                    ProviderEvidenceKind.FIRST_PUBLICATION_DATE,
                    value,
                    ClaimScope.WORK,
                    date_precision=precision,
                )
            )
    contributions, overflow, _invalid = _optional_bounded_list(
        book["contributions"],
        MAX_CONTRIBUTIONS,
        {"id", "contribution", "author"},
    )
    if overflow:
        return tuple(
            sorted(
                (
                    replace(value, source_ordinal=index)
                    for index, value in enumerate(evidence)
                ),
                key=lambda value: (
                    value.scope.value,
                    value.kind.value,
                    value.value,
                    value.role or "",
                    value.taxonomy_type or "",
                ),
            )
        )
    for contribution in _contributions_once(contributions):
        try:
            role = _role(contribution["contribution"]).casefold()
        except EvidenceValueError:
            # The claim projection records the malformed role. It cannot
            # safely support identity evidence, but it must not discard the
            # otherwise valid candidate.
            continue
        author = _field_local_author(contribution["author"])
        if author is None:
            continue
        try:
            author_id = _identifier(author["id"])
        except ValueError:
            continue
        if role == "author":
            evidence.append(
                ProviderEvidence(
                    ProviderEvidenceKind.AUTHOR_IDENTITY,
                    f"hardcover-author-{author_id:010d}",
                    ClaimScope.WORK,
                )
            )
        else:
            evidence.append(
                ProviderEvidence(
                    ProviderEvidenceKind.CONTRIBUTOR_IDENTITY,
                    f"hardcover-author-{author_id:010d}",
                    ClaimScope.WORK,
                    role,
                )
            )
    return tuple(
        sorted(
            (
                replace(value, source_ordinal=index)
                for index, value in enumerate(evidence)
            ),
            key=lambda value: (
                value.scope.value,
                value.kind.value,
                value.value,
                value.role or "",
                value.taxonomy_type or "",
            ),
        )
    )


def _contributions_once(contributions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Contributions, with one that only blank space repeats counted once (#2637)."""
    members = StatedMembers[tuple[object, ...]]()
    for index, item in enumerate(contributions):
        author = item["author"]
        name = author.get("name") if type(author) is dict else None
        stated = (item["contribution"], name)
        if all(type(value) is str for value in stated):
            who = repr(author.get("id"))
            read = tuple(trimmed_text(value) for value in stated)
            members.add((who, *stated), (who, *read))
        else:
            # Nothing readable repeats another, so it is a member of its own.
            members.add((index,), (index,))
    return [contributions[index] for index in members.positions]


def _contributions(
    provider: str,
    identity: str,
    value: object,
    scope: ClaimScope,
    local: tuple[LocalClaim, ...],
    offset: int,
    rejected: _OptionalRejections | None = None,
    identity_bindings: list[ProviderIdentityBinding] | None = None,
) -> list[ProviderClaim]:
    claims: list[ProviderClaim] = []
    contributions, overflow, invalid = _optional_bounded_list(
        value, MAX_CONTRIBUTIONS, {"id", "contribution", "author"}, rejected
    )
    if overflow:
        # No prefix can determine which roles occur in an unadmitted source
        # collection, so expose the two supported contribution fields only.
        return [
            _state_claim(
                provider,
                identity,
                kind,
                FieldState.OVERSIZED,
                scope,
                local,
                offset + index,
            )
            for index, kind in enumerate((ClaimKind.CREATOR, ClaimKind.CONTRIBUTOR))
        ]
    for item in _contributions_once(contributions):
        raw_role = item["contribution"]
        if raw_role is None:
            role = None
        else:
            try:
                role = _role(raw_role).casefold()
            except EvidenceValueError:
                if rejected:
                    rejected.reject()
                claims.append(
                    _state_claim(
                        provider,
                        identity,
                        ClaimKind.CONTRIBUTOR,
                        FieldState.MALFORMED,
                        scope,
                        local,
                        offset + len(claims),
                    )
                )
                continue
        kind = ClaimKind.CREATOR if role in {None, "author"} else ClaimKind.CONTRIBUTOR
        author = _field_local_author(item["author"], rejected)
        if author is None:
            claims.append(
                _state_claim(
                    provider,
                    identity,
                    kind,
                    FieldState.MALFORMED,
                    scope,
                    local,
                    offset + len(claims),
                )
            )
            continue
        try:
            author_id = _identifier(author["id"])
        except ValueError:
            author_id = None
            if rejected:
                rejected.reject()
        claim = _claim(
            provider,
            identity,
            kind,
            _author_name(author["name"], local)
            if kind is ClaimKind.CREATOR
            else author["name"],
            scope,
            "not_applicable",
            role,
            local,
            offset + len(claims),
            rejected,
        )
        claims.append(claim)
        if (
            identity_bindings is not None
            and author_id is not None
            and kind is ClaimKind.CREATOR
            and scope is ClaimScope.WORK
            and claim.state is FieldState.VALID
        ):
            identity_bindings.append(
                ProviderIdentityBinding(
                    claim.reference,
                    f"hardcover-author-{author_id:010d}",
                    ClaimScope.WORK,
                    role,
                    len(identity_bindings),
                )
            )
    if invalid:
        claims.append(
            _state_claim(
                provider,
                identity,
                ClaimKind.CONTRIBUTOR,
                FieldState.MALFORMED,
                scope,
                local,
                offset + len(claims),
            )
        )
    return claims


def _author_name(value: object, local: tuple[LocalClaim, ...]) -> object:
    """Read one Hardcover author name in display order (#1497).

    Whitespace runs collapse and accents compose. A name equal to one of the book's own author
    names is kept as it is. Otherwise it is reordered only when Hardcover marks
    it inverted, as one personal `Family, Given` comma. A name that is one of
    the book's own only with its words rotated keeps its order here: it stays
    creator evidence as stated, and the proposal set just does not offer it.
    Every value another source states is left as it is.
    """
    if type(value) is not str or len(value) > MAX_SCALAR_CHARACTERS:
        return value
    name = " ".join(unicodedata.normalize("NFC", value).split())
    local_names = {
        " ".join(
            without_spelling_marks(
                unicodedata.normalize("NFC", claim.canonical)
            ).split()
        ).casefold()
        for claim in local
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.state is FieldState.VALID
        and type(claim.canonical) is str
    }
    if " ".join(without_spelling_marks(name).split()).casefold() in local_names:
        return name
    if comma_inverted_name(name) is not None:
        family, given = (part.strip() for part in name.split(",", 1))
        return f"{given} {family}"
    return name


def _field_local_author(
    value: object, rejected: _OptionalRejections | None = None
) -> dict[str, Any] | None:
    if type(value) is not dict or set(value) != {"id", "name"}:
        if rejected:
            rejected.reject()
        return None
    return value


def _claim(
    provider: str,
    identity: str,
    kind: ClaimKind,
    value: object,
    scope: ClaimScope,
    applicability: str,
    role: str | None,
    local: tuple[LocalClaim, ...],
    raw_order: int,
    rejected: _OptionalRejections | None = None,
) -> ProviderClaim:
    state, text = _field(kind, value, rejected)
    precision = (
        _release_precision(text)
        if kind is ClaimKind.PUBLICATION_DATE and text is not None
        else None
    )
    bare = ProviderClaim.create(
        provider=provider,
        candidate=identity,
        kind=kind,
        value=text,
        state=state,
        scope=scope,
        applicability=applicability,
        role=role,
        raw_order=raw_order,
        date_precision=precision,
    )
    return ProviderClaim.create(
        provider=provider,
        candidate=identity,
        kind=kind,
        value=text,
        state=state,
        scope=scope,
        applicability=applicability,
        role=role,
        raw_order=raw_order,
        links=comparison_links(bare, local),
        date_precision=precision,
    )


def _state_claim(
    provider: str,
    identity: str,
    kind: ClaimKind,
    state: FieldState,
    scope: ClaimScope,
    local: tuple[LocalClaim, ...],
    raw_order: int,
) -> ProviderClaim:
    bare = ProviderClaim.create(
        provider=provider,
        candidate=identity,
        kind=kind,
        value=None,
        state=state,
        scope=scope,
        applicability="not_applicable",
        raw_order=raw_order,
    )
    return ProviderClaim.create(
        provider=provider,
        candidate=identity,
        kind=kind,
        value=None,
        state=state,
        scope=scope,
        applicability="not_applicable",
        raw_order=raw_order,
        links=comparison_links(bare, local),
    )


def _field(
    kind: ClaimKind, value: object, rejected: _OptionalRejections | None = None
) -> tuple[FieldState, str | None]:
    if kind is ClaimKind.DESCRIPTION:
        # Read once, as every description is (#1424).
        value = stated_description(value)
    if value is None:
        return FieldState.ABSENT, None
    maximum = (
        MAX_DESCRIPTION_CHARACTERS
        if kind is ClaimKind.DESCRIPTION
        else MAX_SCALAR_CHARACTERS
    )
    try:
        if (
            kind is ClaimKind.SERIES_SEQUENCE
            and type(value) in {Decimal, int}
            and type(value) is not bool
        ):
            # The guard above admits only exact `Decimal` and `int` values.
            return FieldState.VALID, _position(cast("Decimal | int", value))
        text = claim_text(kind, value, maximum)
        if kind is ClaimKind.ISBN:
            text = _isbn(text, len(text.replace("-", "").replace(" ", "")))
        if kind is ClaimKind.ASIN:
            text = text.upper()
            if (
                len(text) != 10
                or not text.isascii()
                or not text.isalnum()
                or not text.startswith("B")
            ):
                raise ValueError("provider ASIN invalid")
        if kind is ClaimKind.PUBLICATION_DATE:
            normalize_date_value(text)
        if kind is ClaimKind.SERIES_SEQUENCE:
            text = _position(text)
        if kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}:
            validate_observed_title(text)
        return FieldState.VALID, text
    except (ValueError, EvidenceValueError):
        if rejected:
            rejected.reject()
        return (
            FieldState.OVERSIZED
            if type(value) is str and len(value) > maximum
            else FieldState.MALFORMED
        ), None


def _bounded_list(
    value: object, maximum: int, keys: set[str]
) -> tuple[list[dict[str, Any]], bool]:
    if type(value) is not list:
        raise ValueError("provider list invalid")
    values = [_closed(item, keys) for item in value]
    return values, len(values) > maximum


def _optional_bounded_list(
    value: object,
    maximum: int,
    keys: set[str],
    rejected: _OptionalRejections | None = None,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Retain valid optional members only after a whole-field cap check."""
    if type(value) is not list:
        if rejected:
            rejected.reject()
        return [], False, True
    if len(value) > maximum:
        # Cardinality is authoritative: do not inspect or retain a prefix.
        if rejected:
            rejected.reject()
        return [], True, False
    values: list[dict[str, Any]] = []
    invalid = False
    for item in value:
        try:
            values.append(_closed(item, keys))
        except ValueError:
            if rejected:
                rejected.reject()
            invalid = True
    return values, False, invalid


def _closed(value: object, keys: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise ValueError("provider object invalid")
    return value


def _closed_subset(
    value: object,
    required: set[str],
    allowed: set[str],
) -> dict[str, Any]:
    if (
        type(value) is not dict
        or not required <= set(value)
        or not set(value) <= allowed
    ):
        raise ValueError("provider object invalid")
    return value


def _anchored_projection(
    value: object, required: set[str], allowed: set[str]
) -> dict[str, Any]:
    """Retain a safely anchored provider row while discarding additive fields."""
    if type(value) is not dict or not required <= set(value):
        raise ValueError("provider object invalid")
    return {key: value[key] for key in allowed & set(value)}


def _closed_or_none(value: object, keys: set[str]) -> dict[str, Any] | None:
    return None if value is None else _closed(value, keys)


def _optional_closed(
    value: object, keys: set[str], rejected: _OptionalRejections | None = None
) -> dict[str, Any] | None:
    try:
        return _closed_or_none(value, keys)
    except ValueError:
        if rejected:
            rejected.reject()
        return None


def _optional_mapping(
    value: object, rejected: _OptionalRejections | None = None
) -> dict[str, Any] | None:
    """An optional parent is not an anchor; validate its children locally."""
    if type(value) is dict:
        return value
    if value is not None and rejected:
        rejected.reject()
    return None


def _optional_member(
    value: object, key: str, rejected: _OptionalRejections | None = None
) -> object:
    mapping = _optional_mapping(value, rejected)
    return None if mapping is None else mapping.get(key)


def _optional_projection_rejections(
    payload: bytes, *, books_query: bool = False
) -> int:
    """Count unknown additive keys only at safely traversable parser seams.

    Strict anchor and join keys are deliberately exempt: their validation is
    fatal in the candidate parser, rather than an optional diagnostic. Nested
    bounded collections are owned by their field parsers and are not traversed
    here, so an over-cap field remains one rejection with no prefix inspection.
    """
    try:
        source = json.loads(payload.decode("utf-8", "strict"))
        data = source.get("data") if type(source) is dict else None
    except (UnicodeError, ValueError, json.JSONDecodeError):
        return 0
    if type(data) is not dict:
        return 0
    count = 0
    editions = data.get("editions")
    if type(editions) is list and len(editions) <= MAX_CANDIDATES:
        edition_keys = {
            "id",
            "book_id",
            "isbn_10",
            "isbn_13",
            "asin",
            "title",
            "subtitle",
            "release_date",
            "image",
            "publisher",
            "language",
            "contributions",
        }
        for row in editions:
            if type(row) is not dict:
                continue
            count += len(set(row) - edition_keys)
            publisher = row.get("publisher")
            if type(publisher) is dict:
                count += len(set(publisher) - {"id", "name", "parent_id"})
            language = row.get("language")
            if type(language) is dict:
                count += len(set(language) - {"id", "code2", "code3", "language"})
    books = data.get("books")
    if type(books) is list and len(books) < (
        _BOOKS_LIMIT if books_query else MAX_CANDIDATES + 1
    ):
        work_keys = _book_keys(books_query)
        for book in books:
            if type(book) is dict:
                count += len(set(book) - work_keys)
    return min(count, MAX_DIAGNOSTIC_COUNT)


def _identifier(value: object) -> int:
    if type(value) is not int or type(value) is bool or not 1 <= value <= 2_147_483_647:
        raise ValueError("provider identity invalid")
    return value


def _role(value: object) -> str:
    return validate_role_projection(trimmed_text(value))


def _text(value: object, maximum: int) -> str:
    value = trimmed_text(value)
    if (
        type(value) is not str
        or not value
        or len(value) > maximum
        or value.strip() != value
        or "\x00" in value
        or not without_spelling_marks(value).strip()
        or any(
            unicodedata.category(character) in {"Cc", "Cf", "Cs"}
            and character not in SPELLING_MARKS
            for character in value
        )
    ):
        raise ValueError("provider text invalid")
    return value


def _isbn(value: str, length: int) -> str:
    text = _text(value, 32).replace("-", "").replace(" ", "").upper()
    if (
        length not in {10, 13}
        or len(text) != length
        # `isdigit` also takes full-width and Arabic digits, which the claim
        # refuses together with the whole answer (#2717).
        or not text.isascii()
        or any(
            not character.isdigit()
            and not (length == 10 and character == "X" and index == 9)
            for index, character in enumerate(text)
        )
    ):
        raise ValueError("provider ISBN invalid")
    # Thirteen digits are an ISBN only under 978 or 979 (#2452).
    if length == 13 and not text.startswith(("978", "979")):
        raise ValueError("provider ISBN invalid")
    if (
        length == 13
        and int(text[-1])
        != (
            10
            - sum(
                (1 if index % 2 == 0 else 3) * int(character)
                for index, character in enumerate(text[:12])
            )
            % 10
        )
        % 10
    ):
        raise ValueError("provider ISBN invalid")
    if (
        length == 10
        and sum(
            (10 - index) * (10 if character == "X" else int(character))
            for index, character in enumerate(text)
        )
        % 11
    ):
        raise ValueError("provider ISBN invalid")
    return text


def _position(value: int | str | Decimal) -> str:
    try:
        decimal = Decimal(value)
    except (InvalidOperation, ValueError) as error:
        raise ValueError("provider position invalid") from error
    if not decimal.is_finite():
        raise ValueError("provider position invalid")
    source = decimal.as_tuple()
    digits_tuple = source.digits
    # `DecimalTuple.exponent` is only the "n"/"N"/"F" sentinel for NaN and
    # infinity, which the `is_finite` guard above has already rejected.
    exponent = cast(int, source.exponent)
    while len(digits_tuple) > 1 and exponent < 0 and digits_tuple[-1] == 0:
        digits_tuple = digits_tuple[:-1]
        exponent += 1
    normalized = Decimal((source.sign, digits_tuple, exponent))
    if normalized.is_zero():
        return "0"
    digits = len(digits_tuple)
    sign = 1 if source.sign else 0
    if exponent >= 0:
        length = sign + digits + exponent
    elif digits + exponent > 0:
        length = sign + digits + 1
    else:
        length = sign + 2 + -(digits + exponent) + digits
    if not 1 <= length <= MAX_SCALAR_CHARACTERS:
        raise ValueError("provider position invalid")
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("provider field duplicated")
        result[key] = value
    return result


def _reject_number(_: str) -> float:
    raise ValueError("provider number invalid")


class _CandidateLimit(ValueError):
    pass


__all__ = [
    "HARDCOVER_SCHEMA_COMMIT",
    "HARDCOVER_URL",
    "HardcoverMetadataProvider",
    "HardcoverPacer",
]
