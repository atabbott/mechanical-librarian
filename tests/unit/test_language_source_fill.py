"""An empty or undetermined language is filled when two independent sources
agree and nothing disagrees (#2251), and an ebook's language no source names is
replaced by the one they all name (#2256)."""

import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.field_outcomes import (
    language_names_one,
    library_languages_valid,
)
from mechanical_librarian.domain.language_names import LANGUAGE_BASE_NAMES
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FieldState,
    MetadataReport,
    ProviderClaim,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.language_reports import (
    publish_language_case,
    recording_language_report,
    sourced_language_report,
)
from tests.support.metadata_report_doubles import single_track_audio_facts

_THIS_BOOK = ("Current title", "Ada Writer")
_OTHER_ISBN = "9781861972712"
_TWO_AGREE = (("hardcover", "en"), ("open_library", "eng"))
_NO_LANGUAGE = (
    ("und", None),
    ("UND", None),
    ("Und", None),
    (None, TargetFieldState.MISSING),
    (None, TargetFieldState.EMPTY),
    (None, TargetFieldState.NULL),
)
_NOT_ENOUGH = "Not enough sources agree to choose a value for you."


def _language(report):
    return next(
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.LANGUAGE
    )


def _decided(report):
    """The language proposal, its candidates and the automatic decision."""
    proposal = evaluate_report(report)
    result = next(
        value for value in proposal.results if value.destination.value == "language"
    )
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    language = next(
        value for value in packet.proposals if value["destination"] == "language"
    )
    decision = next(
        value
        for value in decide_shadow_packet(packet).decisions
        if value.proposal_id == language["proposal_id"]
    )
    return result, language["candidates"], decision


def _field(tmp_path, report):
    """The language field as the owner's review page reads it."""
    with closing(open_repository(tmp_path / "language.sqlite")) as repository:
        case_id, _ = publish_language_case(repository, report)
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == "language"
        )
        decisions = [
            json.loads(value)
            for value in repository.get_review_case_decisions(case_id)
            if json.loads(value)["destination"] == "language"
        ]
        document = repository.read_current_review_case(
            case_id, None
        ).final_outcome_document
    assert document is not None
    outcome = next(
        value
        for value in ShadowOutcomeSet.from_json(document).outcomes
        if value.destination == "language"
    )
    return field, decisions, outcome


@pytest.mark.parametrize("current, state", _NO_LANGUAGE)
def test_two_agreeing_sources_fill_a_language_that_names_none(
    tmp_path, current, state
) -> None:
    report = sourced_language_report(_TWO_AGREE, current, state=state)
    result, candidates, decision = _decided(report)

    assert [value.value.value for value in result.alternatives] == ["English"]
    assert candidates[0]["assessment"] == "fills_empty"
    assert candidates[0]["decision_summary"]["support"] == {
        "independent_provider_correlations": 2,
        "local_evidence": 0,
        "target_only_preservation": 0,
    }
    assert (decision.recommendation, decision.reason_code) == (
        "recommend_candidate",
        "unique_supported_candidate",
    )
    field, decisions, outcome = _field(tmp_path, report)
    assert field["automatic_decision"]["selected_value"] == {
        "kind": "text",
        "value": "English",
    }
    assert field["automatic_withheld_reason"] is None
    assert outcome.disposition == "candidate"
    assert len(decisions) == 1


def test_a_file_that_says_und_does_not_stop_the_fill(tmp_path) -> None:
    report = sourced_language_report(_TWO_AGREE, "UND", local=("und", "UND"))
    _, candidates, decision = _decided(report)

    assert len(candidates) == 1
    assert decision.recommendation == "recommend_candidate"
    field, _, _ = _field(tmp_path, report)
    assert field["automatic_decision"]["selected_value"]["value"] == "English"


