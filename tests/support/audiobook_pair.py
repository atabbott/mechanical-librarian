"""An audiobook whose title and subtitle Automatic writes together (ADR-0073),
over a fake Audiobookshelf item, and the lane that plans and applies the pair."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_item import (
    AudiobookshelfItemReader,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.audiobook_reports import (
    publish_audiobook_preview,
    synthetic_audiobook_bibliographic_report,
)
from tests.support.audiobookshelf_targets import (
    FieldEffectTargetCase,
    synthetic_audio_file,
)
from tests.support.field_effects import CAPABILITY


@pytest.fixture
def audiobook_pair(tmp_path, effects):
    out = tmp_path
    report = synthetic_audiobook_bibliographic_report()
    case = FieldEffectTargetCase()
    env = effects
    state = SimpleNamespace(repo=None, case=case, env=env)
    authors = next(
        f.value for f in report.target.fields if f.destination.value == "authors"
    )
    assert type(authors) is tuple and all(type(name) is str for name in authors)
    try:
        case.detail.update(isInvalid=False, isMissing=False)
        case.detail["media"].update(
            audioFiles=[synthetic_audio_file("synthetic.m4b")],
            metadata={
                "title": "Synthetic Journey: A Tale of Courage",
                "authors": [{"name": name} for name in authors],
            },
        )
        reader = AudiobookshelfItemReader(
            client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json=case.detail,
                    )
                )
            ),
            endpoint="https://abs.example.invalid",
            library_id="library-1",
            service_path="/library",
            maximum_bytes=65536,
        )
        before = reader.read("item-1")
        report = MetadataReport.create(
            target=replace(
                report.target, connection="primary", item="item-1", fields=before.fields
            ),
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
            audio=report.audio,
        )
        state.report = report
        state.reader = reader
        state.repo = open_repository(out / "state.sqlite")
        state.case_id, _ = publish_audiobook_preview(
            state.repo,
            report,
            ("title_layout", "subtitle"),
            selected_options={
                "title_layout": "title_and_subtitle",
                "subtitle": "corroborated_split",
            },
        )
        state.repo.persist_shadow_outcome(state.case_id, 4)
        state.decisions = {
            d.destination: d
            for raw in state.repo.get_review_case_decisions(state.case_id)
            if (d := AutomaticDecision.from_json(raw)).destination
            in ("title", "subtitle")
        }
        state.repo.grant_field_effect_consents(
            "primary", ("audio",), ("title", "subtitle"), 5
        )

        def reopen():
            state.repo.close()
            state.repo = open_repository(out / "state.sqlite")
            state.authority = PersistedFieldEffectAuthority(state.repo)
            state.service = env.persisted_service(
                state.repo, case.target, state.authority
            )

        state.reopen = reopen
        reopen()
        state.plan = lambda: state.service.plan_title_subtitle(
            state.decisions["title"],
            state.decisions["subtitle"],
            title_capability_digest=CAPABILITY,
            subtitle_capability_digest=CAPABILITY,
        )
        state.patches = lambda: [
            json.loads(r.content) for r in case.requests if r.method == "PATCH"
        ]
        yield state
    finally:
        if state.repo:
            state.repo.close()
        case.close()


def _pair_lane(pair):
    return ContinuousGuardedApplication(
        pair.repo,
        {("primary", "audio"): pair.service},
        {("primary", "audio"): pair.env.capabilities},
        pair.authority,
        (("primary", "audio"),),
        pair.env.clock,
        lambda *_: None,
    )
