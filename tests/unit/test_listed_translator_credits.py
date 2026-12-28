"""Translator credits a source lists inside its authors (#1878, ADR-0018).

Audible and Audnexus give a translator inside a product's authors, the role
after the name: "Name — Translator". These cases prove the closed suffix table,
the adapters' translator claims and their readback, the one predicate that
lifts the translation veto for a listed translator on Audible's title search
alone, the paths that read it, that every ASIN lane reads a listed translator
as an author as main did, the local drop against a listing naming the same translator,
the stored-author keep rule, and that nothing main c95cf4e matched is lost
(settlement 12): a recording its own ASIN names, stored authors naming the
listed credits, and the corroborated rule. Every title, name and identifier
here is synthetic.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from mechanical_librarian.adapters.persistence.provider_responses import (
    SQLiteProviderResponseStore,
)
from mechanical_librarian.adapters.providers import audible_catalog_metadata
from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    AudibleCatalogMetadataProvider,
)
from mechanical_librarian.adapters.providers.audiosilo_metadata import (
    AudioSiloMetadataProvider,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AUDNEXUS_BOOKS_URL,
    AudnexusMetadataProvider,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    _candidate as audnexus_candidate,
)
from mechanical_librarian.adapters.providers.response_reuse import (
    ProviderResponseReuse,
    RetainingProvider,
)
from mechanical_librarian.application import metadata_report as m
from mechanical_librarian.application.metadata_report import (
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.application.provider_retry_successor import _retry_plan
from mechanical_librarian.domain import metadata_report as d
from mechanical_librarian.domain import proposal_set as p
from mechanical_librarian.domain.audiobook_corroboration import (
    listed_translation_admissible,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderQueryKind,
    ProviderStatus,
    ReportValueError,
    TargetDestination,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAssessment,
    evaluate_report,
)
from mechanical_librarian.domain.work_identity import (
    PRODUCER_CREDIT_SUFFIXES,
    TRANSLATOR_CREDIT_SUFFIXES,
    comparison_author,
    split_credit_suffix,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.audiobook_providers import payload
from tests.support.metadata_report_doubles import single_track_audio_facts

_TITLE = "Plain Work"
_AUTHOR = "Author A"
_CREDIT = "Trans T — Translator"
_TRANSLATOR = "Trans T"
_NARRATOR = "Nell Reader"
_ASIN = "B000000001"
# 58,244 s locally: 970 minutes is inside the tight band, 900 outside the
# loose one.
_RUNTIME = "58244.201"
_DIGEST = "b" * 64


def _local(
    kind: ClaimKind,
    value: str,
    occurrence: int,
    *,
    basis: str = "embedded_tag",
    role: str | None = None,
    scope: ClaimScope | None = None,
) -> LocalClaim:
    return LocalClaim.create(
        kind=kind,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        basis=basis,
        checksum="not_applicable",
        applicability_basis="not_applicable",
        role=role,
        occurrence=occurrence,
        scope=scope,
    )


def _title_claim(title: str = _TITLE) -> LocalClaim:
    return _local(
        ClaimKind.TITLE, title, 0, basis="target_metadata", scope=ClaimScope.WORK
    )


def _claims(
    *,
    title: str = _TITLE,
    runtime: str | None = _RUNTIME,
    narrator: str | None = _NARRATOR,
    language: str | None = None,
) -> tuple[LocalClaim, ...]:
    return (
        _title_claim(title),
        *(() if runtime is None else (_local(ClaimKind.DURATION, runtime, 1),)),
        *(
            ()
            if narrator is None
            else (_local(ClaimKind.CONTRIBUTOR, narrator, 2, role="narrator"),)
        ),
        *(() if language is None else (_local(ClaimKind.LANGUAGE, language, 3),)),
    )


def _fields(
    authors: tuple[str, ...] = (_AUTHOR,),
    *,
    title: str = _TITLE,
    asin: str | None = None,
) -> tuple[TargetField, ...]:
    overrides = {
        TargetDestination.AUTHORS: TargetField(
            TargetDestination.AUTHORS, TargetFieldState.VALUE, authors
        )
    }
    if asin is not None:
        overrides[TargetDestination.ASIN] = TargetField(
            TargetDestination.ASIN, TargetFieldState.VALUE, asin
        )
    return tuple(
        overrides.get(field.destination, field)
        for field in default_target_fields(title)
    )


def _snapshot(
    authors: tuple[str, ...] = (_AUTHOR,),
    *,
    title: str = _TITLE,
    asin: str | None = None,
    media: str = "audiobook",
) -> TargetSnapshot:
    return TargetSnapshot(
        media,
        title,
        (TargetFile("a" * 64, "book.m4b", "m4b"),) if media == "audiobook" else (),
        fields=_fields(authors, title=title, asin=asin),
    )


def _plan(
    claims: tuple[LocalClaim, ...],
    authors: tuple[str, ...] = (_AUTHOR,),
    *,
    title: str = _TITLE,
    asin: str | None = None,
) -> m.MetadataDiscoveryPlan:
    return m.audiobook_discovery_plan(
        _snapshot(authors, title=title, asin=asin),
        claims,
        audio=single_track_audio_facts(_DIGEST),
    )


def _report(
    plan: m.MetadataDiscoveryPlan,
    observation: d.ProviderObservation,
    authors: tuple[str, ...] = (_AUTHOR,),
    *,
    title: str = _TITLE,
    asin: str | None = None,
) -> MetadataReport:
    report = MetadataReport.create(
        target=d.TargetFacts(
            "primary", "audio", "item-1", _fields(authors, title=title, asin=asin)
        ),
        file=d.FileFacts(0, "a" * 64, _DIGEST, "m4b"),
        local_claims=plan.local_claims,
        local_reasons=("embedded_tag_duration",),
        providers=(observation,),
        audio=plan.audio,
    )
    assert MetadataReport.from_json(report.to_json()) == report
    return report


def _json(value: object) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "application/json"}, json=value)


# -- Audible -----------------------------------------------------------------


def _product(
    *,
    asin: str = _ASIN,
    title: str = _TITLE,
    authors: tuple[str, ...] = (_AUTHOR, _CREDIT),
    narrators: tuple[str, ...] = (_NARRATOR,),
    minutes: int | None = 970,
    language: str | None = None,
    subtitle: str | None = None,
) -> dict[str, Any]:
    product: dict[str, Any] = {
        "asin": asin,
        "title": title,
        "authors": [{"name": value} for value in authors],
        "narrators": [{"name": value} for value in narrators],
    }
    if minutes is not None:
        product["runtime_length_min"] = minutes
    if language is not None:
        product["language"] = language
    if subtitle is not None:
        product["subtitle"] = subtitle
    return product


def _audible(
    handle: Callable[[httpx.Request], httpx.Response],
    responses: ProviderResponseReuse | None = None,
) -> AudibleCatalogMetadataProvider:
    return AudibleCatalogMetadataProvider(
        "audible",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        marketplaces=("us",),
        responses=responses,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _value: None,
        jitter=lambda: 0.0,
    )


def _searched(
    plan: m.MetadataDiscoveryPlan, *products: dict[str, Any]
) -> d.ProviderObservation:
    """The catalogue's walk of `plan`, every page answering `products`."""
    return _paged(plan, (products,))


def _paged(
    plan: m.MetadataDiscoveryPlan, pages: tuple[tuple[dict[str, Any], ...], ...]
) -> d.ProviderObservation:
    """The catalogue's walk of `plan`, search request n answering page n.

    Every request after the last page answers the last page again.
    """
    products = tuple(value for page in pages for value in page)
    searches: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if "/catalog/products/" in request.url.path:
            asin = request.url.path.rsplit("/", 1)[-1]
            return _json(
                {
                    "product": next(
                        (value for value in products if value["asin"] == asin),
                        products[0],
                    )
                }
            )
        searches.append(str(request.url))
        page = pages[min(len(searches), len(pages)) - 1]
        return _json({"total_results": len(page), "products": list(page)})

    provider = _audible(handle)
    try:
        return m.observe_provider(
            "audible", "audible_catalog", provider, plan
        ).observation
    finally:
        provider._client.close()


def _audible_candidate(
    product: dict[str, Any], claims: tuple[LocalClaim, ...] = ()
) -> ProviderCandidate:
    return audible_catalog_metadata._candidate(
        "audible",
        product,
        claims,
        marketplace="us",
        schema_rejections=lambda _count: None,
    )


def _claims_of(
    candidate: ProviderCandidate, kind: ClaimKind, role: str | None = None
) -> tuple[ProviderClaim, ...]:
    return tuple(
        claim
        for claim in candidate.claims
        if claim.kind is kind and (role is None or claim.role == role)
    )


# -- Audnexus ----------------------------------------------------------------


