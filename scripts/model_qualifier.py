"""Owner-run model qualifier: build a private case pack, then qualify a model.

A workbench instrument, deliberately not part of the installed product. The
pack commands work offline on paths the owner passes and send nothing to any
model. ``preflight`` makes only OpenRouter's free key and catalogue requests,
reads a local server's identity and model files, and prints a confirmation
code; ``run`` sends the planned requests through
the product's own request builders, adapters and admission, one at a time
under a spending cap; ``score`` rebuilds ``result.json`` from a run folder
with no network. ``docs/operations/model-qualifier.md`` is the guide; the
pack format is in ``scripts/qualifier_pack.py`` and the scorers in
``scripts/qualifier_score.py``.

Usage:
    uv run python scripts/model_qualifier.py pack covers --packets FILE \\
        --previews DIR --labels FILE --out PACK [--cases 60]
    uv run python scripts/model_qualifier.py pack taste --cases FILE \\
        --previews DIR --out PACK [--calibration 25]
    uv run python scripts/model_qualifier.py pack descriptions \\
        --database /copy/application.sqlite3 --out PACK [--cases 50] \\
        [--cleanup marketing,sales,praise]
    uv run python scripts/model_qualifier.py label covers|descriptions --pack PACK
    uv run python scripts/model_qualifier.py answers covers|descriptions \\
        --pack PACK --file ~/Downloads/cover-answers.json
    uv run python scripts/model_qualifier.py pack seal --pack PACK
    uv run python scripts/model_qualifier.py preflight --pack PACK \\
        --candidate openrouter:vendor/model-name | llamacpp:NAME \\
        --tasks cover,description,taste-profile,suggestions \\
        [--openrouter-key-file ~/.openrouter-key] [--spend-cap-usd 10] \\
        [--builds 3] [--cover-vocabulary current|revised] [--reference-run RUN] \\
        [--local-server http://127.0.0.1:8080] [--local-projector-file FILE] \\
        [--local-deadline-seconds 600]
    uv run python scripts/model_qualifier.py run ... same options ... \\
        --output NEW_FOLDER --confirm CODE
    uv run python scripts/model_qualifier.py score --run RUN --pack PACK
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, TextIO, cast

import httpx

from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterReviewer
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewerError,
    ContainedReviewRequest,
    canonical_json,
    unique_json_object,
)
from mechanical_librarian.application.cover_observation import (
    CURRENT_CONTRACT,
    REVISED_CONTRACT,
    ObservationContract,
    observe_cover_packet,
)
from mechanical_librarian.application.cover_taste_contract import (
    TASTE_INSTRUCTION,
    TASTE_INSTRUCTION_SHA256,
    TASTE_OUTPUT_SCHEMA,
    TASTE_OUTPUT_TOKENS,
    TasteChargeUnknownError,
    admit_taste_build_request,
)
from mechanical_librarian.application.cover_taste_inputs import assemble_taste_inputs
from mechanical_librarian.application.cover_taste_judge_contract import (
    TASTE_JUDGE_INSTRUCTION,
    TASTE_JUDGE_INSTRUCTION_SHA256,
    TASTE_JUDGE_OUTPUT_SCHEMA,
    TASTE_JUDGE_OUTPUT_TOKENS,
    TASTE_JUDGE_SCHEMA_SHA256,
    TasteJudgeImage,
    admit_taste_judge_request,
    admit_taste_verdict,
)
from mechanical_librarian.application.description_advice import (
    admit_description_reply,
)
from mechanical_librarian.application.reviewer_access import (
    TASTE_RECOMMENDED_MODEL,
    ReviewerAccessView,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
    openrouter_cover_profile,
    openrouter_profile,
    openrouter_taste_judge_profile,
    openrouter_taste_profile,
)
from mechanical_librarian.domain.cover_taste import (
    TasteProfile,
    merge_taste_rebuild,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    description_document,
)
from mechanical_librarian.domain.reviewer_access import ReviewerTask
from mechanical_librarian.domain.reviewer_cost import (
    REVIEWER_COST_EVIDENCE_SCHEMA,
    ReviewerCostEvidence,
)

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import cover_observation_smoke as smoke
    from scripts import qualifier_local as local
    from scripts import qualifier_pack as pack
    from scripts import qualifier_score as scoring
    from scripts.uncounted_charge import UNCOUNTED
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import cover_observation_smoke as smoke  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import qualifier_local as local  # type: ignore[no-redef,import-not-found]  # reason: as above
    import qualifier_pack as pack  # type: ignore[no-redef,import-not-found]  # reason: as above
    import qualifier_score as scoring  # type: ignore[no-redef,import-not-found]  # reason: as above
    from uncounted_charge import UNCOUNTED  # type: ignore[no-redef,import-not-found]  # reason: as above

Role = Literal["candidate", "reference"]
Kind = Literal["cover", "description", "build", "judge"]
ROLES: tuple[Role, Role] = ("candidate", "reference")

TASKS: tuple[str, ...] = ("cover", "description", "taste-profile", "suggestions")
TASK_NAMES = {
    "cover": "Cover review",
    "description": "Description advice",
    "taste-profile": "Taste profiles",
    "suggestions": "Suggestions",
}
PLAN_SCHEMA = "model-qualifier-plan-v1"
REQUEST_SCHEMA = "model-qualifier-request-v1"
RESULT_SCHEMA = "model-qualifier-result-v1"
DEFAULT_CAP_USD = "10"
DEFAULT_BUILDS = 3
MAX_BUILDS = 10
# Every reference the product recommends today is an OpenRouter model.
REFERENCE_ENGINE = "openrouter"
# The adapter's call deadline, and the longer one a taste request gets
# (`OpenRouterReviewer`, `_TASTE_SECONDS`).
CHAT_DEADLINE_SECONDS = 30.0
TASTE_DEADLINE_SECONDS = 300.0
PROGRESS_EVERY = 25
# Each task's completion ceiling (contract S7): the cover posture, the
# description request, the taste build and the judge.
OUTPUT_TOKENS: dict[str, int] = {
    "cover": smoke.COMPLETION_TOKEN_CEILING,
    "description": 8192,
    "build": TASTE_OUTPUT_TOKENS,
    "judge": TASTE_JUDGE_OUTPUT_TOKENS,
}
# Upper bounds for request parts the plan cannot see: a cover output schema,
# and a judge packet whose profile is not built yet (at most 8,192 code
# points of rules, four bytes each, beside 13 candidates).
COVER_SCHEMA_ALLOWANCE = 8192
JUDGE_PACKET_ALLOWANCE = 48_000
_FOLDERS = {
    "cover": "cover",
    "description": "description",
    "build": "taste-build",
    "judge": "taste-judge",
}
# Failures where the model answered and the product's admission refused it.
REJECTED = frozenset({"output_rejected", "malformed_response", "response_too_large"})

_NAME_CANDIDATE = (
    "Name the candidate as engine and model, such as openrouter:vendor/model-name "
    "or llamacpp:NAME."
)
_NOT_A_RUN = "{folder} is not a qualifier run. Pass the folder given to --output."
_REFUSAL_REMEDIES = {
    "invalid_key": "Check the key in your key file.",
    "quota_exhausted": "Add credit to your OpenRouter account, then run the "
    "preflight again.",
    "rate_limited": "Wait a minute, then run the preflight again.",
    "model_unavailable": "Check the model id on OpenRouter.",
    "model_text_only": "This model cannot read images. Leave cover, taste-profile "
    "and suggestions out of --tasks.",
    "data_policy_refused": "Allow this model in your OpenRouter privacy settings.",
}
_STOPPED = {
    "spending_cap": "Stopped before a request that could pass the spending cap. "
    "Raise --spend-cap-usd, or lower --builds or leave a task out of --tasks, "
    "then run the preflight again.",
    "unknown_charge": smoke._STOPPED["unknown_charge"],
    "consecutive_failures": "Stopped after five failures in a row. Put right what "
    "the failures line names, then run the preflight again.",
    "charge_above_ceiling": "Stopped because a request cost more than its worst "
    "case, so the spending cap cannot be relied on. Check the charge in your "
    "OpenRouter activity.",
    "interrupted": "Stopped because the run was interrupted. Run the preflight "
    "again to start a new run.",
    "key_in_reply": "Stopped because a reply contained your OpenRouter key. The "
    "reply was not saved. Make a new key on OpenRouter and delete this one.",
    "server_changed": "Stopped because the server or one of its model files "
    "changed. Put the server back as it was, or leave it to qualify what it "
    "serves now, then run the preflight again.",
}

# ------------------------------------------------------------ engines (S8)

Prices = smoke.Prices


@dataclass(frozen=True)
class Engine:
    """Everything the runners need from one engine; nothing else is engine-specific.

    ``adapter(key, model, *, transport)`` returns an object with the product
    adapter's four calls (``run``, ``run_description``, ``run_taste_build``,
    ``run_taste_judge``), ``close`` and the price check ``prices`` reads.
    """

    adapter: Callable[..., Any]
    profiles: Mapping[str, Callable[[str], bytes]]
    prices: Callable[[Any, str], Prices]
    meter: Callable[[httpx.BaseTransport, bool, float], Any]


def _openrouter_prices(adapter: Any, kind: str) -> Prices:
    status = adapter.probe_description() if kind == "description" else adapter.probe()
    return smoke.prices_from(status)


def _openrouter_meter(
    delegate: httpx.BaseTransport, paid: bool, deadline: float
) -> smoke.ChargeTransport:
    return smoke.ChargeTransport(delegate, paid=paid, deadline_seconds=deadline)


ENGINES: dict[str, Engine] = {
    "openrouter": Engine(
        OpenRouterReviewer,
        MappingProxyType(
            {
                "cover": openrouter_cover_profile,
                "description": openrouter_profile,
                "build": openrouter_taste_profile,
                "judge": openrouter_taste_judge_profile,
            }
        ),
        _openrouter_prices,
        _openrouter_meter,
    )
}


_FREE = Prices(Decimal(0), Decimal(0), Decimal(0), Decimal(0))


def local_engine(server: local.LocalServer) -> Engine:
    """The record for one llama.cpp server, built once its identity is read."""

    def profile(task: ReviewerTask) -> Callable[[str], bytes]:
        return lambda _model: server.profile(task)

    return Engine(
        lambda _key, _model, *, transport: local.reviewer(server, transport),
        MappingProxyType(
            {kind: profile(task) for kind, task in local.TASK_OF_KIND.items()}
        ),
        lambda _adapter, _kind: _FREE,
        lambda delegate, paid, _deadline: local.LocalMeter(
            delegate, server.origin, paid=paid
        ),
    )


def parse_candidate(value: str) -> tuple[str, str]:
    """``ENGINE:MODEL``; the model is checked by the engine's own rule."""
    engine, colon, model = value.partition(":")
    if not colon or not engine or not model:
        raise pack.PackRefused(_NAME_CANDIDATE)
    if engine == local.ENGINE:
        try:
            return engine, local.parse_alias(model)
        except local.LocalRefused as refusal:
            raise pack.PackRefused(str(refusal)) from None
    if engine not in ENGINES:
        raise pack.PackRefused(
            f"{engine} is not an engine this tool can use yet. Use openrouter "
            f"or {local.ENGINE}."
        )
    try:
        ENGINES[engine].profiles["cover"](model)
    except ValueError as error:
        raise pack.PackRefused(
            f"{model} is not a model id {engine} accepts. Copy the id from the "
            "model's page, such as vendor/model-name."
        ) from error
    return engine, model


