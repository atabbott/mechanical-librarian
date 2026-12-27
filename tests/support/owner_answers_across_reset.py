"""A library the owner answered, before and after its derived data is rebuilt."""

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
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.automatic_title import activate_policy as _activate
from tests.support.automatic_title import title_profile as _profile
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.owner_field_record import request_resume
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.review_web_doubles import idle_preparation
from tests.unit.review_app_fixture import create_transport_test_app

_ORIGIN = "https://review.test"


_PASSWORD = "correct horse"


# The owner answers a few hours before the run, which
# `regenerate` finishes at 1_700_000_000; the books are
# prepared again after it, and the screens are read later still, so every
# row is inside Activity's 30-day range.
_BEFORE = 1_699_990_000


_AFTER = 1_700_000_010


_NOW = 1_700_000_500


_ENTERED = {"kind": "text", "value": "Alder Owner Title"}


def _book(item: str, name: str, **changes: Any) -> MetadataReport:
    """Book ``item`` of the library, named ``name`` in Audiobookshelf."""
    report = isbn_title_report(
        current=f"{name} Series 01 - {name} Title",
        titles=changes.pop("titles", (f"{name} Title",)),
    )
    return MetadataReport.create(
        target=replace(report.target, item=item),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
    )


_A = _book("item-a", "Alder")


_CONFIGURED = frozenset({(_A.target.connection, _A.target.library)})


_B = _book("item-b", "Birch")


_C = _book("item-c", "Cedar")


# A written title is read back, as the scan after a write reads it.
_A_READ_BACK = rewritten(_A, title=str(_ENTERED["value"]))


# B's sources now offer another title: the question changed.
_B_AGAIN = _book("item-b", "Birch", titles=("Birch Title, Revised",))


def _store(root: Path) -> OwnerStore:
    store = OwnerStore(root, None)
    store.ticks = _BEFORE
    store.repository.enter_shadow_preview(1, ())
    _activate(
        store,
        _profile("First policy", "automatic"),
        MetadataPolicyProfile.builtin(),
        _A.target.library,
    )
    store.repository.activate_qualified_automatic(store.clock())
    return store


def _proposed_title(store: OwnerStore) -> dict[str, object]:
    proposal = next(
        value for value in store.case.proposals if value["destination"] == "title"
    )
    return next(
        alternative["value"]
        for alternative in proposal["result"]["alternatives"]
        if alternative["assessment"] != "preserves_target"
    )


@contextmanager
def _client(store: OwnerStore, root: Path) -> Iterator[TestClient]:
    """A logged-in client over the store's repository, with Activity read
    by the activity projection as the product composes it."""
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash(_PASSWORD))
    password.chmod(0o600)
    activity = ContinuousGuardedApplication(
        store.repository,
        {},
        {},
        PersistedFieldEffectAuthority(store.repository),
        (("primary", _A.target.library),),
        lambda: _NOW,
        lambda *_: None,
        activity_only=True,
    )
    app = create_transport_test_app(
        store.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=_ORIGIN,
            owner_password_hash_file=str(password),
        ),
        clock=lambda: _NOW,
        review_preparation=idle_preparation("primary", _A.target.library),
        activity_projection=activity,
    )
    with TestClient(app, base_url=_ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": _PASSWORD},
            headers={"Origin": _ORIGIN},
        )
        assert login.status_code == 200, login.text
        yield client


def _answer_six_fields(store: OwnerStore) -> dict[str, Any]:
    """The owner's answers before the run; returns each by (book, field)."""
    answers: dict[tuple[str, str], Any] = {}
    cases = {}
    for report in (_A, _B, _C):
        cases[report.target.item] = store.publish(report).review_case_id

    store.load(cases["item-a"])
    entered = store.decide("owner_entered", _ENTERED)
    store.write(entered)
    answers["item-a", "title"] = entered
    answers["item-a", "isbn"] = store.decide("keep_current", destination="isbn")
    answers["item-a", "authors"] = store.decide("pin", destination="authors")

    store.load(cases["item-b"])
    answers["item-b", "title"] = store.decide("accept", _proposed_title(store))
    answers["item-b", "isbn"] = store.decide("keep_current", destination="isbn")

    store.load(cases["item-c"])
    answers["item-c", "title"] = store.decide("keep_current")
    request = request_resume(store.repository, cases["item-c"], "title", store.clock())
    assert request is not None
    (scan,) = store.repository._connection.execute(
        "SELECT scan_id FROM owner_field_events WHERE event_id=?", (request,)
    ).fetchone()
    assert store.repository._fail_open_resumes_for_scan(scan, store.clock()) == 1
    store.repository._connection.commit()
    # A decline is a historical answer no current page offers; it is still
    # read and still asked again.
    answers["item-c", "isbn"] = store.decide("reject", destination="isbn")

    # The written title is read back by the next scan: a new case of A,
    # where both of A's answers are carried before the run.
    cases["item-a"] = store.publish(_A_READ_BACK).review_case_id
    return {"answers": answers, "cases": cases}