@pytest.mark.parametrize("current, state", _NO_LANGUAGE)
@pytest.mark.parametrize(
    "sources",
    (
        (("hardcover", "en"),),
        # Two answers repeating one upstream record are one source.
        (("hardcover", "en"), ("hardcover", "eng")),
    ),
)
def test_one_source_alone_does_not_fill(tmp_path, sources, current, state) -> None:
    report = sourced_language_report(sources, current, state=state)
    result, candidates, decision = _decided(report)

    assert [value.value.value for value in result.alternatives] == ["English"]
    assert (
        candidates[0]["decision_summary"]["support"][
            "independent_provider_correlations"
        ]
        == 1
    )
    assert (decision.recommendation, decision.reason_code) == (
        "manual",
        "insufficient_support",
    )
    field, decisions, outcome = _field(tmp_path, report)
    assert field["automatic_decision"] is None
    assert field["automatic_withheld_reason"] == _NOT_ENOUGH
    assert outcome.disposition == "abstention"
    assert decisions == []


@pytest.mark.parametrize("current", ("und", "UND", None))
@pytest.mark.parametrize(
    "sources, local",
    (
        # Two say English and a third says Dutch.
        ((("hardcover", "en"), ("open_library", "eng"), ("google_books", "nl")), ()),
        # Two say English and the file itself says Dutch.
        (_TWO_AGREE, ("nl",)),
        # An unknown code is no language, but it is not agreement either.
        ((("hardcover", "en"), ("open_library", "eng"), ("google_books", "qqq")), ()),
    ),
)
def test_a_disagreeing_source_still_asks(tmp_path, sources, local, current) -> None:
    report = sourced_language_report(sources, current, local=local)
    result, candidates, decision = _decided(report)

    assert result.reasons == ("field_policy_conflict",)
    assert len(candidates) == 2
    assert decision.recommendation == "manual"
    field, decisions, outcome = _field(tmp_path, report)
    assert field["notices"] == ["field_policy_conflict"]
    assert field["automatic_decision"] is None
    assert outcome.disposition not in {"candidate", "keep_current"}
    assert decisions == []


@pytest.mark.parametrize("current", ("nl", "NL", "dut", "Dutch"))
@pytest.mark.parametrize(
    "local",
    # The package says nothing, the tag's language, or both languages.
    ((), ("nl",), ("nl", "en-US"), ("und",)),
)
def test_a_tag_every_source_contradicts_is_replaced(tmp_path, local, current) -> None:
    report = sourced_language_report(
        _TWO_AGREE, current, local=local, record=_THIS_BOOK
    )
    result, candidates, decision = _decided(report)

    assert result.reasons == ("language_sources_contradict_current",)
    assert [value["value"]["value"] for value in candidates] == ["English"]
    assert candidates[0]["assessment"] == "replaces_target"
    assert decision.recommendation == "recommend_candidate"
    field, decisions, outcome = _field(tmp_path, report)
    assert field["notices"] == ["language_sources_contradict_current"]
    assert field["automatic_decision"]["selected_value"]["value"] == "English"
    assert outcome.disposition == "candidate"
    assert len(decisions) == 1


@pytest.mark.parametrize("current", ("nl", "Dutch"))
@pytest.mark.parametrize(
    "sources, local",
    (
        pytest.param(_TWO_AGREE[:1], ("en",), id="one-source"),
        pytest.param(
            (("hardcover", "en"), ("hardcover", "eng")), (), id="one-record-repeated"
        ),
        pytest.param(
            (*_TWO_AGREE, ("google_books", "nl")), (), id="a-source-names-the-tag"
        ),
        pytest.param(
            (*_TWO_AGREE, ("google_books", "fr")), (), id="a-source-names-a-third"
        ),
        pytest.param(
            (*_TWO_AGREE, ("google_books", "qqq")), (), id="a-source-is-unreadable"
        ),
        pytest.param(
            (("hardcover", "en"), ("open_library", "und")), (), id="one-names-none"
        ),
        pytest.param(_TWO_AGREE, ("fr",), id="the-file-names-a-third"),
        # The second record was not reached through the book's own ISBN.
        pytest.param(
            (_TWO_AGREE[0], ("open_library", "eng", _OTHER_ISBN)),
            (),
            id="one-has-another-isbn",
        ),
    ),
)
def test_a_tag_not_every_source_contradicts_still_asks(
    tmp_path, sources, local, current
) -> None:
    report = sourced_language_report(sources, current, local=local, record=_THIS_BOOK)
    result, _, decision = _decided(report)

    assert result.reasons == ("field_policy_conflict",)
    assert decision.recommendation == "manual"
    field, decisions, _ = _field(tmp_path, report)
    assert field["notices"] == ["field_policy_conflict"]
    assert field["automatic_decision"] is None
    assert decisions == []


