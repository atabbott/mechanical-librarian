"""SQLite proof for bounded, current-only policy impact pairs."""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    MetadataReportError,
    open_repository,
    open_shadow_preview_repository,
)
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetFacts,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import bibliographic_source as _source


def _case_report(index: int) -> MetadataReport:
    source = _bibliographic_report(
        current_title="Current title",
        providers=(
            _source("catalogue", f"edition-{index}", titles=("Corrected title",)),
        ),
    )
    return MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", f"item-{index:02d}", source.target.fields
        ),
        file=FileFacts(index, f"{index:064x}", f"{index + 100:064x}"),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=source.cover_sources,
    )


def test_prior_persisted_policy_schema_is_rejected_without_mutation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        database = Path(temporary) / "state.sqlite3"
        repository = open_repository(database)
        row = repository._connection.execute(
            "SELECT policy_id,document FROM metadata_policy_drafts"
        ).fetchone()
        assert row is not None
        document = json.loads(row[1])
        document["schema_version"] = "metadata-policy-profile-v1"
        document["options"].pop("subtitle")
        document["options"].pop("series")
        document["options"].update(
            {
                "asin": "canonical_asin",
                "description_fill": "fill_when_empty",
                "genres": "catalogue",
                "isbn_form": "isbn13",
                "tags": "catalogue",
            }
        )
        document["destinations"].pop("subtitle")
        document["destinations"].pop("series")
        repository._connection.execute("DROP TRIGGER metadata_policy_drafts_no_update")
        repository._connection.execute(
            "UPDATE metadata_policy_drafts SET document=? WHERE policy_id=?",
            (json.dumps(document, sort_keys=True, separators=(",", ":")), row[0]),
        )
        repository._connection.execute(
            "CREATE TRIGGER metadata_policy_drafts_no_update BEFORE UPDATE "
            "ON metadata_policy_drafts BEGIN SELECT "
            "RAISE(ABORT,'immutable metadata policy draft'); END"
        )
        repository._connection.commit()
        repository.close()
        before = database.read_bytes()
        with pytest.raises(MetadataReportError):
            open_repository(database, create=False)
        assert before == database.read_bytes()


def test_current_pairs_are_bounded_ordered_and_read_only() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        database = Path(temporary) / "state.sqlite3"
        repository = open_repository(database)
        for index in range(21):
            report = _case_report(index)
            repository.publish(report, lambda: True)
            proposal = evaluate_report(report)
            repository.publish_proposal(proposal)
            repository.admit_review_case(proposal)
        before = database.read_bytes()
        total, pairs = repository.current_policy_impact_pairs("ebooks", 20)
        assert 21 == total
        assert 20 == len(pairs)
        assert tuple(sorted(report.target.item for report, _ in pairs)) == tuple(
            report.target.item for report, _ in pairs
        )
        assert before == database.read_bytes()
        assert (21, 21, 20) == (total, total, len(pairs))
        assert (0, ()) == repository.current_policy_impact_pairs("missing", 20)
        repository.close()
        reader = open_shadow_preview_repository(database)
        assert 21 == reader.current_unapplied_count("ebooks")
        assert (21, 20) == (
            reader.current_policy_impact_pairs("ebooks", 20)[0],
            len(reader.current_policy_impact_pairs("ebooks", 20)[1]),
        )
        reader.close()
        assert before == database.read_bytes()


def test_limit_and_malformed_rows_fail_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        database = Path(temporary) / "state.sqlite3"
        repository = open_repository(database)
        report = _case_report(1)
        repository.publish(report, lambda: True)
        proposal = evaluate_report(report)
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
        assert 1 == repository.current_policy_impact_pairs("ebooks", 20)[0]
        with pytest.raises(MetadataReportError):
            repository.current_policy_impact_pairs("ebooks", 0)
        # Persisted proposals are append-only; attempted corruption cannot
        # create a partial preview row.
        with pytest.raises(sqlite3.IntegrityError):
            repository._connection.execute("UPDATE proposal_sets SET document='{}'")
        assert 1 == repository.current_policy_impact_pairs("ebooks", 20)[0]
        repository._connection.execute("DROP TRIGGER proposal_sets_no_update")
        repository._connection.execute("UPDATE proposal_sets SET document='{}'")
        repository._connection.execute(
            "CREATE TRIGGER proposal_sets_no_update BEFORE UPDATE ON "
            "proposal_sets BEGIN SELECT RAISE(ABORT,'immutable proposal set'); END"
        )
        repository._connection.commit()
        with pytest.raises(MetadataReportError):
            repository.current_policy_impact_pairs("ebooks", 20)
        assert not repository._connection.in_transaction
        repository.close()


