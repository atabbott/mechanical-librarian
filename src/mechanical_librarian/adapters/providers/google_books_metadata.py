"""Bounded, report-only Google Books metadata observation."""

from __future__ import annotations

import math
import random
import re
import time
from dataclasses import replace
from datetime import datetime, timedelta
from datetime import time as datetime_time
from typing import Any, Callable, cast
from zoneinfo import ZoneInfo

import httpx

from mechanical_librarian.adapters.providers.response_reuse import (
    ProviderResponseReuse,
)
from mechanical_librarian.adapters.providers.retry_safety import (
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
    decode_json,
    observed_result,
    owner_search_page,
    provider_bounds,
    provider_client_lifetime,
    run_owner_search,
)
from mechanical_librarian.adapters.providers.visible_text import (
    StatedMembers,
    claim_text,
    formatted_claim,
    projected_description,
    trimmed_text,
)
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryPlan,
    MetadataLookup,
    ProviderLaneResult,
    ProviderResult,
    QualifiedLaneObservation,
    identifier_suppresses_discovery,
    observe_work_ladder,
    provider_discovery_lane_order,
    provider_isbn_applicability,
    provider_observation,
    qualify_provider_observation,
)
from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    validate_projection_text,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_DESCRIPTION_CHARACTERS,
    MAX_PROVIDER_EVIDENCE,
    MAX_SCALAR_CHARACTERS,
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    comparison_links,
    finalize_candidate_comparisons,
    isbn13_check_digit_valid,
    isbn_family,
    title_key,
    validate_observed_title,
)
from mechanical_librarian.domain.owner_link import (
    OWNER_SEARCH_REQUEST_LIMIT,
    OwnerSearchAnswer,
    OwnerSearchQuery,
    OwnerSearchRecord,
)
from mechanical_librarian.domain.work_identity import (
    WorkDispatchLineage,
    WorkDispatchRung,
    WorkQuery,
    narrowing_work_query,
    work_query_ladder,
)

GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"
_VOLUME_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_RESULTS = 5
_MAX_RETURNED_RESULTS = _MAX_RESULTS + 1
_MAX_VALUES = 8
_MAX_AGGREGATE_RESPONSE_BYTES = 2_097_152
_MAX_ATTEMPTS_PER_QUERY = 6
_MAX_ATTEMPTS_PER_OBSERVATION = 54
_BURST_WINDOW_SECONDS = 100
# The unit Google's error details give its "Queries per day" limit.
_DAILY_QUOTA_UNIT = "1/d/{project}"
_PACIFIC = ZoneInfo("America/Los_Angeles")
GOOGLE_BOOKS_HTML_VISIBLE_TEXT_VERSION = "google-books-html-visible-text-v1"
_FIELDS = (
    "totalItems,items(id,volumeInfo(title,subtitle,authors,publisher,"
    "publishedDate,description,industryIdentifiers,pageCount,"
    "printType,categories,language,contentVersion))"
)


