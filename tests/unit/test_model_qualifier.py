"""The model qualifier's preflight, run and score, against fakes only.

No test here reaches a model or provider: every exchange goes to an
``httpx`` MockTransport, and every pack is synthetic, built with the pack
tests' own fixtures.
"""

from __future__ import annotations

import io
import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from scripts import cover_observation_smoke as smoke
from scripts import model_qualifier as mq
from scripts import qualifier_pack as qp

from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewerError,
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.cover_observation import REVISED_CONTRACT
from mechanical_librarian.application.description_advice import (
    admit_description_reply,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    DescriptionAdviceOutput,
    DescriptionPreferences,
    description_document,
)
from tests.unit.test_qualifier_pack import (  # noqa: F401  # reason: the pack tests' fixtures, reused
    CANARY,
    _answer_everything,
    october_covers,
    october_picks,
    pack,
)

# --------------------------------------------- description reply admission


def _description_request() -> ContainedReviewRequest:
    projected = DescriptionAdviceInput(
        descriptions=("An invented tale of a lighthouse.",),
        preferences=DescriptionPreferences(),
    )
    return ContainedReviewRequest(
        DESCRIPTION_INSTRUCTION,
        description_document(projected.model_dump()),
        DESCRIPTION_OUTPUT_SCHEMA,
    )


def _reply(request: ContainedReviewRequest, **result: object) -> str:
    return canonical_json(
        {
            "request_sha256": request.digest,
            "result": {
                "description": "An invented tale.",
                "disposition": "ready",
                **result,
            },
        }
    )


def test_admit_description_reply_admits_the_bound_result() -> None:
    request = _description_request()
    assert admit_description_reply(request, _reply(request)) == (
        DescriptionAdviceOutput(description="An invented tale.", disposition="ready")
    )


def _not_text(request: ContainedReviewRequest) -> object:
    return json.loads(_reply(request))


def _oversized(request: ContainedReviewRequest) -> object:
    return _reply(request, description="x" * 65_536)


def _not_canonical(request: ContainedReviewRequest) -> object:
    return _reply(request).replace(":", ": ", 1)


def _not_json(request: ContainedReviewRequest) -> object:
    return "private raw failure canary"


def _not_an_object(request: ContainedReviewRequest) -> object:
    return "[]"


def _extra_key(request: ContainedReviewRequest) -> object:
    document = json.loads(_reply(request))
    document["tool"] = "x"
    return canonical_json(document)


def _other_request(request: ContainedReviewRequest) -> object:
    document = json.loads(_reply(request))
    document["request_sha256"] = "f" * 64
    return canonical_json(document)


def _bad_result(request: ContainedReviewRequest) -> object:
    return _reply(request, disposition="publish")


def _duplicate_key(request: ContainedReviewRequest) -> object:
    return _reply(request).replace('"result":', '"result":{},"result":')


@pytest.mark.parametrize(
    ("make", "error"),
    [
        (_not_text, ValueError),
        (_oversized, ValueError),
        (_not_canonical, ContainedReviewerError),
        (_not_json, ContainedReviewerError),
        (_not_an_object, ContainedReviewerError),
        (_duplicate_key, ContainedReviewerError),
        (_extra_key, ValueError),
        (_other_request, ValueError),
        (_bad_result, ValidationError),
    ],
    ids=[
        "not_text",
        "oversized",
        "not_canonical",
        "not_json",
        "not_an_object",
        "duplicate_key",
        "extra_key",
        "other_request",
        "bad_result",
    ],
)
def test_admit_description_reply_refuses_with_the_product_errors(
    make: Callable[[ContainedReviewRequest], object], error: type[Exception]
) -> None:
    request = _description_request()
    with pytest.raises(error):
        admit_description_reply(request, make(request))


# ------------------------------------------------------------- fake provider

KEY = "sk-or-synthetic-key-0123456789"
CANDIDATE = "example/candidate-model"
REFERENCES = mq.reference_models()
REWRITE = "A calm invented story about a lighthouse at a party."


def _verdict(body: dict[str, Any]) -> dict[str, Any]:
    """Choose the largest cover that is not current: the owner's art here."""
    packet = json.loads(body["messages"][0]["content"][0]["text"].split(SEALED)[1])
    others = [c for c in packet["candidates"] if not c["current"]]
    best = max(others, key=lambda c: c["width"] * c["height"])
    return {
        "candidate": best["reference"],
        "confidence": 80,
        "decision": "choose",
        "rules": [1],
    }


SEALED = "\nSealed packet:\n"