def test_tags_edit_compares_both_media_on_the_same_captured_inputs(
    tmp_path, monkeypatch
) -> None:
    from mechanical_librarian.application.metadata_policy import preview_policy
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )
    from tests.support.audiobook_reports import admitted_audiobook_report
    from tests.support.ebook_synopsis import synopsis_report

    database = tmp_path / "state.sqlite"
    repository = open_repository(database)
    reports = (admitted_audiobook_report(), synopsis_report())
    libraries = tuple(sorted(report.target.library for report in reports))
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations["asin"] = "automatic"
    active = MetadataPolicyProfile.create("Active", dict(DEFAULT_OPTIONS), destinations)
    resolutions = {library: resolve_policy(active, library) for library in libraries}
    repository.create_metadata_policy_draft(active.canonical_json)
    repository.activate_metadata_policy(
        active.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        tuple(
            (library, resolved.resolved_id, resolved.canonical_json)
            for library, resolved in resolutions.items()
        ),
        1,
        expected_active_generation=1,
    )
    for report in reports:
        resolved = resolutions[report.target.library]
        proposal = evaluate_report(
            report, resolved.resolved_id, human_review_destinations(resolved)
        )
        repository.publish(report, lambda: True)
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
    repository.close()
    before = database.read_bytes()
    reader = open_shadow_preview_repository(database)
    draft = MetadataPolicyProfile.create(
        "Tags draft",
        dict(active.options) | {"tags": "fill_empty"},
        destinations | {"tags": "automatic"},
    )
    from mechanical_librarian.application import metadata_policy as policy_application

    compilation_reads = []

    def compile_after_read(*args, **kwargs):
        assert not reader._connection.in_transaction
        compilation_reads.append(args[0].report_id)
        return evaluate_report(*args, **kwargs)

    monkeypatch.setattr(policy_application, "evaluate_report", compile_after_read)
    preview = preview_policy(draft, libraries, {}, reader)
    assert sorted(compilation_reads) == sorted(
        report.report_id for report in reports for _ in range(2)
    )
    comparisons = {
        case.media_kind: case
        for impact in preview.libraries
        for case in impact.comparisons
    }
    assert set(comparisons) == {"ebook", "audiobook"}
    asin = next(
        field
        for field in comparisons["audiobook"].fields
        if field.draft.field == "asin"
    )
    assert asin.active.current_value is None
    assert asin.active.desired_value == asin.draft.desired_value
    assert asin.draft.desired_value is not None
    assert not asin.changed
    tags = next(
        field for field in comparisons["ebook"].fields if field.draft.field == "tags"
    )
    assert tags.active.reason == "policy_off"
    assert tags.draft.desired_value == ("Exploration",)
    assert tags.changed
    # Each side says why in the review case's sentence, or nothing (#1819).
    sides = json.loads(json.dumps(tags.to_data()))
    assert sides["active"]["refusal"] == "Tag handling is off."
    assert sides["draft"]["refusal"] is None
    unchanged = preview_policy(active, libraries, {}, reader)
    assert not any(
        field.changed
        for impact in unchanged.libraries
        for case in impact.comparisons
        for field in case.fields
    )
    monkeypatch.setattr(policy_application, "evaluate_report", evaluate_report)
    reader.close()
    assert database.read_bytes() == before

    # Transport uses the same real SQLite/application capture, not canned rows.
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient

    from mechanical_librarian.application.configuration import ReviewWebConfiguration
    from tests.unit.review_app_fixture import (
        TEST_REACT_BUILD_IDENTITY,
        create_transport_test_app,
    )

    password = tmp_path / "owner.hash"
    password.write_text(PasswordHasher().hash("synthetic owner password"))
    password.chmod(0o600)
    repository = open_repository(database, cross_thread=True)
    configuration = ReviewWebConfiguration(
        canonical_origin="http://review.test",
        owner_password_hash_file=str(password),
    )
    app = create_transport_test_app(
        repository,
        configuration,
        policy_libraries=tuple((library, None) for library in libraries),
    )
    with TestClient(app, base_url="http://review.test") as client:
        headers = {
            "Origin": "http://review.test",
            "X-ML-Build-Identity": TEST_REACT_BUILD_IDENTITY,
        }
        login = client.post(
            "/api/v1/session/login",
            headers=headers,
            json={"password": "synthetic owner password"},
        )
        assert login.status_code == 200
        headers["X-CSRF-Token"] = login.json()["csrf_token"]
        response = client.post(
            "/api/v1/metadata-policy/preview",
            headers=headers,
            json={
                "name": draft.name,
                "options": dict(draft.options),
                "destinations": dict(draft.destinations),
            },
        )
        assert response.status_code == 200, response.text
        assert [item["comparisons"] for item in response.json()["libraries"]] == [
            json.loads(json.dumps([case.to_data() for case in impact.comparisons]))
            for impact in preview.libraries
        ]
    repository.close()