def reference_models() -> dict[str, str]:
    """Today's recommended model per task, read from the product (contract S6, Q1)."""
    view = ReviewerAccessView.model_fields
    evidence = ReviewerCostEvidence.model_validate_json(
        files("mechanical_librarian")
        .joinpath(f"resources/{REVIEWER_COST_EVIDENCE_SCHEMA}.json")
        .read_bytes()
    )
    return {
        "cover": cast("tuple[str, ...]", view["recommendations"].default)[0],
        "description": next(
            row.model for row in evidence.models if row.task == "description"
        ),
        "build": TASTE_RECOMMENDED_MODEL,
        "judge": cast("tuple[str, ...]", view["judge_recommendations"].default)[0],
    }


def contract_digests(vocabulary: str) -> dict[str, dict[str, str]]:
    cover = _cover_contract(vocabulary)
    return {
        "cover": {
            "instruction_sha256": cover.instruction_sha256,
            "output_schema_version": cover.output_schema_version,
            "taxonomy_reference": cover.taxonomy_reference,
        },
        "description": {
            "instruction_sha256": _sha(DESCRIPTION_INSTRUCTION.encode("utf-8")),
            "output_schema_sha256": _sha(DESCRIPTION_OUTPUT_SCHEMA.encode("utf-8")),
        },
        "build": {
            "instruction_sha256": TASTE_INSTRUCTION_SHA256,
            "output_schema_sha256": _sha(TASTE_OUTPUT_SCHEMA.encode("utf-8")),
        },
        "judge": {
            "instruction_sha256": TASTE_JUDGE_INSTRUCTION_SHA256,
            "output_schema_sha256": TASTE_JUDGE_SCHEMA_SHA256,
        },
    }


def _cover_contract(vocabulary: str) -> ObservationContract:
    return REVISED_CONTRACT if vocabulary == "revised" else CURRENT_CONTRACT


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


# ------------------------------------------------------------ sealed pack


@dataclass(frozen=True)
class PackData:
    """A verified pack, read once; every file checked against the seal."""

    path: Path
    seal: dict[str, Any]
    cover: pack.CoverSection | None
    cover_answers: dict[str, Any]
    description: pack.DescriptionSection | None
    description_answers: dict[str, Any]
    taste: dict[str, Any] | None
    taste_answers: dict[str, Any]

    @property
    def digest(self) -> str:
        return cast(str, self.seal["pack_sha256"])

    def counts(self) -> dict[str, int]:
        """Counted from the sealed files; ``pack.json`` counts are not bound."""
        return {
            "calibration": len(self.taste["calibration"]) if self.taste else 0,
            "cover_cases": len(self.cover.cases) if self.cover else 0,
            "description_cases": len(self.description.cases) if self.description else 0,
            "held_out": len(self.taste["held_out"]) if self.taste else 0,
        }

    def line(self) -> str:
        return pack.pack_line({"counts": self.counts(), "pack_sha256": self.digest})

    def read(self, relative: str) -> bytes:
        payload = (self.path / relative).read_bytes()
        if self.seal["files"].get(relative) != _sha(payload):
            raise pack.PackRefused(pack._CHANGED)
        return payload

    def preview(self, digest: str) -> bytes:
        return self.read(f"previews/{digest}.png")

    def sealed_json(self, relative: str) -> Any:
        if relative not in self.seal["files"]:
            return {}
        return json.loads(self.read(relative), object_pairs_hook=unique_json_object)

    def cover_case(self, case: str) -> dict[str, Any]:
        assert self.cover is not None
        return next(item for item in self.cover.cases if item["case"] == case)

    def held_out(self, case: str) -> dict[str, Any]:
        assert self.taste is not None
        return cast(
            "dict[str, Any]",
            next(item for item in self.taste["held_out"] if item["case"] == case),
        )

    def description_input(self, case: str) -> str:
        assert self.description is not None
        return description_document(
            DescriptionAdviceInput(
                descriptions=self.description.cases[case],
                preferences=self.description.preferences,
            ).model_dump()
        )


def read_pack(path: Path) -> PackData:
    seal = pack.verify(path)
    cover = pack.read_cover_section(path)
    description = pack.read_description_section(path)
    data = PackData(path, seal, cover, {}, description, {}, None, {})
    try:
        if cover is not None and (
            data.sealed_json("cover/cases.json")["cases"] != cover.cases
        ):
            raise ValueError
        taste = data.sealed_json("taste/set.json") or None
        return replace(
            data,
            cover_answers=data.sealed_json("cover/answers.json").get("answers", {}),
            description_answers=data.sealed_json("description/answers.json").get(
                "answers", {}
            ),
            taste=taste,
            taste_answers=data.sealed_json("taste/answers.json").get("answers", {}),
        )
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise pack.PackRefused(pack._CHANGED) from error


# ----------------------------------------------------------------- requests


@dataclass(frozen=True)
class Request:
    """One planned request: which kind, which model role sends it, for what.

    A judgement also names whose taste profile (``profile``) it judges under.
    """

    kind: Kind
    role: Role
    item: str
    case: str | None = None
    build: int | None = None
    profile: Role | None = None

    @property
    def path(self) -> str:
        return f"requests/{_FOLDERS[self.kind]}/{self.role}/{self.item}.json"