def _book(**changes: object) -> dict[str, Any]:
    book = copy.deepcopy(payload("audnexus_book"))
    book["authors"] = [
        {"name": "Corin Halloway"},
        {"name": "Trans T — Translator"},
    ]
    book.update(changes)
    return book


def _audnexus_observation(
    plan: m.MetadataDiscoveryPlan, book: dict[str, Any]
) -> d.ProviderObservation:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/chapters"):
            return _json(payload("audnexus_chapters"))
        assert str(request.url).startswith(AUDNEXUS_BOOKS_URL)
        return _json(book)

    provider = AudnexusMetadataProvider(
        "audnexus",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        marketplaces=("us",),
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _value: None,
        jitter=lambda: 0.0,
    )
    try:
        return m.observe_provider("audnexus", "audnexus", provider, plan).observation
    finally:
        provider._client.close()


_EMBER = "Ember Tide Protocol"
_CORIN = "Corin Halloway"
_ILSA = "Ilsa Brandt"
_NEXUS_ASIN = "B0SYNE7P1K"


def _kept(observation: d.ProviderObservation) -> bool:
    """Whether the lane kept its product as the corroborated recording."""
    return any(
        any(
            value.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
            for value in candidate.evidence
        )
        for candidate in observation.candidates
    )


# -- T1: the table, the split and the compared authors -----------------------


def test_the_translator_table_holds_the_seen_words_only() -> None:
    assert set(TRANSLATOR_CREDIT_SUFFIXES) == {
        "translator",
        "traducteur",
        "übersetzer",
        "tradução",
    }
    assert not set(TRANSLATOR_CREDIT_SUFFIXES) & set(PRODUCER_CREDIT_SUFFIXES)


@pytest.mark.parametrize(
    "credit",
    (
        "Trans T — Translator",
        "Trans T - translator",
        "Trans T – TRANSLATOR",
        "Trans T - traducteur",
        "Trans T - Übersetzer",
        "Trans T - U\u0308bersetzer",
        "Trans T - Tradução",
        "Trans T -  translator ",
    ),
)
def test_a_translator_suffix_splits_off_a_credit(credit: str) -> None:
    assert split_credit_suffix(credit, TRANSLATOR_CREDIT_SUFFIXES) == (
        _TRANSLATOR,
        "translator",
    )


@pytest.mark.parametrize(
    "credit",
    (
        "Trans T",
        "Trans T - tarducteur",
        "Trans T - illustrator",
        "Trans T - introduction",
        "Trans T - foreword",
        "Trans T-translator",
        " - translator",
        "Trans T - translator - narrator",
    ),
)
def test_a_credit_without_a_seen_translator_word_is_an_author(credit: str) -> None:
    assert split_credit_suffix(credit, TRANSLATOR_CREDIT_SUFFIXES) is None


_HYPHENED = "Trans T - translator"


def test_a_local_translator_credit_is_left_out_only_against_its_own_listing() -> None:
    listed = _audible_candidate(_product())
    plain = _audible_candidate(_product(authors=(_AUTHOR,)))
    other = _audible_candidate(_product(authors=(_AUTHOR, "Other O — Translator")))
    stored = (_AUTHOR, _HYPHENED)

    # Left out only where the product lists that same translator (#1878, 13).
    assert d.listed_translation_local_authors(listed, stored) == (_AUTHOR,)
    assert d.listed_translation_local_authors(plain, stored) == stored
    assert d.listed_translation_local_authors(other, stored) == stored
    # A local credit naming the translator without a suffix is kept ("Not now").
    assert d.listed_translation_local_authors(listed, (_AUTHOR, _TRANSLATOR)) == (
        _AUTHOR,
        _TRANSLATOR,
    )
    # The one-credit reading is still the producer reading alone (#1880).
    assert comparison_author(_CREDIT) == _CREDIT


def test_a_product_is_read_as_listed_only_where_main_admits_it() -> None:
    listed = _audible_candidate(_product(authors=(_CREDIT, _AUTHOR)))

    # The credits as the source listed them, in its own order.
    assert d.listed_credit_authors(listed) == (_CREDIT, _AUTHOR)
    assert (
        d.listed_credit_authors(_audible_candidate(_product(authors=(_AUTHOR,)))) == ()
    )
    sole = _audible_candidate(_product(authors=(_CREDIT,)))
    assert d.listed_credit_authors(sole) == (_CREDIT,)
    # The earlier reading admits exactly what main's exact comparison
    # admitted, the translator one more author and the stored authors as
    # stored, in order (checked against main c95cf4e's own tree).
    for stored in ((_HYPHENED, _AUTHOR), (_CREDIT, _AUTHOR)):
        assert d.listed_exact_reading_admission(listed, _TITLE, stored).admitted
    for other in (
        (_AUTHOR, _HYPHENED),
        (_AUTHOR,),
        (_AUTHOR, _TRANSLATOR),
        (_HYPHENED, _AUTHOR, "B B"),
    ):
        assert not d.listed_exact_reading_admission(listed, _TITLE, other).admitted
    # A product listing no translator has no earlier reading.
    plain = _audible_candidate(_product(authors=(_AUTHOR,)))
    assert not d.listed_exact_reading_admission(plain, _TITLE, (_AUTHOR,)).admitted


# -- T2: Audible's projection, its round trip and a sole translator ----------


def test_audible_projects_a_listed_translator_as_a_translator_claim() -> None:
    candidate = _audible_candidate(_product())

    assert (_AUTHOR,) == tuple(
        claim.value for claim in _claims_of(candidate, ClaimKind.CREATOR)
    )
    (translator,) = _claims_of(candidate, ClaimKind.CONTRIBUTOR, "translator")
    assert (
        translator.value,
        translator.listed_credit,
        translator.state,
        translator.scope,
    ) == (_TRANSLATOR, _CREDIT, FieldState.VALID, ClaimScope.WORK)
    data = translator.to_data()
    assert data["listed_credit"] == _CREDIT
    assert d._provider_claim_from_data(data) == translator
    # No other claim says anything about a listed credit.
    assert all(
        "listed_credit" not in claim.to_data()
        for claim in candidate.claims
        if claim is not translator
    )
    narrators = _claims_of(candidate, ClaimKind.CONTRIBUTOR, "narrator")
    assert (_NARRATOR,) == tuple(claim.value for claim in narrators)


def test_a_listed_credit_is_read_back_only_on_its_own_translator() -> None:
    candidate = _audible_candidate(_product())
    (translator,) = _claims_of(candidate, ClaimKind.CONTRIBUTOR, "translator")
    (narrator,) = _claims_of(candidate, ClaimKind.CONTRIBUTOR, "narrator")
    data = translator.to_data()

    for changed in (
        {**data, "listed_credit": None},
        {**data, "listed_credit": "Other O — Translator"},
        {**data, "listed_credit": "Trans T — Illustrator"},
        {**data, "listed_credit": 7},
        {**narrator.to_data(), "listed_credit": "Nell Reader — Translator"},
    ):
        with pytest.raises(ReportValueError):
            d._provider_claim_from_data(changed)
    with pytest.raises(ReportValueError):
        replace(narrator, listed_credit="Nell Reader — Translator")


def test_a_listing_whose_only_author_is_a_translator_has_no_author() -> None:
    candidate = _audible_candidate(_product(authors=(_CREDIT,)))

    (creator,) = _claims_of(candidate, ClaimKind.CREATOR)
    assert (creator.state, creator.value, creator.role) == (
        FieldState.ABSENT,
        None,
        "author",
    )
    assert not d.provider_candidate_exact_work_identity_admission(
        candidate, _TITLE, (_TRANSLATOR,), audiobook=True
    ).admitted
    assert not listed_translation_admissible(
        candidate, _TITLE, (_TRANSLATOR,), _claims(), ()
    )


# -- T3: Audnexus's projection and the fed ASIN lane -------------------------


def _fed_claims(
    asin: str = _NEXUS_ASIN, *, narrator: str | None = _ILSA
) -> tuple[LocalClaim, ...]:
    return (
        *_claims(title=_EMBER, narrator=narrator),
        _local(
            ClaimKind.ASIN, asin, 0, basis="target_metadata", scope=ClaimScope.EDITION
        ),
    )


def _fed_plan(
    claims: tuple[LocalClaim, ...], authors: tuple[str, ...] = (_CORIN,)
) -> m.MetadataDiscoveryPlan:
    snapshot = _snapshot(authors, title=_EMBER, asin=_NEXUS_ASIN)
    feed = m.audiobook_asin_feed_plan(
        snapshot,
        m.audiobook_discovery_plan(
            snapshot, claims, audio=single_track_audio_facts(_DIGEST)
        ),
        (),
    )
    assert feed is not None
    return feed


