"""Real report constructors for synthetic description advice proofs."""

from __future__ import annotations

import hashlib
import itertools
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.description_advice import DescriptionAdviceService
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterAccountStatus,
    ReviewerProvisioningStatus,
    openrouter_profile,
)
from mechanical_librarian.application.reviewer_host import ReviewerHostStatus
from mechanical_librarian.domain import description_advice as description_advice_domain
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceBinding,
    DescriptionAdviceCandidate,
    DescriptionAdviceSettings,
    DescriptionAdviserIdentity,
    DescriptionPreferences,
    description_digest,
)
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    ProviderCandidate,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.proposal_evidence import _claim, _target_work_candidate
from tests.support.proposal_evidence import _report as _proposal_report
from tests.unit.test_reviewer_access_application import _Auth

# The OpenRouter model the synthetic description adviser runs on, and the key
# its selection is saved with.
DESCRIPTION_MODEL = "openai/gpt-5.6-sol"
DESCRIPTION_KEY = "synthetic-openrouter-key-0000"


# The contained reviewer's arguments, for a test that runs only OpenRouter:
# nothing is provisioned, so selecting or running it is refused.
UNUSED_CODEX: dict = {
    "codex_auth": _Auth("ready"),
    "codex_provisioning": lambda _refresh: ReviewerProvisioningStatus(
        False, "profile_not_provisioned"
    ),
    "codex_host": lambda: ReviewerHostStatus(True, None, 2 * 1024**3),
    "codex_binding": lambda: pytest.fail("unexpected contained reviewer"),
}


class DescriptionOpenRouter:
    """An OpenRouter client that reports a priced model and runs the
    description request on ``runner``; a cover request fails the test."""

    def __init__(self, model: str, runner) -> None:
        self._model = model
        self._runner = runner

    def probe_description(self) -> OpenRouterAccountStatus:
        return OpenRouterAccountStatus(
            tier="paid",
            model=self._model,
            input_modalities=("text",),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
            prompt_price="0.000001",
            completion_price="0.000002",
            request_price="0",
        )

    def run_description(self, profile, instruction, packet, schema) -> str:
        return self._runner(profile, instruction, packet, schema, ())

    def probe(self) -> OpenRouterAccountStatus:
        return OpenRouterAccountStatus(
            tier="paid",
            model=self._model,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
        )

    def run(self, *_args):
        pytest.fail("unexpected cover request")

    def close(self) -> None:
        return None


def select_openrouter_description(
    repository, runner, model: str = DESCRIPTION_MODEL
) -> ReviewerAccessOperations:
    """Reviewer access with OpenRouter selected for descriptions, whose
    requests ``runner`` answers; the store binds the composed identity."""
    access = ReviewerAccessOperations(
        repository.reviewer_access_store(),
        **UNUSED_CODEX,
        openrouter_factory=lambda _key, selected: DescriptionOpenRouter(
            selected, runner
        ),
    )
    access.configure_openrouter(
        expected_revision=access.read().revision,
        api_key=DESCRIPTION_KEY,
        model=model,
        task="description_rewrite",
    )
    return access


def _description_candidate(
    provider: str,
    identity: str,
    work_identity: str,
    description: str,
) -> ProviderCandidate:
    candidate = _target_work_candidate(provider, identity, work_identity)
    return replace(
        candidate,
        claims=tuple(
            _claim(
                provider,
                identity,
                ClaimKind.DESCRIPTION,
                description,
                scope=ClaimScope.WORK,
                order=claim.raw_order,
            )
            if claim.kind is ClaimKind.DESCRIPTION
            else claim
            for claim in candidate.claims
        ),
    )


def _preserved_description_report():
    """A description every source repeats, so the owner has no choice to make."""
    source, *_ = _automatic_no_change_inputs("description_preserved")
    return _proposal_report(
        fields=tuple(
            replace(field, value="A qualified description.")
            if field.destination.value == "description"
            else field
            for field in source.target.fields
        ),
        local_claims=source.local_claims,
        providers=source.providers,
    )


