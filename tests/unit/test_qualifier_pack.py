"""The model qualifier's private pack: build, label, import and seal.

Every input is synthetic: cover packets the product prepares from generated
RGBA previews, invented October-shaped flag and pick files, and a
product-built database of invented descriptions. A canary sits in every
source identifier, title and description the inputs hold; the pack and the
sheets may carry descriptions (the owner labels them) but never a source
identifier.
"""

from __future__ import annotations

import hashlib
import io
import json
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from scripts import model_qualifier as cli
from scripts import qualifier_pack as qp

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.contained_reviewer_contract import canonical_json
from mechanical_librarian.application.cover_observation import REVISED_CONTRACT
from mechanical_librarian.application.cover_packet_semantics import (
    normalize_cover_preview,
)
from mechanical_librarian.application.cover_packets import prepare_cover_packet
from mechanical_librarian.domain.description_advice import DescriptionPreferences
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    ProviderCandidate,
)
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.cover_producers import _preview, _source
from tests.support.description_advice import _description_candidate
from tests.support.proposal_evidence import (
    _target_work_candidate,
    _target_work_report,
)

CANARY = "Quillwort-Vantablack"
ANSWERS = {name: values[0] for name, values in qp.REVISED_VALUES.items()}


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


# ----------------------------------------------------------------- covers


def _packet(indexes: tuple[int, ...]) -> tuple[str, list[bytes]]:
    base = _automatic_no_change_inputs("description_preserved")[0]
    sources = tuple(
        _source(index, _preview(index), incumbent=position == 0)
        for position, index in enumerate(indexes)
    )
    previews = {
        source.artifact.artifact_id: _preview(index)
        for index, source in zip(indexes, sources, strict=True)
        if source.artifact is not None
    }
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        cover_sources=sources,
    )
    prepared = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: previews[artifact]
    )
    return prepared.document, [image.payload for image in prepared.images]


def _references(document: str) -> list[str]:
    return [candidate["reference"] for candidate in json.loads(document)["candidates"]]


@pytest.fixture
def october_covers(tmp_path: Path) -> dict[str, Any]:
    """Four October-shaped cases: rare, plain, missing preview, refused packet."""
    previews = tmp_path / "transport"
    previews.mkdir()
    cases = []
    labels: dict[str, Any] = {}
    for name, indexes, order, flags, keep_previews, tamper in (
        ("rare", (1, 2), 50, ["p", "m"], True, False),
        ("plain", (3, 4), 130, [], True, False),
        ("missing", (5,), 10, [], False, False),
        ("refused", (6, 7), 20, [], True, True),
    ):
        document, payloads = _packet(indexes)
        if keep_previews:
            for payload in payloads:
                (previews / f"{_digest(payload)}.png").write_bytes(payload)
        if tamper:
            document = document.replace('"incumbent":true', '"incumbent":false', 1)
        case_id = f"{CANARY}-{name}"
        cases.append(
            {"case_id": case_id, "medium": "ebook", "packet_document": document}
        )
        references = _references(document)
        labels[case_id] = {
            "order": order,
            "images": {
                references[0]: {"position": 1, "flags": flags},
                **(
                    {references[1]: {"position": 2, "flags": ["c"]}}
                    if len(references) > 1
                    else {}
                ),
            },
        }
    return {
        "packets": _write(tmp_path / "packets.json", {"cases": cases}),
        "labels": _write(tmp_path / "labels.json", {"labels": labels}),
        "previews": previews,
    }


def _build_covers(
    october: dict[str, Any], out: Path, cases: int = 60
) -> qp.BuildSummary:
    return qp.build_covers(
        october["packets"], october["previews"], october["labels"], out, cases
    )