@pytest.mark.parametrize(
    "current, named",
    (
        # One name may be the other said more exactly.
        ("no", "nb"),
        ("Norwegian Bokmål", "no"),
        ("nb", "nn"),
        ("ms", "id"),
        ("min", "ms"),
        ("tl", "fil"),
        ("tw", "ak"),
        ("fat", "ak"),
        ("hr", "sr"),
        ("bs", "hr"),
        ("cnr", "sr"),
        # Records often give an older stage its modern name.
        ("grc", "el"),
        ("en", "enm"),
        # A group, several languages or none may include the other.
        ("Multiple languages", "en"),
        ("en", "mul"),
        ("zxx", "en"),
        ("mis", "en"),
        ("en", "mis"),
        ("fr", "roa"),
    ),
)
def test_a_name_that_may_cover_the_other_still_asks(current, named) -> None:
    result, _, decision = _decided(
        sourced_language_report(
            (("hardcover", named), ("open_library", named)), current, record=_THIS_BOOK
        )
    )

    assert result.reasons == ("field_policy_conflict",)
    assert decision.recommendation == "manual"


def test_every_code_named_for_a_group_or_no_language_names_no_one_language() -> None:
    grouped = {
        base
        for base, name in LANGUAGE_BASE_NAMES.items()
        if name.casefold().endswith("languages")
        or name.startswith(("Creoles and pidgins", "No linguistic"))
    }
    assert grouped == {
        base for base in LANGUAGE_BASE_NAMES if not language_names_one(base)
    }


@pytest.mark.parametrize("current", ("zh-Hant", "Klingonish"))
def test_a_script_or_an_unreadable_tag_is_not_another_language(current) -> None:
    """Only a tag naming another base language is contradicted."""
    sources = (("hardcover", "zh-Hans"), ("open_library", "zh-Hans"))
    result, _, decision = _decided(
        sourced_language_report(sources, current, record=_THIS_BOOK)
    )

    assert result.reasons == ("field_policy_conflict",)
    assert decision.recommendation == "manual"


@pytest.mark.parametrize(
    "record, library, replaced",
    (
        (_THIS_BOOK, _THIS_BOOK, True),
        # A translation that carries the original's ISBN: the sources describe
        # the original, which its own title gives away.
        (("Original Title", "Ada Writer"), _THIS_BOOK, False),
        (("Current title", "Someone Else"), _THIS_BOOK, False),
        # A record or a library item that leaves either open proves nothing.
        (("Original Title", None), _THIS_BOOK, False),
        ((None, "Ada Writer"), _THIS_BOOK, False),
        ((None, None), _THIS_BOOK, False),
        (_THIS_BOOK, ("Current title", None), False),
        (_THIS_BOOK, ("Current title (Abridged)", "Ada Writer"), False),
    ),
)
def test_only_a_record_that_names_this_book_is_a_witness(
    record, library, replaced
) -> None:
    report = sourced_language_report(
        _TWO_AGREE,
        "nl",
        local=("nl",),
        record=record,
        library=(library[0], None if library[1] is None else (library[1],)),
    )
    result, _, _ = _decided(report)

    assert result.reasons == (
        "language_sources_contradict_current" if replaced else "field_policy_conflict",
    )