class GoogleBooksMetadataProvider(SchemaRejections):
    """Observe Google Books volume records without treating them as works."""

    def __init__(
        self,
        name: str,
        client: httpx.Client,
        maximum_bytes: int,
        timeout_seconds: float = 5.0,
        *,
        api_key: str | None = None,
        pacer: ProviderRequestPacer | None = None,
        responses: ProviderResponseReuse | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        bounds = provider_bounds(
            maximum_bytes,
            timeout_seconds,
            attempts_per_request=_MAX_ATTEMPTS_PER_QUERY,
            attempts_per_observation=_MAX_ATTEMPTS_PER_OBSERVATION,
            aggregate_multiple=9,
            aggregate_ceiling_bytes=_MAX_AGGREGATE_RESPONSE_BYTES,
        )
        if api_key is not None and (
            type(api_key) is not str
            or not 1 <= len(api_key) <= 2048
            or any(not 0x21 <= ord(value) <= 0x7E for value in api_key)
        ):
            raise ValueError("provider credential is invalid")
        self._pacer = pacer
        self._name = name
        self._client = client
        self._api_key = api_key
        self._session = BoundedProviderSession(
            name,
            client,
            bounds,
            _DiscoveryRequestLedger("google_books", "volumes-v1"),
            pacer=pacer,
            clocks=ProviderClocks(clock, wall_clock, sleep, jitter),
            responses=responses,
        )
        self._called = False
        self._schema_rejections = 0

    # The two budgets below are the session's own state.  They stay readable
    # and settable under their adapter-local names so a caller can position an
    # observation at a bound without reaching past the adapter.
    @property
    def _attempt_count(self) -> int:
        return self._session.attempt_count

    @_attempt_count.setter
    def _attempt_count(self, value: int) -> None:
        self._session.attempt_count = value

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
            lambda: self._observe(plan, deadline=deadline), self._session
        )

    def _observe(
        self,
        plan: MetadataDiscoveryPlan | MetadataLookup,
        *,
        deadline: float | None = None,
    ) -> ProviderObservation:
        self._schema_rejections = 0
        if self._called:
            return ProviderObservation(
                self._name,
                ProviderStatus.UNAVAILABLE,
                query_kind=(
                    plan.kind
                    if type(plan) is MetadataLookup
                    else ProviderQueryKind.DISCOVERY
                ),
                authority="google_books",
            )
        self._called = True
        if type(plan) is MetadataLookup:
            ledger = _DiscoveryRequestLedger("google_books", "volumes-v1")
            ledger.register(
                kind=plan.kind.value,
                matched_family=plan.matched_family,
                title=plan.title,
                authors=plan.authors,
                projection=_FIELDS,
            )
            self._session.ledger = ledger
            with provider_client_lifetime(self._client):
                value, _ = ledger.resolve(
                    kind=plan.kind.value,
                    matched_family=plan.matched_family,
                    title=plan.title,
                    authors=plan.authors,
                    projection=_FIELDS,
                    execute=lambda: self._observe_lookup(plan, deadline=deadline),
                )
                return replace(value, request_accounting=ledger.accounting())
        if type(plan) is not MetadataDiscoveryPlan:
            raise ValueError("provider lookup is invalid")
        if plan.overflow:
            self._client.close()
            return ProviderObservation(
                self._name,
                ProviderStatus.QUERY_LIMIT_EXCEEDED,
                authority="google_books",
            )
        results: list[ProviderLaneResult] = []
        ledger = _DiscoveryRequestLedger("google_books", "volumes-v1")
        for lane in plan.lanes:
            ledger.register(
                kind=lane.kind.value,
                matched_family=lane.matched_family,
                title=lane.title,
                authors=lane.authors,
                projection=_FIELDS,
            )
        self._session.ledger = ledger
        with provider_client_lifetime(self._client):
            for lane in provider_discovery_lane_order(plan):
                if identifier_suppresses_discovery(plan, results, lane):
                    ledger.suppress(
                        kind=lane.kind.value,
                        matched_family=lane.matched_family,
                        title=lane.title,
                        authors=lane.authors,
                        projection=_FIELDS,
                    )
                    continue
                lookup = MetadataLookup(
                    lane.kind,
                    plan.local_claims,
                    lane.title,
                    lane.authors,
                    lane.matched_family,
                    owner_link=plan.owner_link,
                )
                lane_result, _ = ledger.resolve(
                    kind=lookup.kind.value,
                    matched_family=lookup.matched_family,
                    title=lookup.title,
                    authors=lookup.authors,
                    projection=_FIELDS,
                    execute=lambda: self._observe_lane(lookup, deadline=deadline),  # noqa: B023 - `ledger.resolve` calls `execute` before it returns, so the lambda only ever sees this lane's lookup
                )
                observation = lane_result.observation
                results.append(
                    ProviderLaneResult(
                        lane,
                        observation.status,
                        observation.candidates,
                        observation.accessed_at,
                        diagnostics=lane_result.diagnostics,
                        dispatch_lineage=observation.dispatch_lineage,
                        transformation_lineage=observation.transformation_lineage,
                        exhausted_dispatch=lane_result.exhausted_dispatch,
                        identity_refused_candidates=(
                            lane_result.identity_refused_candidates
                        ),
                    )
                )
        return provider_observation(
            self._name,
            tuple(results),
            authority="google_books",
            diagnostics=self._schema_diagnostics(),
            request_accounting=ledger.accounting(),
        )

    def _observe_lane(
        self,
        lookup: MetadataLookup,
        *,
        deadline: float | None,
    ) -> QualifiedLaneObservation:
        """Qualify one plan lane's answer.

        An ebook WORK lane walks its query ladder through `observe_work_ladder`,
        so a lane that admits nothing records the rungs it sent (#1499).
        """
        if (
            lookup.kind is ProviderQueryKind.WORK
            and lookup.audio is None
            and lookup.title is not None
            and lookup.authors
            and work_query_ladder(lookup.title, lookup.authors)
        ):
            return observe_work_ladder(
                lookup,
                lambda query: self._observe_work_query(
                    lookup, query, lookup.local_claims, deadline=deadline
                ),
                narrow=lambda query: self._observe_work_query(
                    lookup,
                    narrowing_work_query(query),
                    lookup.local_claims,
                    deadline=deadline,
                    query_retry=True,
                ),
            )
        return QualifiedLaneObservation(
            qualify_provider_observation(
                self._observe_lookup(lookup, deadline=deadline), lookup
            )
        )

    def _observe_lookup(
        self,
        lookup: MetadataLookup,
        *,
        deadline: float | None,
    ) -> ProviderObservation:
        local_claims = lookup.local_claims
        if lookup.kind is ProviderQueryKind.ISBN:
            family = lookup.matched_family
            if family is None:
                families = {
                    value
                    for claim in local_claims
                    if claim.kind is ClaimKind.ISBN
                    and claim.canonical is not None
                    and claim.applicability in {"ebook", "unknown"}
                    and claim.basis == "opening_matter"
                    and claim.rear_provenance is None
                    and (value := isbn_family(claim.canonical)) is not None
                }
                if len(families) != 1:
                    return self._result(lookup, ProviderStatus.INSUFFICIENT_INPUT)
                family = next(iter(families))
            # An owner-link ISBN is asked on its own lane, never compared.
            references = tuple(
                sorted(
                    claim.reference
                    for claim in lookup.query_claims
                    if claim.kind is ClaimKind.ISBN
                    and claim.canonical is not None
                    and isbn_family(claim.canonical) == family
                )
            )
            query = f"isbn:{family}"
        elif (
            lookup.kind is ProviderQueryKind.WORK
            and lookup.title is not None
            and lookup.authors
        ):
            family = None
            references = ()
            work_queries = work_query_ladder(
                lookup.title, lookup.authors, audiobook=lookup.audio is not None
            )
            if not work_queries:
                return self._result(lookup, ProviderStatus.INSUFFICIENT_INPUT)
        else:
            return self._result(lookup, ProviderStatus.INSUFFICIENT_INPUT)
        if lookup.kind is ProviderQueryKind.WORK:
            last = self._result(lookup, ProviderStatus.NO_MATCH)
            for work_query in work_queries:
                last = self._observe_work_query(
                    lookup,
                    work_query,
                    local_claims,
                    deadline=deadline,
                )
                if last.status is ProviderStatus.CANDIDATES:
                    return last
                if last.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED:
                    return self._observe_work_query(
                        lookup,
                        narrowing_work_query(work_query),
                        local_claims,
                        deadline=deadline,
                        query_retry=True,
                    )
                if last.status is not ProviderStatus.NO_MATCH:
                    return last
            return last
        try:
            payload = self._request(query, deadline=deadline)
            candidates = _candidates(
                self._name,
                payload,
                local_claims,
                requested_family=family,
                schema_rejections=lambda count: self._reject_schema_members(count),
            )
        except ProviderFailure as error:
            return self._result(lookup, error.status, references=references)
        except (
            EvidenceValueError,
            KeyError,
            TypeError,
            ValueError,
            UnicodeError,
            RecursionError,
        ):
            return self._result(lookup, ProviderStatus.MALFORMED, references=references)
        if len(candidates) > _MAX_RESULTS:
            return self._result(
                lookup,
                ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
                references=references,
            )
        if not candidates:
            return self._result(lookup, ProviderStatus.NO_MATCH, references=references)
        return self._result(
            lookup,
            ProviderStatus.CANDIDATES,
            candidates,
            references=references,
        )

    def _observe_work_query(
        self,
        lookup: MetadataLookup,
        work_query: WorkQuery,
        local_claims: tuple[LocalClaim, ...],
        *,
        deadline: float | None,
        query_retry: bool = False,
    ) -> ProviderObservation:
        query = _google_books_work_query(work_query)
        try:
            payload = self._request(
                query,
                deadline=deadline,
                query_retry=query_retry
                or work_query.rung is not WorkDispatchRung.NORMALIZED
                or work_query.candidate_limit_narrowing_retry,
            )
            candidates = _candidates(
                self._name,
                payload,
                local_claims,
                requested_family=None,
                schema_rejections=lambda count: self._reject_schema_members(count),
            )
        except ProviderFailure as error:
            return self._result(lookup, error.status)
        except (
            EvidenceValueError,
            KeyError,
            TypeError,
            ValueError,
            UnicodeError,
            RecursionError,
        ):
            return self._result(lookup, ProviderStatus.MALFORMED)
        if len(candidates) > _MAX_RESULTS:
            return self._result(lookup, ProviderStatus.CANDIDATE_LIMIT_EXCEEDED)
        if not candidates:
            return self._result(lookup, ProviderStatus.NO_MATCH)
        return self._result(
            lookup,
            ProviderStatus.CANDIDATES,
            candidates,
            dispatch_lineage=WorkDispatchLineage.from_query(work_query),
        )

    def owner_search(
        self, query: OwnerSearchQuery, *, deadline: float
    ) -> OwnerSearchAnswer:
        """One owner search of the volumes route, one attempt (#1477 S8).

        The title search sends the first rung's `q`, as a WORK lane does; the
        ISBN search sends `isbn:`. Only `maxResults` differs. A volume stating
        no ISBN is a card that cannot be chosen; one an ISBN search returns
        without that ISBN is dropped.
        """
        session = self._session.owner_search(
            _DiscoveryRequestLedger("google_books", "owner-search-v1")
        )

        def search() -> OwnerSearchAnswer:
            if query.lane == "title_authors":
                ladder = work_query_ladder(query.title or "", query.authors)
                if not ladder:
                    return OwnerSearchAnswer()
                q = _google_books_work_query(ladder[0])
            else:
                q = f"isbn:{query.isbn}"
            payload = self._request(
                q,
                deadline=deadline,
                session=session,
                max_results=OWNER_SEARCH_REQUEST_LIMIT,
            )
            return owner_search_page(
                _listed_volumes(payload, OWNER_SEARCH_REQUEST_LIMIT),
                lambda item: _owner_search_record(self._name, item, query.isbn),
            )

        return run_owner_search(session, search)

    def _result(
        self,
        lookup: MetadataLookup,
        status: ProviderStatus,
        candidates: tuple[ProviderCandidate, ...] = (),
        *,
        references: tuple[str, ...] = (),
        dispatch_lineage: WorkDispatchLineage | None = None,
    ) -> ProviderObservation:
        return ProviderObservation(
            self._name,
            status,
            references,
            candidates,
            lookup.kind,
            "google_books",
            accessed_at=self._session.accessed_at,
            diagnostics=self._schema_diagnostics(),
            dispatch_lineage=dispatch_lineage,
        )

    def _request(
        self,
        query: str,
        *,
        deadline: float | None,
        query_retry: bool = False,
        session: BoundedProviderSession | None = None,
        max_results: int = _MAX_RETURNED_RESULTS,
    ) -> dict[str, Any]:
        params = {
            "fields": _FIELDS,
            "maxResults": str(max_results),
            "printType": "books",
            "projection": "full",
            "q": query,
            "startIndex": "0",
        }
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        # The key travels in Google's API-key header, never the URL, so no
        # request line, proxy log or error that echoes a URL can carry it.
        if self._api_key is not None:
            headers["X-Goog-Api-Key"] = self._api_key
        return (session or self._session).request_json(
            GOOGLE_BOOKS_URL,
            params=params,
            headers=headers,
            deadline=deadline,
            query_retry=query_retry,
            classify=self._classify,
        )

    def _classify(self, facts: ProviderResponseFacts) -> ProviderFailure:
        failure = _classify(facts)
        if failure.category == "burst_throttled" and self._pacer is not None:
            self._pacer.hold_burst(_BURST_WINDOW_SECONDS)
        hold_spent_quota(self._pacer, failure)
        return failure


