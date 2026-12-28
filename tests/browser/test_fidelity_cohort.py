from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import cast, get_args

import pytest
from argon2 import PasswordHasher
from starlette.testclient import TestClient

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.file_census import FILE_CENSUS_PAGE_SIZE
from mechanical_librarian.domain.file_census import GapReason
from mechanical_librarian.domain.metadata_report import (
    TargetDestination,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.upgrade_notice import UPGRADE_NOTICE_SCHEMA
from mechanical_librarian.domain.value_flags import value_flags
from mechanical_librarian.interfaces.web.app import (
    _CoversResponse,
    _DuplicatesResponse,
    _FileHealthResponse,
    _LibraryProgressResponse,
    _LibraryResponse,
    _NameGroupsResponse,
    _NameVariantsResponse,
    _NameWorksResponse,
    _PreparationResponse,
    _TasteProfileResponse,
    _UpgradeNoticeResponse,
)
from mechanical_librarian.interfaces.web.file_census import _FileCensusResponse
from mechanical_librarian.interfaces.web.find_this_book import _OwnerLinkView
from tests.browser import fidelity_cohort
from tests.browser.fidelity_cohort import (
    COHORT_WRITE_PLANS,
    LIBRARY_PROGRESS_STATES,
    LIBRARY_WORKS,
    THROTTLE_LONG_LIBRARY,
    RichFidelityApiMiddleware,
    finished_preparation,
    rich_payload,
)
from tests.support.seeded_review_server import _report
from tests.unit.review_app_fixture import create_transport_test_app

_ORIGIN = "https://testserver"
_PASSWORD = "rich-fixture-proof"


def test_attention_total_and_row_count_agree_with_the_cohort_works() -> None:
    attention = rich_payload("/api/v1/attention")
    assert isinstance(attention, dict)
    items = attention["items"]
    assert isinstance(items, list)
    expected_attention = sum(
        int(cast(int, work["attention_count"]))
        for work in LIBRARY_WORKS[:4]
        if int(cast(int, work["attention_count"])) > 0
    )
    assert attention["total"] == expected_attention
    assert len(items) == expected_attention


def test_current_only_case_proposes_nothing_and_asks_for_nothing() -> None:
    current_only = rich_payload("/api/v1/review-cases/case-11")
    assert isinstance(current_only, dict)
    for field in current_only["fields"]:
        assert not field["needs_attention"]
        assert not field["manual_required"]
        assert field["proposed_values"] == []


def test_held_case_carries_a_manual_hold() -> None:
    held = rich_payload("/api/v1/review-cases/case-4")
    assert isinstance(held, dict)
    assert any(field["manual_hold"] for field in held["fields"])
    # The hold waits for the owner: no return to automatic is requested yet,
    # so the journey can request one (#1755).
    assert not any(field["manual_return_requested"] for field in held["fields"])
    assert not any(field["manual_return_failed"] for field in held["fields"])


def test_pins_case_carries_every_pin_state_and_a_row_counts_pins() -> None:
    pins = rich_payload("/api/v1/review-cases/case-pins")
    assert isinstance(pins, dict)
    fields = {field["destination"]: field for field in pins["fields"]}
    assert {
        name: field["pin"] and field["pin"]["state"] for name, field in fields.items()
    } == {
        "title": "in_force",
        "authors": "waiting",
        "genres": "changed",
        "publisher": None,
        "language": "in_force",
    }
    # The No change panel holds a field that can be pinned and one pinned there.
    assert {
        name: field["pin_control"]
        for name, field in fields.items()
        if field["inventory_role"] == "contextual"
    } == {
        "publisher": {"pin": "available", "unpin": False},
        "language": {"pin": "available", "unpin": True},
    }
    # The pin in force sits beside a value with nothing to choose, the waiting
    # pin on the value the owner chose, and only the changed pin asks.
    assert fields["title"]["decision_actions"] == []
    assert (
        fields["authors"]["human_decision"]["selected_value"]["value"]
        == (fields["authors"]["pin"]["value"]["value"])
    )
    assert [name for name, field in fields.items() if field["needs_attention"]] == [
        "genres"
    ]
    assert all(
        field["pin_control"] == {"pin": "available", "unpin": True}
        for field in fields.values()
        if field["pin"]
    )
    assert [work["pinned_count"] for work in LIBRARY_WORKS].count(3) == 1
    assert sum(1 for work in LIBRARY_WORKS if work["pinned_count"]) == 1


@pytest.mark.parametrize(
    "state", tuple(COHORT_WRITE_PLANS), ids=tuple(COHORT_WRITE_PLANS)
)
def test_permission_readiness_agrees_with_each_write_plan(
    state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every planned field is listed, and its count is its groups' count (#1336)."""
    plan = COHORT_WRITE_PLANS[state]
    monkeypatch.setattr(fidelity_cohort, "_COHORT_WRITE_PLAN", plan)
    readiness = rich_payload("/api/v1/activity/permission-readiness")
    assert isinstance(readiness, dict)
    assert readiness["plan"] is plan
    groups = cast("list[dict[str, object]]", plan["groups"])
    planned: dict[tuple[str, str], int] = {}
    for group in groups:
        key = (cast("str", group["library"]), cast("str", group["destination"]))
        planned[key] = planned.get(key, 0) + cast("int", group["count"])
    fields = {
        (library["library"], field["destination"]): field["prepared"]
        for library in readiness["capabilities"]
        for field in library["destinations"]
    }
    assert set(planned) <= set(fields)
    assert {key: count for key, count in fields.items() if count} == planned
    assert sum(planned.values()) == plan["total"] == readiness["prepared"]["total"]
    for library in readiness["configured_libraries"]:
        assert library["prepared"]["total"] == sum(
            count for (name, _), count in planned.items() if name == library["library"]
        )


def test_the_cohort_answers_the_upgrade_notice_with_none() -> None:
    """Activity and the Attention rail read the notice; the cohort's library
    has had no regeneration, so the wire answers no notice (#2039)."""
    notice = rich_payload("/api/v1/upgrade-notice")
    assert _UpgradeNoticeResponse.model_validate(notice).notice is None
    assert notice == {"schema_version": UPGRADE_NOTICE_SCHEMA, "notice": None}


def test_activity_carries_a_future_origin_and_every_cover_state() -> None:
    activity = rich_payload("/api/v1/activity")
    assert isinstance(activity, dict)
    assert "future_provider_origin" in {event["origin"] for event in activity["events"]}
    cover_states = {
        event["state"]
        for event in activity["events"]
        if event["destination"] == "cover"
    }
    assert {"completed", "unavailable", "failed", "stale", "superseded"} == cover_states


def test_activity_carries_one_preparations_checks_across_several_fields() -> None:
    activity = rich_payload("/api/v1/activity")
    assert isinstance(activity, dict)
    groups: dict[str, set[str]] = {}
    for event in activity["events"]:
        if event["check_group"] is not None:
            groups.setdefault(event["check_group"], set()).add(event["destination"])
    assert [len(fields) for fields in groups.values()] == [3]


@pytest.mark.parametrize(
    ("case_id", "status"),
    (("case-1", "completed"), ("case-2", "failed"), ("case-3", "unavailable")),
    ids=("completed", "failed", "unavailable"),
)
def test_cover_consideration_reports_its_reviewer_status(
    case_id: str, status: str
) -> None:
    payload = rich_payload(f"/api/v1/review-cases/{case_id}")
    assert isinstance(payload, dict)
    cover = next(
        field for field in payload["fields"] if field["destination"] == "cover"
    )
    consideration = cover["cover_consideration"]
    assert status == consideration["reviewer_status"]
    assert consideration["reviewer_unavailable_reason"] is None
    assert cover["editable"]
    assert cover["human_decision"] is None
    assert consideration["provider_fetching"] is False
    assert consideration["ready"] is True
    assert consideration["policy"]["status"] == "recommended"
    assert consideration["policy"]["recommended_candidate_reference"] == (
        "cover-ref-choice"
    )
    assert consideration["policy"]["acceptable_candidate_references"] == [
        "cover-ref-choice"
    ]
    recommended = next(
        candidate
        for candidate in consideration["candidates"]
        if candidate["reference"] == "cover-ref-choice"
    )
    assert recommended["selectable"] is True
    assert recommended["match_state"] == "same_book"
    assert recommended["deterministic_rank"] == 1
    assert recommended["deterministic_citations"]
    assert recommended["state"] == "recommended"


def test_cover_consideration_keeps_unconfirmed_alternative_manual_only() -> None:
    payload = rich_payload("/api/v1/review-cases/case-1")
    assert isinstance(payload, dict)
    cover = next(
        field for field in payload["fields"] if field["destination"] == "cover"
    )
    consideration = cover["cover_consideration"]
    unconfirmed = next(
        candidate
        for candidate in consideration["candidates"]
        if candidate["reference"] == "cover-ref-unconfirmed"
    )
    assert unconfirmed["identity"]["outcome"] == "unknown"
    assert unconfirmed["match_state"] == "match_not_confirmed"
    assert unconfirmed["selectable"] is False
    assert unconfirmed["manual_eligible"] is True
    assert unconfirmed["deterministic_rank"] is None
    assert unconfirmed["deterministic_rank_key"] is None
    assert unconfirmed["state"] == "excluded"


def test_real_app_gates_aliases_and_synthetic_cursors() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        password_hash = root / "owner.hash"
        password_hash.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
        os.chmod(password_hash, 0o600)

        repository = open_repository(
            root / "application.sqlite3", create=True, cross_thread=True
        )
        report = _report()
        repository.publish(report, lambda: True)
        proposal_set = evaluate_report(report)
        repository.publish_proposal(proposal_set)
        installed_case_id = str(
            json.loads(repository.admit_review_case(proposal_set))["review_case_id"]
        )
        inner = create_transport_test_app(
            repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin=_ORIGIN,
                owner_password_hash_file=str(password_hash),
            ),
            clock=lambda: 1_000,
            close_repository=True,
        )
        app = RichFidelityApiMiddleware(inner, review_case_id=installed_case_id)

        with TestClient(app, base_url=_ORIGIN) as client:
            for target in (
                "/api/v1/review-cases/case-1",
                "/api/v1/review-cases/case-2/evidence?limit=50&cursor=evidence-page-2",
                "/api/v1/library?lens=all&cursor=page-2",
            ):
                assert client.get(target).status_code == 401
            retry = "/api/v1/provider-recovery/retry"
            origin = {"origin": _ORIGIN}
            assert (
                client.post(
                    retry, json={"expected_generation": 1}, headers=origin
                ).status_code
                == 401
            )

            login = client.post(
                "/api/v1/session/login",
                json={"password": _PASSWORD},
                headers={"origin": _ORIGIN},
            )
            assert login.status_code == 200

            linked_works = [
                work for work in LIBRARY_WORKS if work["review_case_id"] is not None
            ]
            for work in linked_works:
                case_id = str(work["review_case_id"])
                response = client.get(f"/api/v1/review-cases/{case_id}")
                assert response.status_code == 200
                payload = response.json()
                assert payload["review_case_id"] == case_id
                assert payload["target"]["title"] == work["title"]
                assert payload["target"]["item"] != payload["target"]["title"]

            evidence = client.get("/api/v1/review-cases/case-2/evidence")
            assert evidence.status_code == 200
            assert evidence.json()["review_case_id"] == "case-2"

            evidence_page_2 = client.get(
                "/api/v1/review-cases/case-2/evidence?limit=50&cursor=evidence-page-2"
            )
            assert evidence_page_2.status_code == 200
            page_2_payload = evidence_page_2.json()
            assert page_2_payload["review_case_id"] == "case-2"
            assert len(page_2_payload["items"]) == 3
            admitted_destinations = {"title", "authors", "series"}
            assert all(
                set(item)
                == {
                    "destinations",
                    "language",
                    "observation",
                    "passage",
                    "role",
                    "source",
                }
                for item in page_2_payload["items"]
            )
            for item in page_2_payload["items"]:
                destinations = item["destinations"]
                assert isinstance(destinations, list)
                assert 0 < len(destinations) <= 16
                assert len(destinations) == len(set(destinations))
                assert set(destinations) <= admitted_destinations
            assert {item["source"] for item in page_2_payload["items"]} == {
                "Open catalogue",
                "Second catalogue",
                "This library",
            }
            assert page_2_payload["next_cursor"] is None

            history = client.get("/api/v1/review-cases/case-2/history")
            assert history.status_code == 200
            assert history.json()["review_case_id"] == "case-2"
            assert {item["kind"] for item in history.json()["items"]} == {
                "admitted",
                "automatic_decision_recorded",
                "automatic_prepared",
                "human_decision_recorded",
                "preview_recorded",
            }

            library_page_2 = client.get("/api/v1/library?lens=all&cursor=page-2")
            assert library_page_2.status_code == 200
            library_payload = library_page_2.json()
            assert len(library_payload["items"]) == 6
            assert library_payload["next_cursor"] == "page-3"
            assert library_payload["items"][-1]["title"] == LIBRARY_WORKS[11]["title"]

            library_page_4 = client.get("/api/v1/library?lens=all&cursor=page-4")
            assert library_page_4.status_code == 200
            final_library_payload = library_page_4.json()
            assert len(final_library_payload["items"]) == 2
            assert final_library_payload["next_cursor"] is None
            assert (
                final_library_payload["items"][-1]["title"]
                == LIBRARY_WORKS[-1]["title"]
            )


def test_preparation_carries_three_throttled_sources_and_every_remedy() -> None:
    preparation = rich_payload("/api/v1/review-preparation")
    assert isinstance(preparation, dict)
    throttling = preparation["provider_throttling"]
    assert throttling["retry"] == "available"
    entries = throttling["entries"]
    assert [(entry["library"], entry["adapter"]) for entry in entries] == [
        ("Synthetic ebooks", "google_books"),
        ("Synthetic ebooks", "hardcover"),
        (THROTTLE_LONG_LIBRARY, "open_library"),
        ("Synthetic ebooks", "inventaire"),
    ]
    assert {entry["remedy"] for entry in entries} == {
        "add_api_key",
        "check_api_key",
        None,
    }
    assert {entry["state"] for entry in entries} == {"waiting", "dormant", "exhausted"}
    assert sorted(entry["deferred"] for entry in entries) == [1, 12, 214, 10_000]
    # The needs-you set (#1494): every entry but the routine Inventaire wait,
    # which has no remedy, is waiting and has not yet waited a day.
    routine = [
        entry["adapter"]
        for entry in entries
        if entry["state"] == "waiting"
        and entry["remedy"] is None
        and entry["notice_at"] > time.time()
    ]
    assert routine == ["inventaire"]


def test_library_progress_states_are_ones_the_server_could_answer() -> None:
    """The cohort's progress and finished-run states pass the wire models (#1335)."""
    library = rich_payload("/api/v1/library?lens=all")
    assert isinstance(library, dict)
    default = rich_payload("/api/v1/library/progress")
    assert isinstance(default, dict)
    # The cohort's own progress agrees with its Library counts.
    assert default["totals"] == library["counts"]
    for state in (default, *LIBRARY_PROGRESS_STATES.values()):
        _LibraryProgressResponse.model_validate(state)
        libraries = state["libraries"]
        assert isinstance(libraries, list)
        totals = state["totals"]
        assert isinstance(totals, dict)
        for key, total in totals.items():
            assert total == sum(row["counts"][key] for row in libraries)
    for run, failed in (("completed_clean", 0), ("completed_with_failures", 2)):
        _PreparationResponse.model_validate(finished_preparation(run, failed=failed))


def test_each_works_findings_are_what_the_looks_wrong_rules_find() -> None:
    """The cohort's flagged rows are ones the server could answer (#1334)."""
    for work in LIBRARY_WORKS:
        authors = tuple(cast("list[str]", work["authors"]))
        fields = tuple(
            replace(field, state=TargetFieldState.VALUE, value=authors)
            if authors and field.destination is TargetDestination.AUTHORS
            else field
            for field in default_target_fields(cast(str, work["title"]))
        )
        assert work["value_flags"] == [
            {"destination": destination, "rule": rule}
            for destination, rule in value_flags(fields, ())
        ], work["title"]
    flagged = rich_payload("/api/v1/library?lens=flagged")
    _LibraryResponse.model_validate(flagged)
    assert isinstance(flagged, dict)
    items = cast("list[dict[str, object]]", flagged["items"])
    assert flagged["counts"]["flagged"] == 6 == len(items)
    assert {len(cast(list, item["value_flags"])) for item in items} == {1, 3}
    assert {item["attention_state"] for item in items} == {
        "needs_attention",
        "no_attention_needed",
        "not_matched",
    }
    assert rich_payload("/api/v1/library?lens=flagged&q=absent-term")["items"] == []


def test_the_cohort_link_view_is_one_the_server_could_answer() -> None:
    """Every cohort work's header reads its book link (#1477)."""
    view = rich_payload(
        "/api/v1/library/link?connection=primary&library=Household+ebooks"
        "&item=internal-case-1"
    )
    _OwnerLinkView.model_validate(view)


@pytest.mark.parametrize(
    ("view", "pages"), [("decide", 3), ("kept", 1), ("switched", 1), ("all", 3)]
)
def test_the_cohort_covers_pages_are_ones_the_server_could_answer(
    view: str, pages: int
) -> None:
    """Each Covers tab's pages pass the wire models and hold every work of
    the tab once (#2194)."""
    seen: list[str] = []
    counted: set[int] = set()
    cursor: str | None = None
    for number in range(1, pages + 1):
        target = f"/api/v1/covers?view={view}" + (f"&cursor={cursor}" if cursor else "")
        read = _CoversResponse.model_validate(rich_payload(target))
        assert read.page == number
        assert read.counts.model_dump()[view] >= len(read.items) > 0
        assert (read.previous_cursor is None) == (number == 1)
        seen += [item.review_case_id for item in read.items]
        counted.add(read.counts.model_dump()[view])
        cursor = read.next_cursor
    assert cursor is None
    # Every page counts the tab alike, and the pages hold each work once.
    assert counted == {len(seen)} == {len(set(seen))}


def test_the_cohort_covers_search_back_and_taste_reads_are_answerable() -> None:
    """Paging back lands where it started; a search and the taste read pass
    the wire models (#2194)."""
    back = _CoversResponse.model_validate(
        rich_payload("/api/v1/covers?view=decide&cursor=page-2")
    )
    first = _CoversResponse.model_validate(
        rich_payload(f"/api/v1/covers?view=decide&cursor={back.previous_cursor}")
    )
    assert first.page == 1
    found = _CoversResponse.model_validate(
        rich_payload("/api/v1/covers?view=decide&q=Lena%20%20Moreau")
    )
    assert found.query == "Lena Moreau"
    assert found.items and all("Lena Moreau" in item.authors for item in found.items)
    _TasteProfileResponse.model_validate(rich_payload("/api/v1/covers/taste"))


def test_the_cohort_duplicates_are_ones_the_server_could_answer() -> None:
    """The Duplicates view's read passes the wire model at both levels (#1342)."""
    for target in (
        "/api/v1/library/duplicates",
        "/api/v1/library/duplicates?match=title_and_creator_exact",
    ):
        read = _DuplicatesResponse.model_validate(rich_payload(target))
        assert read.match == (
            "title_and_creator_exact" if "match=" in target else "title_and_creator"
        )
        # Every tier is shown, a copy is in one group only, and a
        # recommendation names a copy of its own group.
        assert {group.tier for group in read.groups} == {
            "same_file",
            "same_edition",
            "same_work",
        }
        keys = [member.key for group in read.groups for member in group.members]
        assert len(keys) == len(set(keys))
        assert len({group.key for group in read.groups}) == len(read.groups)
        for group in read.groups:
            assert group.recommended in {None, *(m.key for m in group.members)}
            assert (group.recommended is None) == (
                group.reason in {"unread", "languages", "identical_none", "tie"}
            )
            # Nothing is recommended exactly when a work was not read; a
            # copy that is not a work is never read (#1344).
            assert (group.reason == "unread") == (
                not all(m.read for m in group.members if m.placement == "item")
            )
            assert (group.format_reason is None) == (group.reason != "format")
            assert {
                "audiobook" if member.running_seconds is not None else "ebook"
                for member in group.members
            } == {group.kind}


def test_the_cohort_file_health_is_one_the_server_could_answer() -> None:
    """The File health view's read passes its wire model (#1343): two pages,
    every source of a finding, a protected ebook's file included."""
    first = _FileHealthResponse.model_validate(
        rich_payload("/api/v1/library/file-health")
    )
    second = _FileHealthResponse.model_validate(
        rich_payload("/api/v1/library/file-health?page=2")
    )
    assert first.total == first.works == len(first.items) + len(second.items)
    assert second.items
    assert sum(count.works for count in first.counts) == first.works + 3
    sources = {
        (bool(work.media_health), work.preparation is None, work.excluded is None)
        for work in first.items
    }
    assert len(sources) == 4
    assert [work.item for work in first.items if work.ebook_encrypted] == ["kindle"]
    assert [c.works for c in first.counts if c.kind == "ebook_encrypted"] == [1]
    gone = _FileHealthResponse.model_validate(
        rich_payload("/api/v1/library/file-health?kind=stream_encrypted")
    )
    assert (gone.total, gone.items, gone.works) == (0, [], first.works)


def test_the_cohort_files_to_check_are_ones_the_server_could_answer() -> None:
    """The section's read passes its wire model (#1344): two folders, every
    reason, and two pages."""
    first, second = (
        _FileCensusResponse.model_validate(
            rich_payload(f"/api/v1/library/file-census?page={page}")
        )
        for page in (1, 2)
    )
    assert first.total == first.listed == len(first.files) + len(second.files)
    assert len(first.files) == FILE_CENSUS_PAGE_SIZE and second.files
    assert {file.reason for file in (*first.files, *second.files)} == set(
        get_args(GapReason)
    )
    for mount in first.mounts:
        assert mount.files is not None and mount.added is not None
        # Extra files are in Audiobookshelf, so each counts under both.
        extra = sum(
            file.reason == "several_in_item" and file.mount == mount.key
            for file in first.files
        )
        gaps = sum(file.mount == mount.key for file in (*first.files, *second.files))
        assert mount.files == (
            mount.added + mount.recent + mount.unknown + gaps - extra
        )


def test_the_cohort_names_are_ones_the_server_could_answer() -> None:
    """The Names view's three reads pass their wire models (#1522): two
    libraries, one with none; author groups over two pages, one over 16 forms;
    narrator groups with a case difference and a composition-only pair; and a
    form's works over two pages."""
    summary = _NameVariantsResponse.model_validate(
        rich_payload("/api/v1/library/names")
    )
    assert [library.library for library in summary.libraries] == [
        "audiobooks",
        "ebooks",
    ]
    empty = summary.libraries[1]
    assert (empty.authors.groups, empty.narrators.groups) == (0, 0)
    at = "connection=primary&library=audiobooks"
    first = _NameGroupsResponse.model_validate(
        rich_payload(f"/api/v1/library/names/groups?{at}&role=authors")
    )
    assert first.next_cursor is not None and first.previous_cursor is None
    second = _NameGroupsResponse.model_validate(
        rich_payload(
            f"/api/v1/library/names/groups?{at}&role=authors&cursor={first.next_cursor}"
        )
    )
    authors = summary.libraries[0].authors
    assert (
        first.total_groups == authors.groups == len(first.groups) + len(second.groups)
    )
    assert first.total_works == authors.works
    assert any(group.more_forms for group in first.groups)
    narrators = _NameGroupsResponse.model_validate(
        rich_payload(f"/api/v1/library/names/groups?{at}&role=narrators")
    )
    assert {tuple(group.folds) for group in narrators.groups} == {
        ("case", "name_order"),
        ("composition",),
    }
    assert any(
        form.composition_only for group in narrators.groups for form in group.forms
    )
    held = first.groups[0].forms[0]
    works = _NameWorksResponse.model_validate(
        rich_payload(f"/api/v1/library/names/works?{at}&role=authors&form={held.token}")
    )
    assert works.form is not None and works.form.form == held.form
    assert works.total == held.works > len(works.works)
    assert works.next_cursor is not None
    assert {work.review_case_id is None for work in works.works} == {True, False}
    # A token no work holds is an empty page; a parameter no route names is refused.
    gone = _NameWorksResponse.model_validate(
        rich_payload(f"/api/v1/library/names/works?{at}&role=authors&form={'0' * 64}")
    )
    assert gone.form is None and gone.works == []
    with pytest.raises(AssertionError):
        rich_payload("/api/v1/library/names?q=Ada")