def test_cover_build_keeps_admitted_cases_rare_first_and_counts_drops(
    october_covers: dict[str, Any], tmp_path: Path
) -> None:
    summary = _build_covers(october_covers, tmp_path / "pack", cases=1)
    assert summary.kept == 1
    assert dict(summary.dropped) == {"missing_preview": 1, "packet_refused": 1}
    assert summary.detail == {"images": 2, "not_selected": 1}
    cases = json.loads((tmp_path / "pack" / "cover" / "cases.json").read_bytes())
    assert cases["schema_version"] == qp.COVER_CASES_SCHEMA
    (case,) = cases["cases"]
    assert case["case"] == "cover-01"
    # The rare `p` case goes first; its prefill marks the placeholder.
    prefill = json.loads((tmp_path / "pack" / "cover" / "prefill.json").read_bytes())
    first = _references(case["packet_document"])[0]
    assert prefill["prefill"]["cover-01"][first] == {
        "flagged": ["tie_in"],
        "values": {"cover_image_kind": "designed_placeholder"},
    }
    for image in case["images"]:
        assert (tmp_path / "pack" / "previews" / f"{image['sha256']}.png").is_file()


def test_cover_selection_is_deterministic(
    october_covers: dict[str, Any], tmp_path: Path
) -> None:
    _build_covers(october_covers, tmp_path / "one")
    _build_covers(october_covers, tmp_path / "two")
    for name in ("cases.json", "prefill.json"):
        assert (tmp_path / "one" / "cover" / name).read_bytes() == (
            tmp_path / "two" / "cover" / name
        ).read_bytes()


@pytest.mark.parametrize(
    ("flags", "order", "medium", "excluded", "expected"),
    [
        (
            [],
            130,
            "ebook",
            [],
            {
                "cover_image_kind": "front_cover",
                "non_english_text": "none",
                "promotional_text": "absent",
                "tie_in": "absent",
            },
        ),
        (
            [],
            119,
            "ebook",
            [],
            {
                "cover_image_kind": "front_cover",
                "non_english_text": "none",
                "tie_in": "absent",
            },
        ),
        (["p"], 10, "ebook", [], {"cover_image_kind": "designed_placeholder"}),
        (["g", "t"], 130, "ebook", [], {"promotional_text": "prominent"}),
        (["t"], 50, "ebook", [], {"promotional_text": "minor"}),
        (["c"], 50, "ebook", [], {"composition": "busy"}),
        (["f"], 37, "ebook", [], {"format_branding": "audiobook"}),
        (["f"], 37, "audiobook", [], {"format_branding": "text_edition"}),
        (["f"], 36, "ebook", [], {}),
        (["q", "n"], 50, "ebook", [], {}),
        (["t", "c"], 50, "ebook", ["t"], {"composition": "busy"}),
    ],
    ids=[
        "no_flag_late",
        "no_flag_before_promotion_flag",
        "placeholder",
        "prominent_promotion",
        "minor_promotion",
        "busy",
        "format_on_ebook",
        "format_on_audiobook",
        "format_before_case_37",
        "no_visual_dimension",
        "excluded_flag",
    ],
)
def test_prefill_follows_the_contract_table(
    flags: list[str],
    order: int,
    medium: str,
    excluded: list[str],
    expected: dict[str, str],
) -> None:
    carried = qp.prefill_image(flags, order, medium, excluded)
    assert carried is not None
    assert carried["values"] == expected
    assert carried["flagged"] == []


def test_prefill_marks_tie_in_and_language_without_a_value() -> None:
    assert qp.prefill_image(["m", "l"], 50, "ebook", []) == {
        "flagged": ["non_english_text", "tie_in"],
        "values": {},
    }
    assert qp.prefill_image(["m", "l"], 50, "ebook", ["m"]) == {
        "flagged": ["non_english_text"],
        "values": {},
    }
    assert qp.prefill_image(["u", "p"], 50, "ebook", []) is None


# ------------------------------------------------------------------ taste


def _canonical(width: int, height: int, shade: int) -> bytes:
    output = io.BytesIO()
    Image.new("RGBA", (width, height), (shade, 40, 90, 255)).save(output, "PNG")
    payload = output.getvalue()
    return normalize_cover_preview(payload, source_sha256=_digest(payload)).payload