def _prepared(
    tmp_path: Path,
    *,
    automatic: bool = True,
    disposition: str = "ready",
    description: str = "Authored synthetic description.",
    same_current: bool = False,
    pipeline_probe=None,
    output_transform=None,
    during_dispatch=None,
    report_override=None,
    bound_identity=None,
    result_current=True,
    automatic_policy: tuple[str, str] | None = None,
    ask_only_policy: bool = False,
):
    """Prepare description advice for one admitted case in Automatic.

    ``automatic_policy`` chooses the automatic category and option instead of
    the description one, so that no field decision is made for the
    description.  ``ask_only_policy`` then activates a policy with no
    automatic destination, still in Automatic, before advice is prepared.
    Without a description decision the case is the current one.
    ``bound_identity`` is the passive model and profile the advice store
    checks advice against; a test changes what it returns to drift it.
    """
    repository = open_repository(tmp_path / "reports.sqlite")
    report, category, option, _ = _automatic_no_change_inputs("description_preserved")
    if report_override is not None:
        report = report_override
    if automatic_policy is not None:
        category, option = automatic_policy
    existing = _automatic_decisions(
        SimpleNamespace(repository=repository), report, category, option, qualified=True
    )
    if ask_only_policy:
        _activate_ask_only_policy(repository, report)
    deterministic = next(
        (decision for decision in existing if decision.destination == "description"),
        None,
    ) or _current_case(repository)
    calls = []
    identity = bound_identity or (
        lambda: (DESCRIPTION_MODEL, openrouter_profile(DESCRIPTION_MODEL))
    )

    def runner(profile, instruction, inputs, schema, images):
        assert profile == openrouter_profile(DESCRIPTION_MODEL)
        assert images == ()
        request = ContainedReviewRequest(
            instruction.decode(), inputs.decode(), schema.decode()
        )
        calls.append(request)
        if during_dispatch is not None:
            during_dispatch(repository, access, binding, deterministic)
        response = canonical_json(
            {
                "request_sha256": request.digest,
                "result": {
                    "description": next(
                        field.value
                        for field in report.target.fields
                        if field.destination.value == "description"
                    )
                    if same_current
                    else description,
                    "disposition": disposition,
                },
            }
        )

        return response if output_transform is None else output_transform(response)

    access = select_openrouter_description(repository, runner)
    settings = DescriptionAdviceSettings(automatic_application=automatic)
    store = repository.description_advice_store()
    store.bind_settings(settings)
    store.bind_identity(
        lambda engine, _model: (
            (identity()[0], hashlib.sha256(identity()[1]).hexdigest())
            if engine == "openrouter"
            else None
        )
    )
    binding = DescriptionAdviceBinding(
        review_case_id=deterministic.review_case_id,
        report_id=report.report_id,
        proposal_set_id=deterministic.proposal_set_id,
        target_fingerprint=report.target.fingerprint,
        policy_generation=repository._connection.execute(
            "SELECT generation FROM metadata_policy_state"
        ).fetchone()[0],
        access_revision=2,
        preferences_digest=description_digest(settings.model_dump()),
    )
    if pipeline_probe is not None:
        pipeline_probe(repository, report, deterministic, access, calls)
    expected_calls = max(1, len(calls))
    service = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 10
    )
    candidate = service.prepare(
        report, binding, lambda: store.binding_is_current(binding)
    )
    assert (candidate is not None) == (output_transform is None and result_current)
    assert len(calls) == expected_calls
    assert (
        service.prepare(report, binding, lambda: store.binding_is_current(binding))
        == candidate
    )
    assert len(calls) == expected_calls
    if not result_current:
        historical = store.read(binding.review_case_id)["candidate"]
        candidate = DescriptionAdviceCandidate.model_validate(historical)
    return repository, store, binding, candidate, deterministic


def _current_case(repository) -> SimpleNamespace:
    """The one current case, as a decision's case and proposal set name it."""
    ((review_case_id, proposal_set_id),) = repository._connection.execute(
        "SELECT c.review_case_id,c.proposal_set_id FROM current_review_case_lineages l "
        "JOIN review_cases c ON c.review_case_id=l.review_case_id"
    ).fetchall()
    return SimpleNamespace(
        destination="description",
        review_case_id=review_case_id,
        proposal_set_id=proposal_set_id,
    )


def _activate_ask_only_policy(repository, report) -> None:
    """Activate a policy with no automatic destination in Automatic and
    readmit the report's work under it."""
    active_policy_id, generation = repository._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    profile = MetadataPolicyProfile.create(
        "Ask only",
        dict(DEFAULT_OPTIONS),
        {
            name: "unsupported" if name == "explicit" else "ask"
            for name in OPTION_CATALOGUE
        },
    )
    resolved = resolve_policy(profile, report.target.library)
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        active_policy_id,
        ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
        5,
        expected_active_generation=generation,
    )
    proposal_set = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish_proposal(proposal_set)
    repository.admit_review_case(proposal_set)