def planned_requests(
    data: PackData, tasks: Sequence[str], builds: int
) -> tuple[Request, ...]:
    """Every request the tasks need, in send order, candidate and reference
    interleaved request by request."""
    planned: list[Request] = []
    if "description" in tasks and data.description is not None:
        for case in data.description.cases:
            planned += [Request("description", role, case, case=case) for role in ROLES]
    if "cover" in tasks and data.cover is not None:
        for item in data.cover.cases:
            case = item["case"]
            planned += [Request("cover", role, case, case=case) for role in ROLES]
    profile_task = "taste-profile" in tasks
    taste = data.taste if profile_task or "suggestions" in tasks else None
    if taste is None:
        return tuple(planned)
    for build in range(1, builds + 1):
        if profile_task:
            planned.append(Request("build", "candidate", f"build-{build}", build=build))
        planned.append(Request("build", "reference", f"build-{build}", build=build))
    for build in range(1, builds + 1):
        for held in taste["held_out"]:
            case = held["case"]
            judged: list[tuple[Role, Role]] = []
            if profile_task:
                judged.append(("reference", "candidate"))
            judged.append(("reference", "reference"))
            if "suggestions" in tasks:
                judged.append(("candidate", "reference"))
            planned += [
                Request(
                    "judge",
                    role,
                    f"{profile}-build-{build}-{case}",
                    case=case,
                    build=build,
                    profile=profile,
                )
                for role, profile in judged
            ]
    return tuple(planned)


def task_sides(
    task: str, requests: Sequence[Request]
) -> tuple[list[Request], list[Request], list[Request]]:
    """A task's candidate side, reference side, and the candidate's own requests
    (any rejected reply among those fails the task)."""
    kinds = {"cover": "cover", "description": "description"}
    if task in kinds:
        side = {
            role: [r for r in requests if r.kind == kinds[task] and r.role == role]
            for role in ROLES
        }
        return side["candidate"], side["reference"], side["candidate"]
    reference = [
        r
        for r in requests
        if (r.kind == "build" and r.role == "reference")
        or (r.kind == "judge" and r.role == "reference" and r.profile == "reference")
    ]
    if task == "taste-profile":
        builds = [r for r in requests if r.kind == "build" and r.role == "candidate"]
        judged = [r for r in requests if r.kind == "judge" and r.profile == "candidate"]
        return builds + judged, reference, builds
    judges = [r for r in requests if r.kind == "judge" and r.role == "candidate"]
    return judges, reference, judges


def answered_by(
    task: str, requests: Sequence[Request]
) -> tuple[list[Request], list[Request]]:
    """A task's requests by the model that answers them: the candidate's own,
    then the reference's. On taste profiles the reference judge also picks
    under the candidate's profiles; those picks are the reference model's
    requests, though they score on the candidate's side."""
    candidate, reference, own = task_sides(task, requests)
    mine = set(own)
    return own, [r for r in (*candidate, *reference) if r not in mine]


def _nonce(digest: str, *parts: object) -> bytes:
    """The same packet for both roles: from the pack digest, build and case."""
    return hashlib.sha256(canonical_json([digest, *parts]).encode("utf-8")).digest()


def build_input(data: PackData, build: int) -> Any:
    assert data.taste is not None
    built = assemble_taste_inputs(
        [pack.decision_source(decision) for decision in data.taste["calibration"]],
        data.preview,
        kept=(),
        left_out=(),
        nonce=_nonce(data.digest, "build", build),
    )
    if built is None:
        raise pack.PackRefused(pack._CHANGED)
    return built


# --------------------------------------------------------------------- plan


@dataclass(frozen=True)
class Plan:
    data: PackData
    tasks: tuple[str, ...]
    candidate: tuple[str, str]
    references: dict[str, str]
    prices: dict[tuple[str, str, str], Prices]
    cap: Decimal
    vocabulary: str
    builds: int
    reference_run: Path | None
    reference_code: str | None
    requests: tuple[Request, ...]
    build_shape: tuple[int, int]
    engines: Mapping[str, Engine]
    server: local.LocalServer | None = None

    def sender(self, request: Request) -> tuple[str, str]:
        if request.role == "candidate":
            return self.candidate
        return REFERENCE_ENGINE, self.references[request.kind]

    def reused(self, request: Request) -> bool:
        return (
            self.reference_code is not None
            and request.role == "reference"
            and request.profile in (None, "reference")
        )

    @property
    def to_send(self) -> tuple[Request, ...]:
        return tuple(r for r in self.requests if not self.reused(r))

    @property
    def kinds(self) -> tuple[str, ...]:
        used = {r.kind for r in self.requests}
        return tuple(kind for kind in _FOLDERS if kind in used)

    def shape(self, request: Request) -> tuple[int, int]:
        """Prompt bytes and image count, as the request will be sent."""
        if request.kind == "cover":
            assert request.case is not None
            case = self.data.cover_case(request.case)
            return (
                len(_cover_contract(self.vocabulary).instruction.encode("utf-8"))
                + len(case["packet_document"].encode("utf-8"))
                + COVER_SCHEMA_ALLOWANCE,
                len(case["images"]),
            )
        if request.kind == "description":
            assert request.case is not None
            return (
                len(DESCRIPTION_INSTRUCTION.encode("utf-8"))
                + len(self.data.description_input(request.case).encode("utf-8"))
                + len(DESCRIPTION_OUTPUT_SCHEMA.encode("utf-8")),
                0,
            )
        if request.kind == "build":
            return self.build_shape
        assert request.case is not None
        return (
            len(TASTE_JUDGE_INSTRUCTION.encode("utf-8"))
            + JUDGE_PACKET_ALLOWANCE
            + len(TASTE_JUDGE_OUTPUT_SCHEMA.encode("utf-8")),
            len(self.data.held_out(request.case)["images"]),
        )

    def ceiling(self, request: Request) -> Decimal:
        """The most this request can cost, with the smoke's allowances."""
        engine, model = self.sender(request)
        prices = self.prices[(engine, model, request.kind)]
        size, images = self.shape(request)
        prompt = (
            size + smoke.IMAGE_TOKEN_ALLOWANCE * images + smoke.PROMPT_OVERHEAD_TOKENS
        )
        return (
            prices.request
            + prices.image * images
            + prices.prompt * prompt
            + prices.completion * OUTPUT_TOKENS[request.kind]
        )

    def document(self) -> dict[str, Any]:
        priced: dict[str, dict[str, dict[str, str]]] = {}
        for (engine, model, kind), prices in sorted(self.prices.items()):
            priced.setdefault(f"{engine}:{model}", {})[kind] = prices.document()
        digests = contract_digests(self.vocabulary)
        return {
            "builds": self.builds,
            "candidate": {
                "engine": self.candidate[0],
                "model": self.candidate[1],
                **({} if self.server is None else {"server": self.server.document()}),
            },
            "cap_usd": str(self.cap),
            "contracts": {kind: digests[kind] for kind in self.kinds},
            "cover_vocabulary": self.vocabulary,
            "pack_sha256": self.data.digest,
            "prices": priced,
            "reference_run": self.reference_code,
            "references": {
                kind: {"engine": REFERENCE_ENGINE, "model": self.references[kind]}
                for kind in self.kinds
            },
            "schema_version": PLAN_SCHEMA,
            "tasks": list(self.tasks),
        }

    @property
    def code(self) -> str:
        return _sha(canonical_json(self.document()).encode("utf-8"))[:16]


def parse_tasks(value: str) -> tuple[str, ...]:
    chosen = [part.strip() for part in value.split(",")]
    if not chosen or len(set(chosen)) != len(chosen) or set(chosen) - set(TASKS):
        raise pack.PackRefused(
            "--tasks takes cover, description, taste-profile and suggestions, "
            "separated by commas."
        )
    return tuple(task for task in TASKS if task in chosen)


def read_key(path: Path | None) -> str:
    """The OpenRouter key from an owner-only file; never printed or written."""
    if path is None:
        raise pack.PackRefused(
            "This run sends requests to OpenRouter, so it needs your key. Pass "
            "--openrouter-key-file."
        )
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise pack.PackRefused(f"{path} could not be read. Check the path.") from error
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise pack.PackRefused(
                "The key file must be a file only you can read. Run chmod 600 on it."
            )
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            payload = stream.read(4097)
    finally:
        os.close(descriptor)
    try:
        key = payload.decode("utf-8").strip()
    except UnicodeError:
        key = ""
    if not key or len(payload) > 4096 or any(c.isspace() for c in key):
        raise pack.PackRefused(
            "The key file must hold only your OpenRouter key. Save the key in it "
            "on its own."
        )
    return key


