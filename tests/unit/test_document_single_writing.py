"""A persisted document writes its JSON once while it is read (#2829).

Reading a document checks its text, its identity and its size against what the
document itself writes. One writing answers all three, and every text is still
read as the same value, or refused with the same error, as when each check
wrote the document again.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from collections.abc import Callable, Iterator
from dataclasses import FrozenInstanceError, dataclass, replace
from functools import partial
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain import metadata_report as metadata_report_module
from mechanical_librarian.domain import shadow_outcome
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_report import (
    CLAIM_BASES,
    ClaimKind,
    FieldResult,
    FieldSource,
    FieldSourceResult,
    FieldState,
    LocalClaim,
    MetadataReport,
    ReportSizeError,
    ReportValueError,
    TargetDestination,
    canonical_json,
    derive_field_results,
    normalize_title,
    report_content_address,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    ProposalValueError,
    proposal_set_content_address,
)
from mechanical_librarian.domain.review_case import (
    ReviewCase,
    ReviewCaseValueError,
    review_proposals,
)
from mechanical_librarian.domain.shadow_outcome import (
    ShadowOutcomeError,
    ShadowOutcomeSet,
)
from tests.support.author_evidence import author_report
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.decision_books import decide, generated_book

READERS: dict[str, Any] = {
    "report": MetadataReport,
    "proposal set": ProposalSet,
    "case": ReviewCase,
    "outcome set": ShadowOutcomeSet,
}
REFUSALS: dict[str, type[Exception]] = {
    "report": ReportValueError,
    "proposal set": ProposalValueError,
    "case": ReviewCaseValueError,
    "outcome set": ShadowOutcomeError,
}
KINDS = tuple(READERS)


@dataclass(frozen=True)
class Stored:
    """One prepared work's documents and its one automatic decision."""

    texts: dict[str, str]
    decision: AutomaticDecision

    def read(self) -> tuple[ReviewCase, MetadataReport, ProposalSet, ShadowOutcomeSet]:
        return (
            ReviewCase.from_json(self.texts["case"]),
            MetadataReport.from_json(self.texts["report"]),
            ProposalSet.from_json(self.texts["proposal set"]),
            ShadowOutcomeSet.from_json(self.texts["outcome set"]),
        )


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stored]:
    root = tmp_path_factory.mktemp("single-writing", numbered=True)
    root.chmod(0o700)
    report = author_report(Path(root) / "media", "supported")
    repository = open_repository(Path(root) / "reports.sqlite")
    try:
        (decision,) = _automatic_decisions(
            SimpleNamespace(repository=repository),
            report,
            "contributor_names",
            "canonical",
            qualified=True,
        )
        connection = repository._connection
        yield Stored(
            {
                kind: connection.execute(f"SELECT document FROM {table}").fetchone()[0]
                for kind, table in (
                    ("report", "metadata_reports"),
                    ("proposal set", "proposal_sets"),
                    ("case", "review_cases"),
                    ("outcome set", "shadow_decision_outcomes"),
                )
            },
            decision,
        )
    finally:
        repository.close()


@pytest.fixture(scope="module")
def combined() -> ReviewCase:
    """A case with title combinations and a withheld series (#2722)."""
    decided = decide(
        replace(generated_book(67, "audiobook"), destinations=(("series", "ignore"),))
    )
    case = ReviewCase.create(decided.proposal, decided.report)
    assert decided.proposal.bibliographic_combinations
    assert decided.proposal.policy_withheld
    return case


# -- the same value and the same text ----------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_a_whole_document_reads_as_the_value_that_wrote_it(
    stored: Stored, kind: str
) -> None:
    text = stored.texts[kind]
    value = READERS[kind].from_json(text)
    assert value.to_json() == text == canonical_json(json.loads(text))
    # What the reading was checked against is not part of the value.
    again = READERS[kind].from_json(text)
    assert again == value and again is not value
    assert repr(again) == repr(value)
    assert not any(name in repr(value) for name in ("read_from=", "written=", "read="))
    # A case's frozen content has never been picklable.
    if kind != "case":
        copied = pickle.loads(pickle.dumps(value))  # noqa: S301  # reason: made here
        assert copied == value and copied.to_json() == text