class Fake:
    """OpenRouter as a MockTransport, recording every exchange.

    ``replies`` maps (model, schema name) to a function of the request body
    returning the reply content, so one model can misbehave on one task.
    """

    def __init__(
        self,
        *,
        charge: object = 0.001,
        status: int = 200,
        pricing: dict[str, str] | None = None,
    ) -> None:
        self.exchanges: list[tuple[str, str, str | None]] = []
        self.bodies: list[dict[str, Any]] = []
        self.charge = charge
        self.status = status
        self.pricing = pricing or {
            "prompt": "0.000001",
            "completion": "0.000002",
            "request": "0",
            "image": "0",
        }
        self.replies: dict[tuple[str, str], Callable[[dict[str, Any]], str]] = {}
        self.on_post: Callable[[dict[str, Any]], None] | None = None
        self.text_only: set[str] = set()

    def __call__(self) -> httpx.BaseTransport:
        return httpx.MockTransport(self.respond)

    def _catalogue(self) -> httpx.Response:
        models = sorted({CANDIDATE, *REFERENCES.values()})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": model,
                        "architecture": {
                            "input_modalities": ["text"]
                            if model in self.text_only
                            else ["text", "image"],
                            "output_modalities": ["text"],
                        },
                        "supported_parameters": ["structured_outputs"],
                        "pricing": self.pricing,
                    }
                    for model in models
                ]
            },
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/key":
            self.exchanges.append(("GET", request.url.path, None))
            return httpx.Response(200, json={"data": {"is_free_tier": False}})
        if request.url.path == "/api/v1/models":
            self.exchanges.append(("GET", request.url.path, None))
            return self._catalogue()
        assert request.method == "POST"
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        self.exchanges.append(("POST", body["model"], name))
        self.bodies.append(body)
        if self.on_post is not None:
            self.on_post(body)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": self.status}})
        reply = self.replies.get((body["model"], name), _DEFAULT_REPLIES[name])
        usage = {} if self.charge is None else {"cost": self.charge}
        return httpx.Response(
            200,
            json={
                "id": "generation",
                "model": body["model"],
                "usage": usage,
                "choices": [{"message": {"content": reply(body)}}],
            },
        )

    def posts(self, model: str | None = None, name: str | None = None) -> int:
        return sum(
            method == "POST"
            and (model is None or who == model)
            and (name is None or what == name)
            for method, who, what in self.exchanges
        )


def _cover_reply(body: dict[str, Any], values: Mapping[str, str] | None = None) -> str:
    schema = body["response_format"]["json_schema"]["schema"]
    item = schema["properties"]["observations"]["items"]["properties"]
    packet = json.loads(body["messages"][0]["content"][0]["text"].split(SEALED)[1])
    labels = {
        name: item[name]["enum"][0] for name in item if name != "candidate_reference"
    }
    if "composition" in labels and "dense" in item["composition"]["enum"]:
        labels["composition"] = "minimal"
    return json.dumps(
        {
            "schema_version": schema["properties"]["schema_version"]["const"],
            "observations": [
                {
                    "candidate_reference": row["reference"],
                    **labels,
                    **(values or {}),
                }
                for row in packet["candidates"]
            ],
        }
    )


_DEFAULT_REPLIES: dict[str, Callable[[dict[str, Any]], str]] = {
    "cover_observation": _cover_reply,
    "description_rewrite": lambda body: json.dumps(
        {"description": REWRITE, "disposition": "ready"}
    ),
    "cover_taste_profile": lambda body: json.dumps(
        {
            "sections": {
                "drawn_to": ["Large, sharp art."],
                "avoid": ["Small copies."],
                "trade_offs": [],
                "keep_or_switch": ["Switch to the sharpest art."],
            }
        }
    ),
    "cover_taste_verdict": lambda body: json.dumps(_verdict(body)),
}


# ------------------------------------------------------------------ helpers