def _read_run_json(run: Path, relative: str) -> dict[str, Any]:
    path = run / relative
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError
        value = json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
        if type(value) is not dict:
            raise ValueError
    except (OSError, ValueError, UnicodeError) as error:
        raise pack.PackRefused(_NOT_A_RUN.format(folder=run)) from error
    return value


def match_reference_run(
    run: Path,
    data: PackData,
    references: Mapping[str, str],
    kinds: Iterable[str],
    vocabulary: str,
    builds: int,
) -> str:
    """The earlier run's plan code, when its reference replies can stand in."""
    earlier = _read_run_json(run, "plan.json")
    digests = contract_digests(vocabulary)
    try:
        matches = (
            earlier["schema_version"] == PLAN_SCHEMA
            and earlier["pack_sha256"] == data.digest
            and earlier["builds"] == builds
            and type(earlier["code"]) is str
            and all(
                earlier["references"].get(kind)
                == {"engine": REFERENCE_ENGINE, "model": references[kind]}
                and earlier["contracts"].get(kind) == digests[kind]
                for kind in kinds
            )
        )
    except (KeyError, TypeError, AttributeError):
        matches = False
    if not matches:
        raise pack.PackRefused(
            f"The run in {run} does not match this pack, reference model or "
            "contract. Leave out --reference-run to measure the reference again."
        )
    return cast(str, earlier["code"])


def build_plan(
    arguments: argparse.Namespace, transport: smoke.TransportFactory
) -> tuple[Plan, str | None]:
    data = read_pack(arguments.pack)
    tasks = parse_tasks(arguments.tasks)
    for task, part, command in (
        ("cover", data.cover, "pack covers"),
        ("description", data.description, "pack descriptions"),
        ("taste-profile", data.taste, "pack taste"),
        ("suggestions", data.taste, "pack taste"),
    ):
        if task in tasks and part is None:
            noun = {"cover": "cover", "description": "description"}.get(task, "taste")
            raise pack.PackRefused(
                f"This pack has no {noun} cases. Run {command} first."
            )
    candidate = parse_candidate(arguments.candidate)
    if not 1 <= arguments.builds <= MAX_BUILDS:
        raise pack.PackRefused(f"--builds must be between 1 and {MAX_BUILDS}.")
    try:
        cap = smoke.parse_cap(arguments.spend_cap_usd)
    except smoke.SmokeRefused as refusal:
        raise pack.PackRefused(str(refusal)) from None
    references = reference_models()
    requests = planned_requests(data, tasks, arguments.builds)
    engines: dict[str, Engine] = dict(ENGINES)
    server = None
    if candidate[0] == local.ENGINE:
        server = _local_server(arguments, candidate[1], requests, transport)
        engines[local.ENGINE] = local_engine(server)
    build_shape = (0, 0)
    if any(r.kind == "build" for r in requests):
        built = build_input(data, 1)
        build_shape = (
            len(TASTE_INSTRUCTION.encode("utf-8"))
            + len(built.packet_document.encode("utf-8"))
            + len(TASTE_OUTPUT_SCHEMA.encode("utf-8")),
            len(built.images),
        )
    plan = Plan(
        data,
        tasks,
        candidate,
        references,
        {},
        cap,
        arguments.cover_vocabulary,
        arguments.builds,
        arguments.reference_run,
        None,
        requests,
        build_shape,
        engines,
        server,
    )
    if arguments.reference_run is not None:
        reused = {
            r.kind
            for r in requests
            if r.role == "reference" and r.profile in (None, "reference")
        }
        plan = replace(
            plan,
            reference_code=match_reference_run(
                arguments.reference_run,
                data,
                references,
                sorted(reused),
                arguments.cover_vocabulary,
                arguments.builds,
            ),
        )
    # The key is read only when a request will go to OpenRouter, so a run
    # whose every request goes to the owner's own server needs none.
    key = (
        read_key(arguments.openrouter_key_file)
        if any(plan.sender(r)[0] == REFERENCE_ENGINE for r in plan.to_send)
        else None
    )
    return replace(plan, prices=probe_prices(plan, key, transport)), key


def _local_server(
    arguments: argparse.Namespace,
    alias: str,
    requests: Sequence[Request],
    transport: smoke.TransportFactory,
) -> local.LocalServer:
    """The candidate's server, its identity read and its files hashed."""
    try:
        return local.probe_server(
            transport(),
            local.parse_origin(arguments.local_server),
            alias,
            arguments.local_projector_file,
            local.parse_deadline(arguments.local_deadline_seconds),
            images=any(
                r.kind != "description" and r.role == "candidate" for r in requests
            ),
        )
    except local.LocalRefused as refusal:
        raise pack.PackRefused(str(refusal)) from None


def probe_prices(
    plan: Plan, key: str | None, transport: smoke.TransportFactory
) -> dict[tuple[str, str, str], Prices]:
    """Only each adapter's key and catalogue checks; nothing is posted."""
    prices: dict[tuple[str, str, str], Prices] = {}
    for engine_name, model, kind in sorted(
        {(*plan.sender(r), r.kind) for r in plan.to_send}
    ):
        engine = plan.engines[engine_name]
        meter = engine.meter(transport(), False, CHAT_DEADLINE_SECONDS)
        adapter = None
        try:
            adapter = engine.adapter(key, model, transport=meter)
            prices[(engine_name, model, kind)] = engine.prices(adapter, kind)
        except OpenRouterReviewerError as error:
            if plan.server is not None and engine_name == local.ENGINE:
                raise pack.PackRefused(
                    f"The server at {plan.server.origin} stopped answering. Start "
                    "it again, then run the preflight again."
                ) from error
            raise pack.PackRefused(
                f"OpenRouter refused the model check for {model}. "
                "Nothing was sent. "
                + _REFUSAL_REMEDIES.get(error.code, "Try the preflight again later.")
            ) from error
        except smoke.SmokeRefused as refusal:
            raise pack.PackRefused(str(refusal)) from None
        except local.ServerChanged:
            raise pack.PackRefused(_STOPPED["server_changed"]) from None
        finally:
            if adapter is not None:
                adapter.close()
        if meter.posted:  # pragma: no cover - the meter refuses it first
            raise pack.PackRefused("A paid request was attempted during the preflight.")
    return prices


def _plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


def _size(count: int) -> str:
    return (
        f"{count / 1_000_000_000:.1f} GB"
        if count >= 100_000_000
        else f"{count:,} bytes"
    )


def _candidate_lines(plan: Plan) -> list[str]:
    engine, model = plan.candidate
    if plan.server is None:
        return [f"Candidate: {model} on {engine}"]
    server = plan.server.document()
    lines = [
        f"Candidate: {model} on the llama.cpp server at {server['origin']}, "
        f"build {server['build']}",
        f"Model file: {server['model_file']['name']}, {server['quantisation']}, "
        f"{_size(server['model_file']['size'])}, SHA-256 "
        f"{server['model_file']['sha256']}",
    ]
    projector = server["projector_file"]
    if projector is not None:
        lines.append(
            f"Projector file: {projector['name']}, {_size(projector['size'])}, "
            f"SHA-256 {projector['sha256']}"
        )
    lines.append(
        f"Context: {server['context']:,} tokens, "
        f"{_plural(server['slots'], '1 slot', f'{server["slots"]} slots')}. Each "
        f"request to the server may take up to {server['deadline_seconds']:,} "
        "seconds and costs nothing."
    )
    largest = max(
        (plan.shape(r)[1] for r in plan.to_send if plan.sender(r)[0] == local.ENGINE),
        default=0,
    )
    if largest:
        lines.append(
            f"The largest request to the server holds "
            f"{_plural(largest, '1 image', f'{largest} images')}."
        )
    if not any(plan.sender(r)[0] == REFERENCE_ENGINE for r in plan.to_send):
        lines.append(
            "Nothing goes to OpenRouter: every request goes to your own server."
        )
    return lines


