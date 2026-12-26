"""What a case says while no preparation has read its work's book link (#2219).

`link_pending` is set exactly when the owner's decisions on the case would be
refused `link_changed`, so a page that hides options on it hides exactly the
ones the server would not take.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.owner_links import (
    OwnerLinkItem,
    owner_link_bound,
    record_owner_link,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    preparation_work_id,
)
from mechanical_librarian.application.review_web import (
    _TERMINAL_PREPARATION_GUIDANCE,
    InspectCurrentReviewCase,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    OwnerLinkFacts,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkAction,
    OwnerLinkScope,
    OwnerLinkTarget,
)
from mechanical_librarian.interfaces.web.app import _LinkPending
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.owner_links import link_lane, linked_candidate
from tests.support.owner_values import OwnerStore

UNLINKED = isbn_title_report()
ITEM = OwnerLinkItem(
    UNLINKED.target.connection, UNLINKED.target.library, UNLINKED.target.item
)
LINKED = OwnerLinkTarget(
    OwnerLinkScope.WORK, "open_library", "/works/OL1W", "Linked Title"
)
OTHER = OwnerLinkTarget(OwnerLinkScope.WORK, "hardcover", "8765", "Another Title")
EDITION = OwnerLinkTarget(
    OwnerLinkScope.EDITION, "hardcover", "9780306406157", "Linked Title"
)
FILE = OwnerLinkTarget(OwnerLinkScope.EDITION, None, "9780306406157", None)


def _read(outcome: str) -> MetadataReport:
    """The same work prepared again with its link read, to `outcome`."""
    kept = (
        linked_candidate(
            "open_library", "open-library-edition-1", "open-library-work-OL1W"
        )
        if outcome == "admitted"
        else None
    )
    status = ProviderStatus.UNAVAILABLE if kept is None else ProviderStatus.CANDIDATES
    linked = ProviderObservation(
        "open_library",
        status,
        (),
        () if kept is None else (kept,),
        ProviderQueryKind.LINK,
        authority="open_library",
        lanes=(link_lane("open_library", LINKED.identity, kept, status=status),),
    )
    return MetadataReport.create(
        target=UNLINKED.target,
        file=UNLINKED.file,
        local_claims=UNLINKED.local_claims,
        local_reasons=UNLINKED.local_reasons,
        providers=(*UNLINKED.providers, linked),
        owner_link=OwnerLinkFacts(
            "ebook", "work", "open_library", LINKED.identity, outcome
        ),
    )


def _unchecked(store: OwnerStore) -> sqlite3.Connection:
    """A connection that writes a row without the scan or import it names."""
    return sqlite3.connect(store.root / "owner.sqlite", isolation_level=None)


def _write(
    store: OwnerStore, target: OwnerLinkTarget | None, expected: str | None = None
) -> str:
    connection = _unchecked(store)
    action = (
        OwnerLinkAction.WITHDRAW
        if target is None
        else OwnerLinkAction.LINK
        if expected is None
        else OwnerLinkAction.REPLACE
    )
    filed = target is not None and target.provider is None
    connection.execute("BEGIN IMMEDIATE")
    row = record_owner_link(
        connection,
        item=ITEM,
        action=action,
        expected_current=expected,
        target=target,
        source="file" if filed else "search",
        medium="ebook",
        actor="owner",
        occurred_at=1_700_000_000,
        request_id=f"request-link-{store.clock():06d}",
        request_sha256="a" * 64,
        import_id=f"identifier_import_{'1' * 64}" if filed else None,
    )
    connection.execute("COMMIT")
    connection.close()
    return row.link_row_id


def _pending(store: OwnerStore) -> object:
    case_id = store.case.review_case_id
    pending = InspectCurrentReviewCase(store.repository).run(case_id)["link_pending"]
    bound = owner_link_bound(store.repository._connection, case_id)
    assert (pending is None) is bound
    if pending is not None:
        _LinkPending.model_validate(pending)
    return pending


def _preparation(
    store: OwnerStore, state: str, code: str | None, root: str | None = None
) -> None:
    connection = _unchecked(store)
    connection.execute(
        "INSERT OR REPLACE INTO review_preparation_work(work_id,scan_id,ordinal,"
        "connection_name,library_name,library_id,item_id,file_identity,"
        "source_revision,source_fingerprint,producer_fingerprint,"
        "catalogue_generation,catalogue_fingerprint,stage,state,failure_code,"
        "failure_root,updated_at) VALUES(?,'scan',0,?,?,'library-1',?,?,0,?,?,1,?,"
        "'complete',?,?,?,2000)",
        (
            preparation_work_id(ITEM.connection_name, ITEM.library_name, ITEM.item_id),
            ITEM.connection_name,
            ITEM.library_name,
            ITEM.item_id,
            "a" * 64,
            "c" * 64,
            "d" * 64,
            "e" * 64,
            state,
            code,
            root,
        ),
    )
    connection.close()


def test_an_unlinked_work_has_nothing_pending(tmp_path: Path) -> None:
    assert _pending(OwnerStore(tmp_path, UNLINKED)) is None


@pytest.mark.parametrize(
    ("target", "link"),
    [
        pytest.param(
            LINKED,
            {
                "identifier": None,
                "provider": "open_library",
                "scope": "work",
                "title": "Linked Title",
            },
            id="whole-book",
        ),
        pytest.param(
            EDITION,
            {
                "identifier": "9780306406157",
                "provider": "hardcover",
                "scope": "edition",
                "title": "Linked Title",
            },
            id="edition",
        ),
        pytest.param(
            FILE,
            {
                "identifier": "9780306406157",
                "provider": None,
                "scope": "edition",
                "title": None,
            },
            id="identifiers-file",
        ),
    ],
)
def test_a_link_no_preparation_has_read_is_named(
    tmp_path: Path, target: OwnerLinkTarget, link: dict[str, object]
) -> None:
    store = OwnerStore(tmp_path, UNLINKED)
    _write(store, target)
    assert _pending(store) == {"link": link, "recovery": None}


# An unavailable source left the record unread, and the report still read the
# link, so its options show.
@pytest.mark.parametrize("outcome", ["admitted", "unavailable"])
def test_a_report_that_read_the_link_leaves_nothing_pending(
    tmp_path: Path, outcome: str
) -> None:
    store = OwnerStore(tmp_path, UNLINKED)
    _write(store, LINKED)
    assert _pending(store) is not None
    store.publish(_read(outcome))
    assert _pending(store) is None


def test_a_changed_then_withdrawn_link_is_pending_again(tmp_path: Path) -> None:
    store = OwnerStore(tmp_path, UNLINKED)
    first = _write(store, LINKED)
    store.publish(_read("admitted"))
    second = _write(store, OTHER, first)
    changed = _pending(store)
    assert isinstance(changed, dict)
    assert changed["link"]["title"] == "Another Title"
    _write(store, None, second)
    assert _pending(store) == {"link": None, "recovery": None}


@pytest.mark.parametrize("withdrawn", [False, True], ids=["linked", "withdrawn"])
def test_a_preparation_that_could_not_finish_is_said_until_the_next(
    tmp_path: Path, withdrawn: bool
) -> None:
    store = OwnerStore(tmp_path, UNLINKED)
    row = _write(store, LINKED)
    if withdrawn:
        store.publish(_read("admitted"))
        _write(store, None, row)
    _preparation(store, "failed", "provider")
    pending = _pending(store)
    assert isinstance(pending, dict)
    assert pending["recovery"] == _TERMINAL_PREPARATION_GUIDANCE["provider"][1]
    assert (pending["link"] is None) is withdrawn
    _preparation(store, "queued", None)
    again = _pending(store)
    assert isinstance(again, dict)
    assert again["recovery"] is None


def test_a_named_cause_gives_the_next_step_its_library_row_gives(
    tmp_path: Path,
) -> None:
    store = OwnerStore(tmp_path, UNLINKED)
    _write(store, LINKED)
    _preparation(store, "failed", "unsupported_media", "encrypted")
    pending = _pending(store)
    assert isinstance(pending, dict)
    assert pending["recovery"] == (
        "Replace it with an edition sold without DRM, then scan this library again."
    )


def test_a_failed_preparation_alone_leaves_nothing_pending(tmp_path: Path) -> None:
    store = OwnerStore(tmp_path, UNLINKED)
    _preparation(store, "failed", "provider")
    assert _pending(store) is None


def test_a_removed_librarys_work_is_told_to_add_the_library_back(
    tmp_path: Path,
) -> None:
    """The case gives the next step its Library row gives: a library the
    settings no longer name has no Scan now, so it is not told to scan that
    library again (#2603)."""
    store = OwnerStore(tmp_path, UNLINKED)
    _write(store, LINKED)
    _preparation(store, "failed", "provider")
    case_id = store.case.review_case_id
    inspect = InspectCurrentReviewCase(store.repository)
    removed = (
        "Its library is not in Settings → Libraries, so it is not tried again. "
        "Add the library there to retry it."
    )
    for configured in (frozenset(), frozenset({(ITEM.connection_name, "other")})):
        pending = inspect.run(case_id, configured)["link_pending"]
        assert isinstance(pending, dict)
        assert pending["recovery"] == removed
    # Its library still configured, or no settings to read, it scans again.
    for kept in (frozenset({(ITEM.connection_name, ITEM.library_name)}), None):
        pending = inspect.run(case_id, kept)["link_pending"]
        assert isinstance(pending, dict)
        assert pending["recovery"] == _TERMINAL_PREPARATION_GUIDANCE["provider"][1]