def test_audnexus_projects_a_listed_translator_as_a_translator_claim() -> None:
    candidate = audnexus_candidate(
        "audnexus",
        _book(),
        (),
        marketplace="us",
        chapters=None,
        schema_rejections=lambda _count: None,
    )

    assert (_CORIN,) == tuple(
        claim.value for claim in _claims_of(candidate, ClaimKind.CREATOR)
    )
    (translator,) = _claims_of(candidate, ClaimKind.CONTRIBUTOR, "translator")
    assert (translator.value, translator.listed_credit) == (
        _TRANSLATOR,
        "Trans T — Translator",
    )


@pytest.mark.parametrize("narrator", (_ILSA, None))
def test_a_fed_asin_lane_reads_a_listed_translator_as_main_does(
    narrator: str | None,
) -> None:
    # An ASIN lane never lifts (#1878 as decided): it reads the listed
    # translator as one more author, as main did, so the stored author alone
    # does not name the listing's work and the product is not kept, with or
    # without agreeing narrators. The gain given up: fix rounds 1-5 kept it
    # here with agreeing narrators.
    plan = _fed_plan(_fed_claims(narrator=narrator))
    observation = _audnexus_observation(plan, _book())

    assert not _kept(observation)
    report = _report(plan, observation, (_CORIN,), title=_EMBER, asin=_NEXUS_ASIN)
    (provider,) = report.providers
    (candidate,) = provider.candidates
    assert not p.provider_candidate_represents_target_work(report, provider, candidate)


# -- T4: band admission, readback and the proposal set -----------------------


def test_a_tight_listed_translation_admits_on_the_band_and_replays() -> None:
    plan = _plan(_claims())
    observation = _searched(plan, _product())

    (lane,) = observation.lanes
    assert ProviderStatus.CANDIDATES is lane.status
    report = _report(plan, observation)
    (provider,) = report.providers
    (candidate,) = provider.candidates
    assert _claims_of(candidate, ClaimKind.CONTRIBUTOR, "translator")
    assert p.provider_candidate_represents_target_work(report, provider, candidate)


def test_a_held_catalogue_answer_is_read_again_with_this_projection(
    tmp_path: Path,
) -> None:
    # The response store keeps a provider's body bytes alone (ADR-0101), and a
    # held body is handed to the adapter's current reader in place of the
    # network: a preparation after a derived regeneration projects a body kept
    # by an earlier build with this build's translator reading (#1878, 9).
    plan = _plan(_claims())
    store = SQLiteProviderResponseStore.open(tmp_path / "provider-responses.sqlite")
    try:

        def observe(
            handle: Callable[[httpx.Request], httpx.Response],
        ) -> d.ProviderObservation:
            reuse = ProviderResponseReuse(store, "audible_catalog", False)
            provider = _audible(handle, reuse)
            try:
                return m.observe_provider(
                    "audible",
                    "audible_catalog",
                    RetainingProvider(provider, reuse),
                    plan,
                ).observation
            finally:
                provider._client.close()

        def answer(request: httpx.Request) -> httpx.Response:
            return _json({"total_results": 1, "products": [_product()]})

        def never(request: httpx.Request) -> httpx.Response:
            raise AssertionError("a held answer was asked for again")

        live = observe(answer)
        (kept,) = store._connection.execute(
            "SELECT count(*) FROM provider_responses"
        ).fetchone()
        assert kept >= 1
        held = observe(never)
    finally:
        store.close()

    assert held == live
    (candidate,) = held.candidates
    (translator,) = _claims_of(candidate, ClaimKind.CONTRIBUTOR, "translator")
    assert (translator.value, translator.listed_credit) == (_TRANSLATOR, _CREDIT)


def test_the_listed_translation_rule_reads_the_band_alone() -> None:
    lifted = _audible_candidate(_product(), _claims())
    admission = d.provider_candidate_set_work_identity_admission(
        (lifted,),
        _TITLE,
        (_AUTHOR,),
        d.WorkDispatchLineage.from_query(
            d.work_query_ladder(_TITLE, (_AUTHOR,), audiobook=True)[0]
        ),
        audiobook=True,
        band_claims=_claims(),
    )
    assert admission.admitted
    # Without band claims the veto stands, as for every unwidened set.
    assert not d.provider_candidate_set_work_identity_admission(
        (lifted,),
        _TITLE,
        (_AUTHOR,),
        d.WorkDispatchLineage.from_query(
            d.work_query_ladder(_TITLE, (_AUTHOR,), audiobook=True)[0]
        ),
        audiobook=True,
    ).admitted


# -- T5: what still refuses --------------------------------------------------


def _adapter_claim(candidate: ProviderCandidate, role: str) -> ProviderCandidate:
    return replace(
        candidate,
        claims=(
            *candidate.claims,
            ProviderClaim.create(
                provider="audible",
                candidate=candidate.identity,
                kind=ClaimKind.CONTRIBUTOR,
                value="Other O",
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role=role,
                raw_order=len(candidate.claims),
            ),
        ),
    )


def _abridged(
    candidate: ProviderCandidate, statement: str = "abridged"
) -> ProviderCandidate:
    return replace(
        candidate,
        evidence=d.canonical_provider_evidence(
            [
                *candidate.evidence,
                ProviderEvidence(
                    ProviderEvidenceKind.EDITION_STATEMENT,
                    statement,
                    ClaimScope.EDITION,
                ),
            ]
        ),
    )


@pytest.mark.parametrize(
    ("candidate", "authors", "claims", "title"),
    (
        (_audible_candidate(_product(authors=(_CREDIT,))), (_TRANSLATOR,), None, None),
        (
            _audible_candidate(_product(language="german")),
            (_AUTHOR,),
            _claims(language="english"),
            None,
        ),
        (
            _abridged(_audible_candidate(_product())),
            (_AUTHOR,),
            _claims(title="Plain Work (Unabridged)"),
            "Plain Work (Unabridged)",
        ),
        (
            _abridged(_audible_candidate(_product()), "dramatized"),
            (_AUTHOR,),
            _claims(title="Plain Work (Unabridged)"),
            "Plain Work (Unabridged)",
        ),
        (
            _adapter_claim(_audible_candidate(_product()), "adapter"),
            (_AUTHOR,),
            None,
            None,
        ),
        (
            _adapter_claim(_audible_candidate(_product()), "abridger"),
            (_AUTHOR,),
            None,
            None,
        ),
        (
            _audible_candidate(_product(subtitle="A Translated Edition")),
            (_AUTHOR,),
            None,
            None,
        ),
        (_audible_candidate(_product(minutes=900)), (_AUTHOR,), None, None),
        (
            _audible_candidate(_product(narrators=("Otto Voice",))),
            (_AUTHOR,),
            None,
            None,
        ),
        (_audible_candidate(_product(narrators=())), (_AUTHOR,), None, None),
        (_audible_candidate(_product()), (_AUTHOR,), _claims(narrator=None), None),
        (_audible_candidate(_product()), (_AUTHOR, "Author B"), None, None),
        (_audible_candidate(_product()), ("Author B",), None, None),
        (
            _audible_candidate(_product(authors=(_AUTHOR, "Author B", _CREDIT))),
            (_AUTHOR,),
            None,
            None,
        ),
        (_audible_candidate(_product(authors=(_AUTHOR,))), (_AUTHOR,), None, None),
    ),
    ids=(
        "sole_author_translator",
        "languages_differ",
        "abridged_against_unabridged",
        "dramatised_against_reading",
        "adapter",
        "abridger",
        "title_variant",
        "outside_tight_band",
        "narrators_disjoint",
        "product_narrators_unknown",
        "local_narrators_unknown",
        "local_author_missing_from_listing",
        "remaining_authors_differ",
        "listing_adds_an_author",
        "no_listed_translator",
    ),
)
def test_a_listed_translation_is_refused_outside_the_rule(
    candidate: ProviderCandidate,
    authors: tuple[str, ...],
    claims: tuple[LocalClaim, ...] | None,
    title: str | None,
) -> None:
    local = _claims() if claims is None else claims
    assert not listed_translation_admissible(
        candidate, title or _TITLE, authors, local, ()
    )


def test_the_refused_variants_admit_without_their_variant() -> None:
    # The controls the refusals above vary from: the same unabridged local
    # title admits the plain product, and the plain local claims admit it.
    unabridged = "Plain Work (Unabridged)"
    assert listed_translation_admissible(
        _audible_candidate(_product()),
        unabridged,
        (_AUTHOR,),
        _claims(title=unabridged),
        (),
    )
    assert listed_translation_admissible(
        _audible_candidate(_product()), _TITLE, (_AUTHOR,), _claims(), ()
    )


def test_a_listed_translation_is_refused_with_both_languages_stated_apart() -> None:
    plan = _plan(_claims(language="english"))

    observation = _searched(plan, _product(language="german"))

    assert ProviderStatus.CANDIDATES is not observation.status


