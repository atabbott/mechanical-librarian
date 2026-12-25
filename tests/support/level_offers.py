"""Audiobook description offers bound to a source agreement level."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.level_reconciliation import (
    current_level_offer,
)
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.metadata_report import (
    provider_observation,
)
from mechanical_librarian.domain.human_decision import (
    HumanDecision,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderClaim,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetFacts,
)
from mechanical_librarian.domain.review_case import (
    current_offer,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.owner_values import OwnerStore
from tests.unit import test_identity_refused_retention as retained
from tests.unit.review_app_fixture import create_transport_test_app

LEVEL = WorkIdentityLevel.TITLE_AND_CREATOR
SYNOPSIS = "A synopsis of the example book."
LIVE_SYNOPSIS = "A live synopsis of the example book."
_ORIGIN = "https://review.test"


def _description(provider: str, identity: str, value: str) -> ProviderClaim:
    return ProviderClaim.create(
        provider=provider,
        candidate=identity,
        kind=ClaimKind.DESCRIPTION,
        value=value,
        state=FieldState.VALID,
        scope=ClaimScope.WORK,
        applicability="not_applicable",
        raw_order=2,
    )


def level_description_report(*, live_description: bool = True) -> MetadataReport:
    """An ebook by "R. F. Example" whose description a live identifier
    answer proposes, and whose refused WORK answer (the author's initials
    respelled) offers another description at a wider level.

    Without ``live_description`` no live answer states a description, so the
    live field is refused (``no_supported_evidence``) and offers nothing.
    """
    live = retained._candidate("live-1", provider="open_library")
    if live_description:
        live = replace(
            live,
            claims=(
                *live.claims,
                _description("open_library", "live-1", LIVE_SYNOPSIS),
            ),
        )
    refused = retained._candidate("refused-1")
    refused = replace(
        refused,
        claims=(
            *refused.claims,
            _description(retained.PROVIDER, "refused-1", SYNOPSIS),
        ),
    )
    opening = LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed="Example Book",
        canonical="Example Book",
        excerpt="Example Book",
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )
    report = MetadataReport.create(
        target=TargetFacts("primary", "ebooks", "item-1", retained._fields()),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(*retained._plan().local_claims, opening),
        local_reasons=("opening_matter_title",),
        providers=(
            provider_observation(
                retained.PROVIDER,
                (retained._refused_lane(refused),),
                authority=retained.PROVIDER,
            ),
            ProviderObservation(
                "open_library",
                ProviderStatus.CANDIDATES,
                (),
                (live,),
                ProviderQueryKind.ISBN,
                "open_library",
            ),
        ),
    )
    return MetadataReport.from_json(report.to_json())


def level_store(
    root: Path, level: WorkIdentityLevel = LEVEL, *, live_description: bool = True
) -> OwnerStore:
    """A store configured at ``level`` holding the fixture's current case."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = OwnerStore(root, None)
    store.repository.bind_current_cover_authority(
        "cover_policy_" + "1" * 64, "cover_replay_" + "2" * 64, level.value
    )
    store.repository.align_book_matching(level.value, 0)
    store.publish(level_description_report(live_description=live_description))
    return store


def offer_of(store: OwnerStore) -> tuple[dict[str, Any], ...]:
    """The field offers the case shows now, as the command reads them."""
    return current_offer(
        store.case,
        current_level_offer(store.repository._connection, store.case.review_case_id),
    )


def _proposal(offer: tuple[dict[str, Any], ...], destination: str) -> dict[str, Any]:
    return next(value for value in offer if value["destination"] == destination)


def _value(proposal: dict[str, Any], text: str) -> dict[str, object]:
    return next(
        alternative["value"]
        for alternative in proposal["result"]["alternatives"]
        if alternative["value"]["value"] == text
    )


def choose(
    store: OwnerStore,
    text: str,
    *,
    offer: tuple[dict[str, Any], ...] | None = None,
    digest: str | None = None,
    key: str = "level-choice-0001",
) -> HumanDecision:
    shown = offer_of(store) if offer is None else offer
    proposal = _proposal(shown, "description")
    return HumanDecision.create(
        store.case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=store.case.target_fingerprint,
        destination="description",
        actor="owner",
        outcome="accept",
        selected_value=_value(proposal, text),
        idempotency_key=key,
        occurred_at=store.clock(),
        offer=shown,
        offered_alternatives_digest=digest,
    )


def counts(store: OwnerStore) -> tuple[int, ...]:
    return tuple(
        store.repository._connection.execute(
            f"SELECT count(*) FROM {table}"
        ).fetchone()[0]
        for table in ("human_decisions", "human_decision_events", "field_effects")
    )


@contextmanager
def owner_client(store: OwnerStore, root: Path) -> Iterator[tuple[TestClient, str]]:
    """A logged-in review client over the store, and its CSRF token."""
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"))
    password.chmod(0o600)
    app = create_transport_test_app(
        store.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=_ORIGIN,
            owner_password_hash_file=str(password),
        ),
        clock=lambda: 5_000,
        activity_projection=ContinuousGuardedApplication(
            store.repository,
            {},
            {},
            PersistedFieldEffectAuthority(store.repository),
            (("primary", "ebooks"),),
            lambda: 5_000,
            lambda *_: None,
            activity_only=True,
        ),
    )
    with TestClient(app, base_url=_ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": _ORIGIN},
        )
        assert login.status_code == 200
        yield client, str(login.json()["csrf_token"])


def field_of(detail: dict[str, Any], destination: str) -> dict[str, Any]:
    return next(
        value for value in detail["fields"] if value["destination"] == destination
    )


def post_choice(
    client: TestClient,
    csrf: str,
    case_id: str,
    field: dict[str, Any],
    text: str,
    digest: str,
    key: str,
) -> Any:
    from tests.unit.review_app_fixture import TEST_REACT_BUILD_IDENTITY

    return client.post(
        f"/api/v1/review-cases/{case_id}/decisions",
        json={
            "proposal_id": field["proposal_id"],
            "target_fingerprint": field["target_fingerprint"],
            "offered_alternatives_digest": digest,
            "destination": field["destination"],
            "outcome": "accept",
            "selected_value": {"kind": "text", "value": text},
        },
        headers={
            "Origin": _ORIGIN,
            "Idempotency-Key": key,
            "X-CSRF-Token": csrf,
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        },
    )
