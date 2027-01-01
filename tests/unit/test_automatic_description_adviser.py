"""Automatic writes the chosen adviser's ready description, whatever the model.

ADR-0115: admission and the automatic write read no list of approved advisers.
The owner's switch, Description set to Automatic (the #2354 amendment), the
description floor and every shared write condition still decide both;
`test_automatic_safety_sites.py` proves the shared ones.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.application.description_advice import (
    DescriptionAdviceService,
    admit_staged_description,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    AuthoredDescriptionDecision,
    DescriptionAdviceSettings,
    description_digest,
)
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support import description_advice as support
from tests.support.description_advice import _prepared

_UNAVAILABLE = "description automatic admission unavailable"
_WRITTEN = {"kind": "text", "value": "Authored synthetic description."}


def _decisions(repository: Any) -> int:
    return int(
        repository._connection.execute(
            "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
            "+(SELECT count(*) FROM automatic_description_decisions)"
        ).fetchone()[0]
    )


@pytest.mark.parametrize("model", ["openai/gpt-5.6-sol", "synthetic/owner-model"])
def test_any_chosen_model_is_admitted_and_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    monkeypatch.setattr(support, "DESCRIPTION_MODEL", model)
    # The clock keeps its own default (#2773).
    defaults = support.select_openrouter_description.__defaults__ or ()
    monkeypatch.setattr(
        support.select_openrouter_description, "__defaults__", (model, *defaults[1:])
    )
    repository, _, binding, candidate, _ = _prepared(tmp_path)
    assert candidate.model == model
    action: Any = SimpleNamespace(review_case_id=binding.review_case_id, report_id=None)
    admit_staged_description(repository, action)
    ((document,),) = repository._connection.execute(
        "SELECT document FROM automatic_description_decisions"
    ).fetchall()
    decision = AuthoredDescriptionDecision.from_json(document)
    assert decision.origin == "automatic_policy"
    resolved = PersistedFieldEffectAuthority(repository).resolve(decision)
    assert resolved.decision_value == _WRITTEN
    repository.close()


@pytest.mark.parametrize(
    "refused",
    [
        {"automatic": False},
        {"disposition": "needs_review"},
        {"description": "A description with <b>markup</b>."},
    ],
    ids=["switch_off", "needs_review", "below_the_floor"],
)
def test_refused_advice_is_only_suggested(
    tmp_path: Path, refused: dict[str, Any]
) -> None:
    repository, store, binding, candidate, _ = _prepared(tmp_path, **refused)
    case_id = binding.review_case_id
    with pytest.raises(ValueError, match=_UNAVAILABLE):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    assert _decisions(repository) == 0
    description = next(
        field
        for field in InspectCurrentReviewCase(repository).run(case_id)["fields"]
        if field["destination"] == "description"
    )
    assert description["editable"] is True
    assert description["description_advice"]["selection"] is None
    shown = description["description_advice"]["candidate"]
    assert shown["candidate_id"] == candidate.candidate_id
    decision = store.admit(candidate.candidate_id, binding, "human", "b" * 64, 12)
    assert decision.origin == "human"
    repository.close()


def test_turning_the_switch_on_applies_prepared_advice_without_asking_again(
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}

    def probe(_repository, report, _deterministic, access, calls) -> None:
        captured.update(report=report, access=access, calls=calls)

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, automatic=False, pipeline_probe=probe
    )
    asked = len(captured["calls"])
    settings = DescriptionAdviceSettings(automatic_application=True)
    store.bind_settings(settings)
    saved = binding.model_copy(
        update={"preferences_digest": description_digest(settings.model_dump())}
    )
    prepared = DescriptionAdviceService(
        store, captured["access"], store.current_settings, lambda: 20
    ).prepare(captured["report"], saved, lambda: store.binding_is_current(saved))
    assert prepared == candidate
    assert len(captured["calls"]) == asked
    action: Any = SimpleNamespace(review_case_id=saved.review_case_id, report_id=None)
    admit_staged_description(repository, action)
    assert _decisions(repository) == 1
    repository.close()


def _activate_description(setting: str) -> Any:
    """`_activate_ask_only_policy` with Description at `setting`."""

    def activate(repository: Any, report: Any) -> None:
        active_policy_id, generation = repository._connection.execute(
            "SELECT active_policy_id,generation FROM metadata_policy_state"
        ).fetchone()
        profile = MetadataPolicyProfile.create(
            "Description " + setting,
            dict(DEFAULT_OPTIONS),
            {
                name: "unsupported"
                if name == "explicit"
                else setting
                if name == "description_fill"
                else "ask"
                for name in OPTION_CATALOGUE
            },
        )
        resolved = resolve_policy(profile, report.target.library)
        repository.create_metadata_policy_draft(profile.canonical_json)
        repository.activate_metadata_policy(
            profile.policy_id,
            active_policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            5,
            expected_active_generation=generation,
        )
        proposal_set = evaluate_report(
            report, resolved.resolved_id, human_review_destinations(resolved)
        )
        repository.publish_proposal(proposal_set)
        repository.admit_review_case(proposal_set)

    return activate


@pytest.mark.parametrize("setting", ["ask", "ignore"])
def test_ask_me_and_ignore_on_description_hold_against_the_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """#2354: with the switch on and Automatic on, Description set to Ask me or
    Ignore records no automatic description decision and gives none write
    authority. Before the amendment Ask me admitted the adviser's text and
    would have written it over "Existing description."."""
    monkeypatch.setattr(
        support, "_activate_ask_only_policy", _activate_description(setting)
    )
    repository, store, binding, candidate, _ = _prepared(
        tmp_path,
        ask_only_policy=True,
        automatic_policy=("cover_order", "fixed_source_order"),
    )
    policy = dict(repository.current_resolved_metadata_policy("ebooks").destinations)
    assert policy["description_fill"] == setting
    assert store.current_settings().automatic_application is True
    action: Any = SimpleNamespace(review_case_id=binding.review_case_id, report_id=None)
    admit_staged_description(repository, action)
    assert _decisions(repository) == 0
    with pytest.raises(ValueError, match=_UNAVAILABLE):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    if setting == "ask":
        # The owner can still choose the adviser's text under Ask me.
        decision = store.admit(candidate.candidate_id, binding, "human", "b" * 64, 12)
        assert decision.origin == "human"
        resolved = PersistedFieldEffectAuthority(repository).resolve(decision)
        assert resolved.decision_value == _WRITTEN
    repository.close()


@pytest.mark.parametrize(
    "description",
    ["\u200b", "&#8203;", "&lt;br&gt;\u200b"],
    ids=["zero_width", "zero_width_reference", "encoded_line_break"],
)
def test_advice_that_shows_nothing_never_replaces_the_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, description: str
) -> None:
    """Prepared advice, staged admission and the guarded write all refuse it."""
    from mechanical_librarian.adapters.persistence import description_advice
    from mechanical_librarian.domain.field_effect import FieldEffectError

    repository, _, binding, candidate, _ = _prepared(tmp_path, description=description)
    assert candidate.output.disposition == "ready"
    action: Any = SimpleNamespace(review_case_id=binding.review_case_id, report_id=None)
    admit_staged_description(repository, action)
    assert _decisions(repository) == 0
    # Admitted anyway, the write still refuses it. The invisible characters
    # are in no source either (#2771), so that check is lifted too.
    with monkeypatch.context() as floor:
        floor.setattr(description_advice, "automatic_floor_met", lambda _text: True)
        floor.setattr(description_advice, "adds_unsourced_address", lambda *_: False)
        admit_staged_description(repository, action)
    ((document,),) = repository._connection.execute(
        "SELECT document FROM automatic_description_decisions"
    ).fetchall()
    decision = AuthoredDescriptionDecision.from_json(document)
    with pytest.raises(FieldEffectError, match="authority_binding"):
        PersistedFieldEffectAuthority(repository).resolve(decision)
    repository.close()


_LINKED_SOURCE = (
    "A qualified description. More at https://example.com/book, "
    "or write to Jane.Doe@example.org."
)


def _linked_source_report() -> Any:
    """The prepared report, its source description holding a web address and
    an email address."""
    from dataclasses import replace

    from mechanical_librarian.domain.metadata_report import ClaimKind
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.proposal_evidence import _claim, _report

    source, *_ = _automatic_no_change_inputs("description_preserved")
    return _report(
        fields=source.target.fields,
        local_claims=source.local_claims,
        providers=tuple(
            replace(
                provider,
                candidates=tuple(
                    replace(
                        candidate,
                        claims=tuple(
                            _claim(
                                provider.provider,
                                candidate.identity,
                                ClaimKind.DESCRIPTION,
                                _LINKED_SOURCE,
                                scope=claim.scope,
                                order=claim.raw_order,
                            )
                            if claim.kind is ClaimKind.DESCRIPTION
                            else claim
                            for claim in candidate.claims
                        ),
                    )
                    for candidate in provider.candidates
                ),
            )
            for provider in source.providers
        ),
    )


@pytest.mark.parametrize(
    "description",
    [
        "A qualified description. More at https://evil.example.net/book.",
        "A qualified description. More at www.evil.example.net.",
        "A qualified description. More at evil.example.net/book.",
        "A qualified description. More at https&#58;//evil.example.net.",
        "A qualified description. More at \uff45\uff56\uff49\uff4c\uff0e\uff4e\uff45\uff54.",
        "A qualified description. Write to someone@evil.example.net.",
        "A qualified [description](https://example.com/book).",
        "A qualified description. More at https://example.com/book.evil.net.",
        "A qualified de\u200bscription.",
        "A qualified description.\U000e0041\U000e0042",
        "A qualified description. More at evil\u2065.com.",
        "A qualified description. More at evil&lt;wbr&gt;.example.net.",
        "A qualified description. More at evil&lt;!-- --&gt;.example.net.",
        "A qualified description. More at evil&lt;wbr&gt;.com.",
        "A qualified description. Write to x&lt;wbr&gt;@evil.example.net.",
        "A qualified description. More at \u0301evil.example.net today.",
        "A qualified description. Write to evil+@example.org.",
        "A qualified description. More at example.com.:443/evil today.",
    ],
    ids=[
        "web_address",
        "www_address",
        "bare_domain",
        "encoded_address",
        "full_width_domain",
        "email_address",
        "markdown_link_to_a_source_address",
        "source_address_extended",
        "zero_width_space",
        "tag_characters",
        "reserved_invisible_character",
        "address_joined_by_encoded_markup",
        "address_joined_by_encoded_comment",
        "address_only_in_the_text_as_written",
        "email_joined_by_encoded_markup",
        "mark_before_a_host",
        "email_ending_in_a_plus_sign_at_a_source_domain",
        "source_host_with_a_final_dot_before_a_port",
    ],
)
def test_advice_that_adds_an_unsourced_address_is_never_written_unasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, description: str
) -> None:
    """#2771 (ADR-0115 amendment): a rewrite holding a link, an address or an
    invisible character that no source description holds is not admitted,
    and not written if admitted anyway; the owner can still choose it."""
    from mechanical_librarian.adapters.persistence import description_advice
    from mechanical_librarian.domain.field_effect import FieldEffectError

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, description=description, report_override=_linked_source_report()
    )
    assert candidate.output.disposition == "ready"
    # The floor alone would admit it: only the new condition refuses.
    assert description_advice.automatic_floor_met(candidate.output.description)
    action: Any = SimpleNamespace(review_case_id=binding.review_case_id, report_id=None)
    admit_staged_description(repository, action)
    assert _decisions(repository) == 0
    with pytest.raises(ValueError, match=_UNAVAILABLE):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    with monkeypatch.context() as unchecked:
        unchecked.setattr(
            description_advice, "adds_unsourced_address", lambda *_: False
        )
        admit_staged_description(repository, action)
    ((document,),) = repository._connection.execute(
        "SELECT document FROM automatic_description_decisions"
    ).fetchall()
    decision = AuthoredDescriptionDecision.from_json(document)
    with pytest.raises(FieldEffectError, match="authority_binding"):
        PersistedFieldEffectAuthority(repository).resolve(decision)
    repository.close()


def test_the_owner_can_choose_advice_that_adds_an_unsourced_address(
    tmp_path: Path,
) -> None:
    repository, store, binding, candidate, _ = _prepared(
        tmp_path,
        description="A qualified description. More at https://evil.example.net.",
        report_override=_linked_source_report(),
    )
    shown = next(
        field
        for field in InspectCurrentReviewCase(repository).run(binding.review_case_id)[
            "fields"
        ]
        if field["destination"] == "description"
    )["description_advice"]["candidate"]
    assert shown["candidate_id"] == candidate.candidate_id
    decision = store.admit(candidate.candidate_id, binding, "human", "b" * 64, 12)
    resolved = PersistedFieldEffectAuthority(repository).resolve(decision)
    assert resolved.decision_value == {
        "kind": "text",
        "value": "A qualified description. More at https://evil.example.net.",
    }
    repository.close()


@pytest.mark.parametrize(
    "description",
    [
        "A qualified description. More at https://example.com/book.",
        "A qualified description. More at HTTPS://Example.com/book!",
        "A qualified description. More at example.com.",
        "A qualified description. Write to jane.doe@example.org.",
        "A qualified description, e.g. a story. U.S. edition, 3.5 stars, Ph.D.",
    ],
    ids=["same_address", "other_case", "its_domain", "same_email", "abbreviations"],
)
def test_advice_that_keeps_a_source_address_is_written(
    tmp_path: Path, description: str
) -> None:
    repository, _, binding, _, _ = _prepared(
        tmp_path, description=description, report_override=_linked_source_report()
    )
    action: Any = SimpleNamespace(review_case_id=binding.review_case_id, report_id=None)
    admit_staged_description(repository, action)
    ((document,),) = repository._connection.execute(
        "SELECT document FROM automatic_description_decisions"
    ).fetchall()
    decision = AuthoredDescriptionDecision.from_json(document)
    resolved = PersistedFieldEffectAuthority(repository).resolve(decision)
    assert resolved.decision_value == {"kind": "text", "value": description}
    repository.close()


def test_advice_in_paragraphs_is_written_in_paragraphs(tmp_path: Path) -> None:
    """The instruction asks for them, and nothing on the way joins them (#2895)."""
    assert "paragraphs with one blank line between them" in DESCRIPTION_INSTRUCTION
    description = "A keeper finds a ledger.\n\nIts tides belong to a lost sea."
    repository, _, binding, _, _ = _prepared(tmp_path, description=description)
    action: Any = SimpleNamespace(review_case_id=binding.review_case_id, report_id=None)
    admit_staged_description(repository, action)
    ((document,),) = repository._connection.execute(
        "SELECT document FROM automatic_description_decisions"
    ).fetchall()
    decision = AuthoredDescriptionDecision.from_json(document)
    resolved = PersistedFieldEffectAuthority(repository).resolve(decision)
    assert resolved.decision_value == {"kind": "text", "value": description}
    repository.close()
