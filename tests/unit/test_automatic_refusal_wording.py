"""Prove an automatic refusal is worded once, and alike on every screen (#1765, #1819).

`AUTOMATIC_REFUSAL_TEXT` in `domain/automatic_refusal.py` is the one copy of
these sentences. The review case and the policy preview read it on the server,
the browser shows the preview's `refusal` member, and Activity derives its ISBN
phrases from it. A second hand-kept copy anywhere in product source would let
the screens drift apart again, so the guard below fails on one.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from mechanical_librarian.application.metadata_policy import PolicyFieldComparison
from mechanical_librarian.application.review_web import _automatic_withheld
from mechanical_librarian.domain.automatic_refusal import AUTOMATIC_REFUSAL_TEXT
from mechanical_librarian.domain.readable_activity import ISBN_REFUSAL_REASONS
from mechanical_librarian.domain.rich_metadata_preview import RichFieldPreview
from mechanical_librarian.domain.shadow_outcome import ShadowFieldOutcome

_ROOT = Path(__file__).resolve().parents[2]
_PACKAGE = _ROOT / "src" / "mechanical_librarian"
_TABLE = _PACKAGE / "domain" / "automatic_refusal.py"
_BROWSER = _ROOT / "frontend" / "src"
_LABELS = _BROWSER / "labels.ts"
# The one place a table sentence may also appear: the label of the comparison
# condition the title-conflict refusal states. It names that condition
# wherever it is shown alone, so it keeps the same words (#1514), pinned below.
_EXEMPT = {(_LABELS, "isbn_title_material_conflict")}


def _bodies() -> dict[str, str]:
    """Each sentence without its final full stop, as a guard matches it."""
    return {
        code: text.removesuffix(".").casefold()
        for code, text in AUTOMATIC_REFUSAL_TEXT.items()
    }


def _python_strings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.value.casefold()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def _browser_sources() -> list[Path]:
    return sorted(
        path
        for pattern in ("*.ts", "*.tsx")
        for path in _BROWSER.rglob(pattern)
        if ".test." not in path.name
        and "generated" not in path.relative_to(_BROWSER).parts
    )


def _copies(texts: dict[Path, list[str]]) -> dict[tuple[Path, str], int]:
    """How many times each file restates each table sentence."""
    return {
        (path, code): count
        for path, strings in texts.items()
        for code, body in _bodies().items()
        if (count := sum(text.count(body) for text in strings))
    }


def _product_texts() -> dict[Path, list[str]]:
    texts = {
        path: _python_strings(path)
        for path in sorted(_PACKAGE.rglob("*.py"))
        if path != _TABLE
    }
    texts.update(
        {
            path: [path.read_text(encoding="utf-8").casefold()]
            for path in _browser_sources()
        }
    )
    return texts


def test_no_product_source_keeps_a_second_copy_of_a_refusal_sentence() -> None:
    texts = _product_texts()
    # The scan reaches both the server package and the browser source.
    assert _LABELS in texts and len(texts) > 200
    copies = _copies(texts)
    unexpected = sorted(
        f"{path.relative_to(_ROOT)} restates {code}"
        for (path, code) in copies
        if (path, code) not in _EXEMPT
    )
    assert unexpected == []
    assert {key: copies.get(key) for key in _EXEMPT} == dict.fromkeys(_EXEMPT, 1)


def test_the_guard_finds_a_copy_wherever_it_is_written() -> None:
    # Negative control for the matcher: a sentence restated in another case,
    # without its full stop, or inside a longer string is still a copy.
    planted = {
        Path("planted.ts"): ["const reason = 'tag handling is off'".casefold()],
        Path("planted.py"): ["Note: The sources give different ISBNs".casefold()],
    }
    assert _copies(planted) == {
        (Path("planted.ts"), "policy_off"): 1,
        (Path("planted.py"), "source_values_conflict"): 1,
    }


def _preview_refusal(reason: str) -> object:
    side = RichFieldPreview(
        field="subtitle",
        option="fill_empty",
        target_state="missing",
        current_value=None,
        outcome="abstain",
        desired_value=None,
        reason=reason,
    )
    comparison = PolicyFieldComparison(
        active=side,
        draft=side,
        active_destination="automatic",
        draft_destination="automatic",
        changed=False,
        destination="subtitle",
    ).to_data()
    active = cast(dict[str, object], comparison["active"])
    draft = cast(dict[str, object], comparison["draft"])
    assert active["refusal"] == draft["refusal"]
    return active["refusal"]


@pytest.mark.parametrize(
    "code", sorted(AUTOMATIC_REFUSAL_TEXT), ids=sorted(AUTOMATIC_REFUSAL_TEXT)
)
def test_the_preview_and_the_review_case_word_a_refusal_alike(code: str) -> None:
    """Both screens say the table's sentence for a refusal (#1765).

    The review case alone says something else in states the preview never
    shows, and those are left out here on purpose: a degraded current value
    with nothing proposed (`_CURRENT_VALUE_REFUSAL_TEXT`), an audiobook's
    regional language tag, sources that agree with the current value
    (`ambiguous_evidence` with nothing proposed), a lone candidate for an empty
    field (the unoffered dissent), and the paused prefix.
    """
    outcome = cast(
        ShadowFieldOutcome, SimpleNamespace(reason_code=code, policy_option=None)
    )
    field = {
        "destination": "title",
        "notices": [],
        "current": {"state": "missing", "value": None},
        "proposed_values": [
            {"kind": "text", "value": "One"},
            {"kind": "text", "value": "Two"},
        ],
    }
    message, _ = _automatic_withheld(field, outcome, "title", paused=False)
    assert _preview_refusal(code) == message == AUTOMATIC_REFUSAL_TEXT[code]


def test_a_reason_without_a_sentence_sends_none() -> None:
    # The browser then says its own fallback.
    assert _preview_refusal("unrecognized_retained_reason") is None


def test_a_withheld_title_conflict_restates_its_condition_word_for_word() -> None:
    # The condition's label is the refusal without its full stop, so the same
    # state reads in the same words wherever either is shown (#1514).
    source = _LABELS.read_text(encoding="utf-8")
    start = source.index(
        "isbn_title_material_conflict:", source.index("materialReasonLabels")
    )
    label = source[start:].split("'")[1]
    assert f"{label}." == AUTOMATIC_REFUSAL_TEXT["isbn_title_material_conflict"]


def test_activity_names_an_isbn_refusal_in_the_review_case_words() -> None:
    assert ISBN_REFUSAL_REASONS
    for code, phrase in ISBN_REFUSAL_REASONS.items():
        assert f"{phrase}." == AUTOMATIC_REFUSAL_TEXT[code]
