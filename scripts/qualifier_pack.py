"""Build, label and seal a private model qualification pack.

A workbench instrument, deliberately not part of the installed product. The
owner runs it on his own machine with paths he passes; it sends nothing to any
model and opens every input read-only. ``scripts/model_qualifier.py`` is its
command line; ``docs/operations/model-qualifier.md`` is the guide.

A pack is one owner-private folder (mode 700, files 600):

    pack.json                  written by seal; absent until sealed
    previews/<sha256>.png      canonical RGBA PNG transports, content-addressed
    cover/cases.json           cover observation inputs
    cover/prefill.json         answers carried from earlier flags (labelling aid)
    cover/answers.json         the owner's frozen cover answers
    description/cases.json     description inputs and cleanup choices
    description/answers.json   the owner's frozen description answers
    taste/set.json             calibration decisions and held-out cases
    taste/answers.json         the owner's picked art per held-out case
    labelling/                 generated sheets; never sealed

Every JSON file is canonical JSON. Every case and image is re-admitted by the
product's own checks when it is built and again when the pack is sealed.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import stat
import subprocess
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_shadow_preview_repository,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
    unique_json_object,
)
from mechanical_librarian.application.cover_observation import (
    REVISED_CONTRACT,
    REVISED_TAXONOMY,
)
from mechanical_librarian.application.cover_packet_semantics import (
    bind_cover_packet,
    read_cover_packet_document,
    validate_cover_preview,
)
from mechanical_librarian.application.cover_taste_contract import (
    admit_taste_build_request,
)
from mechanical_librarian.application.cover_taste_inputs import (
    TasteCandidateSource,
    TasteDecisionSource,
    assemble_taste_inputs,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.cover_rules import (
    COVER_FLOOR_SHORT_EDGE,
    SQUARE_MAX_ASPECT,
    SQUARE_MIN_ASPECT,
)
from mechanical_librarian.domain.cover_taste import (
    TASTE_JUDGE_MAX_ALTERNATIVES,
    TASTE_MAX_IMAGES,
    TASTE_MIN_ARTS,
    TASTE_PREVIEWS_PER_DECISION,
)
from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceInput,
    DescriptionPreferences,
)
from mechanical_librarian.domain.metadata_report import MetadataReport

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import database_copy
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import database_copy  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

PACK_SCHEMA = "model-qualifier-pack-v1"
COVER_CASES_SCHEMA = "model-qualifier-cover-cases-v1"
COVER_PREFILL_SCHEMA = "model-qualifier-cover-prefill-v1"
COVER_ANSWERS_SCHEMA = "model-qualifier-cover-answers-v1"
DESCRIPTION_CASES_SCHEMA = "model-qualifier-description-cases-v1"
# What the labelling sheets download; import turns them into the answers files.
COVER_SHEET_SCHEMA = "model-qualifier-cover-sheet-v1"
DESCRIPTION_SHEET_SCHEMA = "model-qualifier-description-sheet-v1"

DEFAULT_COVER_CASES = 60
DEFAULT_DESCRIPTION_CASES = 50
MAX_CASES = 500
# The product's first build (TASTE_FIRST_BUILD_DECISIONS) fills its image cap
# at four previews a decision; a larger calibration would be truncated.
MAX_CALIBRATION = TASTE_MAX_IMAGES // TASTE_PREVIEWS_PER_DECISION
DEFAULT_CALIBRATION = MAX_CALIBRATION
CALIBRATION_SEED = "model-qualifier-calibration-v1"
MAX_INPUT_BYTES = 268_435_456
MAX_ANSWERS_BYTES = 16_777_216
MAX_TERMS = 20
MIN_TERM_CHARACTERS = 2
MAX_TERM_CHARACTERS = 200

# Labelling-session conventions of the earlier flags (contract S3): `f` means
# visible format marking only from this presentation order, and `g` exists, so
# an unflagged image has no prominent promotion, only from the second.
FORMAT_FLAG_FROM_ORDER = 37
PROMOTION_FLAG_FROM_ORDER = 120
FLAGS = frozenset("pnftqlmcug")
# The question each flag speaks to; an excluded flag drops that prefill.
_FLAG_QUESTION = {
    "p": "cover_image_kind",
    "g": "promotional_text",
    "t": "promotional_text",
    "m": "tie_in",
    "l": "non_english_text",
    "c": "composition",
    "f": "format_branding",
}

REVISED_VALUES: dict[str, tuple[str, ...]] = {
    name: tuple(value for value, _meaning in values)
    for name, values in REVISED_TAXONOMY
}
QUESTIONS = tuple(REVISED_VALUES)

CLEANUP_CHOICES = {
    "marketing": "remove_marketing",
    "sales": "remove_sales_boasts",
    "praise": "remove_praise",
}
Disposition = Literal["ready", "needs_review", "either"]
DISPOSITIONS: tuple[str, ...] = ("ready", "needs_review", "either")


class PackRefused(Exception):
    """A refusal the owner reads: what is wrong and what to do."""


_EDITED_ANSWERS = (
    "The answers file has been changed since the sheet saved it. Save the "
    "answers again from the sheet."
)
_CHANGED = (
    "The pack changed after it was sealed. Seal it again. Runs made before will "
    "not match it."
)


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _not_a_pack(pack: Path) -> PackRefused:
    return PackRefused(
        f"{pack} is not a pack. Pass the folder given to pack covers, pack taste "
        "or pack descriptions."
    )


def _found_nothing(kind: str) -> PackRefused:
    return PackRefused(
        f"The pack builder found no {kind} it could use in that file. Check the path."
    )


# ---------------------------------------------------------------- files


def _read_json_input(path: Path, maximum: int = MAX_INPUT_BYTES) -> Any:
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise ValueError
        return json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
    except (OSError, ValueError, UnicodeError, RecursionError) as error:
        raise PackRefused(f"{path} could not be read. Check the path.") from error


def _write_new(path: Path, payload: bytes) -> None:
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _replace(path: Path, payload: bytes) -> None:
    """Write a whole file in place of any earlier one, never half of it."""
    temporary = path.with_name(path.name + ".partial")
    temporary.unlink(missing_ok=True)
    _write_new(temporary, payload)
    os.replace(temporary, path)


def _write_json(path: Path, value: object) -> None:
    _write_new(path, canonical_json(value).encode("utf-8"))


# What an existing --out folder may hold: a pack's own entries, and the file
# Finder leaves in any folder it shows.
_PACK_ENTRIES = frozenset(
    {"cover", "description", "taste", "previews", "labelling", "pack.json", ".DS_Store"}
)
PARTS: dict[str, tuple[str, ...]] = {
    "cover": ("cover/answers.json", "cover/cases.json", "cover/prefill.json"),
    "description": ("description/answers.json", "description/cases.json"),
    "taste": ("taste/answers.json", "taste/set.json"),
}


def _private_folder(path: Path) -> None:
    """Create an owner-only folder, or accept an empty or existing pack folder."""
    if path.is_symlink():
        raise _not_a_pack(path)
    if path.exists():
        if not path.is_dir() or {entry.name for entry in path.iterdir()} - (
            _PACK_ENTRIES
        ):
            raise PackRefused(
                f"{path} is not empty and is not a pack. Pass a new folder or a "
                "pack folder."
            )
        path.chmod(0o700)
        return
    try:
        path.mkdir(mode=0o700, parents=False)
    except FileNotFoundError as error:
        raise PackRefused(f"The folder above {path} does not exist.") from error
    path.chmod(0o700)


def _new_section(pack: Path, name: str) -> Path:
    _private_folder(pack)
    section = pack / name
    if section.exists() or section.is_symlink():
        raise PackRefused(f"{section} already exists. Build into a new pack folder.")
    section.mkdir(mode=0o700)
    section.chmod(0o700)
    return section


def _store_preview(pack: Path, payload: bytes) -> str:
    folder = pack / "previews"
    if not folder.exists():
        folder.mkdir(mode=0o700)
        folder.chmod(0o700)
    digest = _digest(payload)
    target = folder / f"{digest}.png"
    if not target.exists():
        _write_new(target, payload)
    return digest


def _pack_json(pack: Path, relative: str) -> Any:
    """A pack file, which must be canonical JSON."""
    path = pack / relative
    if path.is_symlink() or not path.is_file():
        raise _not_a_pack(pack)
    payload = path.read_bytes()
    try:
        value = json.loads(payload, object_pairs_hook=unique_json_object)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise _not_a_pack(pack) from error
    if canonical_json(value).encode("utf-8") != payload:
        raise _not_a_pack(pack)
    return value


def _pack_code(pack: Path, relative: str) -> str:
    """Binds a labelling sheet to the cases it was written for."""
    return _digest((pack / relative).read_bytes())[:16]


def _read_preview(previews: Path, digest: str) -> bytes | None:
    """A canonical transport preview named by its digest, or None."""
    path = previews / f"{digest}.png"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        payload = path.read_bytes()
        if _digest(payload) != digest:
            return None
        validate_cover_preview(payload)
    except (OSError, ValueError):
        return None
    return payload


def _source_head() -> str | None:
    try:
        head = subprocess.run(
            [
                "git",
                "-C",
                str(Path(__file__).resolve().parents[1]),
                "rev-parse",
                "HEAD",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return head if re.fullmatch(r"[0-9a-f]{40}", head) else None


# ------------------------------------------------------- term matching (S5)

_QUOTES = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "′": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "″": '"',
    }
)
_DASHES = re.compile(r"[‐-―−⸺⸻﹘﹣－]")
_WHITESPACE = re.compile(r"\s+")


def normalise_text(text: str) -> str:
    """NFKC, casefold, straight quotes, one dash, one space (contract S5)."""
    folded = unicodedata.normalize("NFKC", text).casefold().translate(_QUOTES)
    return _WHITESPACE.sub(" ", _DASHES.sub("-", folded)).strip()


def term_present(term: str, text: str) -> bool:
    """Whether the term occurs with no letter or digit directly beside it."""
    needle, haystack = normalise_text(term), normalise_text(text)
    if not needle:
        return False
    start = haystack.find(needle)
    while start >= 0:
        end = start + len(needle)
        before = haystack[start - 1] if start else " "
        after = haystack[end] if end < len(haystack) else " "
        if not before.isalnum() and not after.isalnum():
            return True
        start = haystack.find(needle, start + 1)
    return False


# ------------------------------------------------------------ build summary


@dataclass
class BuildSummary:
    kept: int = 0
    dropped: Counter[str] = field(default_factory=Counter)
    detail: dict[str, int] = field(default_factory=dict)


# ------------------------------------------------------------- taste (S2.2)


def _square(width: int, height: int) -> bool:
    return SQUARE_MIN_ASPECT <= height / width <= SQUARE_MAX_ASPECT


def wrong_shape(medium: str, width: int, height: int, square_exists: bool) -> bool:
    """The product's shape rule on an original's size (`cover_rules`)."""
    if medium == "ebook":
        return _square(width, height)
    return square_exists and height / width > SQUARE_MAX_ASPECT


def _taste_case(value: object) -> dict[str, Any] | None:
    """One October selection case, checked for the fields the pack reads."""
    if (
        type(value) is not dict
        or type(value.get("case_id")) is not str
        or value.get("medium") not in ("ebook", "audiobook")
        or type(value.get("images")) is not list
        or not value["images"]
    ):
        return None
    for image in value["images"]:
        if (
            type(image) is not dict
            or type(image.get("position")) is not int
            or type(image.get("current")) is not bool
            or type(image.get("picked")) is not bool
            or type(image.get("width")) is not int
            or type(image.get("height")) is not int
            or not 1 <= image["width"] <= 65_535
            or not 1 <= image["height"] <= 65_535
            or type(image.get("transport_sha256")) is not str
            or type(image.get("art")) not in (int, str)
        ):
            return None
    images = value["images"]
    if (
        sum(image["picked"] for image in images) != 1
        or sum(image["current"] for image in images) > 1
        or len({image["position"] for image in images}) != len(images)
    ):
        return None
    return cast("dict[str, Any]", value)


def _letters(images: list[dict[str, Any]]) -> dict[object, str] | None:
    letters: dict[object, str] = {}
    for image in images:
        letters.setdefault(image["art"], chr(ord("A") + len(letters)))
    return letters if len(letters) <= 26 else None


def _judge_set(
    images: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """What `judge_candidates` sends: the current image, one per other art."""
    current = next((image for image in images if image["current"]), None)
    largest: dict[str, dict[str, Any]] = {}
    for image in images:
        if current is not None and image["art"] == current["art"]:
            continue
        best = largest.get(image["art"])
        if best is None or image["width"] * image["height"] > (
            best["width"] * best["height"]
        ):
            largest[image["art"]] = image
    alternatives = sorted(largest.values(), key=lambda image: image["position"])[
        :TASTE_JUDGE_MAX_ALTERNATIVES
    ]
    if len(alternatives) < (1 if current is not None else 2):
        return None
    return ([] if current is None else [current]) + alternatives


def decision_source(decision: Mapping[str, Any]) -> TasteDecisionSource:
    """A stored calibration decision as the product's build input."""
    name = decision["decision"]
    return TasteDecisionSource(
        selection_id=name,
        medium=decision["medium"],
        chosen_reference=f"{name}-{decision['chosen']}",
        candidates=tuple(
            TasteCandidateSource(
                reference=f"{name}-{index}",
                preview_sha256=image["sha256"],
                transport_sha256=image["sha256"],
                width=image["width"],
                height=image["height"],
                current=image["current"],
                rank=None,
                ordinal=index,
                wrong_shape=image["wrong_shape"],
                art=image["art"],
            )
            for index, image in enumerate(decision["images"])
        ),
    )


