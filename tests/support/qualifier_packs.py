"""A labelled pack to qualify reviewer models with."""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from scripts import qualifier_pack as qp

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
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
from tests.support.proposal_evidence import _target_work_candidate, _target_work_report

CANARY = "Quillwort-Vantablack"


ANSWERS = {name: values[0] for name, values in qp.REVISED_VALUES.items()}


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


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


def _answer_everything(pack: Path, tmp_path: Path) -> None:
    qp.import_cover_answers(
        pack, _write(tmp_path / "c.json", _cover_sheet_answers(pack))
    )
    qp.import_description_answers(
        pack, _write(tmp_path / "d.json", _description_sheet_answers(pack))
    )