def test_capture_holds_one_snapshot_across_generation_and_case_changes(
    tmp_path, monkeypatch
):
    import threading

    database = tmp_path / "state.sqlite"
    owner = open_repository(database, cross_thread=True)
    report = _case_report(1)
    owner.publish(report, lambda: True)
    proposal = evaluate_report(report)
    owner.publish_proposal(proposal)
    owner.admit_review_case(proposal)
    successor = _case_report(2)
    owner.publish(successor, lambda: True)
    successor_proposal = evaluate_report(successor)
    owner.publish_proposal(successor_proposal)
    owner.admit_review_case(successor_proposal)
    reader = open_repository(database, authority=owner.authority)
    original = reader._metadata_policy.metadata_policy_preview_baseline
    begin_write = threading.Event()
    commit_attempted = threading.Event()
    committed = threading.Event()
    failures: list[BaseException] = []

    def write_successor():
        try:
            assert begin_write.wait(5), "capture never released writer"
            owner._connection.execute("BEGIN IMMEDIATE")
            owner._connection.execute(
                "DELETE FROM current_review_packages WHERE item_id='item-01'"
            )
            # Raw generation mutation isolates read-snapshot consistency;
            # activation transition behavior has its own public-seam proof.
            owner._connection.execute(
                "UPDATE metadata_policy_state SET generation=generation+1 WHERE singleton=1"
            )
            commit_attempted.set()
            owner._connection.commit()
            committed.set()
        except BaseException as error:
            owner._connection.rollback()
            failures.append(error)
            commit_attempted.set()

    def change_after_baseline(libraries):
        baseline = original(libraries)
        begin_write.set()
        assert commit_attempted.wait(5), "writer never attempted commit"
        assert not failures
        assert not committed.is_set()
        return baseline

    worker = threading.Thread(target=write_successor)
    try:
        monkeypatch.setattr(
            reader._metadata_policy,
            "metadata_policy_preview_baseline",
            change_after_baseline,
        )
        worker.start()
        capture = reader.capture_policy_preview(("ebooks",), 20)
        assert capture.generation == 1
        assert capture.libraries[0].current_unapplied_count == 2
        assert [report.target.item for report, _ in capture.libraries[0].pairs] == [
            "item-01",
            "item-02",
        ]
        assert not reader._connection.in_transaction
        worker.join(5)
        assert not worker.is_alive()
        assert not failures
        assert committed.is_set()
        monkeypatch.setattr(
            reader._metadata_policy, "metadata_policy_preview_baseline", original
        )
        next_capture = reader.capture_policy_preview(("ebooks",), 20)
        assert next_capture.generation == 2
        assert next_capture.libraries[0].current_unapplied_count == 1
        assert [
            report.target.item for report, _ in next_capture.libraries[0].pairs
        ] == ["item-02"]
    finally:
        begin_write.set()
        reader.close()
        worker.join(5)
        owner.close()


def test_immutable_preview_refuses_a_changed_database(tmp_path):
    database = tmp_path / "state.sqlite"
    owner = open_repository(database)
    reader = open_shadow_preview_repository(database)
    try:
        assert reader.capture_policy_preview(("ebooks",), 20).generation == 1
        owner.publish(_case_report(1), lambda: True)
        with pytest.raises(MetadataReportError, match="database authority changed"):
            reader.capture_policy_preview(("ebooks",), 20)
    finally:
        reader.close()
        owner.close()


@pytest.mark.parametrize(
    (
        "current",
        "active_option",
        "active_route",
        "draft_option",
        "draft_route",
        "changed",
    ),
    [
        # A kept value reads "No change" under both settings, so the row is
        # not listed (#1524, one listing rule for all fourteen fields).
        (("Exploration",), "fill_empty", "ask", "fill_empty", "automatic", False),
        (("Exploration",), "fill_empty", "automatic", "fill_empty", "ask", False),
        (None, "fill_empty", "ask", "fill_empty", "ignore", True),
        (None, "off", "ask", "off", "ask", False),
        (None, "fill_empty", "automatic", "fill_empty", "automatic", False),
    ],
)
def test_actual_candidate_routing_is_distinct_from_library_value_change(
    tmp_path, current, active_option, active_route, draft_option, draft_route, changed
) -> None:
    from mechanical_librarian.application.metadata_policy import preview_policy
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        resolve_policy,
    )
    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetField,
        TargetFieldState,
    )
    from tests.support.ebook_synopsis import synopsis_report

    source = synopsis_report()
    report = MetadataReport.create(
        target=TargetFacts(
            source.target.connection,
            source.target.library,
            source.target.item,
            tuple(
                TargetField(TargetDestination.TAGS, TargetFieldState.VALUE, current)
                if field.destination is TargetDestination.TAGS and current is not None
                else field
                for field in source.target.fields
            ),
        ),
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=source.cover_sources,
    )
    destinations = {
        field: "unsupported" if field == "explicit" else "ask"
        for field in OPTION_CATALOGUE
    }
    active = MetadataPolicyProfile.create(
        "Active",
        dict(DEFAULT_OPTIONS) | {"tags": active_option},
        destinations | {"tags": active_route},
    )
    draft = MetadataPolicyProfile.create(
        "Renamed draft",
        dict(DEFAULT_OPTIONS) | {"tags": draft_option},
        destinations | {"tags": draft_route},
    )
    library = report.target.library
    resolved = resolve_policy(active, library)
    repository = open_repository(tmp_path / "state.sqlite")
    try:
        repository.create_metadata_policy_draft(active.canonical_json)
        repository.activate_metadata_policy(
            active.policy_id,
            MetadataPolicyProfile.builtin().policy_id,
            ((library, resolved.resolved_id, resolved.canonical_json),),
            1,
            expected_active_generation=1,
        )
        repository.publish(report, lambda: True)
        proposal = evaluate_report(
            report, resolved.resolved_id, dict(resolved.destinations)
        )
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
        preview = preview_policy(draft, (library,), {}, repository)
        tags = next(
            field
            for field in preview.libraries[0].comparisons[0].fields
            if field.draft.field == "tags"
        )
        assert tags.changed is changed
        assert (tags.active_destination, tags.draft_destination) == (
            active_route,
            draft_route,
        )
        if current is not None:
            assert tags.active.desired_value == tags.draft.desired_value == current
            assert (
                tags.active.source_candidate_id
                is tags.draft.source_candidate_id
                is None
            )
        assert not repository._connection.in_transaction
    finally:
        repository.close()