def calibration_admitted(
    calibration: Sequence[Mapping[str, Any]], read: Callable[[str], bytes]
) -> bool:
    """Whether the product's build input keeps every calibration decision."""
    try:
        built = assemble_taste_inputs(
            [decision_source(decision) for decision in calibration],
            read,
            kept=(),
            left_out=(),
            nonce=bytes(32),
        )
        if built is None:
            return False
        admit_taste_build_request(built.packet_document, built.images)
    except (KeyError, TypeError, ValueError):
        return False
    return (
        built.record["dropped"] == 0
        and built.record["included"] == len(calibration)
        and built.record["truncated"] is False
    )


def _pack_reader(pack: Path) -> Callable[[str], bytes]:
    def read(digest: str) -> bytes:
        return (pack / "previews" / f"{digest}.png").read_bytes()

    return read


def build_taste(
    cases_file: Path, previews: Path, out: Path, calibration: int
) -> BuildSummary:
    """Calibration decisions and held-out judge sets from the October picks."""
    if not 1 <= calibration <= MAX_CALIBRATION:
        raise PackRefused(f"--calibration must be between 1 and {MAX_CALIBRATION}.")
    document = _read_json_input(cases_file)
    raw = document.get("cases") if type(document) is dict else None
    if type(raw) is not list:
        raise _found_nothing("pick cases")
    summary = BuildSummary()
    complete: list[tuple[dict[str, Any], dict[object, str], dict[str, bytes]]] = []
    for value in raw:
        case = _taste_case(value)
        letters = None if case is None else _letters(case["images"])
        if case is None or letters is None:
            summary.dropped["unreadable"] += 1
            continue
        found = {
            image["transport_sha256"]: _read_preview(
                previews, image["transport_sha256"]
            )
            for image in case["images"]
        }
        if any(payload is None for payload in found.values()):
            summary.dropped["missing_preview"] += 1
            continue
        complete.append((case, letters, cast("dict[str, bytes]", found)))
    if not complete:
        raise _found_nothing("pick cases")
    order = sorted(
        complete,
        key=lambda item: _digest(f"{CALIBRATION_SEED}|{item[0]['case_id']}".encode()),
    )
    chosen = [item for item in order if len(item[1]) >= TASTE_MIN_ARTS][:calibration]
    decisions: list[dict[str, Any]] = []
    held_out: list[dict[str, Any]] = []
    answers: dict[str, dict[str, str]] = {}
    previews_kept: dict[str, bytes] = {}
    for case, letters, payloads in order:
        images = sorted(case["images"], key=lambda image: image["position"])
        if any(case is item[0] for item in chosen):
            decisions.append(_calibration_decision(case, images, letters, decisions))
            previews_kept.update(payloads)
            continue
        judged = _judge_set(images)
        picked = next(image for image in images if image["picked"])
        if judged is None:
            summary.dropped["no_other_art"] += 1
            continue
        if picked["art"] not in {image["art"] for image in judged}:
            summary.dropped["pick_beyond_cap"] += 1
            continue
        name = f"held-{len(held_out) + 1:02d}"
        held_out.append(
            {
                "case": name,
                "medium": case["medium"],
                "images": [_taste_image(image, letters) for image in judged],
            }
        )
        answers[name] = {"art": letters[picked["art"]]}
        previews_kept.update(
            (image["transport_sha256"], payloads[image["transport_sha256"]])
            for image in judged
        )
    if not decisions or not calibration_admitted(decisions, previews_kept.__getitem__):
        raise PackRefused(
            "The product's taste build would not take these calibration picks. "
            "Check the selection case file."
        )
    taste = _new_section(out, "taste")
    for payload in previews_kept.values():
        _store_preview(out, payload)
    _write_json(taste / "set.json", {"calibration": decisions, "held_out": held_out})
    _write_json(taste / "answers.json", {"answers": answers})
    summary.kept = len(decisions) + len(held_out)
    summary.detail = {"calibration": len(decisions), "held_out": len(held_out)}
    return summary