def test_a_source_whose_language_cannot_be_read_stops_the_replacement() -> None:
    report = sourced_language_report(
        (*_TWO_AGREE, ("google_books", "en")), "nl", record=_THIS_BOOK
    )
    provider = report.providers[2]
    (candidate,) = provider.candidates
    broken = replace(
        candidate,
        claims=tuple(
            ProviderClaim.create(
                provider=provider.provider,
                candidate=candidate.identity,
                kind=claim.kind,
                value=None,
                state=FieldState.MALFORMED,
                scope=claim.scope,
                applicability=claim.applicability,
                role=claim.role,
                raw_order=claim.raw_order,
            )
            if claim.kind is ClaimKind.LANGUAGE
            else claim
            for claim in candidate.claims
        ),
    )
    result, _, _ = _decided(
        MetadataReport.create(
            target=report.target,
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=(
                *report.providers[:2],
                replace(provider, candidates=(broken,)),
            ),
        )
    )

    assert result.reasons == ("field_policy_conflict",)


@pytest.mark.parametrize(
    "state", (FieldState.MALFORMED, FieldState.OVERSIZED, FieldState.UNSUPPORTED)
)
def test_a_file_language_that_cannot_be_read_stops_the_replacement(state) -> None:
    """The file may name a third language there."""
    result, _, decision = _decided(
        sourced_language_report(
            _TWO_AGREE, "nl", local=("nl",), record=_THIS_BOOK, local_state=state
        )
    )

    assert result.reasons == ("field_policy_conflict",)
    assert decision.recommendation == "manual"


# Two sources confirmed for the recording; Audnexus repeats Audible (#2992).
_RECORDING_WITNESSES = ("audible_catalog", "audiosilo")


def test_an_audiobook_language_two_recording_sources_contradict_is_replaced(
    tmp_path,
) -> None:
    report = recording_language_report("german", "nl", authorities=_RECORDING_WITNESSES)
    field, decisions, outcome = _field(tmp_path, report)

    assert (outcome.disposition, outcome.policy_option) == (
        "candidate",
        "display_name:audiobook_language_replace",
    )
    assert field["automatic_decision"]["selected_value"]["value"] == "German"
    assert len(decisions) == 1


@pytest.mark.parametrize(
    "authorities",
    (("audible_catalog",), ("audible_catalog", "audnexus")),
    ids=("one_source", "audible_and_audnexus"),
)
def test_an_audiobook_language_one_witness_states_is_never_replaced(
    tmp_path, authorities
) -> None:
    report = recording_language_report("german", "nl", authorities=authorities)
    field, decisions, _ = _field(tmp_path, report)

    assert field["notices"] == ["field_policy_conflict"]
    assert decisions == []


@pytest.mark.parametrize(
    ("current", "language"),
    (("nb", "norwegian"), ("de", "english")),
    ids=("related_language", "file_names_a_third"),
)
def test_an_audiobook_language_is_kept_where_an_ebooks_would_be(
    current, language
) -> None:
    """The related-language and third-language refusals are the ebook's own."""
    report = recording_language_report(
        language,
        current,
        authorities=_RECORDING_WITNESSES,
        local=("fr",) if current == "de" else (),
    )
    assert _language(report).selected_alternative_id is None


def test_an_audiobook_language_needs_sources_confirmed_for_the_recording() -> None:
    report = recording_language_report("german", "nl", authorities=_RECORDING_WITNESSES)
    # A runtime far from the recording's confirms neither record (ADR-0061).
    unconfirmed = recording_language_report(
        "german", "nl", authorities=_RECORDING_WITNESSES, duration="12000.000"
    )
    assert _language(unconfirmed).selected_alternative_id is None
    assert _language(report).reasons == ("language_sources_contradict_current",)


