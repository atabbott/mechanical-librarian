"""Every owner answer holds its field from Automatic (ADR-0085, Amendment 1).

An owner's decision on a field always overrides Automatic for that field
(docs/product/automation-policy.md). Before the amendment a hold was set only
where an automatic decision sat on the same case as the answer, so an answer
given after Automatic's write had been read back, in Preview, while automatic
decisions were paused, or while the field was Ask me set no hold, and
Automatic wrote over it on a later read of the work. Each test here failed on
main 5c3606d, where the audit of automatic decision paths proved the defect,
except the two marked as kept green and the withdrawal cases that hold
nothing. Synthetic fixtures only.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mechanical_librarian.application.field_effects import GuardedApplicationError
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    resolve_policy,
)
from tests.support.automatic_title import (
    GENRES,
    ORIGINAL,
    OWN,
    SOURCES,  # noqa: F401  # reason: other test modules still import it from here
    _hold,
)
from tests.support.automatic_title import activate_policy as _activate
from tests.support.automatic_title import automatic_decisions as _automatic
from tests.support.automatic_title import (
    automatic_writes_first as _automatic_writes_first,
)
from tests.support.automatic_title import case_field as _field
from tests.support.automatic_title import queued_write as _queued
from tests.support.automatic_title import title_profile as _profile
from tests.support.automatic_title import title_store as _store
from tests.support.genre_reports import genre_report
from tests.support.owner_field_record import (
    hold_root,
    record_recomputes,  # noqa: F401
    resume,
)
from tests.support.owner_values import OwnerStore, rewritten


def _root(store: OwnerStore, destination: str = "title") -> str | None:
    return hold_root(store.repository, store.case.review_case_id, destination)


def _held_from_automatic(store: OwnerStore, token: str) -> None:
    """The current case holds the field with the owner's answer, Automatic's
    decision on it waits for Resume, and the case shows Resume. A later case
    asking the same question holds it as the copy the question check carried
    there (ADR-0108, step 4)."""
    assert _root(store) == token
    assert _queued(store) is None
    assert _automatic(store, "title")[-1].review_case_id == store.case.review_case_id
    assert _field(store, "title")["manual_hold"] is True


# 1. The ordinary case: Automatic changed the title, the owner types another.
def test_a_title_typed_after_an_automatic_change_stays(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    decision = store.decide("owner_entered", OWN)
    # The answer holds the field, and Resume shows wherever the field is
    # Automatic, with or without an automatic decision on this case (V1).
    assert _hold(store) == decision.decision_id
    assert _field(store, "title")["manual_hold"] is True
    store.write(decision)
    store.publish(rewritten(report, title=OWN["value"]))  # the read-back
    _held_from_automatic(store, decision.decision_id)
    store.publish(rewritten(report, title=OWN["value"], publisher="Changed Elsewhere"))
    _held_from_automatic(store, decision.decision_id)
    store.close()


# 2. The owner puts the original title back ("Use previous value").
def test_the_original_title_put_back_stays(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    decision = store.decide("owner_entered", {"kind": "text", "value": ORIGINAL})
    store.write(decision)
    store.publish(rewritten(report, title=ORIGINAL))  # the first case recurs
    # The first case recurs in a new episode and asks the same question, so
    # the written answer is carried there, settled (ADR-0108, step 4).
    assert _root(store) == decision.decision_id
    assert _queued(store) is None
    store.publish(rewritten(report, title=ORIGINAL, publisher="Changed Elsewhere"))
    _held_from_automatic(store, decision.decision_id)
    store.close()


# 3. Kept in Preview, then Automatic is turned on.
def test_a_title_kept_in_preview_stays_after_automatic_is_turned_on(
    tmp_path: Path,
) -> None:
    store, report, _ = _store(tmp_path, posture="preview")
    first = store.publish(report)
    assert _automatic(store, "title") == []
    decision = store.decide("keep_current", destination="title")
    store.repository.activate_qualified_automatic(store.clock())
    store.repository.persist_shadow_outcome(first.review_case_id, store.clock())
    assert _automatic(store, "title") == []  # the answered case stays the owner's
    store.publish(rewritten(report, publisher="Changed Elsewhere"))
    _held_from_automatic(store, decision.decision_id)
    store.close()


# 4. Typed in Preview and written, then Automatic is turned on.
def test_a_title_typed_in_preview_stays_after_automatic_is_turned_on(
    tmp_path: Path,
) -> None:
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    decision = store.decide("owner_entered", OWN)
    store.write(decision)
    store.repository.activate_qualified_automatic(store.clock())
    store.publish(rewritten(report, title=OWN["value"]))  # the read-back
    _held_from_automatic(store, decision.decision_id)
    store.close()


# 5. Kept while automatic decisions were paused, then resumed.
def test_a_title_kept_while_paused_stays_after_resume(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    store.repository.pause_automatic_safety(True, store.clock())
    store.publish(report)
    assert _automatic(store, "title") == []
    decision = store.decide("keep_current", destination="title")
    store.repository.pause_automatic_safety(False, store.clock())
    store.publish(rewritten(report, publisher="Changed Elsewhere"))
    _held_from_automatic(store, decision.decision_id)
    store.close()


# 6. Kept while Title was Ask me, then Title is set to Automatic.
def test_a_title_kept_under_ask_me_stays_once_title_is_automatic(
    tmp_path: Path,
) -> None:
    store, report, ask = _store(tmp_path, title="ask")
    store.publish(report)
    assert _automatic(store, "title") == []
    decision = store.decide("keep_current", destination="title")
    assert _field(store, "title")["manual_hold"] is False
    _activate(store, _profile("Second policy", "automatic"), ask, report.target.library)
    store.publish(report)  # prepared again under the new policy, no re-read
    _held_from_automatic(store, decision.decision_id)
    store.close()


# 7. Genres kept in Preview, then Automatic is turned on (the rich engine).
def test_genres_kept_in_preview_stay_after_automatic_is_turned_on(
    tmp_path: Path,
) -> None:
    store = OwnerStore(tmp_path, None)
    library = GENRES.target.library
    options = dict(DEFAULT_OPTIONS)
    options["genres"] = "replace"
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations["genres"] = "automatic"
    profile = MetadataPolicyProfile.create("Genres automatic", options, destinations)
    store.resolved = resolve_policy(profile, library)
    repository = store.repository
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        ((library, store.resolved.resolved_id, store.resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    first = store.publish(GENRES)
    decision = store.decide("keep_current", destination="genres")
    repository.activate_qualified_automatic(store.clock())
    repository.persist_shadow_outcome(first.review_case_id, store.clock())
    assert _queued(store, "genres") is None
    store.publish(rewritten(GENRES, publisher="Changed Elsewhere"))
    # Carried to the successor, which asks the same question (step 4).
    assert _root(store, "genres") == decision.decision_id
    assert _queued(store, "genres") is None
    assert _field(store, "genres")["manual_hold"] is True
    store.close()


# Kept in Preview beside another automatic field, then Automatic is turned on.
def test_a_kept_series_leaves_the_genres_to_automatic(tmp_path: Path) -> None:
    """The owner's answer keeps Automatic off its own field only: the fields
    the case lists after it are still decided."""
    store = OwnerStore(tmp_path, None)
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    store.repository.enter_shadow_preview(1, ())
    _activate(
        store,
        MetadataPolicyProfile.create(
            "Series and genres automatic",
            {**DEFAULT_OPTIONS, "genres": "replace"},
            {**destinations, "series": "automatic", "genres": "automatic"},
        ),
        MetadataPolicyProfile.builtin(),
        GENRES.target.library,
    )
    case = store.publish(GENRES)
    listed = [str(proposal["destination"]) for proposal in case.proposals]
    assert listed.index("series") < listed.index("genres")
    store.decide("keep_current", destination="series")
    store.repository.activate_qualified_automatic(store.clock())
    store.repository.persist_shadow_outcome(case.review_case_id, store.clock())
    assert _automatic(store, "series") == []
    assert _queued(store, "genres") is not None
    store.close()


# Kept green from the audit: genres chosen after Automatic's write stay.
def test_genres_chosen_after_an_automatic_change_stay(tmp_path: Path) -> None:
    store = OwnerStore(tmp_path, None)
    store.automatic("genres", "replace", GENRES.target.library)
    store.publish(GENRES)
    queued = _queued(store, "genres")
    assert queued is not None
    first = store.write(queued)
    assert (first.plan.pre_value, first.plan.desired_value) == (["Drama"], ["Fantasy"])
    store.publish(rewritten(GENRES, genres=("Fantasy",)))  # the read-back
    decision = store.decide(
        "owner_entered", {"kind": "list", "value": ["Drama"]}, destination="genres"
    )
    store.write(decision)
    assert _hold(store, "genres") == decision.decision_id
    store.publish(rewritten(GENRES, genres=("Drama",)))
    assert _queued(store, "genres") is None
    store.publish(rewritten(GENRES, genres=("Drama",), publisher="Changed Elsewhere"))
    assert _queued(store, "genres") is None
    store.close()


# Genres the owner picks from the list's reading stay, though Automatic's
# replace still reads the sources' own names (#1347).
def test_genres_picked_from_the_list_stay_against_automatic_replace(
    tmp_path: Path,
) -> None:
    report = genre_report(
        current=("Drama",), genres=("Fantasy Fiction", "Ghost Stories")
    )
    store = OwnerStore(tmp_path, None)
    store.automatic("genres", "replace", report.target.library)
    store.publish(report)
    queued = _queued(store, "genres")
    assert queued is not None
    # Automatic replaces with the list's reading too (#1347).
    assert store.plan(queued).plan.desired_value == ["Fantasy", "Horror"]
    listed = {"kind": "list", "value": ["Fantasy", "Horror"]}
    proposed = _field(store, "genres")["proposed_values"]
    assert isinstance(proposed, list)
    assert listed in proposed
    decision = store.decide("accept", listed, destination="genres")
    store.write(decision)
    assert _hold(store, "genres") == decision.decision_id
    store.publish(rewritten(report, genres=("Fantasy", "Horror")))
    assert _queued(store, "genres") is None
    store.publish(
        rewritten(report, genres=("Fantasy", "Horror"), publisher="Elsewhere")
    )
    assert _queued(store, "genres") is None
    store.close()


# Kept green from the audit: a pause stops a write Automatic had decided.
# It waits, unclaimed, rather than holding other writes back (#2338).
def test_a_pause_refuses_a_write_already_decided(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    store.publish(report)
    queued = _queued(store)
    assert queued is not None
    operation = store.plan(queued)
    store.repository.pause_automatic_safety(True, store.clock())
    with pytest.raises(GuardedApplicationError) as refused:
        store.service.apply(operation.plan.plan_id)
    assert refused.value.args[0] == "deferred"
    assert store.repository.get_field_effect(operation.plan.plan_id).state == "planned"
    assert store.patches == []
    store.close()


# A withdrawal holds nothing: with no earlier hold the field is as before.
def test_a_withdrawn_answer_leaves_no_hold(tmp_path: Path) -> None:
    store, report, ask = _store(tmp_path, title="ask")
    store.publish(report)
    store.decide("keep_current", destination="title")
    store.decide("withdraw", destination="title")
    assert _hold(store) is None
    _activate(store, _profile("Second policy", "automatic"), ask, report.target.library)
    store.publish(rewritten(report, publisher="Changed Elsewhere"))
    assert _hold(store) is None
    assert _queued(store) is not None
    store.close()


# A withdrawal gives the field back to the work's earlier hold, which the
# withdrawn answer had replaced on this case.
def test_a_withdrawn_answer_restores_the_earlier_hold(tmp_path: Path) -> None:
    store, report, ask = _store(tmp_path, title="ask")
    store.publish(report)
    earlier = store.decide("keep_current", destination="title")
    store.publish(rewritten(report, publisher="Changed Elsewhere"))
    assert _root(store) == earlier.decision_id  # carried to the successor
    later = store.decide("owner_entered", OWN)
    assert _hold(store) == later.decision_id
    store.decide("withdraw", destination="title")
    assert _root(store) == earlier.decision_id
    _activate(store, _profile("Second policy", "automatic"), ask, report.target.library)
    store.publish(rewritten(report, publisher="Changed Again"))
    _held_from_automatic(store, earlier.decision_id)
    store.close()


# Resume releases the answer's hold, and Automatic acts on the field again.
def test_resume_releases_an_answer_held_without_an_automatic_decision(
    tmp_path: Path,
) -> None:
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    decision = store.decide("keep_current", destination="title")
    store.repository.activate_qualified_automatic(store.clock())
    store.publish(rewritten(report, publisher="Changed Elsewhere"))
    _held_from_automatic(store, decision.decision_id)
    assert resume(store.repository, store.case.review_case_id, "title", store.clock())
    assert _hold(store) is None
    assert _queued(store) is not None
    store.close()


# A withdrawal that leaves the field no answer closes the Resume still out
# over it, naming the withdrawal, so no return finishes on an answer the
# owner took back (ADR-0108).
def test_a_withdrawal_leaving_no_answer_closes_its_pending_return(
    tmp_path: Path,
) -> None:
    # Answered in Preview, so Automatic decided nothing here; Resume shows
    # once Automatic is on and the field is Automatic.
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    decision = store.decide("keep_current", destination="title")
    store.repository.activate_qualified_automatic(store.clock())
    scan = store.repository.request_review_scan(
        report.target.connection,
        report.target.library,
        "library-ebooks",
        "a" * 64,
        store.clock(),
    )
    at = store.clock()
    assert store.repository.request_owner_field_resume(
        store.case.review_case_id, "title", decision.decision_id, scan.scan_id, at, at
    )
    withdrawal = store.decide("withdraw", destination="title")
    assert _hold(store) is None
    assert store.repository._connection.execute(
        "SELECT kind,answer_id FROM owner_field_events ORDER BY rowid"
    ).fetchall() == [
        ("resume_requested", decision.decision_id),
        ("resume_superseded", withdrawal.decision_id),
    ]
    assert _field(store, "title")["manual_hold"] is False
    store.close()


# A withdrawal still keeps Automatic off the field, also where it gives the
# field back to the work's earlier hold on a case Automatic decided in an
# earlier generation (ADR-0085, Amendment 4).
def test_a_withdrawal_that_restores_an_earlier_hold_still_refuses_automatic(
    tmp_path: Path,
) -> None:
    store, report, _ = _store(tmp_path)
    store.publish(report)
    earlier = store.decide("keep_current", destination="title")
    successor = rewritten(report, publisher="Changed Elsewhere")
    store.publish(successor)
    assert _root(store) == earlier.decision_id  # carried to the successor
    decided = _automatic(store, "title")[-1]
    assert decided.review_case_id == store.case.review_case_id
    store.decide("owner_entered", OWN)
    # Leaving Automatic re-admits the case in Preview; Automatic's decision is
    # then of an earlier generation, so the answer can be withdrawn, which
    # gives the field back to the earlier hold.
    libraries = (successor.target.library,)
    assert store.repository.enter_shadow_preview(store.clock(), libraries) == "preview"
    store.publish(successor)
    assert store.case.review_case_id == decided.review_case_id
    store.decide("withdraw", destination="title")
    assert _root(store) == earlier.decision_id
    # The preparation pipeline settles the case's reconciliation, then
    # Automatic is turned on again: the withdrawal still keeps it off the field.
    connection = store.repository._connection
    (transition,) = connection.execute(
        "SELECT transition_id FROM metadata_policy_transitions "
        "ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    connection.execute(
        "UPDATE metadata_policy_transition_items SET state='complete' "
        "WHERE transition_id=?",
        (transition,),
    )
    connection.execute(
        "UPDATE metadata_policy_transitions SET state='completed',completed=total,failed=0 "
        "WHERE transition_id=?",
        (transition,),
    )
    connection.commit()
    store.repository.activate_qualified_automatic(store.clock())
    store.repository.persist_shadow_outcome(store.case.review_case_id, store.clock())
    assert _automatic(store, "title")[-1].decision_id == decided.decision_id
    assert _queued(store) is None
    store.close()


@pytest.mark.parametrize("option", ("add", "replace"))
@pytest.mark.parametrize("hold", ("picked", "pinned", "edited", "none"))
def test_genres_the_owner_holds_stay_against_tidy_and_replace(
    tmp_path: Path, option: str, hold: str
) -> None:
    """Tidy and add and Replace read genres through the genre list, and an
    owner's pick, a pin and an Audiobookshelf edit held as the owner's still
    keep Automatic off the field; with none of them Automatic writes it
    (#1347)."""
    report = genre_report(
        current=("Drama", "Ghost Stories"), genres=("Fantasy Fiction",)
    )
    store = OwnerStore(tmp_path, None)
    library = report.target.library
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    profile = MetadataPolicyProfile.create(
        "Genres automatic",
        {**DEFAULT_OPTIONS, "genres": option},
        {**destinations, "genres": "automatic"},
    )
    store.resolved = resolve_policy(profile, library)
    repository = store.repository
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        ((library, store.resolved.resolved_id, store.resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    first = store.publish(report)
    if hold == "picked":
        proposed = _field(store, "genres")["proposed_values"]
        assert isinstance(proposed, list) and proposed
        store.decide("accept", proposed[0], destination="genres")
    elif hold == "pinned":
        store.decide("pin", destination="genres")
    elif hold == "edited":
        with repository._connection:
            repository._connection.execute(
                "INSERT INTO owner_library_edits(edit_id,connection_name,"
                "library_name,item_id,destination,ordinal,basis_kind,basis_id,"
                "basis_version,observed_version,observed_value_document,"
                "review_case_id,recorded_at) VALUES(?,?,?,?,'genres',1,'write',"
                "'plan',?,?,'[]',?,1)",
                (
                    "library_edit_" + "e" * 64,
                    report.target.connection,
                    library,
                    report.target.item,
                    "1" * 64,
                    "2" * 64,
                    first.review_case_id,
                ),
            )
    repository.activate_qualified_automatic(store.clock())
    repository.persist_shadow_outcome(first.review_case_id, store.clock())
    queued = _queued(store, "genres")
    if hold == "none":
        assert queued is not None
        assert store.plan(queued).plan.desired_value == (
            # The list leaves Drama out and reads Ghost Stories as Horror.
            ["Horror", "Fantasy"] if option == "add" else ["Fantasy"]
        )
    else:
        assert queued is None
    store.close()