@pytest.fixture
def october_picks(tmp_path: Path) -> dict[str, Any]:
    previews = tmp_path / "taste-transport"
    previews.mkdir()
    shade = iter(range(1, 250))

    def image(
        position: int,
        art: int,
        *,
        current: bool = False,
        picked: bool = False,
        size: tuple[int, int] = (300, 450),
        stored: bool = True,
    ) -> dict[str, Any]:
        payload = _canonical(4, 6, next(shade))
        if stored:
            (previews / f"{_digest(payload)}.png").write_bytes(payload)
        return {
            "position": position,
            "current": current,
            "picked": picked,
            "width": size[0],
            "height": size[1],
            "transport_sha256": _digest(payload),
            "art": art,
            "obs": {"note": CANARY},
        }

    cases = [
        {
            "case_id": f"{CANARY}-{name}",
            "medium": "ebook",
            "images": [
                image(1, 0, current=True),
                image(2, 1, picked=True, size=(500, 500)),
                image(3, 1, size=(800, 800)),
                image(4, 2),
            ],
        }
        for name in ("one", "two", "three")
    ]
    cases.append(
        {
            "case_id": f"{CANARY}-missing",
            "medium": "ebook",
            "images": [
                image(1, 0, current=True),
                image(2, 1, picked=True, stored=False),
            ],
        }
    )
    cases.append(
        {
            "case_id": f"{CANARY}-single",
            "medium": "audiobook",
            "images": [image(1, 0, current=True, picked=True), image(2, 0)],
        }
    )
    return {
        "cases": _write(tmp_path / "picks.json", {"cases": cases}),
        "previews": previews,
    }


def test_taste_build_draws_calibration_and_judge_sets(
    october_picks: dict[str, Any], tmp_path: Path
) -> None:
    pack = tmp_path / "pack"
    summary = qp.build_taste(
        october_picks["cases"], october_picks["previews"], pack, calibration=1
    )
    assert dict(summary.dropped) == {"missing_preview": 1, "no_other_art": 1}
    assert summary.detail == {"calibration": 1, "held_out": 2}
    taste = json.loads((pack / "taste" / "set.json").read_bytes())
    (decision,) = taste["calibration"]
    assert decision["decision"] == "cal-01"
    assert decision["chosen"] == 1
    assert [image["art"] for image in decision["images"]] == ["A", "B", "B", "C"]
    # Square art on an ebook is the wrong shape.
    assert [image["wrong_shape"] for image in decision["images"]] == [
        False,
        True,
        True,
        False,
    ]
    for case in taste["held_out"]:
        # The current cover, then the largest image of each other art.
        assert [image["art"] for image in case["images"]] == ["A", "B", "C"]
        assert case["images"][1]["width"] == 800
    answers = json.loads((pack / "taste" / "answers.json").read_bytes())
    assert answers == {"answers": {"held-01": {"art": "B"}, "held-02": {"art": "B"}}}


def test_a_pick_beyond_the_judge_cap_is_left_out_with_its_reason(
    tmp_path: Path,
) -> None:
    previews = tmp_path / "transport"
    previews.mkdir()

    def image(position: int, art: int, **flags: bool) -> dict[str, Any]:
        payload = _canonical(4, 6, position)
        (previews / f"{_digest(payload)}.png").write_bytes(payload)
        return {
            "position": position,
            "current": flags.get("current", False),
            "picked": flags.get("picked", False),
            "width": 300,
            "height": 450,
            "transport_sha256": _digest(payload),
            "art": art,
        }

    calibration = [image(1, 0, current=True), image(2, 1, picked=True)]
    wide = [image(10, 0, current=True)] + [
        image(10 + art, art, picked=art == 13) for art in range(1, 14)
    ]
    cases = [
        {"case_id": "calibration", "medium": "ebook", "images": calibration},
        {"case_id": "wide", "medium": "ebook", "images": wide},
    ]
    summary = qp.build_taste(
        _write(tmp_path / "picks.json", {"cases": cases}), previews, tmp_path / "p", 1
    )
    assert dict(summary.dropped) == {"pick_beyond_cap": 1}


def test_audiobook_portrait_is_wrong_only_beside_usable_square_art() -> None:
    assert qp.wrong_shape("audiobook", 300, 450, square_exists=True)
    assert not qp.wrong_shape("audiobook", 300, 450, square_exists=False)
    assert not qp.wrong_shape("audiobook", 500, 500, square_exists=True)
    assert qp.wrong_shape("ebook", 500, 520, square_exists=False)


# ----------------------------------------------------------- descriptions