@pytest.mark.parametrize(
    "corruption", ("generation", "count", "library", "resolution", "pair")
)
def test_capture_rejects_malformed_or_incompatible_inputs(tmp_path, corruption) -> None:
    from dataclasses import replace

    from mechanical_librarian.application.metadata_policy import (
        MetadataPolicyApplicationError,
        preview_policy,
    )
    from mechanical_librarian.domain.metadata_policy import (
        MetadataPolicyProfile,
        resolve_policy,
    )

    repository = open_repository(tmp_path / "state.sqlite")
    try:
        report = _case_report(1)
        proposal = evaluate_report(report)
        repository.publish(report, lambda: True)
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
        captured = repository.capture_policy_preview(("ebooks",), 20)
        library = captured.libraries[0]
        if corruption == "generation":
            captured = replace(captured, generation=0)
        elif corruption == "count":
            captured = replace(
                captured, libraries=(replace(library, current_unapplied_count=0),)
            )
        elif corruption == "library":
            captured = replace(captured, libraries=(replace(library, library="other"),))
        elif corruption == "resolution":
            active = captured.active
            other = MetadataPolicyProfile.create(
                "Different active", dict(active.options), dict(active.destinations)
            )
            captured = replace(
                captured,
                libraries=(
                    replace(library, resolution=resolve_policy(other, "ebooks")),
                ),
            )
        else:
            captured = replace(
                captured,
                libraries=(replace(library, pairs=((_case_report(2), proposal),)),),
            )

        class CapturedRepository:
            def capture_policy_preview(self, libraries, limit, drafts=()):
                return captured

        with pytest.raises(MetadataPolicyApplicationError, match="unavailable"):
            preview_policy(captured.active, ("ebooks",), {}, CapturedRepository())
        assert not repository._connection.in_transaction
    finally:
        repository.close()


@pytest.mark.parametrize("contradictory", (False, True))
@pytest.mark.parametrize(
    "active_route,draft_route", (("ask", "automatic"), ("automatic", "ask"))
)
def test_kept_genres_are_not_listed_between_ask_me_and_automatic_whatever_the_evidence(
    tmp_path, contradictory, active_route, draft_route
):
    from dataclasses import replace

    from mechanical_librarian.application.metadata_policy import preview_policy
    from mechanical_librarian.domain.metadata_policy import (
        MetadataPolicyProfile,
        resolve_policy,
    )
    from mechanical_librarian.domain.metadata_report import (
        ClaimKind,
        ClaimScope,
        TargetDestination,
        TargetField,
        TargetFieldState,
    )
    from tests.support.proposal_evidence import (
        _claim,
        _target_work_candidate,
        _target_work_report,
    )

    candidate = _target_work_candidate("catalogue", "edition-1", "work-1")
    candidate = replace(
        candidate,
        claims=(
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.TITLE,
                "Different Book" if contradictory else "Real Tigers",
                scope=ClaimScope.WORK,
            ),
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.CREATOR,
                "Other Author" if contradictory else "Mick Herron",
                scope=ClaimScope.WORK,
                role="author",
            ),
            *(
                claim
                for claim in candidate.claims
                if claim.kind not in {ClaimKind.TITLE, ClaimKind.CREATOR}
            ),
        ),
    )
    source = _target_work_report(
        (("catalogue", "hardcover", (candidate,), True),),
        target_authors=("Mick Herron",),
    )
    report = MetadataReport.create(
        target=TargetFacts(
            source.target.connection,
            source.target.library,
            source.target.item,
            tuple(
                TargetField(
                    TargetDestination.GENRES, TargetFieldState.VALUE, ("Existing",)
                )
                if field.destination is TargetDestination.GENRES
                else field
                for field in source.target.fields
            ),
        ),
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=source.cover_sources,
    )
    builtin = MetadataPolicyProfile.builtin()

    def profile(route):
        return MetadataPolicyProfile.create(
            route,
            dict(builtin.options) | {"genres": "fill_empty"},
            dict(builtin.destinations) | {"genres": route},
        )

    active, draft = profile(active_route), profile(draft_route)
    resolved = resolve_policy(active, report.target.library)
    repository = open_repository(tmp_path / "state.sqlite")
    try:
        repository.create_metadata_policy_draft(active.canonical_json)
        repository.activate_metadata_policy(
            active.policy_id,
            builtin.policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            1,
            expected_active_generation=1,
        )
        repository.publish(report, lambda: True)
        proposal = evaluate_report(
            report, resolved.resolved_id, dict(resolved.destinations)
        )
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
        preview = preview_policy(draft, (report.target.library,), {}, repository)
        field = next(
            field
            for field in preview.libraries[0].comparisons[0].fields
            if field.draft.field == "genres"
        )
        # Both cells read "No change" for the kept genres, with or without
        # the contradicting evidence, so neither is listed (#1524).
        assert not field.changed
        for projected in (field.active, field.draft):
            assert (
                projected.outcome,
                projected.reason,
                projected.desired_value,
                projected.source_candidate_id,
            ) == ("no_op", "target_preserved", ("Existing",), None)
    finally:
        repository.close()