def test_a_listed_translation_outside_the_tight_band_is_refused() -> None:
    plan = _plan(_claims())

    assert (
        ProviderStatus.CANDIDATES is not _searched(plan, _product(minutes=900)).status
    )


def _corroborated(
    authors: tuple[str, ...], local_authors: tuple[str, ...] = (_AUTHOR,)
) -> bool:
    from mechanical_librarian.domain.audiobook_corroboration import (
        corroborated_recording_candidate,
    )

    candidate = _audible_candidate(
        _product(title="Plain Work Saga", authors=authors), _claims()
    )
    return (
        corroborated_recording_candidate(
            (candidate,),
            _TITLE,
            local_authors,
            _claims(),
            d.RecordingCorroboration(narrators=(_NARRATOR,)),
        )
        is candidate
    )


def test_the_corroborated_rule_reads_the_authors_a_listed_translator_leaves() -> None:
    # The positive control: the rule admits this title without a translator.
    assert _corroborated((_AUTHOR,))
    # A listed translator no longer vetoes it, as when the translator was one
    # more author (#1878, settlement 12a).
    assert _corroborated((_AUTHOR, _CREDIT))
    assert _corroborated((_AUTHOR, _CREDIT), (_AUTHOR, _HYPHENED))
    # It reads the translator as one more author, as main did: a listing that
    # shares its translator with the local authors is admitted as before
    # (settlement 12b), and one that shares nothing is still refused.
    assert _corroborated(("Author B", _CREDIT), (_AUTHOR, _HYPHENED))
    assert _corroborated(("Author B", _CREDIT), (_AUTHOR, _TRANSLATOR))
    assert not _corroborated(("Author B", _CREDIT))
    assert not _corroborated(("Author B",))
    # Any other veto still refuses.
    from mechanical_librarian.domain.audiobook_corroboration import (
        corroborated_recording_candidate,
    )

    abridged = _adapter_claim(
        _audible_candidate(_product(title="Plain Work Saga"), _claims()), "abridger"
    )
    assert (
        corroborated_recording_candidate(
            (abridged,),
            _TITLE,
            (_AUTHOR,),
            _claims(),
            d.RecordingCorroboration(narrators=(_NARRATOR,)),
        )
        is None
    )


# -- T6: a structured translator still vetoes --------------------------------


def test_a_structured_translator_still_vetoes() -> None:
    structured = _adapter_claim(
        _audible_candidate(_product(authors=(_AUTHOR,))), "translator"
    )

    assert d._provider_candidate_has_work_identity_veto(structured, lifted=True)
    assert not listed_translation_admissible(structured, _TITLE, (_AUTHOR,), _claims())
    listed = _audible_candidate(_product())
    assert d._provider_candidate_has_work_identity_veto(listed)
    assert not d._provider_candidate_has_work_identity_veto(listed, lifted=True)


# -- T7 and T8: ebooks, and the local drop -----------------------------------


def test_an_ebook_never_lifts_a_listed_translator() -> None:
    candidate = _audible_candidate(_product())

    assert not d.provider_candidate_exact_work_identity_admission(
        candidate, _TITLE, (_AUTHOR,)
    ).admitted
    assert not d.provider_candidate_set_work_identity_admission(
        (candidate,),
        _TITLE,
        (_AUTHOR,),
        d.WorkDispatchLineage.from_query(d.work_query_ladder(_TITLE, (_AUTHOR,))[0]),
    ).admitted


def test_a_local_translator_credit_is_compared_as_stored() -> None:
    # The lanes ask with the stored credit, for every medium, as before: a
    # local translator credit is left out only against a product listing that
    # same translator (#1878, settlement 13).
    stored = (_AUTHOR, _CREDIT)
    plan = _plan(_claims(), stored)
    (lane,) = (value for value in plan.lanes if value.kind is ProviderQueryKind.WORK)
    assert stored == lane.authors
    assert stored == m.metadata_lookup(_snapshot(stored, media="ebook"), ()).authors
    assert stored == m.metadata_lookup(_snapshot(stored), ()).authors

    observation = _searched(plan, _product())
    report = _report(plan, observation, stored)
    (provider,) = report.providers
    assert p.provider_candidate_represents_target_work(
        report, provider, provider.candidates[0]
    )
    # The record keeps its credit: the listing's authors preserve it.
    assert _alternatives(report, TargetDestination.AUTHORS) == [
        (ProposalAssessment.PRESERVES_TARGET, stored)
    ]


# -- Settlements 12 and 13: nothing main matched is lost ----------------------


def _walk_admits(
    stored: tuple[str, ...],
    product: dict[str, Any],
    claims: tuple[LocalClaim, ...],
) -> bool:
    """Whether the catalogue walk admits `product`, and the report replays it."""
    plan = _plan(claims, stored)
    observation = _searched(plan, product)
    if ProviderStatus.CANDIDATES is not observation.status:
        return False
    report = _report(plan, observation, stored)
    (provider,) = report.providers
    return all(
        p.provider_candidate_represents_target_work(report, provider, candidate)
        for candidate in provider.candidates
    )


@pytest.mark.parametrize("credit", (_CREDIT, _HYPHENED))
@pytest.mark.parametrize(
    ("product", "claims"),
    (
        (_product(), _claims(narrator=None)),
        (_product(minutes=None), _claims()),
        (_product(narrators=()), _claims()),
    ),
    ids=("no_local_narrator", "listing_states_no_runtime", "listing_names_no_narrator"),
)
def test_stored_authors_naming_the_listed_credits_still_match(
    credit: str, product: dict[str, Any], claims: tuple[LocalClaim, ...]
) -> None:
    # Reviewer probe (a): main matched these, the translator one more author
    # on both sides, and 93e24a7 refused them for want of the lift's narrator
    # or band guards. Read as listed, they match exactly as before.
    assert _walk_admits((_AUTHOR, credit), product, claims)


def test_a_fed_asin_lane_keeps_stored_authors_naming_the_listed_credits() -> None:
    # Reviewer probe (b): the ASIN comes from the target's metadata, the tags
    # credit no narrator, and the stored authors are the listing's credits.
    stored = (_CORIN, "Trans T — Translator")
    plan = _fed_plan(_fed_claims(narrator=None), stored)
    observation = _audnexus_observation(plan, _book())

    assert _kept(observation)
    report = _report(plan, observation, stored, title=_EMBER, asin=_NEXUS_ASIN)
    (provider,) = report.providers
    (candidate,) = provider.candidates
    assert p.provider_candidate_represents_target_work(report, provider, candidate)
    # Stored authors that name only the author still need the narrators.
    assert not _kept(
        _audnexus_observation(_fed_plan(_fed_claims(narrator=None)), _book())
    )


def test_the_corroborated_rule_still_admits_a_translated_listing() -> None:
    # Reviewer probe (c): a title only the corroborated rule relates.
    assert _walk_admits(
        (_AUTHOR,),
        _product(title="Plain Work Saga", authors=(_AUTHOR, _CREDIT)),
        _claims(),
    )
    assert not _walk_admits(
        (_AUTHOR,),
        _product(title="Plain Work Saga", authors=("Author B", _CREDIT)),
        _claims(),
    )


def test_a_translated_tag_matches_a_listing_naming_the_same_translator() -> None:
    # The Season-of-Storms shape: the tags and the listing both credit the
    # translator, each in its own form, inside the band, narrators agreeing.
    stored = (_AUTHOR, _HYPHENED)
    plan = _plan(_claims(), stored)
    observation = _searched(plan, _product())

    assert ProviderStatus.CANDIDATES is observation.status
    report = _report(plan, observation, stored)
    (provider,) = report.providers
    assert p.provider_candidate_represents_target_work(
        report, provider, provider.candidates[0]
    )
    assert _alternatives(report, TargetDestination.AUTHORS) == [
        (ProposalAssessment.PRESERVES_TARGET, stored)
    ]


@pytest.mark.parametrize(
    ("product", "claims"),
    (
        (
            _product(authors=(_AUTHOR,), language="english", narrators=("X Y",)),
            _claims(language="german"),
        ),
        (_product(authors=(_AUTHOR,), minutes=None), _claims(narrator=None)),
    ),
    ids=("languages_apart", "listing_states_no_runtime"),
)
def test_a_translated_tag_never_matches_a_listing_naming_no_translator(
    product: dict[str, Any], claims: tuple[LocalClaim, ...]
) -> None:
    # Reviewer finding 4: the item's own translator credit is evidence that it
    # is a translation, so against a listing that lists no translator it is
    # compared as stored, and the original's listing is refused, as before.
    plan = _plan(claims, (_AUTHOR, _HYPHENED))

    assert ProviderStatus.CANDIDATES is not _searched(plan, product).status