def print_plan(plan: Plan, run_command: str, out: TextIO) -> None:
    engine, model = plan.candidate
    lines = [plan.data.line(), *_candidate_lines(plan)]
    reference_kinds = {
        "cover": "cover",
        "description": "description",
        "taste-profile": "build",
        "suggestions": "judge",
    }
    for task in plan.tasks:
        name = TASK_NAMES[task].lower()
        if plan.reference_run is not None:
            lines.append(
                f"Reference for {name}: replies from the run in {plan.reference_run}"
            )
        else:
            reference = plan.references[reference_kinds[task]]
            lines.append(f"Reference for {name}: {reference} on {REFERENCE_ENGINE}")
    if "taste-profile" in plan.tasks:
        lines.append(
            f"{plan.references['judge']} on {REFERENCE_ENGINE} judges the taste "
            "profiles from both builders."
        )
    million = Decimal(1_000_000)
    shown: set[tuple[str, Prices]] = set()
    for (priced_engine, priced_model, _kind), prices in sorted(plan.prices.items()):
        if priced_engine == local.ENGINE or (priced_model, prices) in shown:
            continue
        shown.add((priced_model, prices))
        lines.append(
            f"Prices for {priced_model}: "
            f"{smoke._price(prices.prompt * million)} per million prompt tokens, "
            f"{smoke._price(prices.completion * million)} per million completion "
            f"tokens, {smoke._price(prices.image)} per image, "
            f"{smoke._price(prices.request)} per request"
        )
    sending = set(plan.to_send)
    counted: Counter[Request] = Counter()
    for task in plan.tasks:
        own, by_reference = answered_by(task, plan.requests)
        mine = [r for r in own if r in sending]
        theirs = [r for r in by_reference if r in sending]
        counted.update(mine + theirs)
        lines.append(
            f"{TASK_NAMES[task]}: {pack.counted(len(mine) + len(theirs), 'request')} "
            f"({len(mine):,} for the candidate, {len(theirs):,} for the reference)"
        )
    shared = sum(1 for count in counted.values() if count > 1)
    if shared:
        lines.append(
            f"Taste profiles and suggestions share "
            f"{pack.counted(shared, 'reference request')}, counted once in the total."
        )
    worst = sum((plan.ceiling(r) for r in plan.to_send), Decimal(0))
    total = len(plan.to_send)
    every = "the 1 request" if total == 1 else f"all {total:,} requests"
    lines += [
        f"Worst case for {every}: {smoke._money(worst)}",
        f"Spending cap: {smoke._money(plan.cap)}. The run stops before any request "
        "that could pass it.",
    ]
    if worst > plan.cap:
        lines.append(
            "The worst case is above the cap, so the run stops early if its charges "
            "come near the cap."
        )
    lines += [
        f"Confirmation code: {plan.code}",
        "",
        "Nothing has been sent to a model. To run it, replace NEW_FOLDER with a "
        "folder that does not exist yet:",
        f"  {run_command}",
    ]
    out.write("\n".join(lines) + "\n")


# --------------------------------------------------------------- task runners


class KeyInReply(Exception):
    """A reply held the owner's key: the run stops and the reply is not kept."""


Guard = Callable[[str | None], None]
Profiles = dict[tuple[str, int], TasteProfile]


def _run_cover(
    plan: Plan, request: Request, adapter: Any, profile: bytes, guard: Guard, _p: Any
) -> Any:
    assert request.case is not None
    case = plan.data.cover_case(request.case)
    images = tuple(
        (
            image["transport_reference"],
            image["sha256"],
            plan.data.preview(image["sha256"]),
        )
        for image in case["images"]
    )

    def reviewer(*arguments: Any) -> str:
        document = cast(str, adapter.run(*arguments, charge=UNCOUNTED))
        guard(document)
        return document

    report = observe_cover_packet(
        profile,
        case["packet_document"].encode("utf-8"),
        images,
        reviewer,
        contract=_cover_contract(plan.vocabulary),
    )
    return json.loads(report.document)


def _run_description(
    plan: Plan, request: Request, adapter: Any, profile: bytes, guard: Guard, _p: Any
) -> Any:
    assert request.case is not None
    product = ContainedReviewRequest(
        DESCRIPTION_INSTRUCTION,
        plan.data.description_input(request.case),
        DESCRIPTION_OUTPUT_SCHEMA,
    )
    document = adapter.run_description(
        profile,
        product.instruction.encode("utf-8"),
        product.input_document.encode("utf-8"),
        product.output_schema.encode("utf-8"),
        charge=UNCOUNTED,
    )
    guard(document)
    return admit_description_reply(product, document).model_dump()


def _run_build(
    plan: Plan, request: Request, adapter: Any, profile: bytes, guard: Guard, _p: Any
) -> Any:
    assert request.build is not None
    built = build_input(plan.data, request.build)
    admitted = admit_taste_build_request(built.packet_document, built.images)
    reply = adapter.run_taste_build(profile, admitted, charge=UNCOUNTED)
    if reply.result is None:
        raise ValueError("taste build reply has no result")
    guard(canonical_json(reply.result))
    merged, _left_out = merge_taste_rebuild(
        None, (), TasteProfile.from_output(reply.result)
    )
    return [
        {
            "number": rule.number,
            "provenance": rule.provenance,
            "section": rule.section,
            "text": rule.text,
        }
        for rule in merged.rules
    ]


def _run_judge(
    plan: Plan,
    request: Request,
    adapter: Any,
    profile: bytes,
    guard: Guard,
    profiles: Profiles,
) -> Any:
    assert request.case is not None and request.build is not None
    assert request.profile is not None
    held = plan.data.held_out(request.case)
    images = tuple(
        TasteJudgeImage(
            f"image-{index}",
            image["current"],
            image["width"],
            image["height"],
            image["sha256"],
            plan.data.preview(image["sha256"]),
        )
        for index, image in enumerate(held["images"])
    )
    admitted = admit_taste_judge_request(
        held["medium"],
        1,
        profiles[(request.profile, request.build)],
        images,
        nonce=_nonce(plan.data.digest, "judge", request.build, request.case),
    )
    reply = adapter.run_taste_judge(profile, admitted, charge=UNCOUNTED)
    guard(reply.text)
    verdict = admit_taste_verdict(admitted, reply.text)
    return {
        "candidate": None
        if verdict.candidate is None
        else int(verdict.candidate.removeprefix("image-")),
        "confidence": verdict.confidence,
        "decision": verdict.decision,
        "rules": list(verdict.rules),
    }


TASK_RUNNERS: dict[str, Callable[..., Any]] = {
    "cover": _run_cover,
    "description": _run_description,
    "build": _run_build,
    "judge": _run_judge,
}


@dataclass(frozen=True)
class Attempt:
    output: Any
    failure: str | None
    charge: Decimal | None  # None: sent, but its charge is unknown
    posted: bool


def send(
    plan: Plan,
    request: Request,
    key: str | None,
    transport: smoke.TransportFactory,
    profiles: Profiles,
) -> Attempt:
    """One request through the engine record; Ctrl-C is kept with its charge."""
    engine_name, model = plan.sender(request)
    engine = plan.engines[engine_name]
    deadline = (
        TASTE_DEADLINE_SECONDS
        if request.kind in ("build", "judge")
        else CHAT_DEADLINE_SECONDS
    )
    meter = engine.meter(transport(), True, deadline)

    def guard(text: str | None) -> None:
        if key is not None and text is not None and key in text:
            raise KeyInReply

    output: Any = None
    failure: str | None = None
    adapter = None
    try:
        adapter = engine.adapter(key, model, transport=meter)
        output = TASK_RUNNERS[request.kind](
            plan,
            request,
            adapter,
            engine.profiles[request.kind](model),
            guard,
            profiles,
        )
    except KeyInReply:
        failure = "key_in_reply"
    except local.ServerChanged:
        failure = "server_changed"
    except OpenRouterReviewerError as error:
        failure = error.code
    except TasteChargeUnknownError:
        failure = "unknown_charge"
    except (ValueError, ContainedReviewerError):
        # Admission refused what came back; before anything was posted it is
        # the request the product refused.
        failure = "output_rejected" if meter.posted else "request_rejected"
    except httpx.HTTPError:
        failure = "transport"
    except KeyboardInterrupt:
        failure = "interrupted"
    finally:
        if adapter is not None:
            adapter.close()
    return Attempt(
        None if failure is not None else output,
        failure,
        meter.charge if meter.posted else Decimal(0),
        bool(meter.posted),
    )


# ---------------------------------------------------------------------- run


def _save(path: Path, value: object) -> None:
    """A new owner-only file; folders on the way are made owner-only too."""
    for folder in reversed((path.parent, *path.parent.parents)):
        if not folder.exists():
            folder.mkdir(mode=0o700)
            folder.chmod(0o700)
    smoke._save_json(path, value)


def _new_run_folder(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=False, exist_ok=False)
    except FileExistsError as error:
        raise pack.PackRefused(
            f"{path} already exists. Pass a folder that does not exist yet."
        ) from error
    except FileNotFoundError as error:
        raise pack.PackRefused(
            f"{path.parent} does not exist. Make it first, or pass a folder inside "
            "one that does."
        ) from error
    path.chmod(0o700)