def test_real_activation_api_rejects_aba_and_requires_preview_generation(tmp_path):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient

    from mechanical_librarian.application.configuration import ReviewWebConfiguration
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
    from tests.unit.review_app_fixture import (
        TEST_REACT_BUILD_IDENTITY,
        create_transport_test_app,
    )

    password = tmp_path / "owner.hash"
    password.write_text(PasswordHasher().hash("synthetic owner password"))
    password.chmod(0o600)
    repository = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    repository.enter_shadow_preview(1, ())
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            canonical_origin="http://review.test",
            owner_password_hash_file=str(password),
        ),
    )
    try:
        with TestClient(app, base_url="http://review.test") as client:
            headers = {
                "Origin": "http://review.test",
                "X-ML-Build-Identity": TEST_REACT_BUILD_IDENTITY,
            }
            login = client.post(
                "/api/v1/session/login",
                headers=headers,
                json={"password": "synthetic owner password"},
            )
            assert login.status_code == 200
            headers["X-CSRF-Token"] = login.json()["csrf_token"]
            baseline = MetadataPolicyProfile.builtin()
            profiles = [
                MetadataPolicyProfile.create(
                    name, dict(baseline.options), dict(baseline.destinations)
                )
                for name in ("Other", "Reviewed")
            ]
            payloads = [
                {
                    "name": p.name,
                    "options": dict(p.options),
                    "destinations": dict(p.destinations),
                }
                for p in profiles
            ]
            for payload in payloads:
                assert (
                    client.post(
                        "/api/v1/metadata-policy/drafts", headers=headers, json=payload
                    ).status_code
                    == 201
                )
            captured = client.post(
                "/api/v1/metadata-policy/preview", headers=headers, json=payloads[1]
            ).json()
            assert captured["active_generation"] == 1
            for target, expected, generation in (
                (profiles[0].policy_id, baseline.policy_id, 1),
                (baseline.policy_id, profiles[0].policy_id, 2),
            ):
                changed = client.post(
                    "/api/v1/metadata-policy/activate",
                    headers=headers,
                    json={
                        "policy_id": target,
                        "expected_active_policy_id": expected,
                        "expected_active_generation": generation,
                    },
                )
                assert changed.status_code == 200, changed.text
            body = {
                "policy_id": profiles[1].policy_id,
                "expected_active_policy_id": captured["active_policy_id"],
                "expected_active_generation": captured["active_generation"],
            }
            for invalid in (None, True, False, 0, -1, "3", 3.0):
                assert (
                    client.post(
                        "/api/v1/metadata-policy/activate",
                        headers=headers,
                        json=body | {"expected_active_generation": invalid},
                    ).status_code
                    == 422
                )
            missing = dict(body)
            missing.pop("expected_active_generation")
            assert (
                client.post(
                    "/api/v1/metadata-policy/activate", headers=headers, json=missing
                ).status_code
                == 422
            )
            stale = client.post(
                "/api/v1/metadata-policy/activate", headers=headers, json=body
            )
            assert stale.status_code == 409
            assert stale.json()["error"]["code"] == "policy_activation_is_stale"
            assert (
                repository._connection.execute(
                    "SELECT generation FROM metadata_policy_state"
                ).fetchone()[0]
                == 3
            )
            fresh = client.post(
                "/api/v1/metadata-policy/preview", headers=headers, json=payloads[1]
            ).json()
            assert fresh["active_generation"] == 3
            accepted = client.post(
                "/api/v1/metadata-policy/activate",
                headers=headers,
                json=body | {"expected_active_generation": fresh["active_generation"]},
            )
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["transition"]["generation"] == 4
    finally:
        repository.close()


