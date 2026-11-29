"""The model qualifier's preflight, run and score, against fakes only.

No test here reaches a model or provider: every exchange goes to an
``httpx`` MockTransport, and every pack is synthetic, built with the pack
tests' own fixtures.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from pydantic import ValidationError

from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewerError,
    ContainedReviewRequest,
    canonical_json,
)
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