_UNACCENTED = "Elena Garcia Ortiz"
_ACCENTED = "Elena García Ortiz"


@pytest.mark.parametrize(
    ("stored", "listed", "product", "claims"),
    (
        (
            (_UNACCENTED, _CREDIT),
            (_ACCENTED, _CREDIT),
            {},
            {"narrator": None},
        ),
        ((_UNACCENTED, _CREDIT), (_ACCENTED, _CREDIT), {"minutes": None}, {}),
        (
            (_UNACCENTED, _CREDIT),
            (_ACCENTED, _CREDIT),
            {"narrators": ()},
            {"narrator": None},
        ),
        (
            ("J R Penman", _CREDIT),
            ("J. R. Penman", _CREDIT),
            {"narrators": ()},
            {"narrator": None},
        ),
        (("J R Penman", _CREDIT), ("J. R. Penman", _CREDIT), {}, {"narrator": None}),
    ),
    ids=(
        "accents_no_local_narrator",
        "accents_listing_states_no_runtime",
        "accents_no_narrators",
        "initials_no_narrators",
        "initials_no_local_narrator",
    ),
)
def test_main_folded_spellings_still_match_beside_the_listed_credit(
    stored: tuple[str, ...],
    listed: tuple[str, ...],
    product: dict[str, Any],
    claims: dict[str, Any],
) -> None:
    # Re-review finding 1: main admitted these through its Latin and
    # initials folds, the translator one more author on both sides. Main's
    # own reading decides first, so they still match.
    assert _walk_admits(stored, _product(authors=listed, **product), _claims(**claims))


def _walk_identities(
    stored: tuple[str, ...],
    products: tuple[dict[str, Any], ...],
    claims: tuple[LocalClaim, ...],
) -> tuple[str, ...]:
    """The products the catalogue walk admits from one answer, and replays."""
    plan = _plan(claims, stored)
    observation = _searched(plan, *products)
    if ProviderStatus.CANDIDATES is not observation.status:
        return ()
    report = _report(plan, observation, stored)
    (provider,) = report.providers
    assert all(
        p.provider_candidate_represents_target_work(report, provider, candidate)
        for candidate in provider.candidates
    )
    return tuple(sorted(candidate.identity for candidate in provider.candidates))


def test_band_first_keeps_main_choice_beside_a_translated_second_listing() -> None:
    # Re-review finding 2: the same recording sold under a second ASIN whose
    # listing puts the translator among the authors adds a tight sibling,
    # but main chose the tight untranslated listing and still does.
    untranslated = (
        _product(asin="B000000011", authors=(_AUTHOR,)),
        _product(asin="B000000013", authors=(_AUTHOR,), minutes=900),
    )
    second = _product(asin="B000000012")

    assert _walk_identities((_AUTHOR,), untranslated, _claims()) == (
        "audible-product-B000000011",
    )
    assert _walk_identities((_AUTHOR,), (*untranslated, second), _claims()) == (
        "audible-product-B000000011",
    )


@pytest.mark.parametrize("translated_first", [False, True])
def test_a_lifted_listing_never_displaces_main_corroborated_choice(
    translated_first: bool,
) -> None:
    # Re-review at 8c66b0a, finding 1: main's corroborated rule admits the
    # tight listing that adds a second credited author, though the band
    # refuses it. The tight listing that puts the translator among the
    # authors is admitted by the lift alone, and the lift runs only after
    # every reading main made refuses, so main's choice still stands.
    coauthored = _listing("B000000011", (_AUTHOR, "Author B"))
    translated = _listing("B000000012", (_AUTHOR, _CREDIT))
    products = (
        (translated, coauthored) if translated_first else (coauthored, translated)
    )

    assert _walk_identities((_AUTHOR,), (coauthored,), _claims()) == (
        "audible-product-B000000011",
    )
    assert _walk_identities((_AUTHOR,), (translated,), _claims()) == (
        "audible-product-B000000012",
    )
    assert _walk_identities((_AUTHOR,), products, _claims()) == (
        "audible-product-B000000011",
    )


_NOVEL = "Plain Work: A Novel"
_OTHER_VOICE = "Other Voice"


def _duet_claims(title: str = _TITLE) -> tuple[LocalClaim, ...]:
    """A recording two narrators read, so two disjoint listed casts agree."""
    return (
        *_claims(title=title),
        _local(ClaimKind.CONTRIBUTOR, _OTHER_VOICE, 3, role="narrator"),
    )


def _paged_walk(
    pages: tuple[tuple[dict[str, Any], ...], ...], title: str
) -> tuple[str, ...]:
    """The products the walk over `pages` admits, its report read back.

    The report is created (its validation replays every lane), read back
    from JSON, and each kept product replays as the target work.
    """
    stored = (_AUTHOR,)
    plan = _plan(_duet_claims(title), stored, title=title)
    observation = _paged(plan, pages)
    report = _report(plan, observation, stored, title=title)
    (provider,) = report.providers
    assert all(
        p.provider_candidate_represents_target_work(report, provider, candidate)
        for candidate in provider.candidates
    )
    evaluate_report(report)
    if ProviderStatus.CANDIDATES is not observation.status:
        return ()
    return tuple(sorted(candidate.identity for candidate in provider.candidates))


@pytest.mark.parametrize("translated_first", [True, False])
def test_a_lift_the_rule_refuses_on_its_page_records_what_its_lane_replays(
    translated_first: bool,
) -> None:
    # Re-review at 80b80d7, finding 1 (probes x1 and x3). Main refuses the
    # page: the band refuses the co-authored listing, and the rule refuses
    # two qualifying listings whose casts are disjoint. The lift admits the
    # translated listing alone, and the lane records the lineage its own
    # replay of that one listing reads, so the report is created and read
    # back. At 80b80d7 both orders raised ReportValueError.
    translated = _listing("B000000012", (_AUTHOR, _CREDIT))
    coauthored = _listing(
        "B000000021", (_AUTHOR, "Author Z"), narrators=(_OTHER_VOICE,)
    )
    page = (translated, coauthored) if translated_first else (coauthored, translated)

    assert _paged_walk((page,), _TITLE) == ("audible-product-B000000012",)


@pytest.mark.parametrize(
    ("first", "expected"),
    (
        (("B000000011",), "audible-product-B000000011"),
        (("B000000011", "B000000012"), "audible-product-B000000011"),
        (None, "audible-product-B000000031"),
    ),
    ids=("rung1_coauthored", "rung1_coauthored_and_translated", "every_rung"),
)
def test_a_later_rung_lift_never_displaces_main_rule_on_an_earlier_rung(
    first: tuple[str, ...] | None, expected: str
) -> None:
    # Re-review at 80b80d7, finding 2 (probe x5): a two-rung title, the
    # handler answering a page per search. Main's rule takes the
    # co-authored listing on rung 1 once every exact pass refused; the lift
    # on rung 2's page is read only where main's whole lane admits nothing.
    # At 80b80d7 every row raised ReportValueError; at 8c66b0a the first two
    # kept B000000031.
    authors = {
        "B000000011": (_AUTHOR, "Author B"),
        "B000000012": (_AUTHOR, _CREDIT),
    }
    later = (
        _listing("B000000031", (_AUTHOR, _CREDIT), title=_NOVEL),
        _listing(
            "B000000041",
            (_AUTHOR, "Author Z"),
            title=_NOVEL,
            narrators=(_OTHER_VOICE,),
        ),
    )
    pages = (
        (later,)
        if first is None
        else (
            tuple(_listing(asin, authors[asin], title=_NOVEL) for asin in first),
            later,
        )
    )

    assert _paged_walk(pages, _NOVEL) == (expected,)


_EXACT_LEVEL = WorkIdentityLevel.TITLE_AND_CREATOR_EXACT
_WIDE_LEVEL = WorkIdentityLevel.TITLE_AND_CREATOR


def _levels(
    stored: tuple[str, ...],
    products: tuple[dict[str, Any], ...],
    claims: tuple[LocalClaim, ...],
) -> tuple[tuple[str, str | None, str | None], ...]:
    """Each retained product's ADR-0096 admission at both wider levels."""
    plan = _plan(claims, stored)
    report = _report(plan, _searched(plan, *products), stored)
    (provider,) = report.providers

    def level(candidate: ProviderCandidate, value: WorkIdentityLevel) -> str | None:
        record = p.provider_candidate_level_admission(
            report, provider, candidate, value
        )
        if record is None or record.admission is None:
            return None
        return record.admission.level.value

    return tuple(
        (
            candidate.identity,
            level(candidate, _EXACT_LEVEL),
            level(candidate, _WIDE_LEVEL),
        )
        for candidate in (
            *provider.candidates,
            *provider.identity_refused_candidates,
        )
    )