def _owner_search_record(
    provider: str, item: object, isbn: str | None
) -> OwnerSearchRecord | None:
    """One volume as an owner search card (#1477 S9).

    Its identity is its first checksum-valid ISBN, which is the work and the
    edition at once; a volume with none has no lookup identity.
    """
    if type(item) is not dict or set(item) != {"id", "volumeInfo"}:
        raise ValueError("provider candidate is malformed")
    volume_id, info = item["id"], item["volumeInfo"]
    if (
        type(volume_id) is not str
        or _VOLUME_ID.fullmatch(volume_id) is None
        or type(info) is not dict
    ):
        raise ValueError("provider volume is malformed")
    candidate = _candidate(
        provider,
        volume_id,
        info,
        (),
        requested_family=isbn,
        schema_rejections=lambda _: None,
    )
    if candidate is None:
        return None
    families = [
        family
        for claim in candidate.claims
        if claim.kind is ClaimKind.ISBN
        and claim.value is not None
        and (family := isbn_family(claim.value)) is not None
    ]
    identity = isbn if isbn is not None else (families[0] if families else None)
    return OwnerSearchRecord(candidate, identity, identity)


def _classify(facts: ProviderResponseFacts) -> ProviderFailure:
    """Read Google's own status and reason vocabulary off one response."""
    return _provider_error(
        facts.status_code,
        facts.payload,
        now=facts.now,
        retry_after=facts.headers.get("retry-after"),
    )