@pytest.fixture
def sealed(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """Two cover cases, two description cases, one calibration pick and two
    held-out picks, answered and sealed (the pack tests' ``pack`` fixture)."""
    built: Path = request.getfixturevalue("pack")
    _answer_everything(built, tmp_path)
    qp.seal(built)
    return built


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "openrouter-key"
    path.write_text(KEY + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


ALL_TASKS = "cover,description,taste-profile,suggestions"


def _options(
    sealed: Path, key_file: Path, *extra: str, tasks: str = ALL_TASKS
) -> list[str]:
    return [
        "--pack",
        str(sealed),
        "--candidate",
        f"openrouter:{CANDIDATE}",
        "--tasks",
        tasks,
        "--openrouter-key-file",
        str(key_file),
        *extra,
    ]


def _main(args: list[str], fake: Fake) -> tuple[int, str]:
    out = io.StringIO()
    code = mq.main(args, out=out, transport=fake)
    return code, out.getvalue()


def _code(text: str) -> str:
    match = re.search(r"Confirmation code: ([0-9a-f]{16})", text)
    assert match is not None
    return match.group(1)


def _run(
    options: list[str], output: Path, fake: Fake, preflight: Fake | None = None
) -> tuple[int, str, dict[str, Any]]:
    _status, text = _main(["preflight", *options], preflight or Fake())
    code, text = _main(
        ["run", *options, "--output", str(output), "--confirm", _code(text)], fake
    )
    result = json.loads((output / "result.json").read_bytes())
    return code, text, result


def _verdicts(result: Mapping[str, Any]) -> dict[str, str]:
    return {task: value["verdict"] for task, value in result["tasks"].items()}


# ---------------------------------------------------------------- preflight


def test_preflight_sends_nothing_and_prints_the_plan(
    sealed: Path, key_file: Path
) -> None:
    fake = Fake()
    code, text = _main(["preflight", *_options(sealed, key_file)], fake)
    assert code == 0
    assert fake.posts() == 0
    assert {path for _method, path, _name in fake.exchanges} == {
        "/api/v1/key",
        "/api/v1/models",
    }
    digest = qp.verify(sealed)["pack_sha256"]
    lines = text.splitlines()
    assert lines[:8] == [
        "Pack: 2 cover cases, 2 description cases, 1 calibration pick and 2 "
        f"held-out picks. Digest {digest[:12]}.",
        f"Candidate: {CANDIDATE} on openrouter",
        f"Reference for cover review: {REFERENCES['cover']} on openrouter",
        f"Reference for description advice: {REFERENCES['description']} on openrouter",
        f"Reference for taste profiles: {REFERENCES['build']} on openrouter",
        f"Reference for suggestions: {REFERENCES['judge']} on openrouter",
        f"{REFERENCES['judge']} on openrouter judges the taste profiles from both "
        "builders.",
        f"Prices for {REFERENCES['build']}: $1 per million prompt tokens, $2 per "
        "million completion tokens, $0 per image, $0 per request",
    ]
    assert (
        "Cover review: 4 requests (2 for the candidate, 2 for the reference)" in lines
    )
    assert (
        "Description advice: 4 requests (2 for the candidate, 2 for the reference)"
        in lines
    )
    assert (
        "Taste profiles: 18 requests (3 for the candidate, 15 for the reference)"
        in lines
    )
    assert (
        "Suggestions: 15 requests (6 for the candidate, 9 for the reference)" in lines
    )
    assert (
        "Taste profiles and suggestions share 9 reference requests, counted once "
        "in the total." in lines
    )
    assert any(line.startswith("Worst case for all 32 requests: $") for line in lines)
    assert (
        "Spending cap: $10.00. The run stops before any request that could pass it."
        in lines
    )
    assert not any(line.startswith("The worst case is above the cap") for line in lines)
    assert lines[-2] == (
        "Nothing has been sent to a model. To run it, replace NEW_FOLDER with a "
        "folder that does not exist yet:"
    )
    assert lines[-1].startswith("  uv run python scripts/model_qualifier.py run ")
    assert lines[-1].endswith(f"--output NEW_FOLDER --confirm {_code(text)}")
    assert KEY not in text


# ---------------------------------------------------------------------- run


def test_run_scores_every_task_and_score_rebuilds_it_byte_for_byte(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    output = tmp_path / "run"
    fake = Fake()
    code, text, result = _run(_options(sealed, key_file), output, fake)
    assert code == 0, text
    assert _verdicts(result) == dict.fromkeys(mq.TASKS, "passed")
    assert fake.posts() == 32
    progress, *lines = text.splitlines()
    assert progress == "Sent 25 of 32 requests, $0.02 so far."
    assert lines[0] == (
        "Cover review passed: 2 of 2 answers valid. 0 field errors, against 0 for "
        "the reference."
    )
    assert lines[1] == "Difference 0 (95% interval 0 to 0)."
    assert lines[2] == (
        "Description advice passed: 2 of 2 answers valid. 2 of 2 descriptions "
        "right, against 2 for the reference."
    )
    assert lines[4] == (
        "Taste profiles passed: 3 of 3 answers valid. 100.0% of picks matched, "
        "against 100.0% for the reference."
    )
    assert lines[5] == "Difference 0 points (95% interval 0 to 0)."
    assert lines[6] == (
        "Suggestions passed: 6 of 6 answers valid. 100.0% of picks matched, "
        "against 100.0% for the reference."
    )
    # Counted by the model that answers: the candidate built 3 profiles; the
    # reference built 3 and judged 6 picks under each builder's profiles.
    taste = result["tasks"]["taste-profile"]
    assert taste["candidate"]["requests_planned"] == 3
    assert taste["reference"]["requests_planned"] == 15
    assert lines[-1] == "Spent $0.03 of $10.00."
    assert result["spent_usd"] == "0.032"
    assert result["schema_version"] == "model-qualifier-result-v1"
    shared = (output / "result.json").read_bytes()
    # Only the result is meant to leave the machine: no case, term, text,
    # canary or key reaches it.
    for canary in (
        CANARY,
        KEY,
        "cover-01",
        "description-01",
        "held-01",
        "cal-01",
        "lighthouse",
        "bestselling sensation",
        "party",
        REWRITE,
        "Large, sharp art.",
    ):
        assert canary.encode() not in shared, canary
    for path in output.rglob("*"):
        assert KEY.encode() not in (b"" if path.is_dir() else path.read_bytes())
        expected = 0o700 if path.is_dir() else 0o600
        assert stat.S_IMODE(path.stat().st_mode) == expected, path
    (output / "result.json").unlink()
    code, rescored = _main(
        ["score", "--run", str(output), "--pack", str(sealed)], Fake()
    )
    assert code == 0
    assert (output / "result.json").read_bytes() == shared
    assert rescored.splitlines() == lines


def test_a_cover_reply_for_another_packet_fails_cover_only(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()

    def elsewhere(body: dict[str, Any]) -> str:
        reply = json.loads(_cover_reply(body))
        for row in reply["observations"]:
            row["candidate_reference"] = "cover_candidate_" + "0" * 64
        return json.dumps(reply)

    fake.replies[(CANDIDATE, "cover_observation")] = elsewhere
    code, text, result = _run(
        _options(sealed, key_file, tasks="cover,description"), tmp_path / "run", fake
    )
    assert code == 2
    assert _verdicts(result) == {"cover": "failed", "description": "passed"}
    cover = result["tasks"]["cover"]
    assert cover["failures"] == {"output_rejected": 2}
    assert cover["candidate"]["replies_valid"] == 0
    # A rejected reply scores every field of its case as an error.
    # Eight scored current dimensions on four covers.
    assert cover["candidate"]["score"]["errors"] == 32
    assert cover["reference"]["score"]["errors"] == 0
    assert "Cover review failed: 0 of 2 answers valid." in text
    assert "Failures: 2 output_rejected. The guide says what each means." in text


def test_cover_values_are_scored_on_the_current_vocabulary(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    fake.replies[(CANDIDATE, "cover_observation")] = lambda body: _cover_reply(
        body, {"placeholder": "unknown", "composition": "dense"}
    )
    code, text, result = _run(
        _options(sealed, key_file, tasks="cover"), tmp_path / "run", fake
    )
    assert code == 2
    score = result["tasks"]["cover"]["candidate"]["score"]
    # Four covers: each answered `unknown` against a scored placeholder and a
    # dense composition the owner called minimal.
    assert score["errors"] == 8
    assert score["model_unknown"] == 4
    assert score["errors_by_dimension"] == {"composition": 4, "placeholder": 4}
    assert result["tasks"]["cover"]["verdict"] == "failed"
    assert "8 field errors, against 0 for the reference." in text


def test_the_revised_vocabulary_scores_all_eleven_questions(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    code, _text, result = _run(
        _options(sealed, key_file, "--cover-vocabulary", "revised", tasks="cover"),
        tmp_path / "run",
        fake,
    )
    assert code == 0
    assert result["tasks"]["cover"]["candidate"]["score"]["fields_scored"] == 44
    assert result["cover_vocabulary"] == "revised"
    sent = {
        b["response_format"]["json_schema"]["schema"]["properties"]["schema_version"][
            "const"
        ]
        for b in fake.bodies
    }
    assert sent == {REVISED_CONTRACT.output_schema_version}


def test_description_replies_go_through_the_product_admission(
    sealed: Path, key_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    admitted: list[str] = []

    def spy(request: ContainedReviewRequest, document: object) -> object:
        admitted.append(request.digest)
        return admit_description_reply(request, document)

    monkeypatch.setattr(mq, "admit_description_reply", spy)
    fake = Fake()
    fake.replies[(CANDIDATE, "description_rewrite")] = lambda body: json.dumps(
        {"description": "A bestselling sensation at a feast.", "disposition": "ready"}
    )
    code, text, result = _run(
        _options(sealed, key_file, tasks="description"), tmp_path / "run", fake
    )
    assert len(admitted) == 4
    task = result["tasks"]["description"]
    # Valid but wrong: a Must go term kept in one case, a Must stay term
    # dropped in the other.
    assert task["candidate"]["replies_valid"] == 2
    assert task["candidate"]["score"]["correct"] == 0
    assert task["reference"]["score"]["correct"] == 2
    assert task["verdict"] == "failed"
    assert task["difference"] == -2.0
    assert "0 of 2 descriptions right, against 2 for the reference." in text


def test_an_unreadable_description_reply_fails_the_task(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    fake.replies[(CANDIDATE, "description_rewrite")] = lambda body: json.dumps(
        {"description": "Text.", "disposition": "publish"}
    )
    code, _text, result = _run(
        _options(sealed, key_file, tasks="description"), tmp_path / "run", fake
    )
    assert code == 2
    assert result["tasks"]["description"]["verdict"] == "failed"
    assert result["tasks"]["description"]["failures"] == {"malformed_response": 2}


# ------------------------------------------------------------------- taste


def _taste_text(body: dict[str, Any]) -> str:
    return str(body["messages"][0]["content"][0]["text"])


def test_taste_build_and_judge_are_qualified_separately(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    fake.replies[(CANDIDATE, "cover_taste_profile")] = lambda body: json.dumps(
        {"sections": {"drawn_to": ["Art."]}}
    )
    code, _text, result = _run(_options(sealed, key_file), tmp_path / "run", fake)
    assert code == 2
    verdicts = _verdicts(result)
    assert verdicts["taste-profile"] == "failed"
    assert verdicts["suggestions"] == "passed"
    assert result["tasks"]["taste-profile"]["failures"] == {"output_rejected": 3}
    # Nothing is judged under a rejected profile.
    assert fake.posts(REFERENCES["judge"], "cover_taste_verdict") == 6


def test_a_verdict_naming_no_alternative_fails_suggestions(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()

    def keep_unknown(body: dict[str, Any]) -> str:
        return json.dumps({**_verdict(body), "candidate": "taste_choice_" + "0" * 64})

    fake.replies[(CANDIDATE, "cover_taste_verdict")] = keep_unknown
    code, _text, result = _run(
        _options(sealed, key_file, tasks="suggestions"), tmp_path / "run", fake
    )
    assert code == 2
    task = result["tasks"]["suggestions"]
    assert task["verdict"] == "failed"
    assert task["failures"] == {"output_rejected": 6}
    assert task["candidate"]["score"]["correct"] == 0
    assert task["reference"]["score"]["correct"] == 6


def test_both_roles_see_byte_identical_packets_and_share_reference_profiles(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    fake.replies[(CANDIDATE, "cover_taste_profile")] = lambda body: json.dumps(
        {
            "sections": {
                "drawn_to": ["Calm art."],
                "avoid": [],
                "trade_offs": [],
                "keep_or_switch": [],
            }
        }
    )
    code, _text, _result = _run(_options(sealed, key_file), tmp_path / "run", fake)
    assert code == 0
    builds = [
        b
        for b in fake.bodies
        if b["response_format"]["json_schema"]["name"] == "cover_taste_profile"
    ]
    by_model: dict[str, list[str]] = {}
    for body in builds:
        by_model.setdefault(body["model"], []).append(_taste_text(body))
    assert by_model[CANDIDATE] == by_model[REFERENCES["build"]]
    assert len(set(by_model[CANDIDATE])) == 3
    judged = [
        b
        for b in fake.bodies
        if b["response_format"]["json_schema"]["name"] == "cover_taste_verdict"
    ]
    candidate = [_taste_text(b) for b in judged if b["model"] == CANDIDATE]
    reference = [_taste_text(b) for b in judged if b["model"] == REFERENCES["judge"]]
    # The candidate judge sees exactly the reference judge's packets under the
    # reference profiles; the reference profiles are built once for both tasks.
    assert len(candidate) == 6 and len(reference) == 12
    assert set(candidate) < set(reference)
    assert fake.posts(REFERENCES["build"]) == 3


# -------------------------------------------------------------- stop rules


def test_the_cap_stops_before_a_request_that_could_pass_it(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    options = _options(sealed, key_file, "--spend-cap-usd", "0.04", tasks="cover")
    code, text, result = _run(options, tmp_path / "run", fake)
    assert code == 2
    assert fake.posts() == 0
    assert result["stopped"] == "spending_cap"
    assert result["tasks"]["cover"]["verdict"] == "incomplete"
    assert text.splitlines() == [
        "Cover review incomplete: 0 of 4 requests answered.",
        "Spent $0.00 of $0.04.",
        "Stopped before a request that could pass the spending cap. Raise "
        "--spend-cap-usd, or lower --builds or leave a task out of --tasks, then run "
        "the preflight again.",
    ]


@pytest.mark.parametrize(
    ("fake", "stopped", "posts"),
    [
        (Fake(charge=None), "unknown_charge", 1),
        (Fake(charge=5), "charge_above_ceiling", 1),
        (Fake(status=429), "consecutive_failures", 5),
    ],
    ids=["unknown_charge", "charge_above_ceiling", "five_failures"],
)
def test_a_run_stops_on_the_smoke_rules(
    sealed: Path, key_file: Path, tmp_path: Path, fake: Fake, stopped: str, posts: int
) -> None:
    code, text, result = _run(
        _options(sealed, key_file, tasks="cover,description"), tmp_path / "run", fake
    )
    assert code == 2
    assert fake.posts() == posts
    assert result["stopped"] == stopped
    assert set(_verdicts(result).values()) == {"incomplete"}
    assert mq._STOPPED[stopped] in text


def test_refusals_cost_nothing_and_count_as_failures(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    code, text, result = _run(
        _options(sealed, key_file, tasks="cover,description"),
        tmp_path / "run",
        Fake(status=429),
    )
    assert result["spent_usd"] == "0"
    assert result["failures"] == {"rate_limited": 5}
    # Five requests were sent and refused: none was answered.
    assert text.splitlines() == [
        "Cover review incomplete: 0 of 4 requests answered.",
        "Description advice incomplete: 0 of 4 requests answered.",
        "Spent $0.00 of $10.00.",
        "Failures: 5 rate_limited. The guide says what each means.",
        "Stopped after five failures in a row. Put right what the failures line "
        "names, then run the preflight again.",
    ]


def test_ctrl_c_during_a_request_is_recorded_with_its_charge(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    posted: list[str] = []

    def interrupt(body: dict[str, Any]) -> None:
        posted.append(body["model"])
        if len(posted) == 2:
            raise KeyboardInterrupt

    fake.on_post = interrupt
    code, text, result = _run(
        _options(sealed, key_file, tasks="description"), tmp_path / "run", fake
    )
    assert code == 2
    assert result["stopped"] == "interrupted"
    # The interrupted request may have been charged, so its charge is unknown.
    assert result["unknown_charges"] == 1
    assert result["spent_usd"] == "0.001"
    assert "One request's charge is unknown." in text
    assert mq._STOPPED["interrupted"] in text


def test_ctrl_c_between_requests_stops_the_run(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    calls: list[int] = []

    def transport() -> httpx.BaseTransport:
        # Two price checks, two requests, then Ctrl-C before the third.
        calls.append(1)
        if len(calls) == 5:
            raise KeyboardInterrupt
        return fake()

    _status, text = _main(
        ["preflight", *_options(sealed, key_file, tasks="description")], Fake()
    )
    out = io.StringIO()
    code = mq.main(
        [
            "run",
            *_options(sealed, key_file, tasks="description"),
            "--output",
            str(tmp_path / "run"),
            "--confirm",
            _code(text),
        ],
        out=out,
        transport=transport,
    )
    assert code == 2
    result = json.loads((tmp_path / "run" / "result.json").read_bytes())
    assert result["stopped"] == "interrupted"
    assert fake.posts() == 2
    assert result["unknown_charges"] == 0


def test_a_reply_holding_the_key_stops_the_run_unsaved(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    fake.replies[(CANDIDATE, "description_rewrite")] = lambda body: json.dumps(
        {"description": f"A story about {KEY}.", "disposition": "ready"}
    )
    output = tmp_path / "run"
    code, text, result = _run(
        _options(sealed, key_file, tasks="description"), output, fake
    )
    assert code == 2
    assert fake.posts() == 1
    assert result["stopped"] == "key_in_reply"
    assert mq._STOPPED["key_in_reply"] in text
    for path in output.rglob("*.json"):
        assert KEY.encode() not in path.read_bytes()


def test_taste_requests_get_the_adapters_longer_deadline(
    sealed: Path, key_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deadlines: list[tuple[bool, float]] = []
    engine = mq.ENGINES["openrouter"]

    def meter(delegate: httpx.BaseTransport, paid: bool, deadline: float) -> Any:
        deadlines.append((paid, deadline))
        return engine.meter(delegate, paid, deadline)

    monkeypatch.setitem(mq.ENGINES, "openrouter", replace(engine, meter=meter))
    code, _text, _result = _run(
        _options(sealed, key_file, tasks="description,suggestions"),
        tmp_path / "run",
        Fake(),
    )
    assert code == 0
    paid = [deadline for is_paid, deadline in deadlines if is_paid]
    # Two description requests, then three builds and twelve judgements.
    assert paid == [30.0] * 4 + [300.0] * 15


@pytest.mark.parametrize(
    ("deadline", "cut"),
    [(None, True), (300.0, False)],
    ids=["smoke_default", "taste_deadline"],
)
def test_the_charge_transport_honours_its_deadline(
    monkeypatch: pytest.MonkeyPatch, deadline: float | None, cut: bool
) -> None:
    clock = iter(float(second) for second in range(0, 10_000, 100))
    monkeypatch.setattr(smoke.time, "monotonic", lambda: next(clock))

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(b'{"usage":{"cost":0.25}}'))

    paid = (
        smoke.ChargeTransport(httpx.MockTransport(respond), paid=True)
        if deadline is None
        else smoke.ChargeTransport(
            httpx.MockTransport(respond), paid=True, deadline_seconds=deadline
        )
    )
    with httpx.Client(transport=paid) as client:
        request = lambda: client.post(  # noqa: E731
            "https://openrouter.ai/api/v1/chat/completions", content=b"{}"
        )
        if cut:
            with pytest.raises(httpx.ReadTimeout):
                request()
        else:
            assert request().status_code == 200
            assert paid.charge == Decimal("0.25")


# ------------------------------------------------------- reference reuse


def test_a_matching_reference_run_is_reused_without_reference_requests(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    first = tmp_path / "first"
    code, _text, earlier = _run(_options(sealed, key_file), first, Fake())
    assert code == 0
    fake = Fake()
    options = _options(sealed, key_file, "--reference-run", str(first))
    _status, text = _main(["preflight", *options], Fake())
    assert f"Reference for cover review: replies from the run in {first}" in text
    assert "Cover review: 2 requests (2 for the candidate, 0 for the reference)" in text
    code, _text, result = _run(options, tmp_path / "second", fake)
    assert code == 0
    assert _verdicts(result) == dict.fromkeys(mq.TASKS, "passed")
    # Only the candidate's requests and the reference judge's picks under the
    # candidate's own profiles are sent.
    assert fake.posts() == 19
    assert fake.posts(REFERENCES["build"]) == 0
    assert fake.posts(REFERENCES["cover"], "cover_observation") == 0
    assert fake.posts(REFERENCES["judge"], "cover_taste_verdict") == 6
    assert result["reference_run"] == earlier["plan_code"]
    assert result["spent_usd"] == "0.019"
    assert result["tasks"]["cover"]["reference"]["requests_sent"] == 0
    assert result["tasks"]["cover"]["reference"]["replies_valid"] == 2


def test_a_reference_run_that_does_not_match_is_refused(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    first = tmp_path / "first"
    _run(_options(sealed, key_file, tasks="cover"), first, Fake())
    fake = Fake()
    for extra in (
        ["--builds", "2", "--reference-run", str(first)],
        ["--cover-vocabulary", "revised", "--reference-run", str(first)],
    ):
        with pytest.raises(qp.PackRefused, match="does not match this pack"):
            _main(["preflight", *_options(sealed, key_file, *extra)], fake)
    with pytest.raises(qp.PackRefused, match="does not match this pack"):
        _main(
            [
                "preflight",
                *_options(sealed, key_file, "--reference-run", str(first)),
            ],
            fake,
        )
    with pytest.raises(qp.PackRefused, match="is not a qualifier run"):
        _main(
            [
                "preflight",
                *_options(sealed, key_file, "--reference-run", str(tmp_path)),
            ],
            fake,
        )
    assert fake.posts() == 0


# ------------------------------------------------------------- the plan code


def test_the_code_changes_with_every_bound_option_the_pack_and_prices(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    def code(*extra: str, tasks: str = ALL_TASKS, fake: Fake | None = None) -> str:
        options = _options(sealed, key_file, *extra, tasks=tasks)
        return _code(_main(["preflight", *options], fake or Fake())[1])

    codes = [
        code(),
        code("--spend-cap-usd", "4"),
        code("--builds", "2"),
        code("--cover-vocabulary", "revised"),
        code(tasks="cover,description"),
        code(fake=Fake(pricing={"prompt": "0.000003", "completion": "0.000002"})),
    ]
    assert code() == codes[0]
    answers = json.loads((sealed / "taste" / "answers.json").read_bytes())
    case = next(iter(answers["answers"]))
    answers["answers"][case]["art"] = "A"
    path = sealed / "taste" / "answers.json"
    path.chmod(0o600)
    path.write_bytes(canonical_json(answers).encode("utf-8"))
    qp.seal(sealed)
    codes.append(code())
    assert len(set(codes)) == len(codes)


def test_a_wrong_code_or_a_used_folder_sends_nothing(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    options = _options(sealed, key_file, tasks="cover")
    _status, text = _main(["preflight", *options], Fake())
    fake = Fake()
    with pytest.raises(qp.PackRefused, match="does not match this plan"):
        _main(
            ["run", *options, "--output", str(tmp_path / "a"), "--confirm", "0" * 16],
            fake,
        )
    (tmp_path / "taken").mkdir()
    with pytest.raises(qp.PackRefused, match="already exists"):
        _main(
            [
                "run",
                *options,
                "--output",
                str(tmp_path / "taken"),
                "--confirm",
                _code(text),
            ],
            fake,
        )
    assert fake.posts() == 0


def test_a_pack_changed_after_the_seal_is_refused(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    path = sealed / "description" / "answers.json"
    path.write_bytes(path.read_bytes().replace(b"ready", b"either", 1))
    fake = Fake()
    with pytest.raises(qp.PackRefused, match="changed after it was sealed"):
        _main(["preflight", *_options(sealed, key_file)], fake)
    assert fake.exchanges == []


def test_score_refuses_another_pack(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    output = tmp_path / "run"
    _run(_options(sealed, key_file, tasks="cover"), output, Fake())
    qp.label_covers(sealed)
    answers = sealed / "cover" / "answers.json"
    document = json.loads(answers.read_bytes())
    case = next(iter(document["answers"]))
    reference = next(iter(document["answers"][case]))
    document["answers"][case][reference]["composition"] = "busy"
    answers.write_bytes(canonical_json(document).encode("utf-8"))
    qp.seal(sealed)
    with pytest.raises(qp.PackRefused, match="was not made from this pack"):
        _main(["score", "--run", str(output), "--pack", str(sealed)], Fake())


# -------------------------------------------------------- candidate and key


@pytest.mark.parametrize(
    ("candidate", "message"),
    [
        (CANDIDATE, "Name the candidate as engine and model"),
        ("openrouter:", "Name the candidate as engine and model"),
        (f"anthropic:{CANDIDATE}", "anthropic is not an engine this tool can use yet"),
        ("openrouter:not a model", "is not a model id openrouter accepts"),
    ],
    ids=["missing_colon", "missing_model", "unknown_engine", "invalid_model"],
)
def test_a_candidate_must_name_a_known_engine_and_model(
    candidate: str, message: str
) -> None:
    with pytest.raises(qp.PackRefused, match=message):
        mq.parse_candidate(candidate)


def test_an_openrouter_model_id_may_hold_a_colon() -> None:
    assert mq.parse_candidate("openrouter:vendor/model:free") == (
        "openrouter",
        "vendor/model:free",
    )


def test_the_key_file_must_be_owner_only(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    key_file.chmod(0o644)
    with pytest.raises(qp.PackRefused, match="Run chmod 600 on it"):
        _main(["preflight", *_options(sealed, key_file)], fake)
    key_file.chmod(0o600)
    link = tmp_path / "link"
    os.symlink(key_file, link)
    with pytest.raises(qp.PackRefused, match="could not be read"):
        _main(["preflight", *_options(sealed, link)], fake)
    with pytest.raises(qp.PackRefused, match="could not be read"):
        _main(["preflight", *_options(sealed, tmp_path / "missing")], fake)
    key_file.write_text("two words\n", encoding="utf-8")
    with pytest.raises(qp.PackRefused, match="must hold only your OpenRouter key"):
        _main(["preflight", *_options(sealed, key_file)], fake)
    assert fake.exchanges == []


@pytest.mark.parametrize(
    "tasks",
    ["covers", "cover,cover", ""],
    ids=["unknown_task", "repeated_task", "empty"],
)
def test_tasks_are_closed(tasks: str) -> None:
    with pytest.raises(qp.PackRefused, match="--tasks takes cover"):
        mq.parse_tasks(tasks)


# ---------------------------------------------------------- the engine seam


class StubAdapter:
    """An engine adapter that is not OpenRouter's, recording every call; it
    answers through a real adapter on the fake transport."""

    calls: list[str] = []

    def __init__(self, key: str, model: str, *, transport: Any) -> None:
        from mechanical_librarian.adapters.reviewers.openrouter import (
            OpenRouterReviewer,
        )

        self._inner = OpenRouterReviewer(key, model, transport=transport)

    def __getattr__(self, name: str) -> Any:
        StubAdapter.calls.append(name)
        return getattr(self._inner, name)


def test_the_runners_reach_an_engine_only_through_its_record(
    sealed: Path, key_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_direct_adapter(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the runners built an adapter themselves")

    engine = mq.ENGINES["openrouter"]
    stub = mq.Engine(
        StubAdapter,
        {kind: profile for kind, profile in engine.profiles.items()},
        engine.prices,
        engine.meter,
    )
    monkeypatch.setattr(mq, "OpenRouterReviewer", no_direct_adapter)
    monkeypatch.setattr(mq, "ENGINES", {"openrouter": stub})
    StubAdapter.calls = []
    code, _text, result = _run(_options(sealed, key_file), tmp_path / "run", Fake())
    assert code == 0
    assert set(StubAdapter.calls) == {
        "probe",
        "probe_description",
        "run",
        "run_description",
        "run_taste_build",
        "run_taste_judge",
        "close",
    }
    assert StubAdapter.calls.count("run_taste_judge") == 18


def test_a_rejected_reference_reply_is_wrong_for_the_reference_only(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    fake = Fake()
    fake.replies[(REFERENCES["cover"], "cover_observation")] = lambda body: "{}"
    first = tmp_path / "first"
    code, _text, result = _run(_options(sealed, key_file, tasks="cover"), first, fake)
    cover = result["tasks"]["cover"]
    assert code == 0
    assert cover["verdict"] == "passed"
    assert cover["failures"] == {"output_rejected": 2}
    assert cover["reference"]["score"]["errors"] == 32
    # Reused, the same rejected replies still count against the reference.
    options = _options(sealed, key_file, "--reference-run", str(first), tasks="cover")
    code, _text, again = _run(options, tmp_path / "second", Fake())
    assert code == 0
    assert again["tasks"]["cover"]["reference"]["score"]["errors"] == 32
    assert again["tasks"]["cover"]["reference"]["replies_reused"] == 2
    assert again["failures"] == {}


# ------------------------------------------------------------- round 2


def test_a_rejected_reference_build_is_wrong_for_the_reference(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    """S6 and amendment 1: the reference judge's picks under a refused
    reference profile score as no verdict for the reference, so taste profiles
    stays scorable; suggestions is incomplete, since the candidate judge has
    no profile to work from."""
    fake = Fake()
    builds: list[int] = []

    def first_refused(body: dict[str, Any]) -> str:
        builds.append(1)
        if len(builds) == 1:
            return json.dumps({"sections": {"drawn_to": ["Art."]}})
        return _DEFAULT_REPLIES["cover_taste_profile"](body)

    fake.replies[(REFERENCES["build"], "cover_taste_profile")] = first_refused
    code, text, result = _run(_options(sealed, key_file), tmp_path / "first", fake)
    assert code == 2
    verdicts = _verdicts(result)
    taste = result["tasks"]["taste-profile"]
    assert verdicts["taste-profile"] == "passed"
    assert taste["candidate"]["score"]["correct"] == 6
    assert taste["reference"]["score"]["correct"] == 4
    assert taste["reference"]["score"]["no_verdict"] == 2
    assert taste["failures"] == {"output_rejected": 1}
    assert verdicts["suggestions"] == "incomplete"
    assert "Suggestions incomplete: 11 of 15 requests answered." in text
    # Reused, the refused build reads the same way.
    options = _options(sealed, key_file, "--reference-run", str(tmp_path / "first"))
    code, _text, again = _run(options, tmp_path / "second", Fake())
    assert _verdicts(again)["taste-profile"] == "passed"
    assert again["tasks"]["taste-profile"]["reference"]["score"]["correct"] == 4
    assert _verdicts(again)["suggestions"] == "incomplete"


def test_preflight_warns_when_the_worst_case_is_above_the_cap(
    sealed: Path, key_file: Path
) -> None:
    options = _options(sealed, key_file, "--spend-cap-usd", "0.01", tasks="cover")
    code, text = _main(["preflight", *options], Fake())
    assert code == 0
    lines = text.splitlines()
    index = lines.index(
        "Spending cap: $0.01. The run stops before any request that could pass it."
    )
    assert lines[index + 1] == (
        "The worst case is above the cap, so the run stops early if its charges come "
        "near the cap."
    )


def test_an_output_folder_needs_its_parent(
    sealed: Path, key_file: Path, tmp_path: Path
) -> None:
    options = _options(sealed, key_file, tasks="cover")
    _status, text = _main(["preflight", *options], Fake())
    fake = Fake()
    output = tmp_path / "missing" / "run"
    message = (
        f"{tmp_path / 'missing'} does not exist. Make it first, or pass a folder "
        "inside one that does."
    )
    with pytest.raises(qp.PackRefused) as refused:
        _main(
            ["run", *options, "--output", str(output), "--confirm", _code(text)], fake
        )
    assert str(refused.value) == message
    assert fake.posts() == 0


def test_a_text_only_model_is_told_which_tasks_to_leave_out(
    sealed: Path, key_file: Path
) -> None:
    fake = Fake()
    fake.text_only.add(CANDIDATE)
    with pytest.raises(qp.PackRefused) as refused:
        _main(["preflight", *_options(sealed, key_file, tasks="cover")], fake)
    assert str(refused.value) == (
        f"OpenRouter refused the model check for {CANDIDATE}. Nothing was sent. "
        "This model cannot read images. Leave cover, taste-profile and suggestions "
        "out of --tasks."
    )
    assert fake.posts() == 0


def test_the_charge_stop_names_its_next_step() -> None:
    assert mq._STOPPED["charge_above_ceiling"] == (
        "Stopped because a request cost more than its worst case, so the spending "
        "cap cannot be relied on. Check the charge in your OpenRouter activity."
    )


@pytest.mark.parametrize(
    ("count", "expected"),
    [(0, "0 requests"), (1, "1 request"), (2, "2 requests"), (1200, "1,200 requests")],
    ids=["zero", "one", "two", "thousands"],
)
def test_counts_are_singular_for_one(count: int, expected: str) -> None:
    assert qp.counted(count, "request") == expected