@pytest.mark.parametrize(
    "field,active_route,draft_route,available,recording,populated,changed",
    [
        (field, active, draft, available, False, False, changed)
        for field in ("description_fill", "genres", "series")
        for active, draft, available, changed in (
            ("automatic", "ignore", True, True),
            ("ignore", "ask", True, True),
            ("ask", "ignore", True, True),
            ("automatic", "ask", True, False),
            ("ask", "ask", True, False),
            ("ask", "ignore", False, False),
            ("ignore", "ask", False, False),
        )
    ]
    + [("description_fill", "automatic", "ignore", True, True, False, True)]
    + [
        # Kept genres read "No change" under Ask me and Automatic alike, on a
        # recording too, so the row is not listed (#1524).
        ("genres", active, draft, True, recording, True, False)
        for active, draft in (("automatic", "ask"), ("ask", "automatic"))
        for recording in (False, True)
    ],
)
def test_work_manual_availability_is_policy_impact(
    tmp_path, field, active_route, draft_route, available, recording, populated, changed
):
    from dataclasses import replace

    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient

    from mechanical_librarian.application.configuration import ReviewWebConfiguration
    from mechanical_librarian.application.metadata_policy import preview_policy
    from mechanical_librarian.domain.human_decision import decision_actions
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        MetadataPolicyProfile,
        resolve_policy,
    )
    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetField,
        TargetFieldState,
    )
    from mechanical_librarian.domain.proposal_set import audiobook_review_scope
    from tests.support.audiobook_reports import (
        synthetic_audiobook_product_lookup_report,
    )
    from tests.unit.review_app_fixture import (
        TEST_REACT_BUILD_IDENTITY,
        create_transport_test_app,
    )

    report = synthetic_audiobook_product_lookup_report(
        tuple(
            {
                "asin": f"B00000000{index}",
                "title": "Synthetic Journey",
                "authors": [{"name": "Example Author"}],
                "summary": summary if available or field != "description_fill" else "",
                "genres": [
                    {"type": "genre", "name": "Adventure" if populated else genre}
                ]
                if available or field != "genres"
                else [],
                **({"runtimeLengthMin": 970} if recording else {}),
                **(
                    {"seriesPrimary": {"name": "Example Saga", "position": str(index)}}
                    if field == "series" and available
                    else {}
                ),
            }
            for index, (summary, genre) in enumerate(
                (
                    ("A voyage reveals a hidden city.", "Adventure"),
                    (
                        "An explorer crosses the sea and discovers an ancient city.",
                        "Exploration",
                    ),
                ),
                1,
            )
        ),
        recording_runtime="58200.000" if recording else None,
    )
    if populated:
        source = report
        report = MetadataReport.create(
            target=replace(
                source.target,
                fields=tuple(
                    TargetField(
                        TargetDestination.GENRES, TargetFieldState.VALUE, ("Mystery",)
                    )
                    if value.destination is TargetDestination.GENRES
                    else value
                    for value in source.target.fields
                ),
            ),
            file=source.file,
            local_claims=source.local_claims,
            local_reasons=source.local_reasons,
            providers=source.providers,
            cover_sources=source.cover_sources,
            audio=source.audio,
        )
    assert audiobook_review_scope(report) == ("recording" if recording else "work")
    builtin = MetadataPolicyProfile.builtin()

    def profile(route):
        destinations = {
            key: "unsupported" if value == "unsupported" else "ask"
            for key, value in builtin.destinations
        }
        return MetadataPolicyProfile.create(
            route, dict(DEFAULT_OPTIONS), {**destinations, field: route}
        )

    active, draft = profile(active_route), profile(draft_route)
    resolution = resolve_policy(active, report.target.library)
    database = tmp_path / "manual-impact.sqlite"
    repository = open_repository(database)
    repository.create_metadata_policy_draft(active.canonical_json)
    repository.activate_metadata_policy(
        active.policy_id,
        builtin.policy_id,
        ((report.target.library, resolution.resolved_id, resolution.canonical_json),),
        1,
        expected_active_generation=1,
    )
    repository.publish(report, lambda: True)
    proposal = evaluate_report(
        report, resolution.resolved_id, dict(resolution.destinations)
    )
    repository.publish_proposal(proposal)
    assert json.loads(repository.admit_review_case(proposal))["review_case_id"]
    repository.close()
    before = database.read_bytes()
    reader = open_shadow_preview_repository(database)
    try:
        preview = preview_policy(draft, (report.target.library,), {}, reader)
        assert len(preview.libraries) == 1
        impact = preview.libraries[0]
        assert impact.current_unapplied_count == 1
        assert len(impact.comparisons) == 1
        comparison = next(
            value
            for value in impact.comparisons[0].fields
            if value.active.field == field
        )
        assert comparison.changed is changed
        if populated:
            assert dict(active.options)["genres"] == "fill_empty"
            for value in (comparison.active, comparison.draft):
                assert (
                    value.outcome,
                    value.reason,
                    value.desired_value,
                    value.source_candidate_id,
                ) == ("no_op", "target_preserved", ("Mystery",), None)
            draft_resolution = resolve_policy(draft, report.target.library)
            following = evaluate_report(
                report,
                draft_resolution.resolved_id,
                dict(draft_resolution.destinations),
            )
            previous_genre, following_genre = (
                next(
                    result
                    for result in compiled.results
                    if result.destination is TargetDestination.GENRES
                )
                for compiled in (proposal, following)
            )
            assert previous_genre.alternatives == following_genre.alternatives
            assert decision_actions(
                {"result": previous_genre.to_data()}
            ) == decision_actions({"result": following_genre.to_data()})
        elif recording:
            assert comparison.active.outcome == "projected"
            assert comparison.active.desired_value == "A voyage reveals a hidden city."
            assert comparison.active.source_candidate_id is not None
            assert comparison.draft.outcome == "abstain"
            assert comparison.draft.reason == "policy_ignored"
        else:
            for value in (comparison.active, comparison.draft):
                assert value.outcome == "abstain"
                assert value.desired_value is None and value.qualified_value is None
                assert value.source_candidate_id is None
    finally:
        reader.close()
    assert database.read_bytes() == before

    # One actual transport assertion carries the routing-only change, without
    # inventing a selected description or a value-level metadata change.
    if (field, active_route, draft_route, available, recording) != (
        "description_fill",
        "automatic",
        "ignore",
        True,
        False,
    ):
        return
    password = tmp_path / "owner.hash"
    password.write_text(PasswordHasher().hash("synthetic owner password"))
    password.chmod(0o600)
    repository = open_repository(database, create=False, cross_thread=True)
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            canonical_origin="http://review.test",
            owner_password_hash_file=str(password),
        ),
        policy_libraries=((report.target.library, None),),
    )
    try:
        with TestClient(app, base_url="http://review.test") as client:
            headers = {
                "Origin": "http://review.test",
                "X-ML-Build-Identity": TEST_REACT_BUILD_IDENTITY,
            }
            login = client.post(
                "/api/v1/session/login",
                headers=headers,
                json={"password": "synthetic owner password"},
            )
            assert login.status_code == 200
            headers["X-CSRF-Token"] = login.json()["csrf_token"]
            response = client.post(
                "/api/v1/metadata-policy/preview",
                headers=headers,
                json={
                    "name": draft.name,
                    "options": dict(draft.options),
                    "destinations": dict(draft.destinations),
                },
            )
            assert response.status_code == 200
            wire = next(
                value
                for value in response.json()["libraries"][0]["comparisons"][0]["fields"]
                if value["active"]["field"] == field
            )
            assert wire["changed"] is True
            assert wire["active"]["desired_value"] is None
            assert wire["draft"]["desired_value"] is None
    finally:
        repository.close()