def _listed_volumes(payload: dict[str, Any], limit: int) -> list[Any]:
    """The volumes one search answered, none only where it counted none.

    An empty search states a zero total and no list, so an answer that states
    neither is malformed, never a no-match (#2585).
    """
    total = payload.get("totalItems")
    if type(total) is not int or total < 0:
        raise ValueError("provider result count is malformed")
    items = payload.get("items", [])
    if type(items) is not list or len(items) > limit:
        raise ValueError("provider candidate list is malformed")
    if (total == 0) != (not items):
        raise ValueError("provider result count is inconsistent")
    return items


def _candidates(
    provider: str,
    payload: dict[str, Any],
    local_claims: tuple[LocalClaim, ...],
    *,
    requested_family: str | None,
    schema_rejections: Callable[[int], None],
) -> tuple[ProviderCandidate, ...]:
    if set(payload) - {"items", "totalItems"}:
        raise ValueError("provider response is malformed")
    items = _listed_volumes(payload, _MAX_RETURNED_RESULTS)
    admitted: list[ProviderCandidate] = []
    for item in items:
        if type(item) is not dict or set(item) != {"id", "volumeInfo"}:
            raise ValueError("provider candidate is malformed")
        volume_id = item["id"]
        if type(volume_id) is not str or _VOLUME_ID.fullmatch(volume_id) is None:
            raise ValueError("provider volume identity is malformed")
        info = item["volumeInfo"]
        if type(info) is not dict:
            raise ValueError("provider volume is malformed")
        candidate = _candidate(
            provider,
            volume_id,
            info,
            local_claims,
            requested_family=requested_family,
            schema_rejections=schema_rejections,
        )
        if candidate is not None:
            admitted.append(candidate)
    identities = [value.identity for value in admitted]
    if len(set(identities)) != len(identities):
        raise ValueError("provider candidates are duplicated")
    return tuple(sorted(admitted, key=lambda value: value.identity))