def _guarded_application(repository, root, authority):
    from mechanical_librarian.adapters.field_effect_fakes import (
        FakeBackupReadiness,
        FakeCapabilityObserver,
        FakeDependencyCurrentness,
        FakeForwardReevaluation,
        FakePreclaimHook,
        FakeTargetService,
        PrivateCoverRecoveryStore,
    )
    from mechanical_librarian.adapters.field_effect_runtime import (
        PersistedEffectConsent,
    )
    from mechanical_librarian.application.field_effects import GuardedFieldApplication
    from tests.support.field_effects import CAPABILITY, Clock

    repository.grant_field_effect_consents("primary", ("ebooks",), ("description",), 12)
    from mechanical_librarian.domain.field_effect import field_value_version

    class CanonicalTarget(FakeTargetService):
        def _write(self, plan, value):
            super()._write(plan, value)
            self._versions[self._key(plan)] = field_value_version(
                plan.destination, value
            )

    target = CanonicalTarget()
    application = GuardedFieldApplication(
        repository,
        target,
        FakeBackupReadiness(),
        FakeCapabilityObserver(CAPABILITY),
        authority,
        FakeDependencyCurrentness(),
        PersistedEffectConsent(repository),
        PrivateCoverRecoveryStore(root / "recovery", lambda _plan: b"synthetic"),
        FakeForwardReevaluation(),
        Clock(),
        FakePreclaimHook(),
        FakePreclaimHook(),
        FakePreclaimHook(),
    )
    return application, target


def _contained_profile(root: Path) -> Path:
    """A valid passive profile whose executable paths must never be opened."""
    profile = root / "description-profile.json"
    profile.write_text(
        canonical_json(
            {
                "auth_store_path": str(root / "auth"),
                "codex": {
                    "path": str(root / "missing-codex"),
                    "sha256": "a" * 64,
                    "version": "codex 1",
                },
                "job_root_path": str(root / "jobs"),
                "limits": {
                    "file_bytes": 131072,
                    "memory_bytes": 1073741824,
                    "output_bytes": 65536,
                    "processes": 32,
                    "timeout_seconds": 30,
                },
                "model": "gpt-5.6-sol",
                "reasoning": "medium",
                "sandbox": {
                    "path": str(root / "missing-bwrap"),
                    "sha256": "b" * 64,
                    "version": "bubblewrap 1",
                },
                "schema_version": "contained-reviewer-profile-v1",
            }
        )
    )
    profile.chmod(0o600)
    return profile


# The score digest a synthetic qualification record carries (ADR-0099).
SYNTHETIC_DESCRIPTION_SCORE_SHA256 = "7" * 64


def synthetic_description_record(
    *models: str,
) -> MappingProxyType[DescriptionAdviserIdentity, str]:
    """A record naming each model with this checkout's contract and every cleanup.

    Every cleanup combination is named, so a test that varies the cleanup
    choices refuses or admits for its own reason, not for the record.
    """
    return MappingProxyType(
        {
            DescriptionAdviserIdentity(
                "openrouter",
                model,
                hashlib.sha256(DESCRIPTION_INSTRUCTION.encode()).hexdigest(),
                hashlib.sha256(DESCRIPTION_OUTPUT_SCHEMA.encode()).hexdigest(),
                description_digest(
                    DescriptionPreferences(
                        remove_marketing=marketing,
                        remove_sales_boasts=boasts,
                        remove_praise=praise,
                    ).model_dump()
                ),
            ): SYNTHETIC_DESCRIPTION_SCORE_SHA256
            for model in models or (DESCRIPTION_MODEL,)
            for marketing, boasts, praise in itertools.product((False, True), repeat=3)
        }
    )


def qualify_description_advice(monkeypatch: pytest.MonkeyPatch, *models: str) -> None:
    """Record the synthetic advisers for the rest of one test."""
    monkeypatch.setattr(
        description_advice_domain,
        "QUALIFIED_DESCRIPTION_ADVISERS",
        synthetic_description_record(*models),
    )