def _without_description() -> ProviderCandidate:
    candidate = _target_work_candidate("catalogue", "edition-1", "work-1")
    return replace(
        candidate,
        claims=tuple(
            claim
            for claim in candidate.claims
            if claim.kind is not ClaimKind.DESCRIPTION
        ),
    )


def _description_store(database: Path) -> list[str]:
    texts = {
        "item-a": (
            f"An invented tale of {CANARY} and a lighthouse. A bestselling sensation.",
            f"A second invented account of {CANARY}, the lighthouse and the "
            "keeper\u2019s light.",
        ),
        "item-b": (
            f"A short invented story about {CANARY} at a party <dance> & more.",
        ),
        "item-c": (),
    }
    repository = open_repository(database)
    report_ids = []
    try:
        for item, descriptions in texts.items():
            candidates = tuple(
                _description_candidate("catalogue", f"edition-{index}", "work-1", text)
                for index, text in enumerate(descriptions, 1)
            ) or (_without_description(),)
            base = _target_work_report((("catalogue", "hardcover", candidates, True),))
            report = MetadataReport.create(
                target=replace(base.target, item=f"{item}-{CANARY}"),
                file=base.file,
                local_claims=base.local_claims,
                local_reasons=base.local_reasons,
                providers=base.providers,
                audio=base.audio,
                cover_sources=base.cover_sources,
            )
            repository.publish(report, lambda: True)
            report_ids.append(report.report_id)
    finally:
        repository.close()
    return report_ids


def test_description_build_projects_a_database_copy(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    report_ids = _description_store(database)
    before = database.read_bytes()
    summary = qp.build_descriptions(
        database, tmp_path / "pack", 50, qp.parse_cleanup("marketing,praise")
    )
    assert database.read_bytes() == before
    assert summary.kept == 2
    assert dict(summary.dropped) == {"no_description": 1}
    assert summary.detail == {"several_sources": 1, "not_selected": 0}
    payload = (tmp_path / "pack" / "description" / "cases.json").read_text("utf-8")
    document = json.loads(payload)
    assert document["preferences"] == {
        "remove_marketing": True,
        "remove_praise": True,
        "remove_sales_boasts": False,
    }
    assert sorted(len(case["descriptions"]) for case in document["cases"]) == [1, 2]
    assert all(report_id not in payload for report_id in report_ids)
    assert f"item-a-{CANARY}" not in payload


def test_cleanup_choices_are_closed() -> None:
    assert qp.parse_cleanup("") == DescriptionPreferences(
        remove_marketing=False, remove_sales_boasts=False, remove_praise=False
    )
    with pytest.raises(qp.PackRefused):
        qp.parse_cleanup("marketing,blurbs")


# ------------------------------------------------------------ term matching


@pytest.mark.parametrize(
    ("term", "text", "present"),
    [
        ("art", "A party at the gallery.", False),
        ("art", "Art, and more art.", True),
        ("keeper's", "The keeper’s light.", True),
        ("well-known", "A well—known  tale.", True),
        ("CAFE", "the café", False),
        ("café", "the café", True),
        ("lighthouse keeper", "lighthouse\n keeper", True),
    ],
    ids=[
        "inside_word",
        "whole_word",
        "curly_quote",
        "dash_and_space",
        "accent_differs",
        "nfkc",
        "whitespace_run",
    ],
)
def test_terms_match_whole_words_after_normalising(
    term: str, text: str, present: bool
) -> None:
    assert qp.term_present(term, text) is present


# --------------------------------------------------------- full pack flow


@pytest.fixture
def pack(
    october_covers: dict[str, Any], october_picks: dict[str, Any], tmp_path: Path
) -> Path:
    target = tmp_path / "pack"
    _build_covers(october_covers, target)
    qp.build_taste(october_picks["cases"], october_picks["previews"], target, 1)
    database = tmp_path / "application.sqlite3"
    _description_store(database)
    qp.build_descriptions(database, target, 50, DescriptionPreferences())
    return target


def _cover_sheet_answers(pack: Path, *, code: str | None = None) -> dict[str, Any]:
    section = qp.read_cover_section(pack)
    assert section is not None
    return {
        "schema_version": qp.COVER_SHEET_SCHEMA,
        "pack_code": code or qp._pack_code(pack, "cover/cases.json"),
        "answers": {
            case: {reference: dict(ANSWERS) for reference in references}
            for case, references in section.references.items()
        },
    }


def _description_sheet_answers(pack: Path) -> dict[str, Any]:
    section = qp.read_description_section(pack)
    assert section is not None
    answers = {}
    for case, descriptions in section.cases.items():
        keep = ["lighthouse"] if "lighthouse" in descriptions[0] else ["party"]
        remove = ["bestselling sensation"] if len(descriptions) == 2 else []
        answers[case] = {"disposition": "ready", "keep": keep, "remove": remove}
    return {
        "schema_version": qp.DESCRIPTION_SHEET_SCHEMA,
        "pack_code": qp._pack_code(pack, "description/cases.json"),
        "answers": answers,
    }


def test_pack_folders_and_files_are_owner_only(pack: Path) -> None:
    qp.label_covers(pack)
    assert stat.S_IMODE(pack.stat().st_mode) == 0o700
    for path in pack.rglob("*"):
        expected = 0o700 if path.is_dir() else 0o600
        assert stat.S_IMODE(path.stat().st_mode) == expected, path


def test_building_into_an_existing_section_is_refused(
    pack: Path, october_covers: dict[str, Any]
) -> None:
    with pytest.raises(qp.PackRefused, match="already exists"):
        _build_covers(october_covers, pack)


def test_no_source_identifier_reaches_the_pack_or_sheets(pack: Path) -> None:
    qp.label_covers(pack)
    qp.label_descriptions(pack)
    for path in pack.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".html"):
            text = path.read_text("utf-8")
            # Descriptions carry the canary as invented book text for the
            # owner to mark; no identifier or note does.
            assert f"{CANARY}-" not in text, path
            assert f"item-a-{CANARY}" not in text


