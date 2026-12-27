"""Doubles for the reviewer services an owner connects."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterAccountStatus
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterFailure,
    OpenRouterReviewerError,
)


@dataclass
class _OpenRouter:
    key: str
    model: str
    calls: list[tuple[str, str]]
    fail: bool = False

    def probe(self):
        self.calls.append(("probe", self.model))
        if self.fail:
            raise RuntimeError("typed provider failure")
        return OpenRouterAccountStatus(
            tier="free",
            model=self.model,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
        )

    def run(self, *_args, sent=None):
        self.calls.append(("run", self.model))
        if self.fail:
            raise RuntimeError("typed provider failure")
        if sent is not None:
            sent()
        return "{}"

    def probe_description(self):
        from dataclasses import replace

        return replace(
            self.probe(),
            observed_at=1,
            prompt_price="0.000001",
            completion_price="0.000002",
            request_price="0",
        )

    def run_description(self, profile, instruction, packet, schema, *, sent=None):
        return self.run(profile, instruction, packet, schema, (), sent=sent)

    def run_taste_build(self, *_args):
        self.calls.append(("taste", self.model))
        raise RuntimeError("typed provider failure")

    def run_taste_judge(self, *_args, sent=None):
        self.calls.append(("judge", self.model))
        raise RuntimeError("typed provider failure")

    def close(self):
        self.calls.append(("close", self.model))


@dataclass
class _Lab:
    engine: str
    key: str
    model: str
    calls: list[tuple[str, str, str]]
    fail: OpenRouterFailure | None = None

    def check(self) -> None:
        self.calls.append(("check", self.engine, self.model))
        if self.fail is not None:
            raise OpenRouterReviewerError(self.fail)

    def run(
        self,
        profile: bytes,
        *_args: object,
        sent: Callable[[], object] | None = None,
    ) -> str:
        self.calls.append(("run", self.engine, profile.decode()))
        if sent is not None:
            sent()
        return "{}"

    def run_description(
        self,
        profile: bytes,
        *_args: object,
        sent: Callable[[], object] | None = None,
    ) -> str:
        self.calls.append(("describe", self.engine, profile.decode()))
        if sent is not None:
            sent()
        return "{}"

    def run_taste_build(self, *_args: object) -> object:
        raise AssertionError("opening a taste client runs nothing")

    def run_taste_judge(self, *_args: object, sent: object = None) -> object:
        raise AssertionError("opening a taste client runs nothing")

    def close(self) -> None:
        self.calls.append(("close", self.engine, self.model))