def _candidate(
    provider: str,
    volume_id: str,
    info: dict[str, Any],
    local_claims: tuple[LocalClaim, ...],
    *,
    requested_family: str | None,
    schema_rejections: Callable[[int], None],
) -> ProviderCandidate | None:
    allowed = {
        "authors",
        "categories",
        "contentVersion",
        "description",
        "industryIdentifiers",
        "language",
        "pageCount",
        "printType",
        "publishedDate",
        "publisher",
        "subtitle",
        "title",
    }
    # Google may add optional volumeInfo fields.  They carry no identity or
    # required join material, so ignore them rather than discarding the safely
    # ISBN-anchored record.  Identity and ISBN binding below remain strict.
    # Deliberately do not retain or project unknown optional values.
    schema_rejections(len(set(info) - allowed))
    identity = "google-books-volume-" + volume_id
    identifiers = info.get("industryIdentifiers", [])
    if type(identifiers) is not list or len(identifiers) > _MAX_VALUES:
        raise ValueError("provider identifiers are malformed")
    isbns: list[str] = []
    for identifier in identifiers:
        if type(identifier) is not dict or set(identifier) != {
            "identifier",
            "type",
        }:
            raise ValueError("provider identifier is malformed")
        identifier_type = _text(identifier["type"])
        identifier_value = _text(identifier["identifier"])
        if identifier_type not in {"ISBN_10", "ISBN_13"}:
            continue
        compact = "".join(
            value for value in identifier_value if value.isdigit() or value in "Xx"
        ).upper()
        # A valid EAN-13 outside 978/979 is no ISBN (#2452): skip that value
        # alone. Another invalid ISBN is kept as a malformed claim (#2734).
        if isbn_family(compact) is None and isbn13_check_digit_valid(compact):
            continue
        isbns.append(compact)
    returned_families = {
        value for isbn in isbns if (value := isbn_family(isbn)) is not None
    }
    if requested_family is not None and requested_family not in returned_families:
        return None

    claims: list[ProviderClaim] = []

    def add(
        kind: ClaimKind,
        value: object,
        scope: ClaimScope,
        *,
        applicability: str = "not_applicable",
        role: str | None = None,
    ) -> None:
        state, exact = _field(kind, value)
        bare = ProviderClaim.create(
            provider=provider,
            candidate=identity,
            kind=kind,
            value=exact,
            state=state,
            scope=scope,
            applicability=applicability,
            role=role,
            raw_order=len(claims),
        )
        claims.append(
            ProviderClaim.create(
                provider=provider,
                candidate=identity,
                kind=kind,
                value=exact,
                state=state,
                scope=scope,
                applicability=applicability,
                role=role,
                raw_order=len(claims),
                links=comparison_links(bare, local_claims),
            )
        )

    # An invalid ISBN is a malformed claim and costs only itself (#2734).
    for isbn in sorted(set(isbns)):
        add(
            ClaimKind.ISBN,
            isbn,
            ClaimScope.EDITION,
            applicability=provider_isbn_applicability(isbn, local_claims),
        )
    add(ClaimKind.TITLE, info.get("title"), ClaimScope.WORK)
    add(ClaimKind.SUBTITLE, info.get("subtitle"), ClaimScope.WORK)
    authors = _optional_string_list(
        info.get("authors", []), _MAX_VALUES, schema_rejections
    )
    for author in authors:
        add(
            ClaimKind.CREATOR,
            author,
            ClaimScope.WORK,
            role="author",
        )
    if not authors:
        add(ClaimKind.CREATOR, None, ClaimScope.WORK, role="author")
    add(ClaimKind.PUBLISHER, info.get("publisher"), ClaimScope.EDITION)
    description = info.get("description")
    # Hostile markup is unprojectable rather than an apparent absence, and a
    # value that is not text stays what it is for the field to judge (#1424).
    projected, description_transformed, formatted = (
        projected_description(description)
        if type(description) is str
        else (description, False, None)
    )
    add(ClaimKind.DESCRIPTION, projected, ClaimScope.WORK)
    claims[-1] = formatted_claim(claims[-1], projected, formatted)
    add(ClaimKind.LANGUAGE, info.get("language"), ClaimScope.EDITION)

    evidence = _volume_evidence(info, description_transformed, schema_rejections)
    # Keep each returned occurrence.  Source ordinals are allocated before
    # canonical ordering so repeated provider values remain independently
    # attributable to this candidate.
    canonical_evidence = tuple(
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
            ),
        )
    )
    if len(canonical_evidence) > MAX_PROVIDER_EVIDENCE:
        raise ValueError("provider rich evidence exceeds its bound")
    return finalize_candidate_comparisons(
        ProviderCandidate(
            identity,
            "unresolved",
            tuple(claims),
            canonical_evidence,
        ),
        local_claims,
        provider,
    )