def test_a_wider_level_admits_a_listed_translation_as_main_did() -> None:
    # Re-review finding 3: outside the band, a wider Book matching level
    # admitted these with the translator one more author, and still does.
    far = (_product(minutes=900),)
    product = "audible-product-B000000001"

    assert _levels((_AUTHOR,), far, _claims()) == (
        (product, None, "title_and_creator"),
    )
    assert _levels((_AUTHOR, _CREDIT), far, _claims()) == (
        (product, "title_and_creator_exact", "title_and_creator_exact"),
    )
    # Never more than main: another author beside the translator is refused.
    assert _levels(("Author B",), far, _claims()) == ((product, None, None),)


_Outcome = tuple[tuple[str, ...], tuple[tuple[str, str | None, str | None], ...]]
_Row = tuple[tuple[str, ...], tuple[dict[str, Any], ...], str | None]


def _outcome(
    stored: tuple[str, ...],
    products: tuple[dict[str, Any], ...],
    narrator: str | None,
) -> _Outcome:
    """The walk's admitted and replayed products, and both wider levels."""
    claims = _claims(narrator=narrator)
    walk = _walk_identities(stored, products, claims)
    return walk, _levels(stored, products, claims)


def _main_outcome(
    stored: tuple[str, ...],
    products: tuple[dict[str, Any], ...],
    narrator: str | None,
) -> _Outcome:
    """`_outcome` as main c95cf4e projected the products: no translator read.

    With no listed translator in its candidates, this build admits exactly as
    main did. Fix round 2 ran every row of `_grid` on main's own tree as
    well (a temporary worktree of c95cf4e) and this stand-in agreed with it
    on every row, walk and levels.
    """

    def unread(value: object) -> str | None:
        return None

    original = audible_catalog_metadata.listed_translator_name
    audible_catalog_metadata.listed_translator_name = unread
    try:
        return _outcome(stored, products, narrator)
    finally:
        audible_catalog_metadata.listed_translator_name = original


def _listing(
    asin: str, authors: tuple[str, ...], minutes: int | None = 970, **changes: Any
) -> dict[str, Any]:
    return _product(asin=asin, authors=authors, minutes=minutes, **changes)


def _grid() -> tuple[_Row, ...]:
    narrated = (((_NARRATOR,), _NARRATOR), ((_NARRATOR,), None), ((), _NARRATOR))
    single = tuple(
        (
            stored,
            (
                _product(
                    title=title, authors=authors, minutes=minutes, narrators=narrators
                ),
            ),
            narrator,
        )
        for stored in (
            (_AUTHOR,),
            (_AUTHOR, _CREDIT),
            (_HYPHENED, _AUTHOR),
            (_AUTHOR, _TRANSLATOR),
            (_HYPHENED,),
            ("Author B",),
        )
        for authors in (
            (_AUTHOR,),
            (_AUTHOR, _CREDIT),
            (_CREDIT, _AUTHOR),
            (_AUTHOR, "Author B", _CREDIT),
            ("Author B", _CREDIT),
        )
        for title in (_TITLE, "Plain Work Saga")
        for minutes in (970, None)
        for narrators, narrator in narrated
    )
    # Main's Latin and initials folds (re-review finding 1).
    folded = tuple(
        (stored, (_product(authors=authors, minutes=minutes, narrators=narrators),), n)
        for stored in (
            (_UNACCENTED, _CREDIT),
            (_UNACCENTED, _HYPHENED),
            (_UNACCENTED,),
            ("J R Penman", _CREDIT),
            ("J R Penman",),
        )
        for authors in (
            (_ACCENTED, _CREDIT),
            (_ACCENTED,),
            ("J. R. Penman", _CREDIT),
        )
        for minutes in (970, None)
        for narrators, n in narrated
    )
    # The same recording under a second ASIN listing the translator
    # (finding 2), and beside untranslated listings outside the band, where
    # only the lift relates the item to the tight translated one.
    translated = _listing("B000000012", (_AUTHOR, _CREDIT))
    sets = tuple(
        (stored, products, narrator)
        for stored in ((_AUTHOR,), (_AUTHOR, _CREDIT), (_HYPHENED, _AUTHOR))
        for products in (
            (
                _listing("B000000011", (_AUTHOR,)),
                _listing("B000000013", (_AUTHOR,), 900),
                translated,
            ),
            (_listing("B000000011", (_AUTHOR,)), translated),
            (
                _listing("B000000021", (_AUTHOR,), 900),
                _listing("B000000022", (_AUTHOR,), 1040),
                translated,
            ),
            (translated, _listing("B000000014", (_AUTHOR, _CREDIT), 975)),
            (_listing("B000000012", (_AUTHOR, _CREDIT), 900),),
            # Main's corroborated rule chooses one of a co-authored and a
            # translated tight listing by identity, in either order, and the
            # lift never displaces that choice (re-review at 8c66b0a).
            (_listing("B000000011", (_AUTHOR, "Author B")), translated),
            (translated, _listing("B000000011", (_AUTHOR, "Author B"))),
            (_listing("B000000031", (_AUTHOR, "Author B")), translated),
            (translated, _listing("B000000031", (_AUTHOR, "Author B"))),
        )
        for narrator in (_NARRATOR, None)
    )
    return (*single, *folded, *sets)


def _level_admissions(
    levels: tuple[tuple[str, str | None, str | None], ...],
) -> set[tuple[str, int, str]]:
    return {
        (identity, index, value)
        for identity, *values in levels
        for index, value in enumerate(values)
        if value is not None
    }


def test_every_match_main_made_is_kept_and_any_other_is_the_lift() -> None:
    # Property over a synthetic grid of 504 items: main's projection against
    # this one, through the whole walk and the report's replay, and at both
    # wider Book matching levels (ADR-0096).
    lost: list[object] = []
    gained: list[object] = []
    levels: list[object] = []
    for stored, products, narrator in _grid():
        before, before_levels = _main_outcome(stored, products, narrator)
        after, after_levels = _outcome(stored, products, narrator)
        for identity in sorted(set(after) - set(before)):
            # A gain is only ever the guarded lift.
            product = next(
                value
                for value in products
                if f"audible-product-{value['asin']}" == identity
            )
            claims = _claims(narrator=narrator)
            assert listed_translation_admissible(
                _audible_candidate(product, claims),
                product["title"],
                stored,
                claims,
                () if narrator is None else (narrator,),
            ), (stored, product)
            gained.append((stored, identity))
        lost.extend((stored, value) for value in set(before) - set(after))
        # Each product a wider level admits, and at which level. A product
        # the lift admits on the walk is already the target work, so what a
        # level says of it adds nothing (ADR-0096 lists only products the
        # walk does not represent); a product the walk leaves refused is
        # listed only where a level admits it.
        lifted = set(after) - set(before)
        if {
            value for value in _level_admissions(after_levels) if value[0] not in lifted
        } != _level_admissions(before_levels):
            levels.append((stored, products, before_levels, after_levels))
    # No match main makes is lost, at the walk or at a wider level, and a
    # wider level admits nothing main did not.
    assert lost == []
    assert levels == []
    # The lift's gains: the tight translated listing beside two untranslated
    # ones outside the band, which main refused as two works.
    assert len(gained) == 1


# -- T9 and T13: the keep rule and the recording its own ASIN names -----------


def _own_asin_claims() -> tuple[LocalClaim, ...]:
    return (
        _local(ClaimKind.ASIN, _NEXUS_ASIN, 1),
        _local(ClaimKind.TITLE, _EMBER, 2),
        _local(ClaimKind.CONTRIBUTOR, _ILSA, 3, role="narrator"),
        _local(ClaimKind.DURATION, _RUNTIME, 4),
    )


def _own_asin_report(authors: tuple[str, ...]) -> MetadataReport:
    plan = m.audiobook_discovery_plan(
        _snapshot(authors, title=_EMBER),
        _own_asin_claims(),
        audio=single_track_audio_facts(_DIGEST),
    )
    plan = replace(
        plan, lanes=tuple(v for v in plan.lanes if v.kind is ProviderQueryKind.ASIN)
    )
    observation = _audnexus_observation(plan, _book())
    assert _kept(observation)
    return _report(plan, observation, authors, title=_EMBER)


def _alternatives(
    report: MetadataReport, destination: TargetDestination
) -> list[tuple[ProposalAssessment, object]]:
    result = next(
        value
        for value in evaluate_report(report).results
        if value.destination is destination
    )
    return [(alt.assessment, alt.value.value) for alt in result.alternatives]


