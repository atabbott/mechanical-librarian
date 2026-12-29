"""Durable description attempts, immutable text and independently current bindings."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from mechanical_librarian.adapters.persistence.owner_field_answers import (
    case_episode,
    case_record_sql,
    next_ordinal,
    owner_row_counts_sql,
    record_answer,
    resumed_ordinal_sql,
)
from mechanical_librarian.adapters.persistence.owner_links import (
    OwnerLinkStoreError,
    owner_link_bound,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _AUTOMATIC_SAFETY_ROW_SQL,
    _CASE_AUTHORS_SQL,
    _CASE_TITLE_SQL,
    _authored_description_sql,
    _description_field_automatic_sql,
    library_edit_hold_sql,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    local_operation,
    released_plain_busy,
)
from mechanical_librarian.adapters.providers.visible_text import read_description
from mechanical_librarian.application.description_advice import description_requests
from mechanical_librarian.application.review_pipeline import (
    ReviewPipelineSettlementContention,
)
from mechanical_librarian.application.reviewer_contracts import earlier_reviewers
from mechanical_librarian.application.reviewer_model_families import selection_model
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.automatic_decision import (
    AUTOMATIC_POSTURE,
    automatic_safety_row_permits,
)
from mechanical_librarian.domain.decision_question import DecisionQuestion
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_WORDINGS,
    AuthoredDescriptionDecision,
    DescriptionAdviceBinding,
    DescriptionAdviceCandidate,
    DescriptionAdviceFailure,
    DescriptionAdviceInput,
    DescriptionAdviceSettings,
    DescriptionPreferences,
    DescriptionRetry,
    adds_unsourced_address,
    automatic_description_floor_met,
    description_digest,
    description_document,
    description_qualification_manifests,
)
from mechanical_librarian.domain.human_decision import (
    HumanDecisionError,
    case_target_part,
)
from mechanical_librarian.domain.kindle_inspection import automatic_excluded_format
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.validation import shows_visible_character

# Whether the case's description field offers the owner a choice: the same
# fact, read from the current offer, that makes the field editable and offers
# Keep current. Description advice never decides a field the owner could not
# have decided or reversed (configuration.md, Description advice); a field
# every source repeats offers both beside advice (`_description_choosable`).
_DESCRIPTION_CHOICE_SQL = (
    "SELECT 1 FROM review_case_field_facts WHERE review_case_id=? "
    "AND destination='description' AND has_owner_decision_actions=1"
)

# What keeps automatic advice from deciding the case's description (17b): an
# owner description decision, or the owner's chosen advice, that Resume has
# not taken back, or a pin on the record (ADR-0085, Amendment 2; ADR-0108).
_OWNER_KEEPS_ADVICE_OUT_SQL = (
    "SELECT 1 FROM human_decisions human WHERE human.review_case_id=:case "
    "AND human.destination='description' AND "
    + owner_row_counts_sql("human")
    + " UNION ALL SELECT 1 FROM current_description_decisions chosen "
    "JOIN owner_authored_descriptions authored "
    "ON authored.decision_id=chosen.decision_id WHERE chosen.review_case_id=:case "
    "AND NOT authored.ordinal<=COALESCE("
    + resumed_ordinal_sql("authored", "'description'")
    + ",0) UNION ALL "
    + case_record_sql(":case", "'description'")
    + " AND record.pin_fingerprint IS NOT NULL UNION ALL SELECT 1 WHERE "
    + library_edit_hold_sql(":case", "'description'")
    + " LIMIT 1"
)


@dataclass(frozen=True, slots=True)
class _CurrentRequest:
    """The question a binding's report asks now, and who may have answered it.

    ``digests`` and ``reviewers`` (each a model and its profile's digest)
    start with what this release asks with; the rest are what earlier
    releases asked the same question with, whose answers still stand.
    """

    digests: tuple[str, ...]
    preferences_digest: str
    reviewers: tuple[tuple[str, str], ...]
    engine: str
    access_revision: int

    def identity(self, digest: str, reviewer: tuple[str, str]) -> str:
        return description_digest(
            {
                "request": digest,
                "access_revision": self.access_revision,
                "engine": self.engine,
                "model": reviewer[0],
                "profile": reviewer[1],
            }
        )


class SQLiteDescriptionAdviceRepository(ConnectionScoped):
    def __init__(
        self,
        connection: sqlite3.Connection,
        revoke: Callable[[str, int], object] | None = None,
    ) -> None:
        super().__init__(connection)
        self._revoke = revoke
        self._settings = DescriptionAdviceSettings()
        # The bound setting stands until owner settings are saved; Resume's
        # offer reads it through this, as `current_settings` does (C2b-13).
        connection.create_function(
            "ml_description_automatic_application",
            0,
            lambda: int(self._settings.automatic_application),
        )
        self._identity: Callable[[str, str | None], tuple[str, str] | None] = (
            lambda _engine, _model: None
        )

    def bind_identity(
        self, identity: Callable[[str, str | None], tuple[str, str] | None]
    ) -> None:
        """Bind a passive model/profile check without transport or another store."""
        self._identity = identity

    def bind_settings(self, settings: DescriptionAdviceSettings) -> None:
        self._settings = settings

    @local_operation
    def current_settings(self) -> DescriptionAdviceSettings:
        row = self._connection.execute(
            "SELECT document FROM owner_settings WHERE singleton=1"
        ).fetchone()
        return (
            self._settings
            if row is None
            else DescriptionAdviceSettings.model_validate(
                json.loads(row[0])["description_advice"]
            )
        )

    @local_operation
    def binding_is_current(self, binding: DescriptionAdviceBinding) -> bool:
        return self._binding_current(binding, reviewer=True)

    def _binding_current(
        self,
        binding: DescriptionAdviceBinding,
        *,
        reviewer: bool,
        settings: bool = True,
    ) -> bool:
        """The binding's case, target and policy generation are current, with
        ``settings`` its description settings too, and with ``reviewer`` its
        reviewer selection and access revision. A carried owner description
        names no reviewer, so its authority leaves them out (ADR-0108, step
        5); an owner's choice holds to no description setting but the
        cleanup choices its candidate answers, which its candidate's request
        checks (ADR-0108, chosen-description amendment, decision 4)."""
        from mechanical_librarian.domain.reviewer_access import ReviewerAccessDocument

        row = self._connection.execute(
            "SELECT c.document,a.document,p.generation FROM current_review_case_lineages l "
            "JOIN review_cases c ON c.review_case_id=l.review_case_id "
            "JOIN reviewer_access a ON a.singleton=1 JOIN metadata_policy_state p ON p.singleton=1 "
            "JOIN current_metadata_report_lineages r ON r.connection_name=l.connection_name AND r.library_name=l.library_name AND r.item_id=l.item_id AND r.report_id=l.report_id "
            "WHERE l.review_case_id=? AND l.report_id=? AND l.proposal_set_id=?",
            (binding.review_case_id, binding.report_id, binding.proposal_set_id),
        ).fetchone()
        if row is None:
            return False
        case = ReviewCase.from_json(row[0])
        access = ReviewerAccessDocument.model_validate_json(row[1])
        return (
            case.target_fingerprint == binding.target_fingerprint
            and (
                not reviewer
                or (
                    access.revision == binding.access_revision
                    and access.description_rewrite is not None
                )
            )
            and row[2] == binding.policy_generation
            and (
                not settings
                or description_digest(self.current_settings().model_dump())
                == binding.preferences_digest
            )
            and self._target_unchanged(binding)
        )

    def _target_unchanged(self, binding: DescriptionAdviceBinding) -> bool:
        """A verified changing write retires its original description binding."""
        from mechanical_librarian.domain.field_effect import FieldEffectOperation

        row = self._connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?",
            (binding.review_case_id,),
        ).fetchone()
        if row is None:
            return False
        case = ReviewCase.from_json(row[0])
        target = case.target
        changed = self._connection.execute(
            "SELECT document FROM field_effects WHERE connection_name=? AND library_name=? "
            "AND work_id=? AND destination='description' AND state='verified' "
            "AND json_extract(document,'$.plan.authority.review_case_id')=? "
            "AND json_extract(document,'$.plan.pre_value') IS NOT json_extract(document,'$.plan.desired_value') LIMIT 1",
            (
                target["connection"],
                target["library"],
                target["item"],
                binding.review_case_id,
            ),
        ).fetchone()
        if changed is None:
            return True
        operation = FieldEffectOperation.from_json(changed[0])
        return not (
            operation.state == "verified"
            and operation.plan.authority.review_case_id == binding.review_case_id
            and operation.plan.pre_value != operation.plan.desired_value
        )

    def _current_request(
        self,
        binding: DescriptionAdviceBinding,
        engine: str,
        *,
        owner: bool = False,
    ) -> _CurrentRequest | None:
        """Reconstruct the local question without an access gate or
        transport. With ``owner`` the live access revision and description
        settings are not compared: the request still names the binding's
        revision, and its cleanup choices are the current ones."""
        from mechanical_librarian.domain.reviewer_access import ReviewerAccessDocument

        report_row = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (binding.report_id,),
        ).fetchone()
        access_row = self._connection.execute(
            "SELECT document FROM reviewer_access WHERE singleton=1"
        ).fetchone()
        generation = self._connection.execute(
            "SELECT generation FROM metadata_policy_state WHERE singleton=1"
        ).fetchone()
        if (
            report_row is None
            or access_row is None
            or generation != (binding.policy_generation,)
        ):
            return None
        access = ReviewerAccessDocument.model_validate_json(access_row[0])
        selection = access.description_rewrite
        settings = self.current_settings()
        if (
            selection is None
            or selection.engine != engine
            or (
                not owner
                and (
                    access.revision != binding.access_revision
                    or description_digest(settings.model_dump())
                    != binding.preferences_digest
                )
            )
        ):
            return None
        selected = selection_model(selection)
        try:
            identity = self._identity(engine, selected)
            if identity is None or identity[0] != selected:
                return None
            preferences = settings.cleanup()
            digests = description_request_digests(
                MetadataReport.from_json(report_row[0]), preferences
            )
        except (OSError, ValueError, RuntimeError):
            return None
        return _CurrentRequest(
            digests,
            description_digest(preferences.model_dump()),
            (
                identity,
                *(
                    (model, hashlib.sha256(profile).hexdigest())
                    for model, profile in earlier_reviewers(
                        "description_rewrite", engine, selected
                    )
                ),
            ),
            engine,
            binding.access_revision,
        )

    def _attempt_is_current(
        self,
        request_identity: str,
        binding: DescriptionAdviceBinding,
        engine: str,
        model: str,
    ) -> bool:
        request = self._current_request(binding, engine)
        return (
            request is not None
            and request.reviewers[0][0] == model
            and request.identity(request.digests[0], request.reviewers[0])
            == request_identity
            and self._target_unchanged(binding)
        )

    def _candidate_is_current(
        self,
        candidate: DescriptionAdviceCandidate,
        binding: DescriptionAdviceBinding,
        *,
        owner: bool = False,
    ) -> bool:
        """Whether ``candidate`` still answers ``binding``'s request, in this
        release's wording or an earlier one's, from the reviewer the owner
        chose or the model an earlier release ran it on (ADR-0112). With
        ``owner``, the owner's own choice on its case: it is held to that
        reviewer, its cleanup choices and question, and its case, target and
        policy generation, but not to the reviewer access revision or any
        other description setting, so a save for another reviewer task or
        the automatic-application switch leaves it writing (#2175)."""
        if not self._binding_current(binding, reviewer=not owner, settings=not owner):
            return False
        request = self._current_request(binding, candidate.engine, owner=owner)
        return (
            request is not None
            and (
                candidate.request_digest,
                candidate.instruction_digest,
                candidate.schema_digest,
            )
            in {
                (
                    digest,
                    hashlib.sha256(wording.instruction.encode()).hexdigest(),
                    hashlib.sha256(wording.output_schema.encode()).hexdigest(),
                )
                for digest, wording in zip(
                    request.digests, DESCRIPTION_WORDINGS, strict=True
                )
            }
            and candidate.preferences_digest == request.preferences_digest
            and (candidate.model, candidate.profile_digest) in request.reviewers
            and candidate.access_revision == binding.access_revision
            # Its attempt's: a kept answer's names the wording and model in
            # use when it was found, not those that wrote it.
            and candidate.request_identity
            in {
                request.identity(digest, reviewer)
                for digest in request.digests
                for reviewer in request.reviewers
            }
        )

    @local_operation
    def admit(
        self,
        candidate_id: str,
        expected_binding: DescriptionAdviceBinding,
        origin: str,
        idempotency_digest: str,
        now: int,
    ) -> AuthoredDescriptionDecision:
        from mechanical_librarian.adapters.persistence.decisions import (
            _REPLACEMENT_BLOCKING_EFFECT_SQL,
        )
        from mechanical_librarian.domain.proposal_set import ProposalSet

        with self._transaction("admit_description_decision"):
            replay = self._connection.execute(
                _authored_description_sql(
                    "SELECT document FROM {table} WHERE idempotency_digest=?"
                ),
                (idempotency_digest, idempotency_digest),
            ).fetchone()
            if replay is not None:
                decision = AuthoredDescriptionDecision.from_json(replay[0])
                if (
                    decision.candidate_id != candidate_id
                    or decision.binding != expected_binding
                    or decision.origin != origin
                ):
                    raise ValueError("description idempotency conflict")
                return decision
            row = self._connection.execute(
                "SELECT c.document,p.binding_document FROM current_description_advice p JOIN description_advice_candidates c ON c.candidate_id=p.candidate_id WHERE p.review_case_id=? AND p.candidate_id=?",
                (expected_binding.review_case_id, candidate_id),
            ).fetchone()
            if (
                row is None
                or DescriptionAdviceBinding.model_validate_json(row[1])
                != expected_binding
                or not self.binding_is_current(expected_binding)
            ):
                raise ValueError("description advice is stale")
            candidate_document = row[0]
            candidate = DescriptionAdviceCandidate.from_json(candidate_document)
            if not self._candidate_is_current(candidate, expected_binding):
                raise ValueError("description candidate request mismatch")
            if advised_description(candidate.output.description) is None:
                # Text the reader refuses is never written (#1995, D3).
                raise ValueError("description advice unreadable")
            case_id = expected_binding.review_case_id
            prior = self._connection.execute(
                _authored_description_sql(
                    "SELECT d.document FROM current_description_decisions p JOIN {table} d ON d.decision_id=p.decision_id WHERE p.review_case_id=?"
                ),
                (case_id, case_id),
            ).fetchone()
            choosable = self._description_choosable(case_id)
            if origin == "automatic_policy":
                if self._automatic_admission_refused(
                    candidate, expected_binding, choosable
                ):
                    raise ValueError("description automatic admission unavailable")
            elif origin != "human":
                raise ValueError("invalid description authority")
            elif not owner_link_bound(self._connection, case_id):
                # The book link changed since the case's report (#1477 L9).
                raise HumanDecisionError("link_changed")
            elif not choosable:
                # The review page offers no choice here, so the owner could
                # neither make this one nor reverse it with Keep current.
                raise ValueError("description choice unavailable")
            competing = [
                row[0]
                for row in self._connection.execute(
                    "SELECT decision_id FROM automatic_decisions WHERE review_case_id=? AND destination='description'",
                    (case_id,),
                )
            ]
            if origin == "human":
                competing.extend(
                    row[0]
                    for row in self._connection.execute(
                        "SELECT decision_id FROM human_decisions WHERE review_case_id=? AND destination='description'",
                        (case_id,),
                    )
                )
            if prior is not None:
                competing.append(
                    AuthoredDescriptionDecision.from_json(prior[0]).decision_id
                )
            for decision_id in competing:
                if (
                    self._connection.execute(
                        "SELECT 1 FROM field_effects WHERE decision_id=? AND "
                        + _REPLACEMENT_BLOCKING_EFFECT_SQL
                        + " LIMIT 1",
                        (decision_id, False),
                    ).fetchone()
                    is not None
                ):
                    raise ValueError("description effect is in flight")
            proposal_row = self._connection.execute(
                "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
                (expected_binding.proposal_set_id,),
            ).fetchone()
            if proposal_row is None:
                raise ValueError("description proposal is missing")
            proposal = ProposalSet.from_json(proposal_row[0])
            decision = AuthoredDescriptionDecision.create(
                candidate_id=candidate_id,
                binding=expected_binding,
                origin=origin,
                resolved_policy_id=proposal.resolved_policy_id,
                qualification_manifest_sha256=description_qualification_manifests(
                    self.current_settings().cleanup()
                )[0],
                idempotency_digest=idempotency_digest,
                occurred_at=now,
            )
            for decision_id in competing:
                if self._revoke is None:
                    raise ValueError("description revocation unavailable")
                self._revoke(decision_id, now)
            if origin == "human":
                case_row = self._connection.execute(
                    "SELECT document FROM review_cases WHERE review_case_id=?",
                    (case_id,),
                ).fetchone()
                if case_row is None:
                    raise ValueError("description advice is stale")
                # Its question is the advice request it was chosen from and
                # the description its case read (ADR-0108, step 5).
                self._record_owner_description(
                    decision,
                    candidate_document,
                    case_episode(self._connection, case_id),
                    DecisionQuestion(
                        candidate.request_digest,
                        case_target_part(
                            ReviewCase.from_json(case_row[0]), "description"
                        ),
                    ),
                    None,
                )
            else:
                self._connection.execute(
                    "INSERT INTO automatic_description_decisions(decision_id,"
                    "review_case_id,candidate_id,idempotency_digest,document) "
                    "VALUES(?,?,?,?,?)",
                    (
                        decision.decision_id,
                        case_id,
                        candidate_id,
                        idempotency_digest,
                        decision.to_json(),
                    ),
                )
                self._choose(decision)
            return decision

    def _choose(self, decision: AuthoredDescriptionDecision) -> None:
        """Make ``decision`` its case's chosen advice."""
        self._connection.execute(
            "INSERT INTO current_description_decisions VALUES(?,?) ON CONFLICT(review_case_id) DO UPDATE SET decision_id=excluded.decision_id",
            (decision.review_case_id, decision.decision_id),
        )

    def _record_owner_description(
        self,
        decision: AuthoredDescriptionDecision,
        candidate_document: str,
        episode: int,
        question: DecisionQuestion,
        carried_from: str | None,
    ) -> None:
        """Record the owner's chosen description, chosen or carried, as its
        case's chosen advice and the field's answer, inside the caller's
        transaction (ADR-0108).

        The owner's choice is ledger: it keeps its work and the chosen
        candidate verbatim, and its question with the root it was carried
        from. It is an owner answer: its ordinal is the counter's and its
        title and authors are its case's now.
        """
        case_id = decision.review_case_id
        work = self._connection.execute(
            "SELECT json_extract(document,'$.target.connection'),"
            "json_extract(document,'$.target.library'),"
            "json_extract(document,'$.target.item') "
            "FROM review_cases WHERE review_case_id=?",
            (case_id,),
        ).fetchone()
        if work is None:
            raise ValueError("description advice is stale")
        self._connection.execute(
            "INSERT INTO owner_authored_descriptions(decision_id,review_case_id,"
            "candidate_id,idempotency_digest,document,connection_name,"
            "library_name,item_id,candidate_document,ordinal,episode,"
            "display_title,display_authors) VALUES(?,?,?,?,?,?,?,?,?,?,?,"
            + _CASE_TITLE_SQL
            + ","
            + _CASE_AUTHORS_SQL
            + ")",
            (
                decision.decision_id,
                case_id,
                decision.candidate_id,
                decision.idempotency_digest,
                decision.to_json(),
                *work,
                candidate_document,
                next_ordinal(self._connection),
                episode,
                case_id,
                case_id,
            ),
        )
        self._connection.execute(
            "INSERT INTO owner_authored_description_questions(decision_id,"
            "offer_digest,seen_target_digest,carried_from) VALUES(?,?,?,?)",
            (
                decision.decision_id,
                question.offer_part,
                question.target_part,
                carried_from,
            ),
        )
        self._choose(decision)
        record_answer(self._connection, "authored_description", decision.decision_id)

    def _automatic_admission_refused(
        self,
        candidate: DescriptionAdviceCandidate,
        binding: DescriptionAdviceBinding,
        choosable: bool,
    ) -> bool:
        """Whether automatic advice may not become the case's description
        decision (17b).

        Automatic application, Description set to Automatic in the active
        policy (the #2354 amendment of ADR-0115), ready advice above the floor from
        whichever adviser the owner chose (ADR-0115), a choosable field, the
        book link
        the case's report was prepared with, the Automatic posture and the
        shared safety row must all hold, and no owner answer
        Resume has not taken back, nor a pin, may stand: an owner description
        decision of the case, the owner's chosen advice on it, or a pin on
        the record (ADR-0085, Amendment 2; ADR-0108). The record's answer
        alone does not refuse the decision: a later case records it under
        that answer, and authority_value holds the write.
        """
        case_id = binding.review_case_id
        safety = self._connection.execute(_AUTOMATIC_SAFETY_ROW_SQL).fetchone()
        posture = self._connection.execute(
            "SELECT posture FROM metadata_policy_state WHERE singleton=1"
        ).fetchone()
        # An AZW3 or MOBI work is outside the qualified automatic matrix
        # until the owner has run its qualification (#751, #1482).
        file_format = self._connection.execute(
            "SELECT json_extract(m.document,'$.file.format') FROM review_cases c "
            "JOIN metadata_reports m ON m.report_id=c.report_id "
            "WHERE c.review_case_id=?",
            (case_id,),
        ).fetchone()
        return (
            file_format is None
            or automatic_excluded_format(file_format[0])
            or not self.current_settings().automatic_application
            or not self._description_field_automatic(case_id)
            or candidate.output.disposition != "ready"
            or not self._automatic_floor_met(candidate, binding)
            or self._connection.execute(
                _OWNER_KEEPS_ADVICE_OUT_SQL, {"case": case_id}
            ).fetchone()
            is not None
            or not choosable
            or not owner_link_bound(self._connection, case_id)
            or posture != (AUTOMATIC_POSTURE,)
            or safety is None
            or not automatic_safety_row_permits(safety, "description")
        )

    def _automatic_floor_met(
        self, candidate: DescriptionAdviceCandidate, binding: DescriptionAdviceBinding
    ) -> bool:
        """Whether Automatic may admit or write the candidate's text: the
        description floor, and no link, address or invisible character that
        none of the source descriptions the adviser was given holds, in the
        text or in the text it writes (#2771, ADR-0115). The sources are read
        again from the binding's report under the current cleanup choices, the
        request the candidate is checked against; a report that offers nothing
        to advise refuses.
        """
        text = candidate.output.description
        if not automatic_floor_met(text):
            return False
        row = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (binding.report_id,),
        ).fetchone()
        if row is None:
            return False
        try:
            sources = DescriptionAdviceInput.from_report(
                MetadataReport.from_json(row[0]), self.current_settings().cleanup()
            ).descriptions
        except ValueError:
            return False
        # The text as stated, and as the description reader writes it: markup
        # spelled in character references is rendered there, and can join an
        # address together (`evil&lt;wbr&gt;.com`). The floor has read it.
        written = advised_description(text)
        return written is not None and not any(
            adds_unsourced_address(reading, sources) for reading in (text, written[0])
        )

    def _description_field_automatic(self, case_id: str) -> bool:
        """Whether Description is Automatic for the case's library, so Ask me
        and Ignore hold against the advice switch (the #2354 amendment of
        ADR-0115)."""
        row = self._connection.execute(
            "SELECT " + _description_field_automatic_sql("?"), (case_id,)
        ).fetchone()
        return bool(row is not None and row[0] == 1)

    def _description_choosable(self, case_id: str) -> bool:
        """Whether the description offers the owner a choice with its advice.

        The field's facts say so, or every source repeats the current text,
        where the field offers the adviser's text and Keep current only beside
        advice (#1905). The live proposal stands for the current offer without
        reading level storage (ADR-0096 "Readers"): a level never substitutes
        a description whose alternatives all repeat it, and a substituted one
        has a differing alternative, so its facts already say choosable
        (amendment 24). Advice exists only for an admitted case, so the read
        needs no recording check.
        """
        from mechanical_librarian.domain.human_decision import preserved_description
        from mechanical_librarian.domain.review_case import current_offer

        if self._connection.execute(_DESCRIPTION_CHOICE_SQL, (case_id,)).fetchone():
            return True
        row = self._connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?", (case_id,)
        ).fetchone()
        return row is not None and any(
            preserved_description(proposal)
            for proposal in current_offer(ReviewCase.from_json(row[0]), None)
        )

    def carry_question(
        self, case: ReviewCase, held: str | None
    ) -> tuple[DecisionQuestion | None, bool]:
        """The description's question on ``case`` that an owner's chosen
        description is given against, and whether the field offers the owner
        a choice with advice (ADR-0108, step 5).

        The offer half is the advice request the case's report asks under
        the current cleanup choices, naming no reviewer: ``held``, the
        answer's own, where the two differ only in a release's wording. The
        target half is the description the case read. No question where the
        report offers nothing to advise. Ledger and case rows only: no
        reviewer is asked.
        """
        choosable = self._description_choosable(case.review_case_id)
        row = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (case.report_id,),
        ).fetchone()
        if row is None:
            return None, choosable
        try:
            offers = description_request_digests(
                MetadataReport.from_json(row[0]), self.current_settings().cleanup()
            )
        except (ValueError, RuntimeError):
            return None, choosable
        offer = held if held in offers else offers[0]
        return DecisionQuestion(offer, case_target_part(case, "description")), choosable

    def record_carried_description(
        self,
        case: ReviewCase,
        answer_id: str,
        expected: DecisionQuestion,
        episode: int,
        occurred_at: int,
    ) -> str:
        """Carry the record's authored description ``answer_id`` to ``case``,
        a later case or episode of its book asking the same question, inside
        the caller's savepoint (ADR-0108, step 4). Returns the carried row's id.

        The carried row keeps its root's chosen candidate verbatim and binds
        the new case, the current policy generation and description settings;
        the root's access revision is recorded and never compared. It closes
        the record answer's authority and Automatic's description decisions
        on the case, as an owner's choice does, and the record takes it,
        restoring its root. A question that is no longer ``expected``, or a
        competing write under way, refuses `stale` (a retry checks again);
        a kept text that no longer reads refuses `invalid`.
        """
        from mechanical_librarian.adapters.persistence.decisions import (
            _REPLACEMENT_BLOCKING_EFFECT_SQL,
        )
        from mechanical_librarian.domain.proposal_set import ProposalSet

        row = self._connection.execute(
            "SELECT root.decision_id,root.document,root.candidate_document "
            "FROM owner_authored_descriptions answer "
            "LEFT JOIN owner_authored_description_questions question "
            "ON question.decision_id=answer.decision_id "
            "JOIN owner_authored_descriptions root ON root.decision_id="
            "COALESCE(question.carried_from,answer.decision_id) "
            "WHERE answer.decision_id=?",
            (answer_id,),
        ).fetchone()
        proposal_row = self._connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (case.proposal_set_id,),
        ).fetchone()
        generation = self._connection.execute(
            "SELECT generation FROM metadata_policy_state WHERE singleton=1"
        ).fetchone()
        if row is None or proposal_row is None or generation is None:
            raise HumanDecisionError("stale")
        root_id, root_document, candidate_document = row
        if self.carry_question(case, expected.offer_part)[0] != expected:
            raise HumanDecisionError("stale")
        case_id = case.review_case_id
        competing = [
            answer_id,
            *(
                decision_id
                for (decision_id,) in self._connection.execute(
                    "SELECT decision_id FROM automatic_decisions WHERE "
                    "review_case_id=? AND destination='description' UNION ALL "
                    "SELECT decision_id FROM automatic_description_decisions "
                    "WHERE review_case_id=?",
                    (case_id, case_id),
                )
            ),
        ]
        for decision_id in competing:
            if self._connection.execute(
                "SELECT 1 FROM field_effects WHERE decision_id=? AND "
                + _REPLACEMENT_BLOCKING_EFFECT_SQL
                + " LIMIT 1",
                (decision_id, False),
            ).fetchone():
                raise HumanDecisionError("stale")
        try:
            candidate = DescriptionAdviceCandidate.from_json(candidate_document)
        except ValueError as error:
            raise HumanDecisionError("invalid") from error
        if advised_description(candidate.output.description) is None:
            # Text the reader refuses is never written (#1995, D3).
            raise HumanDecisionError("invalid")
        settings = self.current_settings()
        decision = AuthoredDescriptionDecision.create(
            candidate_id=candidate.candidate_id,
            binding=DescriptionAdviceBinding(
                review_case_id=case_id,
                report_id=case.report_id,
                proposal_set_id=case.proposal_set_id,
                target_fingerprint=case.target_fingerprint,
                policy_generation=generation[0],
                access_revision=AuthoredDescriptionDecision.from_json(
                    root_document
                ).binding.access_revision,
                preferences_digest=description_digest(settings.model_dump()),
            ),
            origin="human",
            resolved_policy_id=ProposalSet.from_json(
                proposal_row[0]
            ).resolved_policy_id,
            qualification_manifest_sha256=description_qualification_manifests(
                settings.cleanup()
            )[0],
            idempotency_digest=hashlib.sha256(
                f"carried-description-v1:{root_id}:{case_id}:{episode}".encode()
            ).hexdigest(),
            occurred_at=occurred_at,
        )
        if self._revoke is None:
            raise ValueError("description revocation unavailable")
        for decision_id in competing:
            self._revoke(decision_id, occurred_at)
        self._record_owner_description(
            decision, candidate_document, episode, expected, root_id
        )
        return decision.decision_id

    def _carried_authority(
        self, decision: AuthoredDescriptionDecision
    ) -> tuple[bool, DescriptionAdviceCandidate | None]:
        """Whether ``decision`` is a carried owner description, and its kept
        candidate while it may write, None otherwise (ADR-0108, step 5).

        A carried row writes while it is stored as it is and is its case's
        chosen advice, its binding is current but for the reviewer and the
        description settings, the advice request its report asks under the
        current cleanup choices is still the one it was carried with, in any
        release's wording, and its kept text still reads. It names no
        reviewer, its candidate is its own verbatim copy, and of the settings
        it holds only to those cleanup choices, so the automatic-application
        switch leaves it writing (#2175).
        """
        row = self._connection.execute(
            "SELECT question.offer_digest,d.document,d.candidate_document,"
            "EXISTS (SELECT 1 FROM current_description_decisions p "
            "WHERE p.review_case_id=d.review_case_id AND p.decision_id=d.decision_id) "
            "FROM owner_authored_description_questions question "
            "JOIN owner_authored_descriptions d ON d.decision_id=question.decision_id "
            "WHERE question.decision_id=? AND question.carried_from IS NOT NULL",
            (decision.decision_id,),
        ).fetchone()
        if row is None:
            return False, None
        offer, document, candidate_document, chosen = row
        report = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (decision.report_id,),
        ).fetchone()
        if (
            document != decision.to_json()
            or not chosen
            or report is None
            or not self._binding_current(
                decision.binding, reviewer=False, settings=False
            )
        ):
            return True, None
        try:
            if offer not in description_request_digests(
                MetadataReport.from_json(report[0]),
                self.current_settings().cleanup(),
            ):
                return True, None
            candidate = DescriptionAdviceCandidate.from_json(candidate_document)
        except (ValueError, RuntimeError):
            return True, None
        if advised_description(candidate.output.description) is None:
            return True, None
        return True, candidate

    @local_operation
    def authority_value(
        self, decision: AuthoredDescriptionDecision
    ) -> tuple[object, str | None]:
        """The advised value a decision writes, and its formatted copy.

        The adviser's text is read as any description is: its visible text is
        the value, and markup it keeps is written as the copy (#1995). A
        carried owner description writes its kept text while its own
        authority holds, whatever the reviewer now is (ADR-0108, step 5), and
        the owner's own choice on its case holds only to what it was written
        under (`_candidate_is_current`, #2175).
        """
        return self._authority_value(decision)

    def chosen_description_writes(self, answer_id: str) -> bool:
        """Whether the owner's chosen description ``answer_id`` may write its
        text now, as `authority_value` holds it, read inside the question
        check's transaction on the case it was chosen on or carried to
        (ADR-0108, chosen-description amendment, decision 1)."""
        from mechanical_librarian.domain.field_effect import FieldEffectError

        row = self._connection.execute(
            "SELECT document FROM owner_authored_descriptions WHERE decision_id=?",
            (answer_id,),
        ).fetchone()
        if row is None:
            return False
        try:
            self._authority_value(AuthoredDescriptionDecision.from_json(row[0]))
        except (FieldEffectError, ValueError):
            return False
        return True

    def _authority_value(
        self, decision: AuthoredDescriptionDecision
    ) -> tuple[object, str | None]:
        from mechanical_librarian.domain.field_effect import FieldEffectError

        if type(decision) is not AuthoredDescriptionDecision:
            raise FieldEffectError("authority_binding")
        carried, kept = self._carried_authority(decision)
        if carried:
            if kept is None:
                raise FieldEffectError("authority_binding")
            return _written_value(kept)
        owner = decision.origin == "human"
        if not self._binding_current(
            decision.binding, reviewer=not owner, settings=not owner
        ):
            raise FieldEffectError("authority_binding")
        row = self._connection.execute(
            _authored_description_sql(
                "SELECT d.document,c.document FROM current_description_decisions p JOIN {table} d ON d.decision_id=p.decision_id JOIN description_advice_candidates c ON c.candidate_id=d.candidate_id WHERE p.review_case_id=? AND p.decision_id=?"
            ),
            (decision.review_case_id, decision.decision_id) * 2,
        ).fetchone()
        if row is None or row[0] != decision.to_json():
            raise FieldEffectError("authority_binding")
        candidate = DescriptionAdviceCandidate.from_json(row[1])
        if not self._candidate_is_current(candidate, decision.binding, owner=owner):
            raise FieldEffectError("authority_binding")
        if decision.origin == "automatic_policy":
            safety = self._connection.execute(_AUTOMATIC_SAFETY_ROW_SQL).fetchone()
            posture = self._connection.execute(
                "SELECT posture FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            # The record's answer for the description holds the write until
            # Resume completes (ADR-0108).
            owner_final = self._connection.execute(
                case_record_sql("?", "'description'"), (decision.review_case_id,)
            ).fetchone()
            # An owner's choice keeps its authority when the offer changes;
            # an automatic one writes only while the field offers a choice.
            choosable = self._description_choosable(decision.review_case_id)
            # The book link may have changed since the case's report (#1477 L9).
            try:
                linked = owner_link_bound(self._connection, decision.review_case_id)
            except OwnerLinkStoreError as error:
                raise FieldEffectError("persistence") from error
            if (
                not self.current_settings().automatic_application
                or not self._description_field_automatic(decision.review_case_id)
                or candidate.output.disposition != "ready"
                or not self._automatic_floor_met(candidate, decision.binding)
                or owner_final is not None
                or not choosable
                or not linked
                or posture != (AUTOMATIC_POSTURE,)
                or safety is None
                or not automatic_safety_row_permits(safety, "description")
                or decision.qualification_manifest_sha256
                not in description_qualification_manifests(
                    self.current_settings().cleanup()
                )
            ):
                raise FieldEffectError("authority_binding")
        return _written_value(candidate)

    @local_operation
    def begin_attempt(
        self,
        request_identity: str,
        binding: DescriptionAdviceBinding,
        engine: str,
        model: str,
        now: int,
        case_current: Callable[[], bool],
        *,
        retry: bool = False,
        reuse_only: bool = False,
    ) -> tuple[str, DescriptionAdviceCandidate | None, DescriptionRetry | None] | None:
        """Persist before dispatch; an ambiguous predecessor never implies retry.

        The third element says whether the new attempt is a retry, and whose,
        so the owner's asks the reviewer rather than reuse a kept answer
        (ADR-0112). An explicit `retry` is the owner's; a pending one is the
        owner's or the product's, as it was recorded (#2833). One the product
        repeats for an owner's Retry that a limit or a pause refused is still
        the owner's.

        With `reuse_only` an earlier attempt or candidate is bound as usual,
        but no attempt is created, no retry is taken and a pending request is
        left in place (#1355). The library's next scan is then asked for, so
        its ordinary projection serves that request (#2062).
        """
        with self._recording("description_attempt"):
            if not case_current() or not self._attempt_is_current(
                request_identity, binding, engine, model
            ):
                return None
            asked_again: DescriptionRetry | None = "owner" if retry else None
            if reuse_only:
                asked_again = None
                if self._connection.execute(
                    "SELECT 1 FROM description_preparation_pending WHERE review_case_id=?",
                    (binding.review_case_id,),
                ).fetchone():
                    request_description_preparation(
                        self._connection,
                        now,
                        review_case_id=binding.review_case_id,
                        preserve_pending=True,
                    )
            else:
                asked_again = asked_again or self.pending_retry(binding.review_case_id)
                self.consume_pending(binding.review_case_id)
            prior = self._connection.execute(
                "SELECT attempt_id,state,binding_document,failure,created_at FROM description_advice_attempts WHERE request_identity=? ORDER BY rowid DESC LIMIT 1",
                (request_identity,),
            ).fetchone()
            if (
                asked_again is None
                and not reuse_only
                and prior is not None
                and prior[3] == "daily_limit"
                and prior[4] // 86_400 < now // 86_400
            ):
                # One an earlier day's limit left out is asked again whatever
                # became of its request: the resume asks for the case it was
                # current for, which a new case can have replaced (#2798).
                asked_again = "product"
            if prior is not None and (
                (asked_again is None and prior[1] != "succeeded")
                or prior[1] in {"requested", "running"}
            ):
                self._bind(binding, prior[0], None)
                if prior[1] in {"requested", "running"} and prior[
                    2
                ] != description_document(binding.model_dump()):
                    # A reuse-only preparation left any pending request.
                    self._connection.execute(
                        "INSERT OR IGNORE INTO description_preparation_pending "
                        "VALUES(?,0,?)",
                        (binding.review_case_id, now),
                    )
                return None
            candidate_row = self._connection.execute(
                "SELECT c.attempt_id,c.document FROM description_advice_candidates c "
                "JOIN description_advice_attempts a ON a.attempt_id=c.attempt_id "
                "WHERE c.request_identity=? AND a.state='succeeded' ORDER BY a.rowid DESC LIMIT 1",
                (request_identity,),
            ).fetchone()
            if (
                asked_again == "product"
                and candidate_row is not None
                and prior is not None
                and prior[1] == "failed"
            ):
                # An answered question fails later only on the owner's Retry,
                # which must not get back the answer it was pressed to replace.
                asked_again = "owner"
            if candidate_row is not None and asked_again is None:
                candidate = DescriptionAdviceCandidate.from_json(candidate_row[1])
                self._bind(binding, candidate_row[0], candidate.candidate_id)
                return candidate_row[0], candidate, None
            if reuse_only:
                return None
            attempt_id = "description_attempt_" + uuid.uuid4().hex
            self._connection.execute(
                "INSERT INTO description_advice_attempts VALUES(?,?,?,?,?,'requested',NULL,?,?)",
                (
                    attempt_id,
                    request_identity,
                    description_document(binding.model_dump()),
                    engine,
                    model,
                    now,
                    now,
                ),
            )
            self._bind(binding, attempt_id, None)
            return attempt_id, None, asked_again

    @contextmanager
    def _recording(self, step: str) -> Iterator[None]:
        """One step of an attempt in its own transaction; contention when
        another connection held the database and nothing changed (#2968)."""
        transaction = self._transaction(step)
        try:
            with transaction:
                yield
        except sqlite3.Error as error:
            if released_plain_busy(error, transaction):
                raise ReviewPipelineSettlementContention() from error
            raise

    def _bind(
        self,
        binding: DescriptionAdviceBinding,
        attempt_id: str,
        candidate_id: str | None,
    ) -> None:
        self._connection.execute(
            "INSERT INTO current_description_advice VALUES(?,?,?,?) "
            "ON CONFLICT(review_case_id) DO UPDATE SET attempt_id=excluded.attempt_id,candidate_id=excluded.candidate_id,binding_document=excluded.binding_document",
            (
                binding.review_case_id,
                attempt_id,
                candidate_id,
                description_document(binding.model_dump()),
            ),
        )

    @local_operation
    def start(
        self, attempt_id: str, now: int, case_current: Callable[[], bool]
    ) -> bool:
        with self._recording("description_start"):
            row = self._connection.execute(
                "SELECT request_identity,binding_document,engine,model FROM description_advice_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                return False
            binding = DescriptionAdviceBinding.model_validate_json(row[1])
            if not case_current() or not self._attempt_is_current(
                row[0], binding, row[2], row[3]
            ):
                self._connection.execute(
                    "UPDATE description_advice_attempts SET state='interrupted',failure='interrupted',updated_at=? WHERE attempt_id=? AND state='requested'",
                    (now, attempt_id),
                )
                return False
            changed = self._connection.execute(
                "UPDATE description_advice_attempts SET state='running',updated_at=? WHERE attempt_id=? AND state='requested'",
                (now, attempt_id),
            ).rowcount
            return changed == 1

    @local_operation
    def finish(
        self,
        attempt_id: str,
        candidate: DescriptionAdviceCandidate | None,
        now: int,
        case_current: Callable[[], bool],
        *,
        failure: DescriptionAdviceFailure | None = None,
    ) -> bool:
        if (candidate is None) != (failure is not None) or failure not in {
            None,
            "unavailable",
            "invalid_output",
            "daily_limit",
            "spending_limit",
            "spending_held",
            "unconfirmed_charges",
        }:
            raise ValueError("description result failure mismatch")
        with self._recording("description_finish"):
            row = self._connection.execute(
                "SELECT request_identity,binding_document,engine,model FROM description_advice_attempts WHERE attempt_id=? AND state='running'",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise ValueError("description attempt is not running")
            binding = DescriptionAdviceBinding.model_validate_json(row[1])
            if candidate is not None:
                DescriptionAdviceCandidate.from_json(candidate.to_json())
                if (
                    candidate.attempt_id,
                    candidate.request_identity,
                    candidate.engine,
                ) != (attempt_id, row[0], row[2]) or candidate.model not in {
                    row[3],
                    *(
                        model
                        for model, _ in earlier_reviewers(
                            "description_rewrite", row[2], row[3]
                        )
                    ),
                }:
                    raise ValueError("description result binding mismatch")
                self._connection.execute(
                    "INSERT INTO description_advice_candidates VALUES(?,?,?,?)",
                    (
                        candidate.candidate_id,
                        attempt_id,
                        candidate.request_identity,
                        candidate.to_json(),
                    ),
                )
            self._connection.execute(
                # The attempt names the model that wrote what it holds.
                "UPDATE description_advice_attempts SET state=?,failure=?,model=?,updated_at=? WHERE attempt_id=?",
                (
                    "succeeded" if candidate is not None else "failed",
                    failure,
                    row[3] if candidate is None else candidate.model,
                    now,
                    attempt_id,
                ),
            )
            admitted = case_current() and self._attempt_is_current(
                row[0], binding, row[2], row[3]
            )
            if candidate is not None and admitted:
                self._connection.execute(
                    "UPDATE current_description_advice SET candidate_id=? WHERE review_case_id=? AND attempt_id=? AND binding_document=?",
                    (
                        candidate.candidate_id,
                        binding.review_case_id,
                        attempt_id,
                        row[1],
                    ),
                )
            if self._task_configured():
                for (case_id,) in self._connection.execute(
                    "SELECT review_case_id FROM current_description_advice WHERE attempt_id=? AND candidate_id IS NULL AND binding_document<>?",
                    (attempt_id, row[1]),
                ).fetchall():
                    request_description_preparation(
                        self._connection,
                        now,
                        review_case_id=case_id,
                        preserve_pending=True,
                    )
            return admitted

    @local_operation
    def request_retry(self, review_case_id: str, now: int) -> tuple[str, str]:
        with self._transaction("retry_description_advice"):
            lineage = self._connection.execute(
                "SELECT connection_name,library_name FROM current_review_case_lineages WHERE review_case_id=?",
                (review_case_id,),
            ).fetchone()
            active = self._connection.execute(
                "SELECT 1 FROM description_advice_attempts WHERE json_extract(binding_document,'$.review_case_id')=? AND state IN ('requested','running') LIMIT 1",
                (review_case_id,),
            ).fetchone()
            if lineage is None or active is not None or not self._task_configured():
                raise ValueError("description retry unavailable")
            report_row = self._connection.execute(
                "SELECT m.document FROM review_cases c JOIN metadata_reports m ON m.report_id=c.report_id WHERE c.review_case_id=?",
                (review_case_id,),
            ).fetchone()
            if report_row is None:
                raise ValueError("description retry unavailable")
            report = MetadataReport.from_json(report_row[0])
            if report.audio is not None and not admitted_audiobook_identity(report):
                raise ValueError("description retry unavailable")
            request_description_preparation(
                self._connection, now, review_case_id=review_case_id, retry=True
            )
            return str(lineage[0]), str(lineage[1])

    def _task_configured(self) -> bool:
        """Any engine's selection configures the task (ADR-0109)."""
        from mechanical_librarian.domain.reviewer_access import ReviewerAccessDocument

        row = self._connection.execute(
            "SELECT document FROM reviewer_access WHERE singleton=1"
        ).fetchone()
        return (
            row is not None
            and ReviewerAccessDocument.model_validate_json(row[0]).description_rewrite
            is not None
        )

    @local_operation
    def consume_pending_if_unconfigured(self, review_case_id: str) -> None:
        with self._transaction("cancel_description_preparation"):
            if not self._task_configured():
                self.consume_pending(review_case_id)

    @local_operation
    def discard_pending(self, review_case_id: str) -> None:
        """Remove the request of a case that has nothing to advise (#2062)."""
        with self._transaction("cancel_description_preparation"):
            self.consume_pending(review_case_id)

    @local_operation
    def pending_retry(self, review_case_id: str) -> DescriptionRetry | None:
        row = self._connection.execute(
            "SELECT retry FROM description_preparation_pending WHERE review_case_id=?",
            (review_case_id,),
        ).fetchone()
        return _PENDING_RETRY.get(row[0]) if row is not None else None

    @local_operation
    def consume_pending(self, review_case_id: str) -> None:
        self._connection.execute(
            "DELETE FROM description_preparation_pending WHERE review_case_id=?",
            (review_case_id,),
        )

    @local_operation
    def interrupt_recovered(self, now: int) -> None:
        """Interrupt retained attempts at the runtime artifact-recovery boundary."""
        self._connection.execute(
            "UPDATE description_advice_attempts SET state='interrupted',failure='interrupted',updated_at=max(updated_at,?) WHERE state IN ('requested','running')",
            (now,),
        )

    @local_operation
    def read(self, review_case_id: str) -> dict[str, object] | None:
        row = self._connection.execute(
            "SELECT a.state,a.failure,a.engine,a.model,a.attempt_id,c.document,p.binding_document,p.candidate_id "
            "FROM current_description_advice p JOIN description_advice_attempts a ON a.attempt_id=p.attempt_id "
            "LEFT JOIN description_advice_candidates c ON c.attempt_id=p.attempt_id WHERE p.review_case_id=?",
            (review_case_id,),
        ).fetchone()
        # The owner's half reads its own copy of the chosen candidate, so a
        # carried choice shows once its candidate row is gone (ADR-0108), and
        # where no advice ran on the case at all (#2172).
        selected = self._connection.execute(
            "SELECT d.document,d.candidate_document FROM current_description_decisions p "
            "JOIN owner_authored_descriptions d ON d.decision_id=p.decision_id "
            "WHERE p.review_case_id=? UNION ALL "
            "SELECT d.document,c.document FROM current_description_decisions p "
            "JOIN automatic_description_decisions d ON d.decision_id=p.decision_id "
            "JOIN description_advice_candidates c ON c.candidate_id=d.candidate_id "
            "WHERE p.review_case_id=?",
            (review_case_id, review_case_id),
        ).fetchone()
        selection = (
            None
            if selected is None
            else AuthoredDescriptionDecision.from_json(selected[0])
        )
        if row is None and selection is None:
            return None
        candidate = (
            None
            if row is None or row[5] is None
            else DescriptionAdviceCandidate.from_json(row[5])
        )
        selected_advice = None
        if selection is not None:
            assert selected is not None
            selected_candidate = DescriptionAdviceCandidate.from_json(selected[1])
            carried, kept = self._carried_authority(selection)
            selected_advice = {
                "candidate": selected_candidate.model_dump(),
                "binding": selection.binding.model_dump(),
                "current": kept is not None
                if carried
                else self._candidate_is_current(
                    selected_candidate,
                    selection.binding,
                    owner=selection.origin == "human",
                ),
                **_advised_reading(selected_candidate),
            }
        advised = (
            None
            if candidate is None
            else advised_description(candidate.output.description)
        )
        application_outcome = None
        if selection is not None:
            # A carried choice reads its chain's write: its root and every row
            # carried from it, as `settled_description_sql` does (ADR-0108).
            applied = self._connection.execute(
                f"WITH chain(decision_id) AS ({_DESCRIPTION_CHAIN_SQL}) "
                "SELECT 'verified' FROM field_effects WHERE decision_id IN chain AND state='verified' "
                "UNION ALL SELECT 'no_change_required' FROM field_effect_no_changes WHERE decision_id IN chain LIMIT 1",
                {"decision": selection.decision_id},
            ).fetchone()
            if applied is not None:
                application_outcome = applied[0]
        if row is None:
            # No advice ran on the case: the owner's choice shows alone, with
            # the selection's own binding and no attempt (#2172).
            assert selection is not None
            return {
                "current": False,
                "selection": selection.model_dump(),
                "selected_advice": selected_advice,
                "application_outcome": application_outcome,
                "state": None,
                "failure": None,
                "engine": None,
                "model": None,
                "attempt_id": None,
                "candidate": None,
                "formatted": None,
                "visible_text": None,
                "readable": True,
                "binding": selection.binding.model_dump(),
            }
        binding = DescriptionAdviceBinding.model_validate_json(row[6])
        return {
            "current": self.binding_is_current(binding)
            if candidate is None
            else row[7] == candidate.candidate_id
            and self._candidate_is_current(candidate, binding),
            "selection": None if selection is None else selection.model_dump(),
            "selected_advice": selected_advice,
            "application_outcome": application_outcome,
            "state": row[0],
            "failure": row[1],
            "engine": row[2],
            "model": row[3],
            "attempt_id": row[4],
            "candidate": None if candidate is None else candidate.model_dump(),
            # How the advice shows and is written (#1995): its formatted copy,
            # and whether the reader refused it, so it can't be chosen.
            "formatted": None if advised is None else advised[1],
            "visible_text": None if advised is None else advised[0],
            "readable": candidate is None or advised is not None,
            "binding": DescriptionAdviceBinding.model_validate_json(
                row[6]
            ).model_dump(),
        }


def description_request_digests(
    report: MetadataReport, preferences: DescriptionPreferences
) -> tuple[str, ...]:
    """The digest of the advice request ``report`` asks under these cleanup
    choices, then of the same question in each earlier release's wording: its
    sources' descriptions, the instruction and the output schema, with no
    reviewer named. Any of them is the offer half of an owner's chosen
    description's question (ADR-0108, step 5). Raises `ValueError` where the
    report offers nothing to advise."""
    return tuple(
        request.digest for request in description_requests(report, preferences)
    )


def advised_description(text: str) -> tuple[str, str | None] | None:
    """An adviser's text as it is written: its visible text and formatted
    copy, or `None` where the description reader refuses it (#1995, D3).
    """
    shown, _, formatted, _ = read_description(text)
    return (shown, formatted) if type(shown) is str else None


def automatic_floor_met(text: str) -> bool:
    """Whether Automatic may admit or write an adviser's text: the
    description floor, and the text it writes, once the description reader
    has read it, still shows a character (#2347). A reply whose encoded
    markup renders away would otherwise pass the floor and write nothing
    visible. Below this the text stays a choice for the owner. Text whose
    character references cannot be read at all, once or after a second
    decoding the reader checks for, fails here rather than raising.
    """
    if not automatic_description_floor_met(text):
        return False
    try:
        advised = advised_description(text)
    except ValueError:
        return False
    return advised is not None and shows_visible_character(advised[0])


def _written_value(
    candidate: DescriptionAdviceCandidate,
) -> tuple[dict[str, object], str | None]:
    """The value a chosen advice writes and its formatted copy; a text the
    reader refuses has no authority."""
    from mechanical_librarian.domain.field_effect import FieldEffectError

    advised = advised_description(candidate.output.description)
    if advised is None:
        raise FieldEffectError("authority_binding")
    return {"kind": "text", "value": advised[0]}, advised[1]


# An owner description's chain: itself, its root and every row carried from
# that root (ADR-0108; #2153).
_DESCRIPTION_CHAIN_SQL = (
    "SELECT :decision UNION SELECT question.carried_from FROM "
    "owner_authored_description_questions question WHERE "
    "question.decision_id=:decision AND question.carried_from IS NOT NULL "
    "UNION SELECT member.decision_id FROM owner_authored_description_questions "
    "question JOIN owner_authored_description_questions member ON "
    "member.carried_from=question.carried_from WHERE question.decision_id=:decision"
)


def chosen_description_value(candidate_document: str) -> object | None:
    """The projected description value an owner's chosen candidate writes,
    as its plan's desired value holds it, or None where it no longer reads
    (ADR-0108, step 3; #2153)."""
    from mechanical_librarian.domain.field_effect import (
        FieldEffectError,
        project_decision_value,
    )

    try:
        return project_decision_value(
            "description",
            _written_value(DescriptionAdviceCandidate.from_json(candidate_document))[0],
        )
    except (FieldEffectError, ValueError):
        return None


def _advised_reading(candidate: DescriptionAdviceCandidate) -> dict[str, str | None]:
    """A chosen advice's formatted copy and visible text, as it is written."""
    advised = advised_description(candidate.output.description)
    return {
        "formatted": None if advised is None else advised[1],
        "visible_text": None if advised is None else advised[0],
    }


def request_description_preparation(
    connection: sqlite3.Connection,
    now: int,
    *,
    review_case_id: str | None = None,
    retry: bool = False,
    preserve_pending: bool = False,
) -> None:
    """Record intent and request only existing scans in the caller's transaction.

    A `retry` is the owner's Try again (#2833)."""
    _request_description_scans(
        connection,
        now,
        _record_description_preparation(
            connection,
            now,
            review_case_id=review_case_id,
            retry="owner" if retry else None,
            preserve_pending=preserve_pending,
        ),
    )


def retry_description_preparations(
    connection: sqlite3.Connection, now: int, review_case_ids: Iterable[str]
) -> None:
    """Ask again the description of each case in the caller's transaction, and
    each library's scan once, whatever the number of its cases.

    The product asks these again itself, as a service pause or daily limit
    ends, so their questions count for the upgrade notice (#2833)."""
    scans: set[_DescriptionScan] = set()
    for review_case_id in review_case_ids:
        scans |= _record_description_preparation(
            connection, now, review_case_id=review_case_id, retry="product"
        )
    _request_description_scans(connection, now, scans)


# A current description the monthly limit held for its read's end or left
# out, whose case is current, so a release can ask it again: a member of the
# group asking first weighs (ADR-0120 S9). `:released` is the last release
# without a press; one left out since then does not go out that way again.
_SPENDING_DESCRIPTION_SQL = (
    "FROM current_description_advice p JOIN description_advice_attempts a "
    "ON a.attempt_id=p.attempt_id JOIN current_review_case_lineages c "
    "ON c.review_case_id=p.review_case_id WHERE a.state='failed' "
    "AND a.failure IN ('spending_held','spending_limit') "
)
_SPENDING_DESCRIPTION_EXCLUDED_SQL = (
    "COALESCE(a.failure='spending_limit' AND a.updated_at>=:released,0)"
)


def spending_description_members(
    connection: sqlite3.Connection, released_at: int | None
) -> tuple[int, int, int]:
    """The group's descriptions: how many were held, how many left out at
    the limit, and how many of those a release without a press leaves out
    (ADR-0120 S9)."""
    held, limited, excluded = connection.execute(
        "SELECT COALESCE(SUM(a.failure='spending_held'),0),"
        "COALESCE(SUM(a.failure='spending_limit'),0),"
        "COALESCE(SUM("
        + _SPENDING_DESCRIPTION_EXCLUDED_SQL
        + "),0) "
        + _SPENDING_DESCRIPTION_SQL,
        {"released": released_at},
    ).fetchone()
    return int(held), int(limited), int(excluded)


def release_spending_descriptions(
    connection: sqlite3.Connection, now: int, released_at: int | None
) -> None:
    """Ask again each description of the group in the caller's transaction,
    as `retry_description_preparations` does, in a few statements whatever
    their number; but, after a release without a press at ``released_at``,
    none left out since then (ADR-0120 S9)."""
    members = (
        "SELECT p.review_case_id "
        + _SPENDING_DESCRIPTION_SQL
        + "AND NOT "
        + _SPENDING_DESCRIPTION_EXCLUDED_SQL
    )
    parameters = {"released": released_at, "retry": _RETRY_CODES["product"], "now": now}
    connection.execute(
        "INSERT INTO description_preparation_pending "
        "SELECT review_case_id,:retry,:now FROM current_review_case_lineages "
        "WHERE review_case_id IN (" + members + ") "
        "ON CONFLICT(review_case_id) DO UPDATE SET retry=max(retry,excluded.retry),"
        "requested_at=excluded.requested_at",
        parameters,
    )
    # Each library's latest scan, as `_record_description_preparation` finds
    # it for one case (#2080).
    scans = connection.execute(
        "WITH latest AS (SELECT connection_name,library_name,library_id,"
        "producer_fingerprint FROM (SELECT *,row_number() OVER (PARTITION BY "
        "connection_name,library_name ORDER BY requested_at DESC,scan_id DESC) n "
        "FROM review_preparation_scans) WHERE n=1) "
        "SELECT DISTINCT c.connection_name,c.library_name,l.library_id,"
        "l.producer_fingerprint FROM current_review_case_lineages c "
        "JOIN latest l ON l.connection_name=c.connection_name "
        "AND l.library_name=c.library_name "
        "WHERE c.review_case_id IN (" + members + ")",
        parameters,
    ).fetchall()
    _request_description_scans(connection, now, set(scans))


# The pending row's `retry`: 0 for none, 1 for the product's and 2 for the
# owner's, so the owner's wins when both wait (#2833).
_RETRY_CODES: dict[DescriptionRetry | None, int] = {None: 0, "product": 1, "owner": 2}
_PENDING_RETRY: dict[int, DescriptionRetry] = {1: "product", 2: "owner"}

# Connection, library name, library identity and producer fingerprint.
type _DescriptionScan = tuple[str, str, str, str]


def _record_description_preparation(
    connection: sqlite3.Connection,
    now: int,
    *,
    review_case_id: str | None,
    retry: DescriptionRetry | None,
    preserve_pending: bool = False,
) -> set[_DescriptionScan]:
    """Record that each case's description is wanted; the scans that write it."""
    # Only each library's latest scan row is asked again: an older row keeps
    # the producer it ran under, and asking under it while the latest runs
    # under another raises (#2080).
    latest = (
        "s.scan_id=(SELECT latest.scan_id FROM review_preparation_scans latest "
        "WHERE latest.connection_name={0}.connection_name "
        "AND latest.library_name={0}.library_name "
        "ORDER BY latest.requested_at DESC,latest.scan_id DESC LIMIT 1)"
    )
    case_scan = latest.format("c")
    work_scan = latest.format("w")
    rows = connection.execute(
        "SELECT c.review_case_id,c.connection_name,c.library_name,s.library_id,s.producer_fingerprint "
        f"FROM current_review_case_lineages c LEFT JOIN review_preparation_scans s ON {case_scan} "
        "WHERE c.review_case_id IS NOT NULL AND (? IS NULL OR c.review_case_id=?) "
        "UNION SELECT w.review_case_id,w.connection_name,w.library_name,s.library_id,s.producer_fingerprint "
        f"FROM review_preparation_work w JOIN review_preparation_scans s ON {work_scan} "
        "JOIN current_description_advice p ON p.review_case_id=w.review_case_id "
        "AND json_extract(p.binding_document,'$.report_id')=w.report_id "
        "AND json_extract(p.binding_document,'$.proposal_set_id')=w.proposal_set_id "
        "WHERE w.stage='projection' AND w.state='running' AND w.review_case_id=?",
        (review_case_id, review_case_id, review_case_id),
    ).fetchall()
    scans: set[_DescriptionScan] = set()
    for case_id, target, library, library_id, producer in rows:
        connection.execute(
            "INSERT INTO description_preparation_pending VALUES(?,?,?) "
            + (
                "ON CONFLICT(review_case_id) DO NOTHING"
                if preserve_pending
                else "ON CONFLICT(review_case_id) DO UPDATE SET retry=max(retry,excluded.retry),requested_at=excluded.requested_at"
            ),
            (case_id, _RETRY_CODES[retry], now),
        )
        if library_id is not None and producer is not None:
            scans.add((target, library, library_id, producer))
    return scans


def _request_description_scans(
    connection: sqlite3.Connection, now: int, scans: set[_DescriptionScan]
) -> None:
    from mechanical_librarian.adapters.persistence.review_scans import (
        SQLiteReviewScanRepository,
    )

    if connection.execute(
        "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
    ).fetchone() == (1,):
        return
    repository = SQLiteReviewScanRepository(connection)
    for target, library, library_id, producer in sorted(scans):
        # Even during the first preparation: the poll would not scan a library
        # whose first scan has ended until it finishes, or ever after failures.
        repository.request_review_scan(
            target, library, library_id, producer, now, waiting_work=True
        )


def pending_description_libraries(
    connection: sqlite3.Connection,
) -> tuple[tuple[str, str], ...]:
    """Name the libraries whose current cases have description work waiting."""
    return tuple(
        (target, library)
        for target, library in connection.execute(
            "SELECT DISTINCT c.connection_name,c.library_name "
            "FROM description_preparation_pending p JOIN current_review_case_lineages c "
            "ON c.review_case_id=p.review_case_id ORDER BY 1,2"
        ).fetchall()
    )


# A question row that is no owner description's, or whose offer part is not
# the advice request its kept candidate answered, or a carried one whose
# root is not an owner description of the same work and candidate, recorded
# before it, carried from nothing itself and answering the same advice
# request (#2153).
_BROKEN_QUESTION_SQL = (
    "SELECT 1 FROM owner_authored_description_questions question "
    "LEFT JOIN owner_authored_descriptions carried "
    "ON carried.decision_id=question.decision_id "
    "LEFT JOIN owner_authored_descriptions root "
    "ON root.decision_id=question.carried_from "
    "LEFT JOIN owner_authored_description_questions root_question "
    "ON root_question.decision_id=question.carried_from "
    "WHERE carried.decision_id IS NULL OR question.offer_digest IS NOT "
    "json_extract(carried.candidate_document,'$.request_digest') "
    "OR (question.carried_from IS NOT NULL "
    "AND (root.decision_id IS NULL "
    "OR root.connection_name<>carried.connection_name "
    "OR root.library_name<>carried.library_name "
    "OR root.item_id<>carried.item_id "
    "OR root.candidate_id<>carried.candidate_id "
    "OR root.ordinal>=carried.ordinal "
    "OR root_question.carried_from IS NOT NULL "
    "OR root_question.offer_digest IS NOT question.offer_digest)) LIMIT 1"
)


def validate_description_history(connection: sqlite3.Connection) -> None:
    """Startup validates document identities and cross-table immutable bindings."""
    from mechanical_librarian.domain.description_advice import (
        AuthoredDescriptionDecision,
    )

    def validate_binding(
        document: str, *, case_required: bool = True
    ) -> DescriptionAdviceBinding:
        """The binding is canonical and, where its case is there, names it.

        Only the owner's decision, which is ledger, may outlive its case
        (ADR-0108); every derived row's case must be there.
        """
        binding = DescriptionAdviceBinding.model_validate_json(document)
        case = connection.execute(
            "SELECT report_id,proposal_set_id,document FROM review_cases WHERE review_case_id=?",
            (binding.review_case_id,),
        ).fetchone()
        if (
            description_document(binding.model_dump()) != document
            or (case is None and case_required)
            or (
                case is not None
                and (
                    case[:2] != (binding.report_id, binding.proposal_set_id)
                    or json.loads(case[2])["target_fingerprint"]
                    != binding.target_fingerprint
                )
            )
        ):
            raise ValueError("invalid description binding")
        return binding

    for (
        attempt_id,
        request_identity,
        binding_document,
        state,
        failure,
    ) in connection.execute(
        "SELECT attempt_id,request_identity,binding_document,state,failure FROM description_advice_attempts"
    ):
        validate_binding(binding_document)
        count = connection.execute(
            "SELECT count(*) FROM description_advice_candidates WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()[0]
        if (
            re.fullmatch(r"description_attempt_[0-9a-f]{32}", attempt_id) is None
            or re.fullmatch(r"[0-9a-f]{64}", request_identity) is None
            or count != (1 if state == "succeeded" else 0)
            or (state in {"requested", "running", "succeeded"} and failure is not None)
            or (
                state == "failed"
                and failure
                not in {
                    "invalid_output",
                    "unavailable",
                    "daily_limit",
                    "spending_limit",
                    "spending_held",
                    "unconfirmed_charges",
                }
            )
            or (state == "interrupted" and failure != "interrupted")
        ):
            raise ValueError("invalid description attempt")

    for candidate_id, attempt_id, request_identity, document in connection.execute(
        "SELECT candidate_id,attempt_id,request_identity,document FROM description_advice_candidates"
    ):
        candidate = DescriptionAdviceCandidate.from_json(document)
        if (
            candidate.candidate_id,
            candidate.attempt_id,
            candidate.request_identity,
        ) != (
            candidate_id,
            attempt_id,
            request_identity,
        ):
            raise ValueError("invalid description history")
        attempt = connection.execute(
            "SELECT request_identity,engine,model,state FROM description_advice_attempts WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        if attempt != (
            request_identity,
            candidate.engine,
            candidate.model,
            "succeeded",
        ):
            raise ValueError("invalid description history")
    for case_id, attempt_id, candidate_id, binding_document in connection.execute(
        "SELECT review_case_id,attempt_id,candidate_id,binding_document FROM current_description_advice"
    ):
        binding = validate_binding(binding_document)
        if candidate_id is not None and connection.execute(
            "SELECT attempt_id FROM description_advice_candidates WHERE candidate_id=?",
            (candidate_id,),
        ).fetchone() != (attempt_id,):
            raise ValueError("invalid description binding")
        if (
            binding.review_case_id != case_id
            or description_document(binding.model_dump()) != binding_document
        ):
            raise ValueError("invalid description binding")
    # The owner's half keeps its work and the chosen candidate; Automatic's
    # names the candidate row. Each row's origin is its half's (ADR-0108).
    for origin, (
        decision_id,
        case_id,
        candidate_id,
        idempotency_digest,
        document,
        work,
        candidate_document,
    ) in (
        *(
            ("human", row)
            for row in connection.execute(
                "SELECT decision_id,review_case_id,candidate_id,idempotency_digest,document,"
                "json_array(connection_name,library_name,item_id),candidate_document "
                "FROM owner_authored_descriptions"
            )
        ),
        *(
            ("automatic_policy", row)
            for row in connection.execute(
                "SELECT decision_id,review_case_id,candidate_id,idempotency_digest,document,"
                "NULL,NULL FROM automatic_description_decisions"
            )
        ),
    ):
        decision = AuthoredDescriptionDecision.from_json(document)
        validate_binding(
            description_document(decision.binding.model_dump()),
            case_required=origin != "human",
        )
        if (
            decision.decision_id,
            decision.review_case_id,
            decision.candidate_id,
            decision.idempotency_digest,
            decision.origin,
        ) != (decision_id, case_id, candidate_id, idempotency_digest, origin):
            raise ValueError("invalid description decision")
        if origin == "human":
            # The copies are its own: the candidate is the one it names and
            # the work its case's. The case and the candidate are derived:
            # while each is there, the copy must equal it (ADR-0108).
            copied = DescriptionAdviceCandidate.from_json(candidate_document)
            target = connection.execute(
                "SELECT json_array(json_extract(document,'$.target.connection'),"
                "json_extract(document,'$.target.library'),"
                "json_extract(document,'$.target.item')) "
                "FROM review_cases WHERE review_case_id=?",
                (case_id,),
            ).fetchone()
            named = connection.execute(
                "SELECT document FROM description_advice_candidates WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
            # Its question's target half is what its case read (#2153).
            seen = connection.execute(
                "SELECT question.seen_target_digest,review_case.document FROM "
                "owner_authored_description_questions question JOIN review_cases "
                "review_case ON review_case.review_case_id=? "
                "WHERE question.decision_id=?",
                (case_id, decision_id),
            ).fetchone()
            if (
                copied.candidate_id != candidate_id
                or target not in {None, (work,)}
                or named not in {None, (candidate_document,)}
                or (
                    seen is not None
                    and seen[0]
                    != case_target_part(ReviewCase.from_json(seen[1]), "description")
                )
            ):
                raise ValueError("invalid description decision")

    # The case's chosen advice names a decision of its own case in exactly
    # one half; no key binds it to either, so open checks it (ADR-0108).
    if (
        connection.execute(
            _authored_description_sql(
                "SELECT 1 FROM current_description_decisions current JOIN {table} decision "
                "ON decision.decision_id=current.decision_id WHERE current.review_case_id<>decision.review_case_id"
            )
            + " UNION ALL SELECT 1 FROM current_description_decisions current "
            "WHERE (SELECT count(*) FROM ("
            + _authored_description_sql(
                "SELECT 1 FROM {table} WHERE decision_id=current.decision_id"
            )
            + "))<>1 LIMIT 1"
        ).fetchone()
        is not None
    ):
        raise ValueError("invalid current description decision")
    if connection.execute(_BROKEN_QUESTION_SQL).fetchone() is not None:
        raise ValueError("invalid description decision")