def test_cover_sheet_is_offline_and_prefilled(pack: Path) -> None:
    page = qp.label_covers(pack).read_text("utf-8")
    assert "Content-Security-Policy" in page and "default-src 'none'" in page
    assert "http://" not in page and "https://" not in page
    assert "<title>Check cover answers</title>" in page
    assert "Answers from your earlier flags are filled in." in page
    assert page.count(">Flagged earlier</span>") == 1
    assert '"designed_placeholder"' in page
    assert page.count('class="cover"') == 4
    assert "../previews/" in page
    # Each preview's size is fixed, so a jump does not land past the image.
    assert page.count('width="1" height="1"') == 4
    # Checked follows the questions it confirms.
    first = page.index('id="cover-1"')
    assert page.index("Series styling", first) < page.index('class="check"', first)
    assert '<span id="keeping">Your answers save in this browser' in page
    assert qp.NOT_KEEPING in page
    assert 'id="load-file"' in page and 'type="file"' in page
    # The storage warning shows once, in its own line; a load still reports.
    assert "say(NOT_KEEPING)" not in page and ": NOT_KEEPING" not in page
    assert 'say("Loaded the answers in " + file.name + ".")' in page
    assert "Choose one " in page and "that Save answers downloaded here." in page


def test_description_sheet_is_offline_and_escapes_text(pack: Path) -> None:
    page = qp.label_descriptions(pack).read_text("utf-8")
    assert "default-src 'none'" in page
    assert "http://" not in page and "https://" not in page
    assert "<title>Mark descriptions</title>" in page
    assert "Cleanup: remove marketing, sales boasts and praise" in page
    assert page.count("<article") == 2
    assert "<dance>" not in page and "&lt;dance&gt; &amp; more" in page
    assert "Ready to write" in page and "Needs you" in page


def test_embedded_sheet_data_holds_no_markup_opening() -> None:
    """Neither "</script" nor "<!--<script" can end or hold open the sheet's
    script element; the data still reads back as written."""
    value = {"text": ["</script><script>alert(1)</script>", "<!--<script>"]}

    embedded = qp._script_json(value)

    assert "<" not in embedded
    assert json.loads(embedded) == value


def test_sheet_questions_cover_the_revised_taxonomy() -> None:
    assert tuple(qp.QUESTION_LABELS) == qp.QUESTIONS
    for name, (_legend, options) in qp.QUESTION_LABELS.items():
        assert len(options) == len(qp.REVISED_VALUES[name])
        assert options[-1] == "Can't tell"