def _volume_evidence(
    info: dict[str, Any],
    description_transformed: bool,
    schema_rejections: Callable[[int], None],
) -> list[ProviderEvidence]:
    """A volume's rich evidence in the order Google states it."""
    evidence = [
        ProviderEvidence(
            ProviderEvidenceKind.EDITION_WORK_RELATION,
            "unresolved",
            ClaimScope.EDITION,
        )
    ]
    if description_transformed:
        evidence.append(
            ProviderEvidence(
                ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION,
                GOOGLE_BOOKS_HTML_VISIBLE_TEXT_VERSION,
                ClaimScope.WORK,
            )
        )
    for field, kind in (
        ("contentVersion", ProviderEvidenceKind.REVISION),
        ("publishedDate", ProviderEvidenceKind.PUBLICATION_DATE_TEXT),
    ):
        if info.get(field) is not None:
            try:
                evidence.append(
                    ProviderEvidence(kind, _text(info[field]), ClaimScope.EDITION)
                )
            except (ValueError, EvidenceValueError):
                schema_rejections(1)
    print_type = info.get("printType")
    if print_type is not None:
        try:
            # Google documents BOOK, MAGAZINE and ALL; only BOOK is usable as
            # physical-format evidence for this edition-level observation.
            normalized_print_type = _text(print_type)
            if normalized_print_type == "BOOK":
                evidence.append(
                    ProviderEvidence(
                        ProviderEvidenceKind.PHYSICAL_FORMAT,
                        normalized_print_type,
                        ClaimScope.EDITION,
                    )
                )
            elif normalized_print_type not in {"MAGAZINE", "ALL"}:
                schema_rejections(1)
        except (ValueError, EvidenceValueError):
            schema_rejections(1)
    pages = info.get("pageCount")
    if pages is not None:
        if (
            type(pages) is not int
            or isinstance(pages, bool)
            or not 1 <= pages <= 100_000
        ):
            schema_rejections(1)
            pages = None
        if pages is not None:
            evidence.append(
                ProviderEvidence(
                    ProviderEvidenceKind.PAGE_COUNT,
                    str(pages),
                    ClaimScope.EDITION,
                )
            )
    for category in _optional_string_list(
        info.get("categories", []), _MAX_VALUES, schema_rejections
    ):
        evidence.append(
            ProviderEvidence(
                ProviderEvidenceKind.SUBJECT,
                category,
                ClaimScope.WORK,
            )
        )
    return evidence


