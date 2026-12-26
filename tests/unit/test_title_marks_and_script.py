"""One source never takes a title's accents or script away unasked (#2555).

Authors and narrators already keep their marks (#1283); a title now does too,
and the letters no decomposition separates (ł, ø, đ, ı, ħ, ŧ, ß) count as
carrying marks for names and titles alike."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_policy import preview_policy
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.proposal_set import (
    mark_stripped_letters,
    mark_stripped_member,
    mark_stripped_title,
    script_changed_title,
)
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from tests.support.decision_books import decide, generated_book
from tests.support.evidence_led_titles import isbn_title_report, publish_title_case
from tests.support.policy_preview import BUILTIN, _Capture
from tests.support.proposal_evidence import (
    _fields,
    _report,
    consensus_local_title,
    consensus_provider_title,
)
from tests.support.shadow_packets import _packet, _rebuild


def _title_outcomes(
    tmp_path: Path, current: str, source: str
) -> list[tuple[object, object]]:
    report = isbn_title_report(current=current, titles=(source,))
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        publish_title_case(repository, report)
        return [
            (document.get("operation"), document.get("outcome"))
            for row in repository._connection.execute(
                "SELECT document FROM automatic_decisions WHERE destination='title'"
            )
            for document in (json.loads(row[0]),)
        ]
    finally:
        repository.close()


@pytest.mark.parametrize(
    "current,source",
    (
        pytest.param("Die Räuber", "Die Rauber", id="german_marks"),
        pytest.param("Die Räuber", "Die Rauber: Ein Schauspiel", id="added_words"),
        pytest.param("Voyage à Paris", "Voyage a Paris", id="one_letter"),
        pytest.param(
            "Voyage à Paris", "Voyage a Paris: Roman", id="one_letter_added_words"
        ),
        pytest.param("À la recherche", "A la recherche: Roman", id="first_letter"),
        pytest.param("Kırmızı", "Kirmizi", id="turkish_dotless_i"),
        pytest.param("ガラスの塔", "カラスの塔", id="japanese_voicing"),
        pytest.param("Чайка", "Chaika", id="russian_script"),
        pytest.param("Чайка", "The Seagull", id="translation"),
        pytest.param("吾輩は猫である", "Wagahai wa Neko de Aru", id="japanese_script"),
    ),
)
def test_one_source_never_takes_marks_or_script_from_a_title(
    tmp_path: Path, current: str, source: str
) -> None:
    assert _title_outcomes(tmp_path, current, source) == []


@pytest.mark.parametrize(
    "source,write",
    (
        ("Voyage a Paris: Roman", None),
        ("Voyage à Paris: Roman", "Voyage à Paris: Roman"),
    ),
)
def test_preview_names_no_title_that_drops_a_one_letter_accent(
    source: str, write: str | None
) -> None:
    report = isbn_title_report(current="Voyage à Paris", titles=(source,))
    active, draft = (
        MetadataPolicyProfile.create(
            mode,
            dict(BUILTIN.options),
            {**dict(BUILTIN.destinations), "title_layout": mode},
        )
        for mode in ("ignore", "automatic")
    )
    (library,) = preview_policy(
        draft, (report.target.library,), {}, _Capture((report,), active)
    ).libraries
    (title,) = (
        row.draft for row in library.comparisons[0].fields if row.destination == "title"
    )
    changed = title.outcome == "projected" and title.desired_value != "Voyage à Paris"
    assert (title.desired_value if changed else None) == write


@pytest.mark.parametrize(
    "current,source",
    (
        pytest.param("Chłopi", "Chlopi", id="polish_letters"),
        pytest.param("Søster", "Soster", id="danish_letters"),
        pytest.param("Die Räuber", "Die Raeuber", id="spelled_out"),
    ),
)
def test_a_letter_spelled_another_way_keeps_the_title_unasked(
    tmp_path: Path, current: str, source: str
) -> None:
    """The source names the same title, so nothing is written or asked (#2790)."""
    assert _title_outcomes(tmp_path, current, source) == [(None, "keep_current")]


@pytest.mark.parametrize(
    "current,source",
    (
        pytest.param(
            "Example Series 03 - Example Title", "Example Title", id="cleanup"
        ),
        pytest.param("Die Rauber", "Die Räuber", id="adds_accents"),
    ),
)
def test_a_title_that_keeps_every_mark_is_still_written(
    tmp_path: Path, current: str, source: str
) -> None:
    assert _title_outcomes(tmp_path, current, source) != []


@pytest.mark.parametrize(
    "current,candidate,stripped",
    (
        ("Peter Weiß", "Peter Weiss", True),
        ("Peter Weiss", "Peter Weiß", False),
        ("Chłopi", "Chlopi", True),
        ("Đorđe", "Dorde", True),
        ("Kırmızı", "Kirmizi", True),
        ("Ana", "Ana", False),
        ("Chłopi", "Chłopi", False),
    ),
)
def test_undecomposed_letters_carry_a_mark(
    current: str, candidate: str, stripped: bool
) -> None:
    assert mark_stripped_member(current, candidate) is stripped


@pytest.mark.parametrize(
    "current,candidate,stripped",
    (
        ("L'Étranger", "L’Etranger", True),
        ("L'Étranger", "L’Étranger", False),
        ("L'Etranger", "L’Étranger", False),
        ("Seán O'Casey", "Sean O’Casey", True),
        ("Ça–Va", "Ca - Va", True),
        ("Die Räuber", "Die Rauber (Roman)", False),
    ),
)
def test_punctuation_and_spacing_never_hide_a_dropped_mark(
    current: str, candidate: str, stripped: bool
) -> None:
    assert mark_stripped_letters(current, candidate) is stripped


@pytest.mark.parametrize(
    "current,candidate,stripped",
    (
        ("Die Räuber (epub)", "Die Rauber", True),
        ("01 - Die Räuber", "Die Rauber", True),
        ("The Café’s Door", "Cafe's Door", True),
        ("Die Räuber", "Die Rauber", True),
        ("Die Räuber (epub)", "Die Räuber", False),
        ("Die Rauber (epub)", "Die Räuber", False),
        ("An Orchard of Bells (epub)", "Orchard of Bells", False),
        # Only whole words count: "Rauber" is not the end of "Räuberin".
        ("Die Räuberin", "Die Rauber", False),
        # Words the candidate adds never hide a dropped mark either.
        ("Die Räuber", "Die Rauber: Ein Schauspiel", True),
        ("Die Räuber", "Die Rauber (Roman)", True),
        ("Les Misérables", "Les Miserables, Tome 1", True),
        ("Die Räuber (epub)", "Die Rauber: Ein Schauspiel", True),
        ("Die Räuber", "Die Räuber: Ein Schauspiel", False),
        ("Die Räuber", "Räuber und Rauber", False),
        # A one-letter word alone is another language's word, not a lost mark.
        ("Voyage à Paris", "A Journey to Paris", False),
        ("À", "A Journey to Paris", False),
        ("À la recherche", "A la recherche", True),
        # Between the same words it is that word, whatever is added (#2809).
        ("Voyage à Paris", "Voyage a Paris: Roman", True),
        ("Voyage à Paris (epub)", "Le Voyage a Paris", True),
        ("À la recherche", "A la recherche du temps perdu", True),
        ("Aller à", "Aller a: Roman", True),
        ("Voyage à Paris", "Voyage à Paris: Roman", False),
        ("Voyage a Paris", "Voyage à Paris: Roman", False),
        ("Voyage à Paris", "Voyage à Paris, ou Voyage a Paris", False),
        # A spelling mark inside the word neither splits it nor hides the loss.
        ("Die R\u00e4u\u00adber", "Die Rauber: Ein Schauspiel", True),
        ("Die R\u00e4u\u200dber", "Die Rauber", True),
        ("Die R\u00e4u\u00adber", "Die R\u00e4uber: Ein Schauspiel", False),
    ),
)
def test_a_label_number_or_article_never_hides_a_dropped_mark(
    current: str, candidate: str, stripped: bool
) -> None:
    assert mark_stripped_title(current, candidate) is stripped


@pytest.mark.parametrize(
    "current,source,reason",
    (
        ("Die Räuber (epub)", "Die Rauber", "candidate_strips_marks"),
        ("01 - Die Räuber", "Die Rauber", "candidate_strips_marks"),
        ("Чайка (epub)", "Chaika", "candidate_changes_script"),
        ("The Café’s Door", "Cafe's Door", "candidate_strips_marks"),
    ),
)
def test_a_labelled_title_keeps_its_marks_and_script_end_to_end(
    current: str, source: str, reason: str
) -> None:
    book = generated_book(1, "audiobook")
    sources = tuple(
        replace(
            connection,
            records=tuple(
                replace(record, title=source, subtitle=None)
                for record in connection.records
            ),
        )
        for connection in book.sources
    )
    library = tuple(
        (name, current if name == "title" else value) for name, value in book.current
    )
    title = decide(replace(book, current=library, sources=sources)).fields["title"]
    assert (title.writes, title.reason) == (False, reason)


@pytest.mark.parametrize(
    "current,candidate,changed",
    (
        ("Чайка", "Chaika", True),
        ("Chaika", "Чайка", True),
        ("吾輩は猫である", "吾輩は猫", False),
        ("ガラスの塔", "硝子の塔", False),
        ("Чайка (Seagull)", "Seagull", False),
        ("1984", "Nineteen Eighty-Four", False),
        ("Die Räuber", "Die Rauber", False),
        ("Ｔｏｗｅｒ", "Tower", False),
        ("𝐓𝐨𝐰𝐞𝐫", "Tower", False),
        ("Чайка (epub)", "Chaika", True),
        ("Чайка [Kindle]", "The Seagull", True),
        ("Чайка (epub)", "Чайка", False),
    ),
)
def test_a_title_in_none_of_the_current_scripts_changes_script(
    current: str, candidate: str, changed: bool
) -> None:
    assert script_changed_title(current, candidate) is changed


@pytest.mark.parametrize(
    "destination,current,candidate,recommendation,reason",
    (
        (
            "authors",
            ["Peter Weiß"],
            ["Peter Weiss"],
            "manual",
            "candidate_strips_marks",
        ),
        (
            "authors",
            ["Weiß, Peter"],
            ["Peter Weiss"],
            "manual",
            "candidate_strips_marks",
        ),
        (
            "authors",
            ["Józef Chłopicki"],
            ["Józef Chlopicki"],
            "manual",
            "candidate_strips_marks",
        ),
        (
            "authors",
            ["Seán O'Casey"],
            ["Sean O’Casey"],
            "manual",
            "candidate_strips_marks",
        ),
        ("title", "Die Räuber", "Die Rauber", "manual", "candidate_strips_marks"),
        ("title", "L'Étranger", "L’Etranger", "manual", "candidate_strips_marks"),
        ("title", "Чайка", "Chaika", "manual", "candidate_changes_script"),
        (
            "title",
            "Die Rauber",
            "Die Räuber",
            "recommend_candidate",
            "unique_supported_candidate",
        ),
    ),
    ids=(
        "sharp_s",
        "sharp_s_family_name_first",
        "stroked_l",
        "apostrophe_and_marks",
        "title_marks",
        "title_apostrophe_and_marks",
        "title_script",
        "title_adds_marks",
    ),
)
def test_the_decision_names_why_a_degraded_candidate_is_left_to_you(
    destination, current, candidate, recommendation, reason
) -> None:
    data = json.loads(_packet(destination).to_json())
    proposal = data["proposals"][0]
    proposal["current"]["value"] = current
    kind = "list" if type(candidate) is list else "text"
    proposal["candidates"][0]["value"] = {"kind": kind, "value": candidate}
    decision = decide_shadow_packet(_rebuild(data)).decisions[0]
    assert (decision.recommendation, decision.reason_code) == (recommendation, reason)


@pytest.mark.parametrize(
    "current,withheld,other",
    (
        ("Die Räuber", "Die Rauber", "The Robbers"),
        ("Чайка", "Chaika", "Чайка (пьеса)"),
    ),
)
def test_a_withheld_title_never_leaves_another_unopposed(
    current: str, withheld: str, other: str
) -> None:
    data = json.loads(_packet("title", candidate_count=2).to_json())
    proposal = data["proposals"][0]
    proposal["current"]["value"] = current
    first, second = proposal["candidates"]
    first["value"] = {"kind": "text", "value": withheld}
    second["value"] = {"kind": "text", "value": other}
    decision = decide_shadow_packet(_rebuild(data)).decisions[0]
    assert decision.recommendation == "manual"
    assert decision.reason_code in {
        "candidate_strips_marks",
        "candidate_changes_script",
    }


@pytest.mark.parametrize(
    "current,sources",
    (
        ("Die Räuber", ("Die Räuber", "Die Räuber", "Die Rauber")),
        ("Die Räuber", ("Die Räuber", "Die Rauber", "The Robbers")),
        ("Чайка", ("Чайка", "Chaika", "Чайка")),
    ),
)
def test_a_supported_current_title_is_still_kept_beside_a_withheld_one(
    tmp_path: Path, current: str, sources: tuple[str, ...]
) -> None:
    report = _report(
        title=current,
        fields=_fields(current),
        local_claims=(consensus_local_title(current),),
        providers=tuple(
            consensus_provider_title(name, value)
            for name, value in zip(
                ("open_library", "hardcover", "google_books"), sources, strict=True
            )
        ),
    )
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        publish_title_case(repository, report)
        written = [
            json.loads(row[0]).get("outcome")
            for row in repository._connection.execute(
                "SELECT document FROM automatic_decisions WHERE destination='title'"
            )
        ]
    finally:
        repository.close()
    assert written == ["keep_current"]