def test_a_recording_its_own_asin_names_loses_nothing_to_a_listed_translator() -> None:
    report = _own_asin_report((_CORIN, _TRANSLATOR))
    (provider,) = report.providers
    (candidate,) = provider.candidates

    assert p.provider_candidate_represents_target_recording(report, provider, candidate)
    references = d.recording_association_references(
        report.local_claims,
        report.providers,
        report.target,
        report.audio,
        provider.provider,
        candidate,
    )
    embedded = next(
        claim.reference for claim in report.local_claims if claim.kind is ClaimKind.ASIN
    )
    assert embedded in references
    narrators = _alternatives(report, TargetDestination.NARRATORS)
    assert narrators
    assert all(_TRANSLATOR not in cast_value(value) for _, value in narrators)


def cast_value(value: object) -> tuple[str, ...]:
    assert type(value) is tuple
    return value


def test_a_stored_author_the_listing_credits_as_translator_is_kept() -> None:
    assert _alternatives(
        _own_asin_report((_CORIN, _TRANSLATOR)), TargetDestination.AUTHORS
    ) == [(ProposalAssessment.PRESERVES_TARGET, (_CORIN, _TRANSLATOR))]
    # A stored translator alone is never offered for removal either; the
    # credited author goes after the one the book has, as Audiobookshelf
    # keeps them (#2880).
    assert _alternatives(
        _own_asin_report((_TRANSLATOR,)), TargetDestination.AUTHORS
    ) == [(ProposalAssessment.REPLACES_TARGET, (_TRANSLATOR, _CORIN))]
    # A stored author the listing does not credit is still replaced.
    assert _alternatives(
        _own_asin_report(("Someone Else",)), TargetDestination.AUTHORS
    ) == [(ProposalAssessment.REPLACES_TARGET, (_CORIN,))]


# -- T10: a carried ASIN ------------------------------------------------------


def test_a_carried_asin_lane_reads_a_listed_translator_as_main_does() -> None:
    # The carried lane re-verifies through the corroborated rule, which reads
    # the listed translator as one more author, as main did, and main kept
    # this recording so (fix round 6, probe f8). No lift is involved.
    claims = (
        *_claims(title=_EMBER, narrator=_ILSA),
        _local(
            ClaimKind.ASIN,
            _NEXUS_ASIN,
            0,
            basis="prior_admission",
            scope=ClaimScope.EDITION,
        ),
    )
    plan = _fed_plan(claims)
    assert any(
        lane.kind is ProviderQueryKind.ASIN and lane.canonical_asin == _NEXUS_ASIN
        for lane in plan.lanes
    )
    observation = _audnexus_observation(plan, _book())

    assert _kept(observation)
    report = _report(plan, observation, (_CORIN,), title=_EMBER, asin=_NEXUS_ASIN)
    (provider,) = report.providers
    assert p.provider_candidate_represents_target_work(
        report, provider, provider.candidates[0]
    )


# -- T14: an ASIN lane reads a listed translator as main does -----------------

_X = "B000000011"
_Y = "B000000012"


def _nexus_book(asin: str, authors: tuple[str, ...]) -> dict[str, Any]:
    book = copy.deepcopy(payload("audnexus_book"))
    book.update(
        asin=asin,
        title=_TITLE,
        authors=[{"name": value} for value in authors],
        narrators=[{"name": _NARRATOR}],
        runtimeLengthMin=970,
    )
    return book


def _audnexus_books(
    plan: m.MetadataDiscoveryPlan, books: dict[str, dict[str, Any]]
) -> d.ProviderObservation:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/chapters"):
            return _json(payload("audnexus_chapters"))
        asin = request.url.path.rstrip("/").rsplit("/", 1)[-1]
        if asin not in books:
            return httpx.Response(404, json={})
        return _json(books[asin])

    provider = AudnexusMetadataProvider(
        "audnexus",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        marketplaces=("us",),
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _value: None,
        jitter=lambda: 0.0,
    )
    try:
        return m.observe_provider("audnexus", "audnexus", provider, plan).observation
    finally:
        provider._client.close()


def _searched_then_fed(
    page: tuple[dict[str, Any], ...], *, asserted: str | None = None
) -> MetadataReport:
    """Audible's search, then the Audnexus lanes it feeds, as one report.

    X lists the author alone; Y is the same recording relisted with its
    translator inside its authors. Audnexus answers both. The report is
    created (validation replays every lane) and read back from JSON.
    """
    claims = (
        *_claims(),
        *(
            ()
            if asserted is None
            else (
                _local(
                    ClaimKind.ASIN,
                    asserted,
                    9,
                    basis="target_metadata",
                    scope=ClaimScope.EDITION,
                ),
            )
        ),
    )
    plan = _plan(claims, asin=asserted)
    audible = _paged(plan, (page,))
    feed = m.audiobook_asin_feed_plan(_snapshot(asin=asserted), plan, (audible,))
    assert feed is not None
    nexus = _audnexus_books(
        feed,
        {_X: _nexus_book(_X, (_AUTHOR,)), _Y: _nexus_book(_Y, (_AUTHOR, _CREDIT))},
    )
    report = MetadataReport.create(
        target=d.TargetFacts("primary", "audio", "item-1", _fields(asin=asserted)),
        file=d.FileFacts(0, "a" * 64, _DIGEST, "m4b"),
        local_claims=plan.local_claims,
        local_reasons=("embedded_tag_duration",),
        providers=(audible, nexus),
        audio=plan.audio,
    )
    back = MetadataReport.from_json(report.to_json())
    assert back == report
    return back


def _fed_outcome(
    report: MetadataReport,
) -> tuple[tuple[str, ...], tuple[tuple[str, str | None], ...], object]:
    """What Audnexus represents, its lanes' recorded bases, and the ASIN result."""
    nexus = next(value for value in report.providers if value.provider == "audnexus")
    represents = tuple(
        candidate.identity[-3:]
        for candidate in nexus.candidates
        if p.provider_candidate_represents_target_work(report, nexus, candidate)
    )
    bases = tuple(
        sorted(
            (member.edition_identity[-3:], member.admission_basis)
            for lane in nexus.lanes
            for member in lane.candidates
        )
    )
    result = next(
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.ASIN
    )
    selected = tuple(
        alternative.value.value
        for alternative in result.alternatives
        if alternative.alternative_id == result.selected_alternative_id
    )
    return represents, bases, (result.outcome.value, selected)


@pytest.mark.parametrize(
    "page",
    (("x", "y"), ("y", "x")),
    ids=("x_then_y", "y_then_x"),
)
def test_a_fed_asin_lane_never_lifts_beside_the_search_match(
    page: tuple[str, ...],
) -> None:
    # Review at 82f24dd, finding 1 (probe f2). Main's search admits X, and
    # the band-first hint feeds Y to Audnexus beside X. Main keeps X alone
    # there and proposes its ASIN; at 82f24dd the fed lane lifted Y too and
    # the ASIN became unresolved_choice (competing_evidence). The recorded
    # bases are main's: X `target`, Y a stub with none.
    products = {
        "x": _product(asin=_X, authors=(_AUTHOR,)),
        "y": _product(asin=_Y, authors=(_AUTHOR, _CREDIT)),
    }
    report = _searched_then_fed(tuple(products[key] for key in page))

    assert _fed_outcome(report) == (
        ("011",),
        (("011", "target"), ("012", None)),
        ("propose_change", (_X,)),
    )


def test_an_asserted_asin_lane_never_lifts_beside_the_search_match() -> None:
    # Review at 82f24dd, finding 1 (probe f3): the target asserts Y and the
    # search finds X alone. Main proposes X's ASIN; at 82f24dd the asserted
    # lane lifted Y and the ASIN became unresolved_choice.
    report = _searched_then_fed((_product(asin=_X, authors=(_AUTHOR,)),), asserted=_Y)

    assert _fed_outcome(report) == (
        ("011",),
        (("011", "target"), ("012", None)),
        ("propose_change", (_X,)),
    )


def test_a_fed_asin_lane_never_lifts_beside_a_recording_another_lane_kept() -> None:
    # Found in fix round 5 (probe f7): the target asserts X, and the search
    # refuses Y under another title, so Y is fed beside X as a hint. Main
    # keeps X on its lane and keeps the ASIN; read alone, Y's lane lifted
    # its translator aside and the ASIN became unresolved_choice. Every lane
    # of the feed is read as main read it, so X stands alone.
    retold = _product(asin=_Y, authors=(_AUTHOR, _CREDIT), title="Plain Work Retold")
    report = _searched_then_fed((retold,), asserted=_X)

    assert _fed_outcome(report) == (
        ("011",),
        (("011", "target"), ("012", None)),
        ("keep", ()),
    )


def test_an_asserted_asin_lane_reads_a_listed_translator_as_main_does() -> None:
    # The search answers nothing, and the asserted lane still reads Y's
    # listed translator as an author, as main did: Y is not the target's
    # work and the ASIN is ineligible. The gain given up: fix round 5 kept Y
    # here with its translator set aside.
    report = _searched_then_fed((), asserted=_Y)

    assert _fed_outcome(report) == ((), (("012", None),), ("ineligible", ()))