def test_cleanup_line_names_the_choices() -> None:
    assert qp.cleanup_line(DescriptionPreferences(remove_sales_boasts=False)) == (
        "Cleanup: remove marketing and praise"
    )
    assert qp.cleanup_line(
        DescriptionPreferences(
            remove_marketing=False, remove_sales_boasts=False, remove_praise=False
        )
    ) == ("Cleanup: none")


def test_cover_import_writes_frozen_answers(pack: Path, tmp_path: Path) -> None:
    sheet = _cover_sheet_answers(pack)
    first = sorted(sheet["answers"])[0]
    sheet["answers"] = {first: sheet["answers"][first]}
    file = _write(tmp_path / "cover-answers.json", sheet)
    assert qp.import_cover_answers(pack, file) == (2, 4)
    stored = json.loads((pack / "cover" / "answers.json").read_bytes())
    assert stored == {
        "answers": sheet["answers"],
        "schema_version": qp.COVER_ANSWERS_SCHEMA,
        "taxonomy_reference": REVISED_CONTRACT.taxonomy_reference,
    }


def _edit_unknown_case(sheet: dict[str, Any]) -> None:
    sheet["answers"]["cover-99"] = next(iter(sheet["answers"].values()))


def _edit_missing_answer(sheet: dict[str, Any]) -> None:
    images = next(iter(sheet["answers"].values()))
    del next(iter(images.values()))["composition"]


def _edit_unknown_value(sheet: dict[str, Any]) -> None:
    images = next(iter(sheet["answers"].values()))
    next(iter(images.values()))["composition"] = "cluttered"


def _edit_unknown_cover(sheet: dict[str, Any]) -> None:
    images = next(iter(sheet["answers"].values()))
    images["cover_ref_" + "0" * 64] = dict(ANSWERS)


@pytest.mark.parametrize(
    "edit",
    [
        _edit_unknown_case,
        _edit_missing_answer,
        _edit_unknown_value,
        _edit_unknown_cover,
    ],
    ids=["unknown_case", "missing_answer", "unknown_value", "unknown_cover"],
)
def test_cover_import_refuses_an_edited_file(
    pack: Path, tmp_path: Path, edit: Any
) -> None:
    sheet = _cover_sheet_answers(pack)
    edit(sheet)
    with pytest.raises(qp.PackRefused, match="changed since the sheet saved it"):
        qp.import_cover_answers(pack, _write(tmp_path / "a.json", sheet))
    assert not (pack / "cover" / "answers.json").exists()


def test_cover_import_refuses_another_packs_answers(pack: Path, tmp_path: Path) -> None:
    sheet = _cover_sheet_answers(pack, code="0123456789abcdef")
    with pytest.raises(qp.PackRefused, match="belong to another pack"):
        qp.import_cover_answers(pack, _write(tmp_path / "a.json", sheet))


def test_description_import_writes_frozen_answers(pack: Path, tmp_path: Path) -> None:
    sheet = _description_sheet_answers(pack)
    assert qp.import_description_answers(pack, _write(tmp_path / "d.json", sheet)) == (
        2,
        2,
    )
    stored = json.loads((pack / "description" / "answers.json").read_bytes())
    assert stored == {"answers": sheet["answers"]}


@pytest.mark.parametrize(
    ("keep", "remove", "message"),
    [
        (["harbour"], [], "is not in that description"),
        (["art"], [], "is not in that description"),
        (["lighthouse"], ["Lighthouse"], "is marked twice in description {number}"),
        (["keeper\u2019s light"], ["Keeper's  light"], "is marked twice"),
        ([f"lighthouse{index}" for index in range(21)], [], "changed since"),
        (["l"], [], "changed since the sheet saved it"),
    ],
    ids=[
        "not_in_sources",
        "inside_a_word",
        "in_both_lists",
        "in_both_lists_after_folding",
        "too_many",
        "too_short",
    ],
)
def test_description_import_refuses_unusable_terms(
    pack: Path, tmp_path: Path, keep: list[str], remove: list[str], message: str
) -> None:
    sheet = _description_sheet_answers(pack)
    case = _lighthouse_case(pack)
    sheet["answers"][case] = {"disposition": "either", "keep": keep, "remove": remove}
    # Cases are in id order, and an id moves with the report schema.
    section = qp.read_description_section(pack)
    assert section is not None
    number = list(section.cases).index(case) + 1
    with pytest.raises(qp.PackRefused, match=message.format(number=number)):
        qp.import_description_answers(pack, _write(tmp_path / "d.json", sheet))