def _taste_image(
    image: Mapping[str, Any], letters: Mapping[object, str]
) -> dict[str, Any]:
    return {
        "art": letters[image["art"]],
        "current": image["current"],
        "height": image["height"],
        "sha256": image["transport_sha256"],
        "width": image["width"],
    }


def _calibration_decision(
    case: Mapping[str, Any],
    images: list[dict[str, Any]],
    letters: Mapping[object, str],
    decisions: Sequence[object],
) -> dict[str, Any]:
    square_exists = any(
        _square(image["width"], image["height"])
        and min(image["width"], image["height"]) >= COVER_FLOOR_SHORT_EDGE
        for image in images
    )
    return {
        "decision": f"cal-{len(decisions) + 1:02d}",
        "medium": case["medium"],
        "chosen": next(index for index, image in enumerate(images) if image["picked"]),
        "images": [
            {
                **_taste_image(image, letters),
                "wrong_shape": wrong_shape(
                    case["medium"], image["width"], image["height"], square_exists
                ),
            }
            for image in images
        ],
    }


# ------------------------------------------------------- covers (S2.1, S3)


def prefill_image(
    flags: Sequence[str], order: int, medium: str, excluded: Sequence[str]
) -> dict[str, Any] | None:
    """The answers an image's earlier flags carry (contract S3 table).

    Returns ``{"values": {question: value}, "flagged": [question]}``, or None
    when the image was marked unsure. A flag the adjudication excluded
    carries nothing for its question.
    """
    given = set(flags)
    if "u" in given:
        return None
    values: dict[str, str] = {}
    flagged: list[str] = []
    if not given:
        values.update(
            cover_image_kind="front_cover", tie_in="absent", non_english_text="none"
        )
        if order >= PROMOTION_FLAG_FROM_ORDER:
            values["promotional_text"] = "absent"
    if "p" in given:
        values["cover_image_kind"] = "designed_placeholder"
    if "g" in given:
        values["promotional_text"] = "prominent"
    elif "t" in given:
        values["promotional_text"] = "minor"
    if "m" in given:
        flagged.append("tie_in")
    if "l" in given:
        flagged.append("non_english_text")
    if "c" in given:
        values["composition"] = "busy"
    if "f" in given and order >= FORMAT_FLAG_FROM_ORDER:
        values["format_branding"] = "audiobook" if medium == "ebook" else "text_edition"
    dropped = {_FLAG_QUESTION[flag] for flag in excluded if flag in _FLAG_QUESTION}
    return {
        "flagged": sorted(question for question in flagged if question not in dropped),
        "values": {
            question: value
            for question, value in sorted(values.items())
            if question not in dropped
        },
    }


def _case_labels(value: object) -> tuple[int, dict[str, dict[str, Any]]] | None:
    """One labels entry in the workbench or adjudication overlay shape."""
    if (
        type(value) is not dict
        or type(value.get("order")) is not int
        or type(value.get("images")) is not dict
    ):
        return None
    images: dict[str, dict[str, Any]] = {}
    for reference, image in value["images"].items():
        flags = image.get("flags") if type(image) is dict else None
        excluded = image.get("excluded_dimensions", []) if type(image) is dict else None
        if (
            type(flags) is not list
            or any(type(flag) is not str or flag not in FLAGS for flag in flags)
            or type(excluded) is not list
            or any(type(flag) is not str for flag in excluded)
        ):
            return None
        images[reference] = {"flags": flags, "excluded": excluded}
    return value["order"], images


def _rare(order: int, images: Mapping[str, Mapping[str, Any]]) -> bool:
    for image in images.values():
        dropped = {_FLAG_QUESTION.get(flag) for flag in image["excluded"]} - {None}
        flags = {
            flag for flag in image["flags"] if _FLAG_QUESTION.get(flag) not in dropped
        }
        if flags & {"p", "m", "l", "g"} or (
            "f" in flags and order >= FORMAT_FLAG_FROM_ORDER
        ):
            return True
    return False


def build_covers(
    packets: Path, previews: Path, labels: Path, out: Path, cases: int
) -> BuildSummary:
    """Re-admitted bake-off packets, their previews and the flag prefill."""
    if not 1 <= cases <= MAX_CASES:
        raise PackRefused(f"--cases must be between 1 and {MAX_CASES}.")
    packet_document = _read_json_input(packets)
    labels_document = _read_json_input(labels)
    raw = packet_document.get("cases") if type(packet_document) is dict else None
    labelled = labels_document.get("labels") if type(labels_document) is dict else None
    if type(raw) is not list or type(labelled) is not dict:
        raise _found_nothing("cover cases")
    summary = BuildSummary()
    usable: list[tuple[bool, str, str, dict[str, Any], tuple[bytes, ...]]] = []
    for value in raw:
        if (
            type(value) is not dict
            or type(value.get("case_id")) is not str
            or value.get("medium") not in ("ebook", "audiobook")
            or type(value.get("packet_document")) is not str
        ):
            summary.dropped["unreadable"] += 1
            continue
        labels_entry = labelled.get(value["case_id"])
        parsed_labels = None if labels_entry is None else _case_labels(labels_entry)
        if labels_entry is not None and parsed_labels is None:
            summary.dropped["unreadable"] += 1
            continue
        admitted = _admit_packet(value["packet_document"], previews)
        if isinstance(admitted, str):
            summary.dropped[admitted] += 1
            continue
        packet, payloads = admitted
        prefill = _case_prefill(packet, value["medium"], parsed_labels)
        rare = parsed_labels is not None and _rare(*parsed_labels)
        usable.append(
            (rare, value["case_id"], value["packet_document"], prefill, payloads)
        )
    if not usable:
        raise _found_nothing("cover cases")
    usable.sort(key=lambda item: (not item[0], _digest(item[1].encode("utf-8"))))
    selected = usable[:cases]
    section = _new_section(out, "cover")
    stored_cases: list[dict[str, Any]] = []
    prefill_by_case: dict[str, dict[str, Any]] = {}
    for number, (_rare_case, _case_id, document, prefill, payloads) in enumerate(
        selected, 1
    ):
        name = f"cover-{number:02d}"
        packet = read_cover_packet_document(document)
        candidates = cast("list[dict[str, Any]]", packet["candidates"])
        for payload in payloads:
            _store_preview(out, payload)
        stored_cases.append(
            {
                "case": name,
                "packet_document": document,
                "images": [
                    {
                        "sha256": candidate["transport_sha256"],
                        "transport_reference": candidate["transport_reference"],
                    }
                    for candidate in candidates
                ],
            }
        )
        if prefill:
            prefill_by_case[name] = prefill
    _write_json(
        section / "cases.json",
        {"schema_version": COVER_CASES_SCHEMA, "cases": stored_cases},
    )
    _write_json(
        section / "prefill.json",
        {"schema_version": COVER_PREFILL_SCHEMA, "prefill": prefill_by_case},
    )
    summary.kept = len(selected)
    summary.detail = {
        "images": sum(len(item[4]) for item in selected),
        "not_selected": len(usable) - len(selected),
    }
    return summary


def _admit_packet(
    document: str, previews: Path
) -> tuple[dict[str, object], tuple[bytes, ...]] | str:
    """The packet and its payloads, or the reason the case is dropped."""
    try:
        packet = read_cover_packet_document(document)
    except ValueError:
        return "packet_refused"
    candidates = cast("list[dict[str, Any]]", packet["candidates"])
    payloads = []
    for candidate in candidates:
        payload = _read_preview(previews, candidate["transport_sha256"])
        if payload is None:
            return "missing_preview"
        payloads.append(payload)
    try:
        bind_cover_packet(
            document,
            tuple(
                (
                    candidate["transport_reference"],
                    candidate["transport_sha256"],
                    payload,
                )
                for candidate, payload in zip(candidates, payloads, strict=True)
            ),
        )
    except ValueError:
        return "packet_refused"
    return packet, tuple(payloads)


def _case_prefill(
    packet: Mapping[str, object],
    medium: str,
    labels: tuple[int, dict[str, dict[str, Any]]] | None,
) -> dict[str, Any]:
    if labels is None:
        return {}
    order, images = labels
    prefill: dict[str, Any] = {}
    for candidate in cast("list[dict[str, Any]]", packet["candidates"]):
        image = images.get(candidate["reference"])
        if image is None:
            continue
        carried = prefill_image(image["flags"], order, medium, image["excluded"])
        if carried is not None and (carried["values"] or carried["flagged"]):
            prefill[candidate["reference"]] = carried
    return prefill


# ------------------------------------------------------ descriptions (S2.3)


def parse_cleanup(value: str) -> DescriptionPreferences:
    """`marketing,sales,praise`, any subset; an empty value turns all off."""
    names = [name.strip() for name in value.split(",") if name.strip()]
    if any(name not in CLEANUP_CHOICES for name in names) or len(set(names)) != len(
        names
    ):
        raise PackRefused(
            "--cleanup takes marketing, sales and praise, separated by commas."
        )
    return DescriptionPreferences(
        **{choice: key in names for key, choice in CLEANUP_CHOICES.items()}
    )