@pytest.mark.parametrize("current", ("en-GB", "EN-GB"))
def test_an_audiobook_regional_tag_is_written_by_name(tmp_path, current) -> None:
    """Respelled as an ebook's is (#2992)."""
    report = recording_language_report("english", current)
    field, decisions, outcome = _field(tmp_path, report)

    assert (outcome.disposition, outcome.policy_option) == (
        "candidate",
        "display_name:audiobook_language_replace",
    )
    assert field["automatic_decision"]["selected_value"]["value"] == "English"
    assert len(decisions) == 1


@pytest.mark.parametrize("current", (None, "und", "UND"))
def test_an_audiobook_recording_still_fills_a_language_that_names_none(
    tmp_path, current
) -> None:
    """Unchanged: the admitted recording's own language fills it."""
    report = recording_language_report("english", current)
    field, decisions, _ = _field(tmp_path, report)

    assert field["automatic_decision"]["selected_value"]["value"] == "English"
    assert len(decisions) == 1


@pytest.mark.parametrize("value", ("und", "UND", "Und", "en-us", "EN"))
def test_a_library_language_list_keeps_its_accepted_form(value) -> None:
    assert library_languages_valid(("en", "nl", "zh-Hans", "en-GB")) is False
    assert library_languages_valid(("en", "nl", "zh-Hans")) is True
    assert library_languages_valid((value,)) is False


def test_an_audiobooks_language_is_replaced_only_on_its_recordings_sources(
    monkeypatch,
) -> None:
    """The ebook's agreeing records name no recording, so they settle an ebook
    and never an audiobook; two records of the recording do (#2992)."""
    rule: Callable[..., Any] = proposal_set._language_sources_contradict
    asked: list[tuple[Any, ...]] = []

    def recorded(*arguments: Any) -> Any:
        asked.append(arguments)
        return rule(*arguments)

    monkeypatch.setattr(proposal_set, "_language_sources_contradict", recorded)
    ebook = sourced_language_report(_TWO_AGREE, "nl", record=_THIS_BOOK)
    evaluate_report(ebook)
    (evidence,) = (
        arguments[:-1]
        for arguments in asked
        if arguments[0] is TargetDestination.LANGUAGE
    )
    audiobook = MetadataReport.create(
        target=replace(ebook.target, library="audio"),
        file=replace(ebook.file, format="m4b"),
        local_claims=ebook.local_claims,
        local_reasons=ebook.local_reasons,
        providers=ebook.providers,
        audio=single_track_audio_facts(ebook.file.content_digest),
    )

    assert rule(*evidence, ebook) is not None
    assert rule(*evidence, audiobook) is None
    asked.clear()
    recording = recording_language_report(
        "german", "nl", authorities=_RECORDING_WITNESSES
    )
    evaluate_report(recording)
    (arguments,) = (
        arguments for arguments in asked if arguments[0] is TargetDestination.LANGUAGE
    )
    assert rule(*arguments) is not None


def test_an_owners_answer_on_an_audiobook_language_is_never_written_over(
    tmp_path,
) -> None:
    """A language two recording sources now replace never replaces the one
    the owner kept (#2992)."""
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
    from tests.support.owner_values import OwnerStore

    report = recording_language_report("german", "nl", authorities=_RECORDING_WITNESSES)
    builtin = MetadataPolicyProfile.builtin()
    profile = MetadataPolicyProfile.create(
        "Languages",
        dict(builtin.options),
        {**dict(builtin.destinations), "language_rendering": "automatic"},
    )
    store = OwnerStore(tmp_path, None)

    def about_to_write() -> set[str]:
        return {
            str(document["destination"])
            for document in map(
                json.loads,
                store.repository.pending_field_effect_case_decision_documents(
                    store.case.review_case_id
                ),
            )
            if str(document.get("schema_version", "")).startswith("automatic")
            and document["outcome"] == "candidate"
        }

    try:
        store.activate(profile, report.target.library)
        store.publish(report)
        assert "language" in about_to_write()
        store.decide("keep_current", destination="language")
        assert "language" not in about_to_write()
        store.publish(report)
        assert "language" not in about_to_write()
    finally:
        store.close()