def _record(
    request: Request, model: str, attempt: Attempt, reused_from: str | None = None
) -> dict[str, Any]:
    return {
        "build": request.build,
        "case": request.case,
        "charge_usd": None if attempt.charge is None else str(attempt.charge),
        "failure": attempt.failure,
        "item": request.item,
        "kind": request.kind,
        "model": model,
        "output": attempt.output,
        "paid_request_sent": attempt.posted,
        "profile": request.profile,
        "reused_from": reused_from,
        "role": request.role,
        "schema_version": REQUEST_SCHEMA,
    }


def _copy_reference_replies(plan: Plan, output: Path, profiles: Profiles) -> None:
    """The earlier run's reference replies, kept in this run so `score` needs
    only this folder and the pack."""
    assert plan.reference_run is not None and plan.reference_code is not None
    for request in plan.requests:
        if not plan.reused(request):
            continue
        path = plan.reference_run / request.path
        if not path.exists():
            continue
        record = load_record(plan.reference_run, request)
        if record is None:  # pragma: no cover - checked by exists above
            continue
        # Its charge belonged to the earlier run, so this run neither counts
        # it as spent nor as sent.
        copied = {**record, "reused_from": plan.reference_code}
        _save(output / request.path, copied)
        if request.kind == "build" and record["output"] is not None:
            profiles[("reference", cast(int, request.build))] = TasteProfile.from_rules(
                record["output"]
            )


def run_plan(
    plan: Plan,
    key: str | None,
    output: Path,
    transport: smoke.TransportFactory,
    out: TextIO,
) -> dict[str, Any]:
    _new_run_folder(output)
    _save(
        output / "plan.json",
        {
            **plan.document(),
            "code": plan.code,
            "source_head": smoke._source_head(),
            "started_at": int(time.time()),
        },
    )
    profiles: Profiles = {}
    if plan.reference_code is not None:
        _copy_reference_replies(plan, output, profiles)
    stopped = _send_all(plan, key, output, transport, profiles, out)
    _save(output / "run.json", {"stopped": stopped})
    result = summarise(output, plan.data)
    _save(output / "result.json", result)
    return result


def _send_all(
    plan: Plan,
    key: str | None,
    output: Path,
    transport: smoke.TransportFactory,
    profiles: Profiles,
    out: TextIO,
) -> str | None:
    """The stop rules of the cover smoke, request by request; never a retry."""
    spent = Decimal(0)
    consecutive = 0
    sent = 0
    total = len(plan.to_send)
    try:
        for request in plan.to_send:
            if request.kind == "judge" and (
                (request.profile, request.build) not in profiles
            ):
                continue  # its profile was not admitted, so nothing to judge
            ceiling = plan.ceiling(request)
            if spent + ceiling > plan.cap:
                return "spending_cap"
            attempt = send(plan, request, key, transport, profiles)
            _save(
                output / request.path,
                _record(request, plan.sender(request)[1], attempt),
            )
            sent += 1
            if request.kind == "build" and attempt.output is not None:
                profiles[(request.role, cast(int, request.build))] = (
                    TasteProfile.from_rules(attempt.output)
                )
            if attempt.charge is not None:
                spent += attempt.charge
            if sent % PROGRESS_EVERY == 0:
                out.write(
                    f"Sent {sent:,} of {pack.counted(total, 'request')}, "
                    f"{smoke._money(spent)} so far.\n"
                )
                out.flush()
            for reason, happened in (
                ("key_in_reply", attempt.failure == "key_in_reply"),
                ("interrupted", attempt.failure == "interrupted"),
                ("server_changed", attempt.failure == "server_changed"),
                ("unknown_charge", attempt.charge is None),
                (
                    "charge_above_ceiling",
                    attempt.charge is not None and attempt.charge > ceiling,
                ),
            ):
                if happened:
                    return reason
            answered = attempt.output is not None or (
                attempt.failure in REJECTED and attempt.posted
            )
            consecutive = 0 if answered else consecutive + 1
            if consecutive >= smoke.CONSECUTIVE_FAILURE_LIMIT:
                return "consecutive_failures"
    except KeyboardInterrupt:
        return "interrupted"
    return None


# -------------------------------------------------------------------- score


def load_record(run: Path, request: Request) -> dict[str, Any] | None:
    path = run / request.path
    if not path.exists():
        return None
    record = _read_run_json(run, request.path)
    if (
        record.get("schema_version") != REQUEST_SCHEMA
        or record.get("kind") != request.kind
        or record.get("role") != request.role
        or record.get("item") != request.item
    ):
        raise pack.PackRefused(_NOT_A_RUN.format(folder=run))
    return record


def outcome(record: Mapping[str, Any] | None) -> str:
    """unsent, admitted, rejected (the model answered and admission refused
    it) or failed (no answer: a refusal, a transport loss or a stop)."""
    if record is None:
        return "unsent"
    if record["output"] is not None:
        return "admitted"
    if record["failure"] in REJECTED and record["paid_request_sent"]:
        return "rejected"
    return "failed"


Records = Mapping[Request, Mapping[str, Any] | None]


def _output(records: Records, request: Request) -> Any:
    record = records.get(request)
    return None if record is None else record["output"]


@dataclass(frozen=True)
class TaskScore:
    candidate: dict[str, Any]
    reference: dict[str, Any]
    clusters: list[scoring.Cluster]
    lower_is_better: bool
    percent: bool


def _score_cover(data: PackData, vocabulary: str, records: Records) -> TaskScore:
    tallies = {"candidate": scoring.CoverTally(), "reference": scoring.CoverTally()}
    clusters = []
    vocabulary_name = cast("scoring.Vocabulary", vocabulary)
    for case, answers in sorted(data.cover_answers.items()):
        errors = {}
        for role in ROLES:
            report = _output(records, Request("cover", role, case, case=case))
            observations = (
                None
                if report is None
                else {row["candidate_reference"]: row for row in report["observations"]}
            )
            tally = scoring.score_cover_case(answers, observations, vocabulary_name)
            tallies[role].add(tally)
            errors[role] = tally.errors
        clusters.append(scoring.Cluster(errors["candidate"], errors["reference"]))
    return TaskScore(
        {"primary": tallies["candidate"].errors, **tallies["candidate"].document()},
        {"primary": tallies["reference"].errors, **tallies["reference"].document()},
        clusters,
        lower_is_better=True,
        percent=False,
    )


def _score_description(data: PackData, records: Records) -> TaskScore:
    assert data.description is not None
    tallies = {
        "candidate": scoring.DescriptionTally(),
        "reference": scoring.DescriptionTally(),
    }
    clusters = []
    for case, descriptions in data.description.cases.items():
        correct = {}
        for role in ROLES:
            reply = _output(records, Request("description", role, case, case=case))
            tally = scoring.score_description_case(
                data.description_answers[case], descriptions, reply
            )
            tallies[role].add(tally)
            correct[role] = tally.correct
        clusters.append(scoring.Cluster(correct["candidate"], correct["reference"]))
    return TaskScore(
        {"primary": tallies["candidate"].correct, **tallies["candidate"].document()},
        {"primary": tallies["reference"].correct, **tallies["reference"].document()},
        clusters,
        lower_is_better=False,
        percent=False,
    )


def _score_taste(
    data: PackData,
    builds: int,
    sides: tuple[tuple[Role, Role], tuple[Role, Role]],
    records: Records,
) -> TaskScore:
    """Picks pooled over builds and held-out cases; each side is the
    (judge role, profile role) whose verdicts it scores."""
    assert data.taste is not None
    tallies = [scoring.TasteTally(), scoring.TasteTally()]
    clusters = []
    for held in data.taste["held_out"]:
        case = held["case"]
        correct = [0, 0]
        for index, (judge, profile) in enumerate(sides):
            for build in range(1, builds + 1):
                verdict = _output(
                    records,
                    Request(
                        "judge",
                        judge,
                        f"{profile}-build-{build}-{case}",
                        case=case,
                        build=build,
                        profile=profile,
                    ),
                )
                tally = scoring.score_taste_pick(
                    held["images"], data.taste_answers[case]["art"], verdict
                )
                tallies[index].add(tally)
                correct[index] += tally.correct
        clusters.append(scoring.Cluster(correct[0], correct[1], builds))
    documents = [
        {
            "primary": round(100.0 * tally.correct / tally.picks, 4)
            if tally.picks
            else 0.0,
            **tally.document(),
        }
        for tally in tallies
    ]
    return TaskScore(
        documents[0], documents[1], clusters, lower_is_better=False, percent=True
    )