def _string_list(value: object, maximum: int) -> tuple[str, ...]:
    if type(value) is not list or len(value) > maximum:
        raise ValueError("provider string list is malformed")
    values = tuple(_text(item) for item in value)
    normalized = tuple(title_key(item) for item in values)
    if len(set(normalized)) != len(normalized):
        raise ValueError("provider string list is duplicated")
    return values


def _optional_string_list(
    value: object, maximum: int, schema_rejections: Callable[[int], None] | None = None
) -> tuple[str, ...]:
    """Keep valid optional members in source order without weakening IDs."""
    if type(value) is not list:
        if schema_rejections is not None:
            schema_rejections(1)
        return ()
    if len(value) > maximum:
        if schema_rejections is not None:
            # A rejected collection is one field-level diagnostic.  Its
            # members are deliberately not inspected or retained.
            schema_rejections(1)
        return ()
    members = StatedMembers[str]()
    for item in value:
        try:
            text = _text(item)
        except (ValueError, EvidenceValueError):
            if schema_rejections is not None:
                schema_rejections(1)
            continue
        members.add(item, text)
    return members.values


def _field(kind: ClaimKind, value: object) -> tuple[FieldState, str | None]:
    if value is None:
        return FieldState.ABSENT, None
    maximum = (
        MAX_DESCRIPTION_CHARACTERS
        if kind is ClaimKind.DESCRIPTION
        else MAX_SCALAR_CHARACTERS
    )
    try:
        text = claim_text(kind, value, maximum)
        if kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}:
            validate_observed_title(text)
        if kind is ClaimKind.ISBN and isbn_family(text) is None:
            raise ValueError("provider ISBN is malformed")
        return FieldState.VALID, text
    except (ValueError, EvidenceValueError):
        return (
            FieldState.OVERSIZED
            if type(value) is str and len(value) > maximum
            else FieldState.MALFORMED,
            None,
        )