@pytest.mark.parametrize("kind", ("report", "proposal set", "outcome set"))
def test_a_replaced_document_is_checked_against_itself(
    stored: Stored, kind: str
) -> None:
    """`replace` carries nothing over from the reading that made the value."""
    value = READERS[kind].from_json(stored.texts[kind])
    assert replace(value) == value
    with pytest.raises(REFUSALS[kind]):
        replace(value, report_id="report_" + "0" * 64)


def test_a_book_with_combinations_and_withheld_results_reads_back(
    combined: ReviewCase,
) -> None:
    assert ReviewCase.from_json(combined.to_json()) == combined
    proposal = combined.proposal_set
    assert ProposalSet.from_json(proposal.to_json()) == proposal
    assert proposal.relationship_data() == proposal.to_data()["relationships"]


# -- the same refusal ---------------------------------------------------------


def _address(kind: str, raw: dict[str, Any]) -> None:
    """Name the damaged document by its own content, as its writer would."""
    if kind == "report":
        raw.pop("report_id", None)
        raw["report_id"] = report_content_address(raw)
    elif kind == "outcome set":
        raw.pop("outcome_set_id", None)
        raw["outcome_set_id"] = (
            "shadow_outcome_set_"
            + hashlib.sha256(canonical_json(raw).encode("utf-8")).hexdigest()
        )


def _changed(
    change: Callable[[dict[str, Any]], object], *, addressed: bool = False
) -> Callable[[str, str], str]:
    def damage(kind: str, text: str) -> str:
        raw = json.loads(text)
        change(raw)
        if addressed:
            _address(kind, raw)
        return canonical_json(raw)

    return damage


def _set(raw: dict[str, Any], path: tuple[str | int, ...], value: object) -> None:
    holder: Any = raw
    for key in path[:-1]:
        holder = holder[key]
    holder[path[-1]] = value


def _put(
    *path: str | int, value: object, addressed: bool = False
) -> Callable[[str, str], str]:
    return _changed(lambda raw: _set(raw, path, value), addressed=addressed)


def _shuffled(_kind: str, text: str) -> str:
    raw = json.loads(text)
    return json.dumps(
        dict(reversed(raw.items())), ensure_ascii=False, separators=(",", ":")
    )


def _repeated_key(_kind: str, text: str) -> str:
    return "{" + text[1 : text.index(":")] + ":null," + text[1:]


# The same content in other bytes: every one is refused, wherever it differs.
SPELLINGS: dict[str, Callable[[str, str], str]] = {
    "a space after": lambda _kind, text: text + " ",
    "a space inside": lambda _kind, text: text.replace(":", ": ", 1),
    "a space deep inside": lambda _kind, text: text[::-1].replace(",", " ,", 1)[::-1],
    "keys in another order": _shuffled,
    "escaped characters": lambda _kind, text: text.replace('"schema', '"\\u0073chema'),
}
NOT_CANONICAL = {
    "report": "report document is not canonical",
    "proposal set": "proposal document is not canonical",
    "case": "review case is not canonical",
    "outcome set": "shadow outcome document is invalid",
}


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("kind", KINDS)
def test_another_spelling_of_the_same_content_is_not_canonical(
    stored: Stored, kind: str, spelling: str
) -> None:
    text = SPELLINGS[spelling](kind, stored.texts[kind])
    assert text != stored.texts[kind]
    assert json.loads(text) == json.loads(stored.texts[kind])
    with pytest.raises(REFUSALS[kind]) as refused:
        READERS[kind].from_json(text)
    assert str(refused.value) == NOT_CANONICAL[kind]