def _lighthouse_case(pack: Path) -> str:
    section = qp.read_description_section(pack)
    assert section is not None
    return next(
        case
        for case, descriptions in section.cases.items()
        if "lighthouse" in descriptions[0]
    )


def test_description_import_drops_a_repeat_within_one_list(
    pack: Path, tmp_path: Path
) -> None:
    sheet = _description_sheet_answers(pack)
    case = _lighthouse_case(pack)
    sheet["answers"][case]["keep"] = [
        "keeper\u2019s light",
        "Keeper's  light",
        "KEEPER\u2019S LIGHT",
    ]
    qp.import_description_answers(pack, _write(tmp_path / "d.json", sheet))
    stored = json.loads((pack / "description" / "answers.json").read_bytes())
    assert stored["answers"][case]["keep"] == ["keeper\u2019s light"]


def _answer_everything(pack: Path, tmp_path: Path) -> None:
    qp.import_cover_answers(
        pack, _write(tmp_path / "c.json", _cover_sheet_answers(pack))
    )
    qp.import_description_answers(
        pack, _write(tmp_path / "d.json", _description_sheet_answers(pack))
    )


def test_seal_refuses_missing_answers(pack: Path) -> None:
    with pytest.raises(qp.PackRefused, match="^2 cover cases have no answers yet"):
        qp.seal(pack)


def test_seal_binds_every_file_and_its_digest_is_stable(
    pack: Path, tmp_path: Path
) -> None:
    _answer_everything(pack, tmp_path)
    qp.label_covers(pack)
    first = qp.seal(pack)
    assert first["counts"] == {
        "calibration": 1,
        "cover_cases": 2,
        "cover_images": 4,
        "description_cases": 2,
        "held_out": 2,
    }
    assert not any(name.startswith("labelling/") for name in first["files"])
    assert "cover/answers.json" in first["files"]
    # Sheets are never sealed: regenerating one changes nothing.
    qp.label_descriptions(pack)
    second = qp.seal(pack)
    assert second["pack_sha256"] == first["pack_sha256"]
    assert qp.verify(pack) == second
    assert qp.pack_line(second) == (
        "Pack: 2 cover cases, 2 description cases, 1 calibration pick and "
        f"2 held-out picks. Digest {second['pack_sha256'][:12]}."
    )


def test_one_changed_byte_is_refused(pack: Path, tmp_path: Path) -> None:
    _answer_everything(pack, tmp_path)
    document = qp.seal(pack)
    preview = next(name for name in document["files"] if name.startswith("previews/"))
    path = pack / preview
    payload = bytearray(path.read_bytes())
    payload[-1] ^= 1
    path.write_bytes(bytes(payload))
    with pytest.raises(qp.PackRefused, match="changed after it was sealed"):
        qp.verify(pack)


def test_unsealed_pack_is_refused(pack: Path) -> None:
    with pytest.raises(qp.PackRefused, match="not sealed"):
        qp.verify(pack)


def test_non_canonical_preview_is_refused_at_seal(pack: Path, tmp_path: Path) -> None:
    _answer_everything(pack, tmp_path)
    output = io.BytesIO()
    Image.new("RGBA", (4, 6), (1, 2, 3, 255)).save(output, "PNG", compress_level=0)
    loose = output.getvalue()
    (pack / "previews" / f"{_digest(loose)}.png").write_bytes(loose)
    taste_path = pack / "taste" / "set.json"
    taste = json.loads(taste_path.read_bytes())
    taste["held_out"][0]["images"][1]["sha256"] = _digest(loose)
    taste_path.write_text(canonical_json(taste), encoding="utf-8")
    with pytest.raises(qp.PackRefused, match="taste cases no longer pass"):
        qp.seal(pack)