def _text(value: object, maximum: int = MAX_SCALAR_CHARACTERS) -> str:
    return validate_projection_text(
        trimmed_text(value), "provider evidence value", maximum
    )


def _provider_error(
    status_code: int, payload: bytes, *, now: float, retry_after: str | None
) -> ProviderFailure:
    """Name one refusal. Only a rate limit that is neither the daily nor the
    burst limit takes the response's own wait; those two have fixed ones."""
    if status_code == 401:
        return ProviderFailure(ProviderStatus.AUTHENTICATION, category="http_401")
    reasons = _error_reasons(payload)
    daily = reasons & {"dailyLimitExceeded", "dailyLimitExceededUnreg"}
    burst = reasons & {"rateLimitExceeded", "userRateLimitExceeded"}
    # Google also names a spent day with a burst's own reason, and then only
    # the limit in the error's details says which it is (#2652).
    if (daily and reasons <= daily) or (
        burst and reasons <= burst and _names_only_the_daily_limit(payload)
    ):
        local = datetime.fromtimestamp(now, tz=_PACIFIC)
        reset = datetime.combine(
            local.date() + timedelta(days=1), datetime_time.min, tzinfo=_PACIFIC
        )
        return ProviderFailure(
            ProviderStatus.RATE_LIMITED,
            category="quota_exhausted",
            retry_after=max(1, math.ceil(reset.timestamp() - now)),
        )
    if burst and reasons <= burst:
        return ProviderFailure(
            ProviderStatus.RATE_LIMITED,
            category="burst_throttled",
            retry_after=_BURST_WINDOW_SECONDS,
        )
    if status_code == 429 or reasons & {
        "dailyLimitExceeded",
        "dailyLimitExceededUnreg",
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "quotaExceeded",
    }:
        return ProviderFailure(
            ProviderStatus.RATE_LIMITED,
            category="http_429",
            retry_after=retry_after_seconds(retry_after, now=now),
        )
    if reasons & {"keyInvalid", "ipRefererBlocked"}:
        return ProviderFailure(ProviderStatus.AUTHENTICATION, category="http_403")
    if status_code == 403:
        return ProviderFailure(ProviderStatus.AUTHORIZATION, category="http_403")
    return ProviderFailure(ProviderStatus.UNAVAILABLE, category=f"http_{status_code}")


def _error_reasons(payload: bytes) -> frozenset[str]:
    try:
        value = decode_json(payload)
        return frozenset(
            cast(str, item.get("reason"))
            for item in value.get("error", {}).get("errors", [])  # type: ignore[attr-defined]  # reason: the decoded payload is deliberately duck-typed here; a non-mapping body raises AttributeError, which this try block already catches.
            if type(item) is dict and type(item.get("reason")) is str
        )
    except (AttributeError, TypeError, ValueError, UnicodeError, RecursionError):
        return frozenset()


def _names_only_the_daily_limit(payload: bytes) -> bool:
    """Whether every limit Google's error details name is its daily one."""
    try:
        value = decode_json(payload)
        units = [
            item["metadata"].get("quota_unit")
            for item in value.get("error", {}).get("details", [])  # type: ignore[attr-defined]  # reason: the decoded payload is deliberately duck-typed here; a non-mapping body raises AttributeError, which this try block already catches.
            if item.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo"
        ]
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        UnicodeError,
        RecursionError,
    ):
        return False
    return bool(units) and all(unit == _DAILY_QUOTA_UNIT for unit in units)


def _google_books_work_query(value: WorkQuery) -> str:
    """Render the documented Google Books q grammar without changing identity."""
    title = value.title.replace('"', " ")
    authors = tuple(author.replace('"', " ") for author in value.authors)
    if value.candidate_limit_narrowing_retry:
        return f'intitle:"{title}" inauthor:"{" ".join(authors)}"'
    return " ".join(
        [f'intitle:"{title}"'] + [f'inauthor:"{author}"' for author in authors]
    )


GoogleBooksPacer = ProviderRequestPacer


__all__ = ["GOOGLE_BOOKS_URL", "GoogleBooksMetadataProvider", "GoogleBooksPacer"]