_OUTCOME = "shadow outcome document is invalid"
_CASE = "review case is invalid"
DAMAGE: tuple[tuple[str, str, Callable[[str, str], Any], str], ...] = (
    ("report", "empty", lambda _k, _t: "", "report document is invalid"),
    ("report", "not text", lambda _k, t: t.encode(), "report document is invalid"),
    ("report", "cut", lambda _k, t: t[:-1], "report document is invalid"),
    (
        "report",
        "lone surrogate",
        lambda _k, t: t + "\ud800",
        "report document is invalid",
    ),
    (
        "report",
        "repeated key",
        _repeated_key,
        "report object contains a duplicate field",
    ),
    ("report", "extra member", _put("zz", value=1), "report object is malformed"),
    (
        "report",
        "another report's id",
        _put("report_id", value="report_" + "0" * 64),
        "report identity is inconsistent",
    ),
    (
        "report",
        "content its id does not name",
        _put("target", "item", value="item-other"),
        "report identity is inconsistent",
    ),
    (
        "report",
        "another version",
        _put("schema_version", value="report-v0", addressed=True),
        "report schema is unsupported",
    ),
    (
        "report",
        "a field state its claims do not give",
        _put("field_results", 0, "state", value="malformed", addressed=True),
        "field results are inconsistent",
    ),
    (
        "report",
        "a source state its claims do not give",
        _put(
            "field_results", 0, "sources", 0, "state", value="malformed", addressed=True
        ),
        "field results are inconsistent",
    ),
    (
        "report",
        "field results in another order",
        _changed(lambda raw: raw["field_results"].reverse(), addressed=True),
        "field results are inconsistent",
    ),
    (
        "report",
        "a field result short",
        _changed(lambda raw: raw["field_results"].pop(), addressed=True),
        "field results are inconsistent",
    ),
    (
        "report",
        "a source short",
        _changed(lambda raw: raw["field_results"][3]["sources"].pop(), addressed=True),
        "field result sources are invalid",
    ),
    (
        "report",
        "an unknown field state",
        _put("field_results", 0, "state", value="x", addressed=True),
        "report document is invalid",
    ),
    (
        "report",
        "an extra member in a field result",
        _put("field_results", 0, "zz", value=1, addressed=True),
        "report object is malformed",
    ),
    (
        "report",
        "field results that are no list",
        _put("field_results", value={}, addressed=True),
        "report list is malformed",
    ),
    (
        "report",
        "a claim short",
        _changed(lambda raw: raw["local"]["claims"].pop(0), addressed=True),
        "field results are inconsistent",
    ),
    ("proposal set", "empty", lambda _k, _t: "", "proposal document is invalid"),
    ("proposal set", "not text", lambda _k, _t: None, "proposal document is invalid"),
    ("proposal set", "cut", lambda _k, t: t[:-1], "proposal document is invalid"),
    (
        "proposal set",
        "repeated key",
        _repeated_key,
        "proposal document has duplicate keys",
    ),
    (
        "proposal set",
        "extra member",
        _put("zz", value=1),
        "proposal document shape is invalid",
    ),
    (
        "proposal set",
        "another policy version",
        _put("policy_version", value="x"),
        "proposal document is invalid",
    ),
    (
        "proposal set",
        "epoch zero",
        _put("derived_epoch", value=0),
        "proposal document is invalid",
    ),
    (
        "proposal set",
        "nothing withheld",
        _put("policy_withheld", value=[]),
        "proposal document is invalid",
    ),
    (
        "proposal set",
        "results in another order",
        _changed(lambda raw: raw["results"].reverse()),
        "proposal set is invalid",
    ),
    ("case", "empty", lambda _k, _t: "", _CASE),
    ("case", "not text", lambda _k, t: t.encode(), _CASE),
    ("case", "repeated key", _repeated_key, _CASE),
    ("case", "extra member", _put("zz", value=1), _CASE),
    ("case", "decided", _put("disposition", value="decided"), _CASE),
    ("case", "another target", _put("target", "item", value="item-other"), _CASE),
    ("case", "another proposal set", _put("proposal_set_id", value="x"), _CASE),
    ("case", "results short", _changed(lambda raw: raw["results"].pop()), _CASE),
    (
        "case",
        "other relationships",
        _put("relationships", "schema_version", value="x"),
        _CASE,
    ),
    ("outcome set", "not text", lambda _k, _t: None, _OUTCOME),
    ("outcome set", "cut", lambda _k, t: t[:-1], _OUTCOME),
    ("outcome set", "repeated key", _repeated_key, _OUTCOME),
    ("outcome set", "a list", lambda _k, _t: "[]", _OUTCOME),
    ("outcome set", "extra member", _put("zz", value=1, addressed=True), _OUTCOME),
    (
        "outcome set",
        "extra member in an outcome",
        _put("outcomes", 0, "zz", value=1, addressed=True),
        _OUTCOME,
    ),
    (
        "outcome set",
        "another set's id",
        _put("outcome_set_id", value="shadow_outcome_set_" + "0" * 64),
        _OUTCOME,
    ),
    (
        "outcome set",
        "content its id does not name",
        _changed(lambda raw: raw["outcomes"].pop()),
        _OUTCOME,
    ),
    (
        "outcome set",
        "generation zero",
        _put("policy_generation", value=0, addressed=True),
        _OUTCOME,
    ),
    (
        "outcome set",
        "a rule its outcome does not name",
        _put("outcomes", 0, "rule_id", value="shadow_rule_" + "0" * 64, addressed=True),
        _OUTCOME,
    ),
)