def _record_cover_comparison(
    repository,
    report: MetadataReport,
    review_case_id: str,
    index: int,
    *,
    outcome: str,
    reason: str | None = None,
    fetching: bool = False,
    schema_version: str | None = None,
    policy_report_document: str | None = None,
    candidates: list[object] | None = None,
) -> str:
    """Record a synthetic current comparison whose policy report has a stage."""
    from mechanical_librarian.adapters.persistence.cover_considerations import (
        COVER_CONSIDERATION_SCHEMA,
    )
    from mechanical_librarian.application.cover_policy import SCHEMA_VERSION

    fills = outcome in {"fill", "replace", "suggest"}
    reference = f"cover-candidate-reference-{index}"
    policy_report = {
        "actual_target_state": "known_empty"
        if outcome in {"fill", "empty"}
        else "known_populated",
        "owner_ready": True,
        "recommended_candidate_reference": reference if fills else None,
        "schema_version": schema_version or SCHEMA_VERSION,
        "stage": {
            "choice": reference if fills else None,
            "edition_preferred": False,
            "exclusions": [],
            "groups": [],
            "issues": [reason] if reason else [],
            "language": None,
            "outcome": outcome,
            "reason": reason,
        },
        "status": "recommended" if fills else "abstained",
    }
    consideration_id = f"cover_consideration_{index:064x}"
    replay_digest = f"{index + 500:064x}"
    repository.record_cover_consideration(
        json.dumps(
            {
                "candidates": candidates
                if candidates is not None
                else [
                    {
                        "artifact_id": f"cover_artifact_{index:064x}",
                        "deterministic_citations": ["cover-citation"],
                        "deterministic_rank_key": [1],
                        "incumbent": False,
                        "reference": reference,
                        "selectable": True,
                    }
                ]
                if fills
                else [],
                "consideration_id": consideration_id,
                "policy_reference": f"cover-policy-reference-{index}",
                "policy_report_document": policy_report_document
                or json.dumps(policy_report, separators=(",", ":"), sort_keys=True),
                "provider_fetching": fetching,
                "replay_digest": replay_digest,
                "replay_reference": f"cover-replay-reference-{index}",
                "report_document": report.to_json(),
                "report_id": report.report_id,
                "review_case_id": review_case_id,
                "schema_version": COVER_CONSIDERATION_SCHEMA,
                "supersedes_id": None,
            },
            separators=(",", ":"),
            sort_keys=True,
        ),
        review_case_id=review_case_id,
        report_id=report.report_id,
        replay_digest=replay_digest,
        supersedes_id=None,
        occurred_at=10,
    )
    return consideration_id


def test_cover_rows_come_from_each_stored_stage_without_a_write_or_an_identity(
    tmp_path,
) -> None:
    """The capture's one narrow read answers every stage and fallback (#1524)."""
    from mechanical_librarian.application.metadata_policy import (
        PolicyPreviewCover,
        preview_policy,
    )
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile

    comparisons: tuple[tuple[dict[str, Any], PolicyPreviewCover | None], ...] = (
        ({"outcome": "fill"}, PolicyPreviewCover(False, "fill", None, True)),
        (
            {"outcome": "replace", "reason": "below_floor"},
            PolicyPreviewCover(False, "replace", "below_floor", False),
        ),
        (
            {"outcome": "suggest", "reason": "sharper_copy"},
            PolicyPreviewCover(False, "suggest", "sharper_copy", False),
        ),
        ({"outcome": "keep"}, PolicyPreviewCover(False, "keep", None, False)),
        ({"outcome": "hold"}, PolicyPreviewCover(False, "hold", None, False)),
        ({"outcome": "empty"}, PolicyPreviewCover(False, "empty", None, False)),
        # Sources are still being fetched.
        (
            {"outcome": "fill", "fetching": True},
            PolicyPreviewCover(True, "fill", None, True),
        ),
        # A comparison that predates the stage at the current schema.
        (
            {"outcome": "fill", "schema_version": "cover-policy-report-v4"},
            PolicyPreviewCover(False, None, None, False),
        ),
        # A stale comparison (retired below).
        ({"outcome": "fill"}, PolicyPreviewCover(False, None, None, False)),
        # No comparison at all.
        ({}, None),
        # A comparison made for another report.
        (
            {"outcome": "fill", "other_report": True},
            PolicyPreviewCover(False, None, None, False),
        ),
    )
    database = tmp_path / "state.sqlite3"
    repository = open_repository(database)
    for index, (comparison, _) in enumerate(comparisons):
        report = _case_report(index)
        repository.publish(report, lambda: True)
        proposal = evaluate_report(report)
        repository.publish_proposal(proposal)
        review_case_id = json.loads(repository.admit_review_case(proposal))[
            "review_case_id"
        ]
        if comparison:
            compared = (
                _case_report(0) if comparison.pop("other_report", False) else report
            )
            consideration_id = _record_cover_comparison(
                repository, compared, review_case_id, index, **comparison
            )
            if index == 8:
                repository._cover_considerations._record_cover_consideration_event(
                    consideration_id, review_case_id, "stale", 11
                )
                repository._connection.commit()
    repository.close()
    before = database.read_bytes()
    reader = open_shadow_preview_repository(database)

    capture = reader.capture_policy_preview(("ebooks",), 20)
    assert tuple(expected for _, expected in comparisons) == (
        capture.libraries[0].covers
    )

    active = MetadataPolicyProfile.builtin()
    draft = MetadataPolicyProfile.create(
        "Draft",
        dict(active.options),
        dict(active.destinations) | {"cover_order": "ask"},
    )
    preview = preview_policy(draft, ("ebooks",), {}, reader)
    reader.close()
    assert before == database.read_bytes()
    rows = [
        next(field for field in case.fields if field.destination == "cover")
        for case in preview.libraries[0].comparisons
    ]
    assert [
        ("projected", "Fills the empty cover", True),
        ("suggested", "Suggests a replacement", False),
        ("suggested", "Suggests a replacement", False),
        ("no_op", "Current cover kept", False),
        ("no_op", "Current cover kept", False),
        ("no_op", None, False),
        ("not_previewed", None, False),
        ("not_previewed", None, False),
        ("not_previewed", None, False),
        ("not_previewed", None, False),
        ("not_previewed", None, False),
    ] == [(row.active.outcome, row.active.desired_value, row.changed) for row in rows]
    assert [
        "provider_fetching",
        "cover_compared_next_scan",
        "cover_compared_next_scan",
        "cover_not_compared",
        "cover_compared_next_scan",
    ] == [row.draft.reason for row in rows[6:]]
    # A cover row is words: no reference, artifact id, digest or token.
    serialised = json.dumps([row.to_data() for row in rows])
    for identity in ("reference", "artifact", "cover_consideration", "replay"):
        assert identity not in serialised
    assert re.search(r"[0-9a-f]{16}", serialised) is None