def _posted(record: Mapping[str, Any] | None) -> bool:
    return record is not None and record["paid_request_sent"] is True


def _side_counts(
    side: Sequence[Request], records: Records, sending: set[Request]
) -> dict[str, int]:
    return {
        "replies_answered": sum(
            outcome(records[r]) in ("admitted", "rejected")
            for r in side
            if r in sending
        ),
        "replies_reused": sum(r not in sending for r in side),
        "replies_valid": sum(outcome(records[r]) == "admitted" for r in side),
        "requests_planned": len(side),
        "requests_sent": sum(_posted(records[r]) for r in side if r in sending),
    }


def _failures(records: Iterable[Mapping[str, Any] | None]) -> dict[str, int]:
    """Failure codes of requests that ended without an admitted reply; an
    interruption is reported as the stop, not as a failure."""
    counted = Counter(
        cast(str, record["failure"])
        for record in records
        if record is not None
        and outcome(record) in ("rejected", "failed")
        and record["failure"] != "interrupted"
    )
    return dict(sorted(counted.items()))


def _settled(request: Request, records: Records) -> bool:
    """Answered, or a pick by the reference judge under a profile the app
    refused: that pick has no verdict and counts as wrong (S6, amendment 1).
    A candidate judge under a refused reference profile stays unsettled."""
    if outcome(records[request]) in ("admitted", "rejected"):
        return True
    if request.kind != "judge" or request.role != "reference":
        return False
    assert request.profile is not None and request.build is not None
    build = Request(
        "build", request.profile, f"build-{request.build}", build=request.build
    )
    return outcome(records.get(build)) == "rejected"


def _task_document(
    task: str,
    plan: Mapping[str, Any],
    data: PackData,
    requests: Sequence[Request],
    records: Records,
    sending: set[Request],
    stopped: str | None,
) -> dict[str, Any]:
    candidate, reference, own = task_sides(task, requests)
    builds = cast(int, plan["builds"])
    if task == "cover":
        score = _score_cover(data, plan["cover_vocabulary"], records)
    elif task == "description":
        score = _score_description(data, records)
    elif task == "taste-profile":
        score = _score_taste(
            data,
            builds,
            (("reference", "candidate"), ("reference", "reference")),
            records,
        )
    else:
        score = _score_taste(
            data,
            builds,
            (("candidate", "reference"), ("reference", "reference")),
            records,
        )
    complete = stopped is None and all(
        _settled(r, records) for r in (*candidate, *reference)
    )
    rejected = any(outcome(records[r]) == "rejected" for r in own)
    cluster_key = "primary" if task in ("cover", "description") else "correct"
    verdict = scoring.task_verdict(
        candidate_rejected=rejected,
        complete=complete,
        candidate=score.candidate[cluster_key],
        reference=score.reference[cluster_key],
        lower_is_better=score.lower_is_better,
    )
    seed = f"{data.digest}:{task}"
    low, high = scoring.paired_interval(score.clusters, seed, percent=score.percent)
    kinds = sorted({r.kind for r in (*candidate, *reference)})
    # Counts follow the model that answers; scores follow the side scored.
    by_candidate, by_reference = answered_by(task, requests)
    return {
        "candidate": {
            **_side_counts(by_candidate, records, sending),
            "score": score.candidate,
        },
        "contracts": {kind: plan["contracts"][kind] for kind in kinds},
        "difference": round(
            scoring.difference(score.clusters, percent=score.percent), 4
        ),
        "failures": _failures(records[r] for r in (*candidate, *reference)),
        "interval": [round(low, 4), round(high, 4)],
        "reference": {
            **_side_counts(by_reference, records, sending),
            "score": score.reference,
        },
        "verdict": verdict,
    }


_PLAN_KEYS = frozenset(
    {
        "builds",
        "candidate",
        "cap_usd",
        "code",
        "contracts",
        "cover_vocabulary",
        "pack_sha256",
        "reference_run",
        "references",
        "source_head",
        "tasks",
    }
)


def summarise(run: Path, data: PackData) -> dict[str, Any]:
    """`result.json` from the run folder and the pack: counts only, no case id,
    text, term, image or title, so it is the one file safe to share."""
    plan = _read_run_json(run, "plan.json")
    # A run that ended without writing run.json was cut off mid-request.
    stopped = (
        _read_run_json(run, "run.json").get("stopped")
        if (run / "run.json").exists()
        else "interrupted"
    )
    try:
        if (
            plan["schema_version"] != PLAN_SCHEMA
            or _PLAN_KEYS - set(plan)
            or not set(plan["tasks"]) <= set(TASKS)
        ):
            raise ValueError
        tasks = tuple(plan["tasks"])
        builds = int(plan["builds"])
    except (KeyError, TypeError, ValueError) as error:
        raise pack.PackRefused(_NOT_A_RUN.format(folder=run)) from error
    if plan["pack_sha256"] != data.digest:
        raise pack.PackRefused(
            f"The run in {run} was not made from this pack. Pass the pack the run used."
        )
    requests = planned_requests(data, tasks, builds)
    records = {request: load_record(run, request) for request in requests}
    sending = {
        r for r, record in records.items() if not (record and record["reused_from"])
    }
    own = [record for r, record in records.items() if r in sending and record]
    spent = sum(
        (Decimal(r["charge_usd"]) for r in own if r["charge_usd"] is not None),
        Decimal(0),
    )
    unknown = sum(r["charge_usd"] is None for r in own)
    files_bound = data.seal["files"]
    return {
        "answers_sha256": {
            part: files_bound[f"{part}/answers.json"]
            for part in ("cover", "description", "taste")
            if f"{part}/answers.json" in files_bound
        },
        "builds": builds,
        "candidate": plan["candidate"],
        "cover_vocabulary": plan["cover_vocabulary"],
        "failures": _failures(own),
        "pack_sha256": data.digest,
        "plan_code": plan["code"],
        "reference_run": plan["reference_run"],
        "references": plan["references"],
        "schema_version": RESULT_SCHEMA,
        "source_head": plan["source_head"],
        "spend_cap_usd": plan["cap_usd"],
        "spent_usd": str(spent),
        "stopped": stopped,
        "tasks": {
            task: _task_document(task, plan, data, requests, records, sending, stopped)
            for task in tasks
        },
        "unknown_charges": unknown,
    }


def _signed(value: float, places: int) -> str:
    text = f"{abs(value):.{places}f}"
    if float(text) == 0:
        return "0"
    return ("+" if value > 0 else "−") + text


def result_lines(result: Mapping[str, Any]) -> list[str]:
    lines = []
    for task, document in result["tasks"].items():
        name = TASK_NAMES[task]
        mine, theirs = document["candidate"], document["reference"]
        verdict = document["verdict"]
        if verdict == "incomplete":
            planned = sum(
                side["requests_planned"] - side["replies_reused"]
                for side in (mine, theirs)
            )
            answered = mine["replies_answered"] + theirs["replies_answered"]
            lines.append(
                f"{name} incomplete: {answered:,} of "
                f"{pack.counted(planned, 'request')} answered."
            )
            continue
        taste = task in ("taste-profile", "suggestions")
        places = 1 if taste else 0
        lines.append(
            f"{name} {verdict}: {mine['replies_valid']:,} of "
            f"{pack.counted(mine['requests_planned'], 'answer')} valid. "
            + _score_sentence(task, mine["score"], theirs["score"])
        )
        low, high = document["interval"]
        unit = " points" if taste else ""
        lines.append(
            f"Difference {_signed(document['difference'], places)}{unit} (95% "
            f"interval {_signed(low, places)} to {_signed(high, places)})."
        )
    spent = Decimal(result["spent_usd"])
    cap = Decimal(result["spend_cap_usd"])
    spend = f"Spent {smoke._money(spent)} of {smoke._money(cap)}."
    if result["unknown_charges"]:
        count = result["unknown_charges"]
        spend = f"Reported spend: {smoke._money(spent)} of {smoke._money(cap)}. " + (
            "One request's charge is unknown."
            if count == 1
            else f"{count} requests' charges are unknown."
        )
    lines.append(spend)
    if result["failures"]:
        lines.append(
            "Failures: "
            + ", ".join(f"{n} {code}" for code, n in result["failures"].items())
            + ". The guide says what each means."
        )
    if result["stopped"] is not None:
        lines.append(_STOPPED[result["stopped"]])
    return lines