def _silo_answer(asin: str, authors: tuple[str, ...]) -> tuple[Any, Any]:
    """AudioSilo's lookup and work documents for one recording of `asin`."""
    work = copy.deepcopy(payload("audiosilo_work"))
    recording = work["recordings"][0]
    recording.update(
        id=f"recording-{asin[-3:]}",
        narrators=[{"id": "nell-reader", "name": _NARRATOR}],
        runtime_min=970,
        asin=[{"region": "us", "asin": asin}],
        purchase_links=[],
    )
    credited = [
        {"id": f"author-{index}", "name": name} for index, name in enumerate(authors)
    ]
    work.update(title=_TITLE, authors=credited, recordings=[recording])
    lookup = copy.deepcopy(payload("audiosilo_lookup"))
    lookup["work"].update(title=_TITLE, authors=credited)
    lookup["recording_id"] = recording["id"]
    return lookup, work


def _audiosilo_books(
    plan: m.MetadataDiscoveryPlan, asin: str, authors: tuple[str, ...]
) -> d.ProviderObservation:
    lookup, work = _silo_answer(asin, authors)

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/chapters"):
            return _json(payload("audiosilo_chapters"))
        if request.url.path.endswith("/lookup"):
            if request.url.params.get("asin") != asin:
                return httpx.Response(404, json={"message": "not found"})
            return _json(lookup)
        return _json(work)

    provider = AudioSiloMetadataProvider(
        "audiosilo",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _value: None,
        jitter=lambda: 0.0,
    )
    try:
        return m.observe_provider("audiosilo", "audiosilo", provider, plan).observation
    finally:
        provider._client.close()


def test_two_fed_sources_answering_apart_keep_main_asin() -> None:
    # Fix round 5's open item 2, constructed in fix round 6 (probe f8). The
    # target asserts X and the search refuses Y under another title, so both
    # are fed to AudioSilo and Audnexus. AudioSilo answers X alone, listing
    # the author; Audnexus answers Y alone, its translator inside its
    # authors. Main keeps X at AudioSilo and keeps the ASIN; at b66417b
    # Audnexus, whose own lanes kept nothing, lifted Y and the ASIN became
    # unresolved_choice (competing_evidence). Both lanes now read as main.
    retold = _product(asin=_Y, authors=(_AUTHOR, _CREDIT), title="Plain Work Retold")
    claims = (
        *_claims(),
        _local(
            ClaimKind.ASIN, _X, 9, basis="target_metadata", scope=ClaimScope.EDITION
        ),
    )
    plan = _plan(claims, asin=_X)
    audible = _paged(plan, ((retold,),))
    feed = m.audiobook_asin_feed_plan(_snapshot(asin=_X), plan, (audible,))
    assert feed is not None
    silo = _audiosilo_books(feed, _X, (_AUTHOR,))
    nexus = _audnexus_books(feed, {_Y: _nexus_book(_Y, (_AUTHOR, _CREDIT))})
    report = MetadataReport.create(
        target=d.TargetFacts("primary", "audio", "item-1", _fields(asin=_X)),
        file=d.FileFacts(0, "a" * 64, _DIGEST, "m4b"),
        local_claims=plan.local_claims,
        local_reasons=("embedded_tag_duration",),
        providers=(audible, silo, nexus),
        audio=plan.audio,
    )
    back = MetadataReport.from_json(report.to_json())
    assert back == report

    def kept(provider: str) -> tuple[tuple[str, str | None], ...]:
        observation = next(
            value for value in back.providers if value.provider == provider
        )
        return tuple(
            (member.edition_identity[-3:], member.admission_basis)
            for lane in observation.lanes
            for member in lane.candidates
        )

    assert (kept("audiosilo"), kept("audnexus")) == (
        (("011", "target"),),
        (("012", None),),
    )
    nexus_back = next(value for value in back.providers if value.provider == "audnexus")
    assert not any(
        p.provider_candidate_represents_target_work(back, nexus_back, candidate)
        for candidate in nexus_back.candidates
    )
    result = next(
        value
        for value in evaluate_report(back).results
        if value.destination is TargetDestination.ASIN
    )
    assert result.outcome.value == "keep"


# -- T11: a retry successor ---------------------------------------------------


def test_a_retry_successor_admits_a_listed_translation_the_same_way() -> None:
    plan = _plan(_claims())
    (asserted,) = plan.lanes
    original = m.provider_observation(
        "audible",
        (m.ProviderLaneResult(asserted, ProviderStatus.UNAVAILABLE),),
        authority="audible_catalog",
    )
    retry = _retry_plan(plan, (asserted,), original)

    first = _searched(plan, _product())
    again = _searched(retry, _product())

    assert ProviderStatus.CANDIDATES is again.lanes[0].status
    assert first.candidates == again.candidates
    assert first.lanes == again.lanes


@pytest.mark.parametrize("unreadable", (123, "x" * 5000, None))
def test_an_unreadable_author_beside_a_listed_translator_still_refuses(
    unreadable: object,
) -> None:
    # Main refuses a listing whose author list holds a credit it cannot read;
    # reading the translator as listed keeps that refusal (review at 08130ce).
    stored = (_AUTHOR, _CREDIT)
    product = _product()
    product["authors"] = [
        {"name": _AUTHOR},
        "junk" if unreadable is None else {"name": unreadable},
        {"name": _CREDIT},
    ]
    candidate = _audible_candidate(product, _claims())
    assert not d.provider_candidate_exact_work_identity_admission(
        candidate, _TITLE, stored, audiobook=True
    ).admitted
    assert not d.provider_candidate_set_exact_work_identity_admission(
        (candidate,), _TITLE, stored, audiobook=True
    ).admitted
    assert not _walk_admits(stored, product, _claims())
    # The control: the same listing without the unreadable credit admits.
    assert _walk_admits(stored, _product(), _claims())


@pytest.mark.parametrize(
    "stored_translator",
    (
        "Trans T (Translator)",
        "Trans T, translator",
        "Trans T - Translator/Editor",
        "T, Trans",
    ),
)
def test_a_stored_translator_in_any_spelling_is_never_proposed_for_removal(
    stored_translator: str,
) -> None:
    # Second review of PR 2488: the keep rule knew only the bare name and a
    # "Name - translator" credit. A stored author holding every word of the
    # listed translator's name is kept, whatever else it says.
    alternatives = _alternatives(
        _own_asin_report((_CORIN, stored_translator)), TargetDestination.AUTHORS
    )
    assert alternatives
    for _assessment, value in alternatives:
        assert type(value) is tuple
        assert stored_translator in value, value


def test_a_product_spelled_another_way_never_displaces_a_lifted_one() -> None:
    """The first walk refuses it, so the lifted walk still finds the other (#2790)."""
    title = "Plain Wörk"
    claims = _claims(title=title)
    lineage = d.WorkDispatchLineage.from_query(
        d.work_query_ladder(title, (_AUTHOR,), audiobook=True)[0]
    )
    first, second, respelled = (
        _audible_candidate(product, claims)
        for product in (
            _product(title=title),
            _product(asin="B000000002", title=title),
            _product(asin="B000000004", title="Plain Woerk", authors=(_AUTHOR,)),
        )
    )

    def admitted(
        *candidates: d.ProviderCandidate, lift: bool
    ) -> tuple[d.ProviderCandidate, ...]:
        return d.provider_candidate_set_work_identity_admission(
            candidates,
            title,
            (_AUTHOR,),
            lineage,
            audiobook=True,
            band_claims=claims,
            narrators=(_NARRATOR,),
            lift=lift,
        ).candidates

    assert admitted(respelled, lift=False) == (respelled,)
    assert admitted(first, respelled, lift=False) == ()
    assert admitted(first, respelled, lift=True) == (first,)
    assert admitted(first, second, respelled, lift=True) == ()


def test_a_product_spelled_another_way_waits_for_every_page() -> None:
    """A later page's product the rule admits comes before it (#2790)."""
    title = "Plain Wörk: A Novel"
    respelled = _listing(
        "B000000004", (_AUTHOR,), title="Plain Woerk: A Novel", minutes=800
    )
    # Only the lift and the rule together admit one of these.
    page = (
        _listing("B000000031", (_AUTHOR, _CREDIT), title=title),
        _listing("B000000032", (_AUTHOR,), title=title, minutes=900),
        _listing("B000000033", (_AUTHOR,), title=title, minutes=1040),
    )

    assert _paged_walk(((respelled,),), title) == ("audible-product-B000000004",)
    assert _paged_walk((page,), title) == ("audible-product-B000000031",)
    assert _paged_walk(((respelled,), page), title) == ("audible-product-B000000031",)