def build_descriptions(
    database: Path, out: Path, cases: int, preferences: DescriptionPreferences
) -> BuildSummary:
    """Description inputs projected by the product from a database copy."""
    if not 1 <= cases <= MAX_CASES:
        raise PackRefused(f"--cases must be between 1 and {MAX_CASES}.")
    if not database.is_file():
        raise PackRefused(f"No database copy at {database}.")
    try:
        reader = open_shadow_preview_repository(database)
    except Exception as error:
        raise PackRefused(
            database_copy.unicode_refusal(database)
            or "This checkout cannot read the database copy. Check out the commit "
            "your install was built from, or copy the database again with the "
            "app stopped."
        ) from error
    summary = BuildSummary()
    inputs: dict[tuple[str, ...], str] = {}
    try:
        connection = reader._reader._connection
        report_ids = sorted(
            {
                row[0]
                for row in connection.execute(
                    "SELECT report_id FROM current_review_packages"
                )
            },
            key=lambda value: _digest(value.encode("utf-8")),
        )
        for report_id in report_ids:
            try:
                report = MetadataReport.from_json(reader._reader.get(report_id))
            except (MetadataReportError, OSError, ValueError):
                summary.dropped["unreadable"] += 1
                continue
            try:
                projected = DescriptionAdviceInput.from_report(report, preferences)
            except ValueError:
                summary.dropped["no_description"] += 1
                continue
            if projected.descriptions in inputs:
                summary.dropped["duplicate"] += 1
                continue
            inputs[projected.descriptions] = report_id
    except Exception as error:
        if isinstance(error, PackRefused):
            raise
        raise PackRefused(
            "This copy is not a Mechanical Librarian application database."
        ) from error
    finally:
        reader.close()
    if not inputs:
        raise _found_nothing("descriptions")
    ordered = sorted(inputs, key=lambda key: _digest(inputs[key].encode("utf-8")))
    several = [key for key in ordered if len(key) >= 2]
    single = [key for key in ordered if len(key) < 2]
    take_several = min(len(several), max(cases // 2, cases - len(single)))
    chosen = set(several[:take_several]) | set(single[: cases - take_several])
    selected = [key for key in ordered if key in chosen]
    section = _new_section(out, "description")
    _write_json(
        section / "cases.json",
        {
            "schema_version": DESCRIPTION_CASES_SCHEMA,
            "preferences": preferences.model_dump(),
            "cases": [
                {"case": f"description-{number:02d}", "descriptions": list(key)}
                for number, key in enumerate(selected, 1)
            ],
        },
    )
    summary.kept = len(selected)
    summary.detail = {
        "several_sources": sum(len(key) >= 2 for key in selected),
        "not_selected": len(ordered) - len(selected),
    }
    return summary


# ------------------------------------------------------------- pack reading


@dataclass(frozen=True)
class CoverSection:
    cases: list[dict[str, Any]]
    prefill: dict[str, Any]
    # case -> ordered candidate references
    references: dict[str, list[str]]


def read_cover_section(pack: Path) -> CoverSection | None:
    if not (pack / "cover").exists():
        return None
    cases = _pack_json(pack, "cover/cases.json")
    prefill = _pack_json(pack, "cover/prefill.json")
    if (
        type(cases) is not dict
        or cases.get("schema_version") != COVER_CASES_SCHEMA
        or type(cases.get("cases")) is not list
        or type(prefill) is not dict
        or prefill.get("schema_version") != COVER_PREFILL_SCHEMA
        or type(prefill.get("prefill")) is not dict
    ):
        raise _not_a_pack(pack)
    references: dict[str, list[str]] = {}
    try:
        for case in cases["cases"]:
            packet = read_cover_packet_document(case["packet_document"])
            references[case["case"]] = [
                candidate["reference"]
                for candidate in cast("list[dict[str, Any]]", packet["candidates"])
            ]
    except (KeyError, TypeError, ValueError) as error:
        raise _not_a_pack(pack) from error
    return CoverSection(cases["cases"], prefill["prefill"], references)


@dataclass(frozen=True)
class DescriptionSection:
    preferences: DescriptionPreferences
    cases: dict[str, tuple[str, ...]]


def read_description_section(pack: Path) -> DescriptionSection | None:
    if not (pack / "description").exists():
        return None
    document = _pack_json(pack, "description/cases.json")
    try:
        if (
            type(document) is not dict
            or document.get("schema_version") != DESCRIPTION_CASES_SCHEMA
            or type(document.get("cases")) is not list
        ):
            raise ValueError
        preferences = DescriptionPreferences.model_validate(document["preferences"])
        cases: dict[str, tuple[str, ...]] = {}
        for case in document["cases"]:
            validated = DescriptionAdviceInput.model_validate(
                {
                    "descriptions": tuple(case["descriptions"])
                    if type(case["descriptions"]) is list
                    else None,
                    "preferences": preferences,
                }
            )
            if type(case["case"]) is not str or case["case"] in cases:
                raise ValueError
            cases[case["case"]] = validated.descriptions
    except (KeyError, TypeError, ValueError) as error:
        raise _not_a_pack(pack) from error
    return DescriptionSection(preferences, cases)


# ---------------------------------------------------------- answers import


def _sheet_file(path: Path, schema: str, saved_name: str) -> dict[str, Any]:
    document = _read_json_input(path, MAX_ANSWERS_BYTES)
    if (
        type(document) is not dict
        or document.get("schema_version") != schema
        or type(document.get("answers")) is not dict
        or type(document.get("pack_code")) is not str
    ):
        raise PackRefused(
            f"{path} is not an answers file. Use the {saved_name} that Save "
            "answers downloaded."
        )
    return document


def _cover_answer_valid(answer: object) -> bool:
    return (
        type(answer) is dict
        and set(answer) == set(QUESTIONS)
        and all(answer[name] in REVISED_VALUES[name] for name in QUESTIONS)
    )


def _cover_answers_valid(section: CoverSection, answers: object) -> bool:
    if type(answers) is not dict:
        return False
    for case, images in answers.items():
        references = section.references.get(case)
        if (
            references is None
            or type(images) is not dict
            or not images
            or not set(images) <= set(references)
            or not all(_cover_answer_valid(answer) for answer in images.values())
        ):
            return False
    return True


def _answered_cover_cases(section: CoverSection, answers: Mapping[str, Any]) -> int:
    return sum(
        set(answers.get(case, {})) == set(references)
        for case, references in section.references.items()
    )


def _cover_count(section: CoverSection) -> int:
    return sum(len(references) for references in section.references.values())


def import_cover_answers(pack: Path, path: Path) -> tuple[int, int]:
    """Validate the cover sheet's file and write `cover/answers.json`."""
    section = read_cover_section(pack)
    if section is None:
        raise PackRefused("This pack has no cover cases. Run pack covers first.")
    document = _sheet_file(path, COVER_SHEET_SCHEMA, "cover-answers.json")
    if document["pack_code"] != _pack_code(pack, "cover/cases.json"):
        raise PackRefused(
            "These answers belong to another pack. Save the answers from this "
            "pack's sheet."
        )
    if set(document) != {"answers", "pack_code", "schema_version"} or not (
        _cover_answers_valid(section, document["answers"])
    ):
        raise PackRefused(_EDITED_ANSWERS)
    _replace(
        pack / "cover" / "answers.json",
        canonical_json(
            {
                "answers": document["answers"],
                "schema_version": COVER_ANSWERS_SCHEMA,
                "taxonomy_reference": REVISED_CONTRACT.taxonomy_reference,
            }
        ).encode("utf-8"),
    )
    answered = sum(len(images) for images in document["answers"].values())
    return answered, _cover_count(section)


def clean_description_answer(
    answer: object, descriptions: Sequence[str], number: int
) -> dict[str, Any]:
    """The answer with any repeat within one list dropped (contract S1, S5).

    Terms are compared as the scorer matches them, after `normalise_text`.
    Raises `PackRefused` with what to do when the answer cannot stand.
    """
    if (
        type(answer) is not dict
        or set(answer) != {"disposition", "keep", "remove"}
        or answer["disposition"] not in DISPOSITIONS
    ):
        raise PackRefused(_EDITED_ANSWERS)
    seen: dict[str, str] = {}
    cleaned: dict[str, Any] = {"disposition": answer["disposition"]}
    for name in ("remove", "keep"):
        terms = answer[name]
        if type(terms) is not list or len(terms) > MAX_TERMS:
            raise PackRefused(_EDITED_ANSWERS)
        kept: list[str] = []
        for term in terms:
            if (
                type(term) is not str
                or not MIN_TERM_CHARACTERS <= len(term) <= MAX_TERM_CHARACTERS
                or term != term.strip()
            ):
                raise PackRefused(_EDITED_ANSWERS)
            key = normalise_text(term)
            if seen.get(key) == name:
                continue
            if key in seen:
                raise PackRefused(
                    f"\u201c{term}\u201d is marked twice in description {number}. "
                    "Remove one in the sheet and save again."
                )
            if not any(term_present(term, text) for text in descriptions):
                raise PackRefused(
                    f"\u201c{term}\u201d is not in that description. Mark words "
                    "from the description itself."
                )
            seen[key] = name
            kept.append(term)
        cleaned[name] = kept
    return cleaned


def import_description_answers(pack: Path, path: Path) -> tuple[int, int]:
    """Validate the description sheet's file and write `description/answers.json`."""
    section = read_description_section(pack)
    if section is None:
        raise PackRefused(
            "This pack has no description cases. Run pack descriptions first."
        )
    document = _sheet_file(path, DESCRIPTION_SHEET_SCHEMA, "description-answers.json")
    if document["pack_code"] != _pack_code(pack, "description/cases.json"):
        raise PackRefused(
            "These answers belong to another pack. Save the answers from this "
            "pack's sheet."
        )
    if set(document) != {"answers", "pack_code", "schema_version"}:
        raise PackRefused(_EDITED_ANSWERS)
    numbers = {case: number for number, case in enumerate(section.cases, 1)}
    cleaned = {}
    for case, answer in document["answers"].items():
        if case not in section.cases:
            raise PackRefused(_EDITED_ANSWERS)
        cleaned[case] = clean_description_answer(
            answer, section.cases[case], numbers[case]
        )
    _replace(
        pack / "description" / "answers.json",
        canonical_json({"answers": cleaned}).encode("utf-8"),
    )
    return len(cleaned), len(section.cases)


# ------------------------------------------------------------ seal (S1)


def _expected_cover_files(pack: Path, section: CoverSection) -> tuple[list[str], int]:
    answers_path = pack / "cover" / "answers.json"
    answers = _pack_json(pack, "cover/answers.json") if answers_path.exists() else None
    if answers is not None and (
        type(answers) is not dict
        or answers.get("schema_version") != COVER_ANSWERS_SCHEMA
        or answers.get("taxonomy_reference") != REVISED_CONTRACT.taxonomy_reference
        or not _cover_answers_valid(section, answers.get("answers"))
    ):
        raise _not_a_pack(pack)
    missing = len(section.cases) - (
        0 if answers is None else _answered_cover_cases(section, answers["answers"])
    )
    if missing:
        raise PackRefused(
            f"{counted(missing, 'cover case')} "
            f"{'has' if missing == 1 else 'have'} no answers yet. Finish the sheet, "
            "import the answers, then seal."
        )
    previews: list[str] = []
    images = 0
    for case in section.cases:
        digests = [image["sha256"] for image in case["images"]]
        found = [_read_preview(pack / "previews", digest) for digest in digests]
        try:
            payloads = [payload for payload in found if payload is not None]
            if len(payloads) != len(found):
                raise ValueError
            bind_cover_packet(
                case["packet_document"],
                tuple(
                    (image["transport_reference"], image["sha256"], payload)
                    for image, payload in zip(case["images"], payloads, strict=True)
                ),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise PackRefused(
                f"{case['case']} no longer passes the product's cover packet check. "
                "Build the cover cases again."
            ) from error
        previews += digests
        images += len(digests)
    return previews, images


def _expected_description_files(pack: Path, section: DescriptionSection) -> None:
    answers_path = pack / "description" / "answers.json"
    answers = (
        _pack_json(pack, "description/answers.json") if answers_path.exists() else {}
    )
    stored = answers.get("answers", {}) if type(answers) is dict else None
    if type(stored) is not dict or not set(stored) <= set(section.cases):
        raise _not_a_pack(pack)
    for case, answer in stored.items():
        try:
            if clean_description_answer(answer, section.cases[case], 1) != answer:
                raise ValueError
        except (PackRefused, ValueError) as error:
            raise _not_a_pack(pack) from error
    missing = len(section.cases) - len(stored)
    if missing:
        raise PackRefused(
            f"{counted(missing, 'description case')} "
            f"{'has' if missing == 1 else 'have'} no answers yet. Finish the sheet, "
            "import the answers, then seal."
        )


def _taste_image_valid(image: object, calibration: bool) -> bool:
    keys = {"art", "current", "height", "sha256", "width"} | (
        {"wrong_shape"} if calibration else set()
    )
    return (
        type(image) is dict
        and set(image) == keys
        and type(image["art"]) is str
        and type(image["current"]) is bool
        and type(image["width"]) is int
        and type(image["height"]) is int
        and image["width"] >= 1
        and image["height"] >= 1
        and type(image["sha256"]) is str
        and (not calibration or type(image["wrong_shape"]) is bool)
    )


def _held_out_valid(case: object, answer: object) -> bool:
    if (
        type(case) is not dict
        or set(case) != {"case", "images", "medium"}
        or case["medium"] not in ("ebook", "audiobook")
        or type(case["images"]) is not list
        or not all(_taste_image_valid(image, False) for image in case["images"])
        or type(answer) is not dict
        or set(answer) != {"art"}
    ):
        return False
    images = case["images"]
    current = [image for image in images if image["current"]]
    others = [image["art"] for image in images if not image["current"]]
    fewest = 1 if current else 2
    return (
        len(current) <= 1
        and images[: len(current)] == current
        and len(set(others)) == len(others)
        and fewest <= len(others) <= TASTE_JUDGE_MAX_ALTERNATIVES
        and (not current or current[0]["art"] not in others)
        and answer["art"] in {image["art"] for image in images}
    )


def _expected_taste_files(pack: Path) -> tuple[list[str], int, int]:
    taste = _pack_json(pack, "taste/set.json")
    answers = _pack_json(pack, "taste/answers.json")
    try:
        calibration = taste["calibration"]
        held_out = taste["held_out"]
        stored = answers["answers"]
        if (
            set(taste) != {"calibration", "held_out"}
            or set(answers) != {"answers"}
            or type(stored) is not dict
            or not all(
                type(decision) is dict
                and set(decision) == {"chosen", "decision", "images", "medium"}
                and all(_taste_image_valid(image, True) for image in decision["images"])
                for decision in calibration
            )
        ):
            raise ValueError
        names = [case["case"] for case in held_out]
        if len(set(names)) != len(names) or set(stored) - set(names):
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise _not_a_pack(pack) from error
    missing = [case for case in held_out if case["case"] not in stored]
    if missing:
        raise PackRefused(
            f"{counted(len(missing), 'held-out pick')} "
            f"{'has' if len(missing) == 1 else 'have'} no answers. Build the taste "
            "cases again."
        )
    previews = [
        image["sha256"]
        for group in (*calibration, *held_out)
        for image in group["images"]
    ]
    readable = all(
        _read_preview(pack / "previews", digest) is not None for digest in previews
    )
    if (
        not readable
        or not all(_held_out_valid(case, stored[case["case"]]) for case in held_out)
        or not calibration_admitted(calibration, _pack_reader(pack))
    ):
        raise PackRefused(
            "The taste cases no longer pass the product's checks. Build the taste "
            "cases again."
        )
    return previews, len(calibration), len(held_out)


def _sealed_files(pack: Path) -> tuple[list[str], dict[str, int]]:
    """Every file the seal covers, after every product check passes."""
    if not pack.is_dir() or pack.is_symlink():
        raise _not_a_pack(pack)
    files: list[str] = []
    previews: list[str] = []
    counts = {
        "calibration": 0,
        "cover_cases": 0,
        "cover_images": 0,
        "description_cases": 0,
        "held_out": 0,
    }
    cover = read_cover_section(pack)
    if cover is not None:
        digests, images = _expected_cover_files(pack, cover)
        previews += digests
        files += PARTS["cover"]
        counts.update(cover_cases=len(cover.cases), cover_images=images)
    description = read_description_section(pack)
    if description is not None:
        _expected_description_files(pack, description)
        files += PARTS["description"]
        counts["description_cases"] = len(description.cases)
    if (pack / "taste").exists():
        digests, calibration, held_out = _expected_taste_files(pack)
        previews += digests
        files += PARTS["taste"]
        counts.update(calibration=calibration, held_out=held_out)
    if not files:
        raise _not_a_pack(pack)
    files += sorted({f"previews/{digest}.png" for digest in previews})
    return files, counts


def _file_digests(pack: Path, files: Sequence[str]) -> dict[str, str]:
    digests = {}
    for relative in files:
        path = pack / relative
        if path.is_symlink() or not path.is_file():
            raise _not_a_pack(pack)
        digests[relative] = _digest(path.read_bytes())
    return digests


def pack_digest(files: Mapping[str, str]) -> str:
    return _digest(
        canonical_json({"files": dict(files), "schema_version": PACK_SCHEMA}).encode(
            "utf-8"
        )
    )


def seal(pack: Path) -> dict[str, Any]:
    """Freeze the pack: check everything, then bind every file's digest."""
    files, counts = _sealed_files(pack)
    digests = _file_digests(pack, files)
    document = {
        "counts": counts,
        "files": digests,
        "pack_sha256": pack_digest(digests),
        "schema_version": PACK_SCHEMA,
        "source_head": _source_head(),
    }
    _replace(pack / "pack.json", canonical_json(document).encode("utf-8"))
    if verify(pack) != document:
        raise PackRefused(_CHANGED)
    return document


def verify(pack: Path) -> dict[str, Any]:
    """The seal, after re-checking every file it binds."""
    if not pack.is_dir() or pack.is_symlink():
        raise _not_a_pack(pack)
    if not (pack / "pack.json").is_file():
        raise PackRefused("The pack is not sealed. Run pack seal first.")
    document = _pack_json(pack, "pack.json")
    if (
        type(document) is not dict
        or document.get("schema_version") != PACK_SCHEMA
        or type(document.get("files")) is not dict
    ):
        raise _not_a_pack(pack)
    files = document["files"]
    unsealed_part = any(
        (pack / part).exists() and not set(layout) <= set(files)
        for part, layout in PARTS.items()
    )
    if not files or unsealed_part:
        raise PackRefused(_CHANGED)
    try:
        current = _file_digests(pack, list(files))
    except PackRefused as error:
        raise PackRefused(_CHANGED) from error
    if current != document["files"] or document.get("pack_sha256") != pack_digest(
        current
    ):
        raise PackRefused(_CHANGED)
    return cast("dict[str, Any]", document)


def counted(count: int, one: str, many: str | None = None) -> str:
    """A count and its noun, singular for one: "1 calibration pick"."""
    return f"{count:,} {one if count == 1 else (many or one + 's')}"


def pack_line(document: Mapping[str, Any]) -> str:
    counts = document["counts"]
    return (
        f"Pack: {counted(counts['cover_cases'], 'cover case')}, "
        f"{counted(counts['description_cases'], 'description case')}, "
        f"{counted(counts['calibration'], 'calibration pick')} and "
        f"{counted(counts['held_out'], 'held-out pick')}. "
        f"Digest {document['pack_sha256'][:12]}."
    )


# ------------------------------------------------------- labelling sheets

# Each revised question's label and its options' labels, in taxonomy order.
QUESTION_LABELS: dict[str, tuple[str, tuple[str, ...]]] = {
    "composition": ("Composition", ("Minimal", "Moderate", "Busy", "Can't tell")),
    "promotional_text": (
        "Praise or selling claims",
        ("None", "Minor", "Prominent", "Can't tell"),
    ),
    "platform_banner": (
        "Retailer or platform banner",
        ("None", "Present", "Can't tell"),
    ),
    "tie_in": (
        "Film, TV, game or stage tie-in",
        (
            "None",
            "Named in text only",
            "Sticker or banner on the book's art",
            "Art from the adaptation",
            "Can't tell",
        ),
    ),
    "cover_image_kind": (
        "Kind of image",
        ("Front cover", "Placeholder or template", "Not a cover", "Can't tell"),
    ),
    "reproduction": (
        "Curl, skew, glare or heavy compression",
        ("None", "Present", "Can't tell"),
    ),
    "overlay_marking": (
        "Watermark, badge, price sticker or library stamp",
        ("None", "Present", "Can't tell"),
    ),
    "format_branding": (
        "Format branding",
        ("None", "Print or ebook", "Audiobook", "Can't tell"),
    ),
    "explicit_imagery": (
        "Sexual or violent imagery",
        ("None", "Implied", "Explicit", "Can't tell"),
    ),
    "non_english_text": (
        "Text not in English",
        ("None", "A minor line", "Title or most text", "Can't tell"),
    ),
    "series_styling": (
        "Series styling",
        ("Standalone", "Series", "Omnibus or set", "Can't tell"),
    ),
}

_SHEET_STYLE = """
:root{color-scheme:light dark;--bg:#fbfaf8;--fg:#1d1b18;--muted:#5f5a52;
--line:#d9d4cc;--card:#ffffff;--accent:#2f5d8a;--accent-fg:#ffffff}
@media (prefers-color-scheme:dark){:root{--bg:#171614;--fg:#ece8e1;
--muted:#a8a197;--line:#3a3732;--card:#211f1c;--accent:#8db7e0;--accent-fg:#10202f}}
*{box-sizing:border-box}
html{scroll-padding-top:8rem}
@media (max-width:1023px){html{scroll-padding-top:11rem}}
body{margin:0;background:var(--bg);color:var(--fg);
font:100%/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
header{position:sticky;top:0;z-index:1;background:var(--bg);
border-bottom:1px solid var(--line);padding:12px 16px;display:flex;flex-wrap:wrap;
gap:8px 16px;align-items:center;justify-content:space-between}
h1{font-size:1.25rem;margin:0}
h2{font-size:1.1rem;margin:0 0 8px}
h3{font-size:1rem;margin:0 0 4px}
header p{margin:0;color:var(--muted);flex-basis:100%}
.status{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
button{font:inherit;padding:8px 14px;border-radius:6px;border:1px solid var(--accent);
background:var(--accent);color:var(--accent-fg);cursor:pointer}
button.quiet,#next,#load{background:transparent;color:var(--accent)}
button:focus-visible,input:focus-visible+span{outline:3px solid var(--accent);
outline-offset:2px}
main{max-width:1100px;margin:0 auto;padding:16px;display:grid;
grid-template-columns:minmax(0,1fr);gap:16px}
article{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:16px}
article.cover{display:grid;grid-template-columns:minmax(120px,320px) minmax(0,1fr);
gap:16px}
figure{margin:0}
figure img{display:block;width:320px;max-width:100%;height:auto;
outline:1px solid var(--line)}
figcaption{color:var(--muted);margin-top:4px}
.questions{display:grid;gap:0 24px}
@media (min-width:1024px){main{max-width:1280px}
.questions{grid-template-columns:1fr 1fr}
.questions fieldset{margin-bottom:6px}
.questions label{min-height:26px;margin:0 12px 0 0}}
fieldset{border:0;margin:0 0 12px;padding:0;min-width:0}
fieldset.missing{outline:2px dashed var(--accent);outline-offset:4px}
legend{font-weight:600;margin-bottom:4px}
.flagged{font-weight:400;color:var(--muted);margin-left:8px}
label{display:inline-flex;align-items:center;gap:6px;margin:2px 14px 2px 0;
min-height:32px}
label.checked{font-weight:600}
.done{border-top:1px solid var(--line);padding-top:8px}
.source p{white-space:pre-wrap;overflow-wrap:anywhere;margin:0 0 12px}
.tools{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 12px}
.lists{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;
margin:0 0 12px}
.lists ul{margin:0;padding-left:1.2rem}
.lists li{margin:2px 0;overflow-wrap:anywhere}
.lists li button{padding:2px 8px;margin-left:8px}
.note{color:var(--muted);min-height:1.45em;margin:0}
@media (max-width:640px){article.cover,.lists{grid-template-columns:minmax(0,1fr)}
label{min-height:44px}}
@media (max-width:640px),(max-height:600px){header{position:static}
html{scroll-padding-top:0}}
"""

NOT_KEEPING = (
    "This browser is not keeping your answers. Open this page in Chrome or Firefox."
)

_STORE_SCRIPT = r"""
let keeping = true;
function say(text) { document.getElementById("saved").textContent = text; }
function notKeeping() {
  keeping = false;
  document.getElementById("keeping").textContent = NOT_KEEPING;
}
const store = (() => {
  try { localStorage.setItem("probe", "1"); localStorage.removeItem("probe");
        return localStorage; } catch (error) { return null; }
})();
if (!store) notKeeping();
function load(key) {
  try { return JSON.parse((store && store.getItem(key)) || "null"); }
  catch (error) { return null; }
}
function persist(key, value) {
  if (!keeping) return;
  try { store.setItem(key, JSON.stringify(value)); } catch (error) { notKeeping(); }
}
function download(name, value) {
  const blob = new Blob([JSON.stringify(value, null, 1)], {type: "application/json"});
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = name;
  document.body.appendChild(link); link.click(); link.remove();
}
function loader(apply) {
  const input = document.getElementById("load-file");
  document.getElementById("load").addEventListener("click", () => input.click());
  input.addEventListener("change", () => {
    const file = input.files && input.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      input.value = "";
      let value = null;
      try { value = JSON.parse(reader.result); } catch (error) {}
      if (!value || value.schema_version !== SCHEMA || !value.answers
          || typeof value.answers !== "object") {
        say("That file is not an answers file from this sheet. Choose one "
          + "that Save answers downloaded here."); return;
      }
      if (value.pack_code !== PACK) {
        say("These answers belong to another pack. Load the file saved from "
          + "this pack's sheet.");
        return;
      }
      apply(value.answers);
      say("Loaded the answers in " + file.name + ".");
    };
    reader.readAsText(file);
  });
}
"""

_COVER_SCRIPT = r"""
const key = "qualifier-covers-" + PACK;
const saved = load(key);
const state = saved && saved.answers && saved.checked ? saved
  : {answers: {}, checked: {}};
COVERS.forEach(c => {
  if (!state.answers[c.key]) state.answers[c.key] = Object.assign({}, c.prefill);
});
const total = COVERS.length;
const article = c => document.getElementById("cover-" + c.number);
function complete(c) { return QUESTIONS.every(q => state.answers[c.key][q]); }
function show() {
  const checked = COVERS.filter(c => state.checked[c.key]).length;
  document.getElementById("progress").textContent =
    checked + " of " + total + " covers checked";
}
function markMissing(card) {
  const open = Array.from(card.querySelectorAll("fieldset")).filter(
    set => !set.querySelector("input:checked"));
  open.forEach(set => set.classList.add("missing"));
  return open[0];
}
function paint(c) {
  const card = article(c);
  card.querySelectorAll("input[type=radio]").forEach(input => {
    input.checked = state.answers[c.key][input.dataset.question] === input.value;
  });
  card.querySelector("input.check").checked = Boolean(state.checked[c.key]);
  card.querySelectorAll(".flagged").forEach(span => {
    span.hidden = Boolean(state.answers[c.key][span.dataset.question]);
  });
}
COVERS.forEach(c => {
  const card = article(c);
  card.querySelectorAll("input[type=radio]").forEach(input => {
    input.addEventListener("change", () => {
      state.answers[c.key][input.dataset.question] = input.value;
      persist(key, state);
      if (keeping) say("");
      input.closest("fieldset").classList.remove("missing");
      paint(c);
    });
  });
  const box = card.querySelector("input.check");
  box.addEventListener("change", () => {
    if (box.checked && !complete(c)) {
      box.checked = false;
      markMissing(card);
      card.querySelector(".note").textContent =
        "Answer every question before checking this cover.";
      return;
    }
    card.querySelector(".note").textContent = "";
    state.checked[c.key] = box.checked;
    persist(key, state);
    if (keeping) say("");
    show();
  });
  paint(c);
});
document.getElementById("next").addEventListener("click", () => {
  const c = COVERS.find(c => !state.checked[c.key]);
  if (!c) { say("Every cover is checked. Press Save answers."); return; }
  const card = article(c);
  const open = markMissing(card);
  card.scrollIntoView();
  (open ? open.querySelector("input") : card.querySelector("input.check")).focus();
});
document.getElementById("save").addEventListener("click", () => {
  const answers = {};
  COVERS.filter(c => state.checked[c.key]).forEach(c => {
    answers[c.case] = answers[c.case] || {};
    answers[c.case][c.reference] = Object.assign({}, state.answers[c.key]);
  });
  download("cover-answers.json", {schema_version: SCHEMA, pack_code: PACK, answers});
  say("Saved to your downloads.");
});
loader(answers => {
  COVERS.forEach(c => {
    const given = answers[c.case] && answers[c.case][c.reference];
    if (!given || typeof given !== "object") return;
    const values = {};
    QUESTIONS.forEach(q => { if (typeof given[q] === "string") values[q] = given[q]; });
    state.answers[c.key] = values;
    state.checked[c.key] = complete(c);
    paint(c);
  });
  persist(key, state);
  show();
});
show();
"""

_DESCRIPTION_SCRIPT = r"""
const key = "qualifier-descriptions-" + PACK;
const state = load(key) || {};
const total = CASES.length;
const wordy = /[\p{L}\p{N}]/u;
const dashes = new RegExp(DASHES, "gu");
// Mirrors normalise_text: the import refuses what this would let through.
function fold(text) {
  const value = Array.from(text.normalize("NFKC").toUpperCase().toLowerCase(),
    ch => QUOTES[ch] || ch).join("");
  return value.replace(dashes, "-").replace(/\s+/g, " ").trim();
}
function entry(name) {
  state[name] = state[name] || {disposition: null, remove: [], keep: []};
  return state[name];
}
function show() {
  const marked = CASES.filter(name => entry(name).disposition).length;
  document.getElementById("progress").textContent =
    marked + " of " + total + " descriptions marked";
}
function draw(article) {
  const answer = entry(article.dataset.case);
  ["remove", "keep"].forEach(list => {
    const ul = article.querySelector('ul[data-list="' + list + '"]');
    ul.replaceChildren();
    answer[list].forEach(term => {
      const li = document.createElement("li");
      li.textContent = term;
      const button = document.createElement("button");
      button.type = "button"; button.className = "quiet"; button.textContent = "Remove";
      button.addEventListener("click", () => {
        answer[list] = answer[list].filter(other => other !== term);
        persist(key, state); draw(article);
      });
      li.appendChild(button);
      ul.appendChild(li);
    });
  });
  article.querySelectorAll("input[type=radio]").forEach(input => {
    input.checked = answer.disposition === input.value;
  });
}
const holder = node => (node.nodeType === 3 ? node.parentElement : node)
  .closest("p.text");
function selected(article) {
  const selection = window.getSelection();
  if (!selection || selection.rangeCount === 0 || selection.isCollapsed) {
    return {note: "Select words in this description first."};
  }
  const range = selection.getRangeAt(0);
  const paragraph = holder(range.startContainer);
  const end = holder(range.endContainer);
  if (!paragraph || !end || !article.contains(paragraph) || !article.contains(end)) {
    return {note: "Select words in this description first."};
  }
  if (paragraph !== end) return {note: "Select words within one source."};
  const text = paragraph.textContent;
  const before = document.createRange();
  before.setStart(paragraph, 0);
  before.setEnd(range.startContainer, range.startOffset);
  let start = before.toString().length;
  let stop = start + range.toString().length;
  while (start > 0 && wordy.test(text[start - 1]) && wordy.test(text[start])) start--;
  while (stop < text.length && wordy.test(text[stop]) && wordy.test(text[stop - 1])) {
    stop++;
  }
  return {term: text.slice(start, stop).replace(/\s+/g, " ").trim()};
}
function add(article, list) {
  const answer = entry(article.dataset.case);
  const note = article.querySelector(".note");
  const picked = selected(article);
  if (!picked.term) { note.textContent = picked.note; return; }
  const term = picked.term;
  if (term.length < MIN_TERM || term.length > MAX_TERM) {
    note.textContent = "Select between 2 and 200 characters."; return;
  }
  const other = list === "remove" ? "keep" : "remove";
  const same = value => fold(value) === fold(term);
  answer[other] = answer[other].filter(value => !same(value));
  if (!answer[list].some(same)) {
    if (answer[list].length >= MAX_TERMS) {
      note.textContent = "Each list holds at most 20 entries."; return;
    }
    answer[list].push(term);
  }
  note.textContent = "";
  window.getSelection().removeAllRanges();
  persist(key, state); draw(article);
}
document.querySelectorAll("article").forEach(article => {
  const answer = entry(article.dataset.case);
  article.querySelectorAll("button[data-add]").forEach(button => {
    button.addEventListener("mousedown", event => event.preventDefault());
    button.addEventListener("click", () => add(article, button.dataset.add));
  });
  article.querySelectorAll("input[type=radio]").forEach(input => {
    input.addEventListener("change", () => {
      answer.disposition = input.value;
      article.querySelector(".note").textContent = "";
      input.closest("fieldset").classList.remove("missing");
      persist(key, state); if (keeping) say(""); show();
    });
  });
  draw(article);
});
document.addEventListener("keydown", event => {
  const list = {g: "remove", s: "keep"}[event.key.toLowerCase()];
  if (!list || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.target.closest && event.target.closest("input, textarea")) return;
  const selection = window.getSelection();
  const node = selection && selection.anchorNode;
  const article = node && (node.nodeType === 3 ? node.parentElement : node)
    .closest("article");
  if (!article) return;
  event.preventDefault();
  add(article, list);
});
document.getElementById("next").addEventListener("click", () => {
  const index = CASES.findIndex(name => !entry(name).disposition);
  if (index < 0) { say("Every description is marked. Press Save answers."); return; }
  const article = document.getElementById("description-" + (index + 1));
  article.querySelector("fieldset").classList.add("missing");
  article.scrollIntoView();
  article.querySelector("button[data-add]").focus();
});
document.getElementById("save").addEventListener("click", () => {
  const answers = {};
  CASES.forEach(name => {
    const answer = entry(name);
    if (answer.disposition) answers[name] = {disposition: answer.disposition,
      remove: answer.remove.slice(), keep: answer.keep.slice()};
  });
  download("description-answers.json", {schema_version: SCHEMA, pack_code: PACK,
    answers});
  say("Saved to your downloads.");
});
loader(answers => {
  const terms = value => Array.isArray(value)
    ? value.filter(term => typeof term === "string") : [];
  CASES.forEach(name => {
    const given = answers[name];
    if (!given || typeof given !== "object") return;
    state[name] = {
      disposition: DISPOSITIONS.includes(given.disposition) ? given.disposition : null,
      remove: terms(given.remove), keep: terms(given.keep)};
  });
  persist(key, state);
  document.querySelectorAll("article").forEach(draw);
  show();
});
show();
"""

_CSP = (
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    "img-src 'self' file:; style-src 'unsafe-inline'; script-src 'unsafe-inline'\">"
)


def _script_json(value: object) -> str:
    # No "<" at all: "</script" ends the element and "<!--<script" keeps the
    # page's own end tag from ending it.
    return canonical_json(value).replace("<", "\\u003c")


def _page(title: str, intro: str, progress_button: str, body: str, script: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{_CSP}<title>{html.escape(title)}</title><style>{_SHEET_STYLE}</style>"
        f'</head><body><header><h1>{html.escape(title)}</h1><div class="status">'
        '<span id="progress" aria-live="polite"></span>'
        f'<button type="button" id="next">{html.escape(progress_button)}</button>'
        '<button type="button" id="save">Save answers</button>'
        '<button type="button" id="load">Load answers file</button>'
        '<input type="file" id="load-file" accept=".json,application/json" hidden>'
        '<span id="saved" aria-live="polite"></span></div>'
        f"{intro}</header><main>{body}</main>"
        f"<script>const NOT_KEEPING={json.dumps(NOT_KEEPING)};{script}</script>"
        "</body></html>"
    )


_KEEPING = '<span id="keeping">Your answers save in this browser as you go.</span>'


def render_cover_sheet(
    pack_code: str, section: CoverSection, sizes: Mapping[str, tuple[int, int]]
) -> str:
    """A self-contained page: no network, no model values, answers stay local.

    `sizes` holds each preview's pixel size, so a card keeps its height while
    its image loads and a jump to a cover lands on the cover.
    """
    covers: list[dict[str, Any]] = []
    articles: list[str] = []
    for case in section.cases:
        name = case["case"]
        for reference, image in zip(
            section.references[name], case["images"], strict=True
        ):
            number = len(covers) + 1
            carried = section.prefill.get(name, {}).get(reference, {})
            covers.append(
                {
                    "case": name,
                    "key": f"{name}/{reference}",
                    "number": number,
                    "prefill": carried.get("values", {}),
                    "reference": reference,
                }
            )
            articles.append(
                _cover_article(
                    number,
                    image["sha256"],
                    sizes.get(image["sha256"]),
                    carried.get("flagged", []),
                )
            )
    script = (
        f"const PACK={json.dumps(pack_code)};const SCHEMA="
        f"{json.dumps(COVER_SHEET_SCHEMA)};const COVERS={_script_json(covers)};"
        f"const QUESTIONS={_script_json(list(QUESTIONS))};"
        f"{_STORE_SCRIPT}{_COVER_SCRIPT}"
    )
    intro = (
        "<p>Answer from the image alone. Answers from your earlier flags are filled "
        f"in. {_KEEPING}</p>"
    )
    return _page(
        "Check cover answers", intro, "Next unchecked", "".join(articles), script
    )


def _cover_article(
    number: int, digest: str, size: tuple[int, int] | None, flagged: list[str]
) -> str:
    fieldsets = []
    for name in QUESTIONS:
        legend, option_labels = QUESTION_LABELS[name]
        choices = "".join(
            f'<label><input type="radio" name="{name}-{number}" value="{value}" '
            f'data-question="{name}"><span>{html.escape(text)}</span></label>'
            for value, text in zip(REVISED_VALUES[name], option_labels, strict=True)
        )
        flag = (
            f'<span class="flagged" data-question="{name}">Flagged earlier</span>'
            if name in flagged
            else ""
        )
        fieldsets.append(
            f"<fieldset><legend>{html.escape(legend)}{flag}</legend>{choices}</fieldset>"
        )
    image = f"../previews/{digest}.png"
    dimensions = "" if size is None else f' width="{size[0]}" height="{size[1]}"'
    return (
        f'<article class="cover" id="cover-{number}"><figure>'
        f'<a href="{image}" target="_blank">'
        f'<img src="{image}" alt="Cover {number}"{dimensions} loading="lazy"></a>'
        f"<figcaption>Cover {number}</figcaption></figure>"
        f'<div><div class="questions">{"".join(fieldsets)}</div>'
        '<div class="done"><label class="checked"><input type="checkbox" '
        'class="check"><span>Checked</span></label>'
        '<p class="note" aria-live="polite"></p></div></div></article>'
    )


def cleanup_line(preferences: DescriptionPreferences) -> str:
    chosen = [
        text
        for on, text in (
            (preferences.remove_marketing, "marketing"),
            (preferences.remove_sales_boasts, "sales boasts"),
            (preferences.remove_praise, "praise"),
        )
        if on
    ]
    if not chosen:
        return "Cleanup: none"
    words = (
        chosen[0] if len(chosen) == 1 else ", ".join(chosen[:-1]) + " and " + chosen[-1]
    )
    return f"Cleanup: remove {words}"


# The quote and dash folding `normalise_text` applies, for the sheet's copy.
_QUOTE_MAP = {chr(code): mapped for code, mapped in _QUOTES.items()}


def render_description_sheet(pack_code: str, section: DescriptionSection) -> str:
    """A self-contained page: no network, no model text, answers stay local."""
    articles = []
    for number, (name, descriptions) in enumerate(section.cases.items(), 1):
        sources = "".join(
            f'<section class="source"><h3>Source {index}</h3>'
            f'<p class="text">{html.escape(text)}</p></section>'
            for index, text in enumerate(descriptions, 1)
        )
        choices = "".join(
            f'<label><input type="radio" name="disposition-{number}" value="{value}">'
            f"<span>{text}</span></label>"
            for value, text in (
                ("ready", "Ready to write"),
                ("needs_review", "Needs you"),
                ("either", "Either"),
            )
        )
        articles.append(
            f'<article id="description-{number}" '
            f'data-case="{html.escape(name, quote=True)}">'
            f"<h2>Description {number}</h2>{sources}"
            '<div class="tools"><button type="button" data-add="remove">Must go'
            '</button><button type="button" data-add="keep">Must stay</button></div>'
            '<p class="note" aria-live="polite"></p>'
            '<div class="lists"><div><h3>Must go</h3><ul data-list="remove"></ul>'
            '</div><div><h3>Must stay</h3><ul data-list="keep"></ul></div></div>'
            f"<fieldset><legend>Adviser's answer</legend>{choices}</fieldset>"
            "</article>"
        )
    script = (
        f"const PACK={json.dumps(pack_code)};const SCHEMA="
        f"{json.dumps(DESCRIPTION_SHEET_SCHEMA)};"
        f"const CASES={_script_json(list(section.cases))};"
        f"const DISPOSITIONS={_script_json(list(DISPOSITIONS))};"
        f"const QUOTES={_script_json(_QUOTE_MAP)};"
        f"const DASHES={json.dumps(_DASHES.pattern)};"
        f"const MIN_TERM={MIN_TERM_CHARACTERS};const MAX_TERM={MAX_TERM_CHARACTERS};"
        f"const MAX_TERMS={MAX_TERMS};{_STORE_SCRIPT}{_DESCRIPTION_SCRIPT}"
    )
    intro = (
        "<p>Select words in a description and press Must go or Must stay. The G and "
        f"S keys do the same. {_KEEPING}</p>"
        f"<p>{html.escape(cleanup_line(section.preferences))}</p>"
    )
    return _page("Mark descriptions", intro, "Next unmarked", "".join(articles), script)


def _write_sheet(pack: Path, name: str, page: str) -> Path:
    folder = pack / "labelling"
    if not folder.exists():
        folder.mkdir(mode=0o700)
        folder.chmod(0o700)
    target = folder / name
    _replace(target, page.encode("utf-8"))
    return target


def label_covers(pack: Path) -> Path:
    section = read_cover_section(pack)
    if section is None:
        raise PackRefused("This pack has no cover cases. Run pack covers first.")
    sizes = {}
    for case in section.cases:
        for image in case["images"]:
            payload = _read_preview(pack / "previews", image["sha256"])
            if payload is not None:
                sizes[image["sha256"]] = validate_cover_preview(payload)
    return _write_sheet(
        pack,
        "covers.html",
        render_cover_sheet(_pack_code(pack, "cover/cases.json"), section, sizes),
    )


def label_descriptions(pack: Path) -> Path:
    section = read_description_section(pack)
    if section is None:
        raise PackRefused(
            "This pack has no description cases. Run pack descriptions first."
        )
    return _write_sheet(
        pack,
        "descriptions.html",
        render_description_sheet(_pack_code(pack, "description/cases.json"), section),
    )