def _score_sentence(
    task: str, mine: Mapping[str, Any], theirs: Mapping[str, Any]
) -> str:
    if task == "cover":
        errors = mine["errors"]
        return (
            f"{errors:,} {_plural(errors, 'field error', 'field errors')}, against "
            f"{theirs['errors']:,} for the reference."
        )
    if task == "description":
        return (
            f"{mine['correct']:,} of {pack.counted(mine['cases'], 'description')} "
            f"right, against {theirs['correct']:,} for the reference."
        )
    return (
        f"{mine['primary']:.1f}% of picks matched, against "
        f"{theirs['primary']:.1f}% for the reference."
    )


def score_run(run: Path, pack_path: Path) -> dict[str, Any]:
    """Rebuild `result.json` byte for byte from the run folder and the pack."""
    data = read_pack(pack_path)
    result = summarise(run, data)
    path = run / "result.json"
    payload = canonical_json(result).encode("utf-8")
    partial = run / "result.json.partial"
    partial.unlink(missing_ok=True)
    smoke._save(partial, payload)
    os.replace(partial, path)
    return result


# ---------------------------------------------------------------------- CLI

# What each drop reason means to the owner, in the order printed.
_DROPPED = {
    "missing_preview": "missing a preview",
    "packet_refused": "refused by the cover packet check",
    "unreadable": "not in the shape the builder reads",
    "no_other_art": "with no other art to suggest",
    "pick_beyond_cap": "with the pick beyond the 12 covers a suggestion can show",
    "no_description": "with no description the adviser could use",
    "duplicate": "the same as another case",
}


def _dropped_line(dropped: dict[str, int]) -> str | None:
    parts = [
        f"{dropped[reason]} {text}"
        for reason, text in _DROPPED.items()
        if dropped.get(reason)
    ]
    return "Left out: " + ", ".join(parts) + "." if parts else None


def _report(lines: Sequence[str | None], out: TextIO) -> None:
    out.write("".join(f"{line}\n" for line in lines if line))


def _qualify_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--pack", required=True, type=Path)
    command.add_argument("--candidate", required=True)
    command.add_argument("--tasks", required=True)
    command.add_argument("--openrouter-key-file", type=Path)
    command.add_argument("--local-server", default=local.DEFAULT_ORIGIN)
    command.add_argument("--local-projector-file", type=Path)
    command.add_argument(
        "--local-deadline-seconds", type=int, default=local.DEFAULT_DEADLINE_SECONDS
    )
    command.add_argument("--spend-cap-usd", default=DEFAULT_CAP_USD)
    command.add_argument("--builds", type=int, default=DEFAULT_BUILDS)
    command.add_argument(
        "--cover-vocabulary", choices=("current", "revised"), default="current"
    )
    command.add_argument("--reference-run", type=Path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    packs = commands.add_parser("pack").add_subparsers(dest="kind", required=True)
    covers = packs.add_parser("covers")
    covers.add_argument("--packets", required=True, type=Path)
    covers.add_argument("--previews", required=True, type=Path)
    covers.add_argument("--labels", required=True, type=Path)
    covers.add_argument("--out", required=True, type=Path)
    covers.add_argument("--cases", type=int, default=pack.DEFAULT_COVER_CASES)
    taste = packs.add_parser("taste")
    taste.add_argument("--cases", required=True, type=Path)
    taste.add_argument("--previews", required=True, type=Path)
    taste.add_argument("--out", required=True, type=Path)
    taste.add_argument("--calibration", type=int, default=pack.DEFAULT_CALIBRATION)
    descriptions = packs.add_parser("descriptions")
    descriptions.add_argument("--database", required=True, type=Path)
    descriptions.add_argument("--out", required=True, type=Path)
    descriptions.add_argument(
        "--cases", type=int, default=pack.DEFAULT_DESCRIPTION_CASES
    )
    descriptions.add_argument("--cleanup", default="marketing,sales,praise")
    sealer = packs.add_parser("seal")
    sealer.add_argument("--pack", required=True, type=Path)
    for name in ("label", "answers"):
        kinds = commands.add_parser(name).add_subparsers(dest="kind", required=True)
        for kind in ("covers", "descriptions"):
            command = kinds.add_parser(kind)
            command.add_argument("--pack", required=True, type=Path)
            if name == "answers":
                command.add_argument("--file", required=True, type=Path)
    _qualify_options(commands.add_parser("preflight"))
    runner = commands.add_parser("run")
    _qualify_options(runner)
    runner.add_argument("--output", required=True, type=Path)
    runner.add_argument("--confirm", required=True)
    scorer = commands.add_parser("score")
    scorer.add_argument("--run", required=True, type=Path)
    scorer.add_argument("--pack", required=True, type=Path)
    return parser


def _pack(arguments: argparse.Namespace, out: TextIO) -> None:
    if arguments.kind == "seal":
        out.write(pack.pack_line(pack.seal(arguments.pack)) + "\n")
        return
    if arguments.kind == "covers":
        summary = pack.build_covers(
            arguments.packets,
            arguments.previews,
            arguments.labels,
            arguments.out,
            arguments.cases,
        )
        kept = (
            f"Kept {pack.counted(summary.kept, 'cover case')} with "
            f"{pack.counted(summary.detail['images'], 'cover')} to check."
        )
    elif arguments.kind == "taste":
        summary = pack.build_taste(
            arguments.cases, arguments.previews, arguments.out, arguments.calibration
        )
        kept = (
            f"Kept {pack.counted(summary.detail['calibration'], 'calibration pick')}"
            f" and {pack.counted(summary.detail['held_out'], 'held-out pick')}."
        )
    else:
        summary = pack.build_descriptions(
            arguments.database,
            arguments.out,
            arguments.cases,
            pack.parse_cleanup(arguments.cleanup),
        )
        kept = (
            f"Kept {pack.counted(summary.kept, 'description case')}, "
            f"{summary.detail['several_sources']} with two or more sources."
        )
    unused = summary.detail.get("not_selected", 0)
    _report(
        (
            kept,
            _dropped_line(dict(summary.dropped)),
            f"{unused} more could be used. Raise --cases to include them."
            if unused
            else None,
        ),
        out,
    )


def _run_command(argv: Sequence[str], code: str) -> str:
    words = ["uv", "run", "python", "scripts/model_qualifier.py", "run"]
    words += [shlex.quote(word) for word in argv[1:]]
    return " ".join(words) + f" --output NEW_FOLDER --confirm {code}"


def _default_transport() -> httpx.BaseTransport:
    return httpx.HTTPTransport(retries=0, trust_env=False)


def _qualify(
    arguments: argparse.Namespace,
    argv: Sequence[str] | None,
    out: TextIO,
    transport: smoke.TransportFactory,
) -> int:
    if arguments.command == "score":
        result = score_run(arguments.run, arguments.pack)
    else:
        plan, key = build_plan(arguments, transport)
        if arguments.command == "preflight":
            given = list(sys.argv[1:] if argv is None else argv)
            print_plan(plan, _run_command(given, plan.code), out)
            return 0
        if arguments.confirm != plan.code:
            raise pack.PackRefused(
                "The confirmation code does not match this plan: the pack, a "
                "model's prices or an option changed. Run the preflight again. "
                "Nothing was sent."
            )
        result = run_plan(plan, key, arguments.output, transport, out)
    out.write("\n".join(result_lines(result)) + "\n")
    passed = all(task["verdict"] == "passed" for task in result["tasks"].values())
    return 0 if passed else 2


def main(
    argv: Sequence[str] | None = None,
    *,
    out: TextIO = sys.stdout,
    transport: smoke.TransportFactory = _default_transport,
) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command in ("preflight", "run", "score"):
        return _qualify(arguments, argv, out, transport)
    if arguments.command == "pack":
        _pack(arguments, out)
    elif arguments.command == "label":
        sheet = (
            pack.label_covers(arguments.pack)
            if arguments.kind == "covers"
            else pack.label_descriptions(arguments.pack)
        )
        out.write(f"Labelling sheet: {sheet}\n")
    else:
        if arguments.kind == "covers":
            answered, total = pack.import_cover_answers(arguments.pack, arguments.file)
        else:
            answered, total = pack.import_description_answers(
                arguments.pack, arguments.file
            )
        noun = "covers" if arguments.kind == "covers" else "descriptions"
        out.write(f"Saved answers for {answered} of {total} {noun}.\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except pack.PackRefused as refusal:
        print(str(refusal), file=sys.stderr)
        raise SystemExit(2) from None