def test_verify_refuses_a_part_added_after_the_seal(
    october_covers: dict[str, Any], october_picks: dict[str, Any], tmp_path: Path
) -> None:
    target = tmp_path / "pack"
    qp.build_taste(october_picks["cases"], october_picks["previews"], target, 1)
    assert qp.seal(target)["counts"]["cover_cases"] == 0
    _build_covers(october_covers, target)
    with pytest.raises(qp.PackRefused, match="changed after it was sealed"):
        qp.verify(target)


def test_verify_refuses_a_seal_that_binds_nothing(pack: Path, tmp_path: Path) -> None:
    _answer_everything(pack, tmp_path)
    document = qp.seal(pack)
    document["files"] = {}
    document["pack_sha256"] = qp.pack_digest({})
    (pack / "pack.json").write_text(canonical_json(document), encoding="utf-8")
    with pytest.raises(qp.PackRefused, match="changed after it was sealed"):
        qp.verify(pack)


def test_out_must_be_empty_or_a_pack(
    october_covers: dict[str, Any], tmp_path: Path
) -> None:
    other = tmp_path / "desktop"
    other.mkdir(mode=0o755)
    (other / "notes.txt").write_text("invented", encoding="utf-8")
    with pytest.raises(qp.PackRefused, match="is not empty and is not a pack"):
        _build_covers(october_covers, other)
    assert stat.S_IMODE(other.stat().st_mode) == 0o755
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _build_covers(october_covers, empty).kept == 2


def test_rare_flags_honour_the_adjudication() -> None:
    assert qp._rare(50, {"r": {"flags": ["m"], "excluded": []}})
    assert not qp._rare(50, {"r": {"flags": ["m"], "excluded": ["m"]}})
    assert not qp._rare(50, {"r": {"flags": ["g", "t"], "excluded": ["t"]}})


def test_seal_refuses_a_folder_that_is_not_a_pack(tmp_path: Path) -> None:
    with pytest.raises(qp.PackRefused, match="is not a pack"):
        qp.seal(tmp_path)


# -------------------------------------------------------------------- CLI


def test_command_line_builds_labels_imports_and_seals(
    october_covers: dict[str, Any], october_picks: dict[str, Any], tmp_path: Path
) -> None:
    target = tmp_path / "pack"
    out = io.StringIO()
    cli.main(
        [
            "pack",
            "covers",
            "--packets",
            str(october_covers["packets"]),
            "--previews",
            str(october_covers["previews"]),
            "--labels",
            str(october_covers["labels"]),
            "--out",
            str(target),
            "--cases",
            "1",
        ],
        out=out,
    )
    cli.main(
        [
            "pack",
            "taste",
            "--cases",
            str(october_picks["cases"]),
            "--previews",
            str(october_picks["previews"]),
            "--out",
            str(target),
            "--calibration",
            "1",
        ],
        out=out,
    )
    cli.main(["label", "covers", "--pack", str(target)], out=out)
    sheet = _write(tmp_path / "cover-answers.json", _cover_sheet_answers(target))
    cli.main(
        ["answers", "covers", "--pack", str(target), "--file", str(sheet)], out=out
    )
    assert cli.main(["pack", "seal", "--pack", str(target)], out=out) == 0
    lines = out.getvalue().splitlines()
    assert lines[:3] == [
        "Kept 1 cover case with 2 covers to check.",
        "Left out: 1 missing a preview, 1 refused by the cover packet check.",
        "1 more could be used. Raise --cases to include them.",
    ]
    assert lines[3:5] == [
        "Kept 1 calibration pick and 2 held-out picks.",
        "Left out: 1 missing a preview, 1 with no other art to suggest.",
    ]
    assert lines[5] == f"Labelling sheet: {target / 'labelling' / 'covers.html'}"
    assert lines[6] == "Saved answers for 2 of 2 covers."
    assert lines[7].startswith("Pack: 1 cover case, 0 description cases, ")


def test_command_line_refuses_a_missing_section(tmp_path: Path) -> None:
    (tmp_path / "pack").mkdir()
    with pytest.raises(qp.PackRefused, match="no description cases"):
        cli.main(["label", "descriptions", "--pack", str(tmp_path / "pack")])