def test_a_comparison_without_a_policy_report_still_says_sources_are_fetching(
    tmp_path, monkeypatch
) -> None:
    """A comparison stored before any cover preview arrived keeps its reason.

    SQLite 3.40, which the image ships, answers json_valid(NULL) with 0 where
    later versions answer NULL; the reader is given that behaviour here so the
    test holds on every engine.
    """
    from mechanical_librarian.application.metadata_policy import (
        PolicyPreviewCover,
        preview_policy,
    )
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile

    database = tmp_path / "state.sqlite3"
    repository = open_repository(database)
    report = _case_report(0)
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    review_case_id = json.loads(repository.admit_review_case(proposal))[
        "review_case_id"
    ]
    record = repository.record_cover_consideration

    def without_policy_report(document: str, **options: Any) -> Any:
        value = json.loads(document)
        value["policy_report_document"] = None
        return record(
            json.dumps(value, separators=(",", ":"), sort_keys=True), **options
        )

    monkeypatch.setattr(repository, "record_cover_consideration", without_policy_report)
    _record_cover_comparison(
        repository, report, review_case_id, 0, outcome="empty", fetching=True
    )
    repository.close()
    reader = open_shadow_preview_repository(database)

    def json_valid_as_shipped(value: object) -> int:
        if value is None:
            return 0
        try:
            json.loads(value if isinstance(value, str) else str(value))
        except ValueError:
            return 0
        return 1

    reader._connection.create_function(
        "json_valid", 1, json_valid_as_shipped, deterministic=True
    )
    assert (PolicyPreviewCover(True, None, None, False),) == (
        reader.capture_policy_preview(("ebooks",), 20).libraries[0].covers
    )
    active = MetadataPolicyProfile.builtin()
    draft = MetadataPolicyProfile.create(
        "Draft",
        dict(active.options),
        dict(active.destinations) | {"cover_order": "ask"},
    )
    preview = preview_policy(draft, ("ebooks",), {}, reader)
    reader.close()
    assert [("not_previewed", "provider_fetching")] == [
        (field.draft.outcome, field.draft.reason)
        for case in preview.libraries[0].comparisons
        for field in case.fields
        if field.destination == "cover"
    ]


def test_an_unreadable_cover_document_is_not_previewed_for_its_work_alone(
    tmp_path,
) -> None:
    """A stored document the SQL cannot read never fails the whole preview."""
    from mechanical_librarian.application.metadata_policy import (
        PolicyPreviewCover,
        preview_policy,
    )
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile

    database = tmp_path / "state.sqlite3"
    repository = open_repository(database)
    # A policy report that is not JSON, a readable one, and candidates that
    # are not objects.
    unreadable: tuple[dict[str, Any], ...] = (
        {"policy_report_document": "not json"},
        {},
        {"candidates": ["not an object"]},
    )
    for index, document in enumerate(unreadable):
        report = _case_report(index)
        repository.publish(report, lambda: True)
        proposal = evaluate_report(report)
        repository.publish_proposal(proposal)
        review_case_id = json.loads(repository.admit_review_case(proposal))[
            "review_case_id"
        ]
        _record_cover_comparison(
            repository, report, review_case_id, index, outcome="fill", **document
        )
    repository.close()
    reader = open_shadow_preview_repository(database)

    assert (
        PolicyPreviewCover(False, None, None, False),
        PolicyPreviewCover(False, "fill", None, True),
        PolicyPreviewCover(False, None, None, False),
    ) == reader.capture_policy_preview(("ebooks",), 20).libraries[0].covers
    active = MetadataPolicyProfile.builtin()
    draft = MetadataPolicyProfile.create(
        "Draft",
        dict(active.options),
        dict(active.destinations) | {"cover_order": "ask"},
    )
    preview = preview_policy(draft, ("ebooks",), {}, reader)
    reader.close()
    assert [
        ("not_previewed", "cover_compared_next_scan"),
        ("suggested", None),
        ("not_previewed", "cover_compared_next_scan"),
    ] == [
        (field.draft.outcome, field.draft.reason)
        for case in preview.libraries[0].comparisons
        for field in case.fields
        if field.destination == "cover"
    ]