@pytest.mark.parametrize(
    ("kind", "damage", "message"),
    [
        pytest.param(kind, damage, message, id=f"{kind}: {name}")
        for kind, name, damage, message in DAMAGE
    ],
)
def test_a_damaged_document_is_refused_for_what_it_is(
    stored: Stored, kind: str, damage: Callable[[str, str], Any], message: str
) -> None:
    with pytest.raises(REFUSALS[kind]) as refused:
        READERS[kind].from_json(damage(kind, stored.texts[kind]))
    assert type(refused.value) is REFUSALS[kind]
    assert str(refused.value) == message
    # The refusal leaves nothing behind: the whole document still reads.
    text = stored.texts[kind]
    assert READERS[kind].from_json(text).to_json() == text


@pytest.mark.parametrize("spelling", ["canonical", "spaced"])
def test_an_outcome_set_refused_for_its_spelling_names_that_first(
    stored: Stored, spelling: str
) -> None:
    """A text that is not its own canonical writing is refused for that before
    any part is read. The write worker calls a refusal caused by a missing key
    unexpected, and one caused by a value error expected (#2829)."""
    raw = json.loads(stored.texts["outcome set"])
    del raw["outcomes"][0]["policy_option"]
    text = json.dumps(raw, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    with pytest.raises(ShadowOutcomeError) as refused:
        ShadowOutcomeSet.from_json(text if spelling == "canonical" else text + " ")
    assert str(refused.value) == "shadow outcome document is invalid"
    assert type(refused.value.__cause__) is (
        KeyError if spelling == "canonical" else ValueError
    )


def test_an_outcome_set_too_deep_to_write_back_is_refused_like_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`json.loads` reads deeper nesting than can be written back, so checking a
    refused text's spelling can fail itself. How deep that is depends on the
    interpreter, so the failure is made here (#2829)."""

    def too_deep(value: object) -> str:
        raise RecursionError

    monkeypatch.setattr(shadow_outcome, "_canonical", too_deep)
    with pytest.raises(ShadowOutcomeError) as refused:
        ShadowOutcomeSet.from_json('{"outcomes":[]}')
    assert str(refused.value) == "shadow outcome document is invalid"
    assert type(refused.value.__cause__) is RecursionError


@pytest.mark.parametrize(
    ("path", "value"),
    (
        (("file_identity",), 5),
        (("proposal_document",), "{}"),
        (("target_fingerprint",), "0" * 64),
        (("report_id",), "report_" + "0" * 64),
        (("results", 0, "reasons"), ["x"]),
        (("relationships", "bibliographic_combinations"), [{}]),
    ),
)
def test_a_case_keeps_its_own_refusals_behind_the_reading(
    stored: Stored, path: tuple[str | int, ...], value: object
) -> None:
    """`create_from_data` shows the refusal that `from_json` covers."""
    raw = json.loads(stored.texts["case"])
    _set(raw, path, value)
    if path == ("file_identity",):
        # The case never checked it, so it reads, under another identity.
        case = ReviewCase.create_from_data(raw)
        assert (
            case.review_case_id
            != ReviewCase.from_json(stored.texts["case"]).review_case_id
        )
        assert ReviewCase.from_json(case.to_json()) == case
        return
    with pytest.raises(ReviewCaseValueError) as refused:
        ReviewCase.create_from_data(raw)
    assert str(refused.value) == (
        "review case target is invalid"
        if path == ("target_fingerprint",)
        else "review case proposal is invalid"
    )


def test_a_case_built_directly_still_checks_its_target_and_identity(
    stored: Stored,
) -> None:
    case = ReviewCase.from_json(stored.texts["case"])

    def build(**changes: object) -> ReviewCase:
        values: dict[str, Any] = {
            "review_case_id": case.review_case_id,
            "proposal_set_id": case.proposal_set_id,
            "report_id": case.report_id,
            "_target": case.target,
            "target_fingerprint": case.target_fingerprint,
            "file_identity": case.file_identity,
            "_results": case.results,
            "_relationships": case.relationships,
            "proposal_document": case.proposal_document,
            **changes,
        }
        return ReviewCase(**values)

    assert build() == case
    for changes, message in (
        ({"review_case_id": "review_case_" + "0" * 64}, "identity is inconsistent"),
        ({"file_identity": "other"}, "identity is inconsistent"),
        ({"_target": {**case.target, "item": "item-other"}}, "proposal is invalid"),
        ({"_target": {}}, "proposal is invalid"),
    ):
        with pytest.raises(ReviewCaseValueError, match=message):
            build(**changes)


def test_a_set_or_case_does_not_trust_the_text_it_is_handed(stored: Stored) -> None:
    """The text its maker wrote must be the one its identity names."""
    case, _report, proposal, _outcome = stored.read()
    with pytest.raises(ProposalValueError, match="identity is inconsistent"):
        replace(proposal, written=proposal.to_json() + " ")
    raw = json.loads(stored.texts["case"])
    target = metadata_report_module.TargetFacts.from_data(raw["target"])
    values = (
        case.review_case_id,
        case.proposal_set_id,
        case.report_id,
        case.target,
        case.target_fingerprint,
        case.file_identity,
        case.results,
        case.relationships,
        case.proposal_document,
    )
    assert ReviewCase(*values, read=(target, stored.texts["case"])) == case
    with pytest.raises(ReviewCaseValueError, match="identity is inconsistent"):
        ReviewCase(*values, read=(target, stored.texts["case"] + " "))
    with pytest.raises(ReviewCaseValueError, match="proposal is invalid"):
        ReviewCase(
            *values,
            read=(replace(target, item="item-other"), stored.texts["case"]),
        )


def test_the_byte_limits_hold_for_a_document_its_own_id_names(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    _case, report, proposal, _outcome = stored.read()
    for size, refused in ((0, False), (-1, True)):
        limit = len(stored.texts["report"].encode("utf-8")) + size
        monkeypatch.setattr(metadata_report_module, "MAX_REPORT_BYTES", limit)
        if refused:
            with pytest.raises(ReportSizeError) as raised:
                replace(report)
            assert raised.value.size == limit + 1
        else:
            assert replace(report) == report
    from mechanical_librarian.domain import proposal_set as module

    limit = len(stored.texts["proposal set"].encode("utf-8"))
    monkeypatch.setattr(module, "MAX_PROPOSAL_BYTES", limit)
    assert replace(proposal) == proposal
    monkeypatch.setattr(module, "MAX_PROPOSAL_BYTES", limit - 1)
    with pytest.raises(ProposalValueError, match="exceeds its byte limit"):
        replace(proposal)


# -- the field results --------------------------------------------------------


_PRECEDENCE = (
    FieldState.MALFORMED,
    FieldState.OVERSIZED,
    FieldState.UNSUPPORTED,
    FieldState.UNTYPED,
    FieldState.INAPPLICABLE,
    FieldState.VALID,
)


def _longhand(claims: tuple[Any, ...]) -> tuple[FieldResult, ...]:
    """The rule read straight off the claims, once per field and source."""

    def first(found: list[Any]) -> FieldState:
        return next(
            (s for s in _PRECEDENCE if any(c.state is s for c in found)),
            FieldState.ABSENT,
        )

    def source(kind: ClaimKind, name: FieldSource) -> FieldState:
        bases = metadata_report_module._SOURCE_CLAIM_BASES[name]
        found = [c for c in claims if c.kind is kind and c.basis in bases]
        if name is FieldSource.PRIOR_ADMISSION and kind is not ClaimKind.ASIN:
            return FieldState.UNSUPPORTED
        if (
            name is FieldSource.TARGET_METADATA
            and kind is not ClaimKind.TITLE
            and not found
        ):
            return FieldState.UNSUPPORTED
        return first(found)

    return tuple(
        FieldResult(
            kind,
            first([c for c in claims if c.kind is kind]),
            tuple(FieldSourceResult(name, source(kind, name)) for name in FieldSource),
        )
        for kind in ClaimKind
    )


def _claims(*stated: tuple[ClaimKind, str, FieldState]) -> tuple[LocalClaim, ...]:
    return cast(
        "tuple[LocalClaim, ...]",
        tuple(
            SimpleNamespace(kind=kind, basis=basis, state=state)
            for kind, basis, state in stated
        ),
    )


def test_field_results_say_what_the_claims_state(stored: Stored) -> None:
    assert derive_field_results(()) == _longhand(())
    # Every kind on every basis in every state, alone and beside another.
    for kind, basis, state in product(ClaimKind, sorted(CLAIM_BASES), FieldState):
        claims = _claims((kind, basis, state))
        assert derive_field_results(claims) == _longhand(claims)
    for basis, other, state, second in product(
        sorted(CLAIM_BASES), sorted(CLAIM_BASES), FieldState, FieldState
    ):
        claims = _claims(
            (ClaimKind.ASIN, basis, state),
            (ClaimKind.ASIN, other, second),
            (ClaimKind.TITLE, other, state),
        )
        assert derive_field_results(claims) == _longhand(claims)
        assert derive_field_results(claims[::-1]) == _longhand(claims)
    report = MetadataReport.from_json(stored.texts["report"])
    assert report.field_results == _longhand(report.local_claims)


def test_remembered_result_texts_are_what_the_results_write(stored: Stored) -> None:
    """A report's text holds its results as remembered by the states its claims
    give (#2852); at most 256 of them are kept, whatever is read."""
    remembered = metadata_report_module._field_results_written
    states = [
        *(
            ((kind, "opening_matter", state),)
            for kind, state in product(ClaimKind, FieldState)
        ),
        *(
            ((ClaimKind.TITLE, basis, first), (ClaimKind.ASIN, basis, second))
            for basis, first, second in product(
                sorted(CLAIM_BASES), FieldState, FieldState
            )
        ),
    ]
    assert len(states) > 256
    for stated in states:
        expected = [value.to_data() for value in derive_field_results(_claims(*stated))]
        assert remembered(frozenset(stated)) == (expected, canonical_json(expected))
        assert remembered.cache_info().currsize <= 256
    assert remembered.cache_info().maxsize == 256
    report = MetadataReport.from_json(stored.texts["report"])
    _deface(report.to_data())
    assert MetadataReport.from_json(stored.texts["report"]) == report


@pytest.mark.parametrize("named", (False, True))
def test_results_its_claims_do_not_derive_are_refused(
    stored: Stored, named: bool
) -> None:
    """The remembered text stands for results proved to be the derived ones,
    never for the ones a document states."""
    raw = json.loads(stored.texts["report"])
    changed = raw["field_results"][0]
    changed["state"] = "malformed" if changed["state"] != "malformed" else "valid"
    if named:
        _address("report", raw)
    with pytest.raises(ReportValueError, match="^field results are inconsistent$"):
        MetadataReport.from_json(canonical_json(raw))


def test_a_written_member_is_put_in_its_place() -> None:
    data: dict[str, object] = {"b": [1, {"d": None, "c": "\u00e9"}], "id": "x", "a": 2}
    plain = metadata_report_module.canonical_texts(data, "id")
    assert plain == (
        canonical_json(data),
        canonical_json({"a": data["a"], "b": data["b"]}),
    )
    assert plain == metadata_report_module.canonical_texts(
        {**data, "b": None}, "id", b=canonical_json(data["b"])
    )


def test_a_title_reads_the_same_each_time_and_a_refusal_is_never_kept() -> None:
    class Named(str):
        pass

    for _ in range(2):
        assert normalize_title("  Cafe\u0301   Noir ") == "Caf\u00e9 Noir"
        assert normalize_title("  cafe\u0301   Noir ") == "caf\u00e9 Noir"
        for refused in ("", "\u202e", "a" * 513, None, Named("Cafe Noir")):
            with pytest.raises(ReportValueError):
                normalize_title(cast("str", refused))
        assert normalize_title("Cafe Noir") == "Cafe Noir"


# -- nothing a caller holds can change what the next caller gets --------------


def _deface(value: object) -> None:
    """Empty every mutable container a caller was handed."""
    if isinstance(value, dict):
        for item in list(value.values()):
            _deface(item)
        value.clear()
    elif isinstance(value, list):
        for item in value:
            _deface(item)
        value.clear()
    elif isinstance(value, tuple):
        for item in value:
            _deface(item)


def test_remembered_field_results_cannot_be_changed_by_a_caller(
    stored: Stored,
) -> None:
    claims = MetadataReport.from_json(stored.texts["report"]).local_claims
    results = derive_field_results(claims)
    expected = _longhand(claims)
    assert type(results) is tuple
    for result in results:
        assert type(result.sources) is tuple
        with pytest.raises(FrozenInstanceError):
            result.state = FieldState.MALFORMED  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            result.sources[0].state = FieldState.MALFORMED  # type: ignore[misc]
        _deface(result.to_data())
    assert derive_field_results(claims) == results == expected


@pytest.mark.parametrize("kind", KINDS)
def test_a_defaced_projection_changes_no_later_reading(
    stored: Stored, kind: str
) -> None:
    text = stored.texts[kind]
    value = READERS[kind].from_json(text)
    _deface(value.to_data())
    if kind == "case":
        for name in ("target", "results", "relationships", "proposals", "actionable"):
            expected = canonical_json(getattr(value, name))
            _deface(getattr(value, name))
            assert canonical_json(getattr(value, name)) == expected, name
        expected = canonical_json(value.proposal("authors"))
        _deface(value.proposal("authors"))
        assert canonical_json(value.proposal("authors")) == expected
    if kind == "proposal set":
        _deface(value.relationship_data())
        assert value.relationship_data() == value.to_data()["relationships"]
    assert value.to_json() == text
    assert READERS[kind].from_json(text) == value


# -- one proposal, and the id a case's proposals carry ------------------------


def test_one_proposal_is_the_one_the_case_projects(
    stored: Stored, combined: ReviewCase
) -> None:
    undecided = decide(generated_book(80, "audiobook"))
    by_hand = ReviewCase.create(undecided.proposal, undecided.report)
    assert any(value["manual_required"] for value in by_hand.proposals)
    for case in (ReviewCase.from_json(stored.texts["case"]), combined, by_hand):
        proposals = {value["destination"]: value for value in case.proposals}
        assert list(proposals) == [value.value for value in TargetDestination]
        for destination, proposal in proposals.items():
            assert case.proposal(cast("str", destination)) == proposal
        assert case.proposal("no such field") is None
        assert case.proposals == review_proposals(
            case.proposal_set_id, case.proposal_document, case.results
        )
        whole = case.proposal_set
        alone = ProposalSet.create(
            report_id=whole.report_id,
            target_fingerprint=whole.target_fingerprint,
            results=whole.results,
            resolved_policy_id=whole.resolved_policy_id,
            media_kind=whole.media_kind,
            derived_epoch=whole.derived_epoch,
        )
        assert whole.results_set_id() == alone.proposal_set_id
        assert alone.proposal_set_id == proposal_set_content_address(alone.to_data())
    # Combinations and withheld results name the set, never its proposals.
    assert combined.proposal_set.results_set_id() != combined.proposal_set_id


@pytest.mark.parametrize("holds", ("both", "combinations", "withheld"))
def test_a_set_names_its_results_alone_whatever_else_it_holds(
    combined: ReviewCase, holds: str
) -> None:
    """Only a set of nothing but results is named by its own id (#2852)."""

    def of_its_results(whole: ProposalSet, **held: Any) -> ProposalSet:
        return ProposalSet.create(
            report_id=whole.report_id,
            target_fingerprint=whole.target_fingerprint,
            results=whole.results,
            resolved_policy_id=whole.resolved_policy_id,
            media_kind=whole.media_kind,
            derived_epoch=whole.derived_epoch,
            **held,
        )

    whole = combined.proposal_set
    if holds == "combinations":
        whole = decide(generated_book(67, "audiobook")).proposal
    elif holds == "withheld":
        whole = of_its_results(whole, policy_withheld=whole.policy_withheld)
    assert bool(whole.bibliographic_combinations) == (holds != "withheld")
    assert bool(whole.policy_withheld) == (holds != "combinations")
    alone = of_its_results(whole)
    assert whole.results_set_id() == alone.proposal_set_id
    assert whole.results_set_id() != whole.proposal_set_id
    assert alone.results_set_id() == alone.proposal_set_id


def test_an_automatic_decision_answers_only_for_the_proposal_it_names(
    stored: Stored,
) -> None:
    case, report, proposal, outcome = stored.read()
    decision = stored.decision
    value = partial(
        _automatic_decision_value,
        case=case,
        report=report,
        proposal_set=proposal,
        source_outcome=outcome,
        genre_list=starter_genre_list(),
    )
    first = value(decision)
    named = case.proposal(decision.destination)
    assert named is not None and named["proposal_id"] == decision.proposal_id
    result = cast("dict[str, Any]", named["result"])
    chosen = next(
        item
        for item in result["alternatives"]
        if item["alternative_id"] == decision.candidate_id
    )
    assert first == chosen["value"]
    _deface(first)
    assert value(decision) == chosen["value"]

    # The decision and its outcome both name another field's proposal.
    other = case.proposal("title")
    assert other is not None
    source = next(
        item
        for item in outcome.outcomes
        if item.outcome_id == decision.source_outcome_id
    )

    def lenient(value: object, **changes: object) -> Any:
        fields = {
            name: getattr(value, name) for name in type(value).__dataclass_fields__
        }
        return SimpleNamespace(**{**fields, **changes})

    moved = lenient(source, proposal_id=other["proposal_id"])
    with pytest.raises(FieldEffectError, match="authority_binding"):
        _automatic_decision_value(
            lenient(decision, proposal_id=other["proposal_id"]),
            case,
            report,
            proposal,
            lenient(outcome, outcomes=(moved,)),
            starter_genre_list(),
        )


# -- each document is written once --------------------------------------------


@pytest.mark.parametrize(
    ("kind", "member"),
    (
        ("report", '"selected_index":'),
        ("proposal set", '"policy_version":'),
        ("case", '"file_identity":'),
        ("outcome set", '"policy_option":"canonical"'),
    ),
)
def test_a_reading_writes_the_document_once(
    stored: Stored, monkeypatch: pytest.MonkeyPatch, kind: str, member: str
) -> None:
    writings: list[str] = []
    dumps = json.dumps

    def counted(value: object, **settings: Any) -> str:
        text = dumps(value, **settings)
        writings.append(text)
        return text

    text = stored.texts[kind]
    assert member in text
    with monkeypatch.context() as patch:
        patch.setattr(json, "dumps", counted)
        READERS[kind].from_json(text)
    # An outcome set also addresses each of its outcomes, so its whole list is
    # what one writing holds.
    held = [
        value
        for value in writings
        if member in value and (kind != "outcome set" or value.startswith("["))
    ]
    assert len(held) == 1


def test_an_automatic_decision_writes_its_own_proposal_alone(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, report, proposal, outcome = stored.read()
    writings: list[object] = []
    dumps = json.dumps

    def counted(value: object, **settings: Any) -> str:
        if type(value) is dict and set(value) == {
            "destination",
            "proposal_set_id",
            "result",
        }:
            writings.append(value["destination"])
        return dumps(value, **settings)

    with monkeypatch.context() as patch:
        patch.setattr(json, "dumps", counted)
        _automatic_decision_value(
            stored.decision, case, report, proposal, outcome, starter_genre_list()
        )
    assert writings == [stored.decision.destination]
