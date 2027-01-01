"""Every unsafe `/api/v1` route: which error answers it can give, and when.

The browser reads a 4xx refusal as "nothing changed" and anything else after
the request was sent as "this may have taken effect" (ADR-0091). That is true
only if no failure after a committed write is ever answered with a 4xx. This
table pins, for each unsafe route, the error status and code its handler can
return and the latest point at which each can happen:

- ``pre-call``: the trust boundary, the session dependency, the body limit or
  request validation answered before the handler body ran;
- ``pre-commit``: the handler refused before its durable write, or the write
  rolled back;
- ``no-commit``: the route writes no owner state at all (a read, a probe, or a
  side effect the client reconciles on any error);
- ``post-commit``: the answer can follow a committed write.

When the same answer can arise at several points, the latest one is recorded.
An unhandled exception is a bare 500 for every route and is not listed. A
code of ``*`` stands for every other code that the route's error mapper
passes through with that status.

The table is read from the handlers and their callees, and each row cites
where. The test checks the route set in both directions, so a new unsafe route
fails until it is classified and a removed one fails until its row is deleted.
It also checks that no 4xx is classified after the commit. The allow-list of
pre-call server codes is proven elsewhere and only run here:
`test_review_web_transport.py::test_pre_call_code_is_raised_only_by_the_session_dependency`
and the `uncertainWriteOutcome` block in `frontend/tests/http.test.ts`.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal, cast, get_args

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from mechanical_librarian.application.reviewer_access import ReviewerAccessFailure
from tests.support.review_web_doubles import (
    FakeReviewRepository,
    ReviewWebContext,
    review_web_context,
)

When = Literal["pre-call", "pre-commit", "no-commit", "post-commit"]
Row = dict[tuple[int, str], When]

_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Answered for every unsafe route before its handler body runs.
COMMON: Row = {
    # `trust_boundary` returns before `call_next` (app.py `_secured_error`).
    (400, "invalid_origin"): "pre-call",
    (403, "origin"): "pre-call",
    # A body that is not UTF-8, or not a number Python reads (#2580).
    (400, "request"): "pre-call",
    # `authenticated_session_cookie` and `_require_session`.
    (401, "unauthorized"): "pre-call",
    (403, "csrf"): "pre-call",
    (409, "browser_build_mismatch"): "pre-call",
    (503, "react_assets_unavailable"): "pre-call",
    # `BodyLimitMiddleware` answers before routing.
    (413, "body_too_large"): "pre-call",
    # The `RequestValidationError` handler (policy routes use their own code).
    (422, "invalid"): "pre-call",
    (422, "policy_validation"): "pre-call",
}

# `reviewer_failure_response`: every `ReviewerAccessApplicationError` code that
# is not 409 or 503 is a 422 refusal. Each is raised before `_replace_document`
# (credential, probe and request checks in `application/reviewer_access.py`),
# or by a command that commits nothing.
_REVIEWER_422 = frozenset(get_args(ReviewerAccessFailure)) - {
    "access_changed",
    "unreachable",
    "timed_out",
}
_REVIEWER_COMMIT: Row = {
    # `_replace_document` CAS or a pre-write `_require_revision`; every
    # committed write answers `_view(committed=True)`, which skips the check.
    (409, "reviewer_access_stale"): "pre-commit",
    # Admission refusal (`ReviewApplication.serialized`) or a store fault,
    # which can include the commit itself.
    (503, "reviewer_access_unavailable"): "post-commit",
    # The provider probe runs before the write.
    (503, "unreachable"): "pre-commit",
    (503, "timed_out"): "pre-commit",
    **{(422, code): "pre-commit" for code in _REVIEWER_422},
}
_REVIEWER_NO_COMMIT: Row = dict.fromkeys(_REVIEWER_COMMIT, "no-commit")
_SPENDING_WRITE: Row = {
    (409, "spending_stale"): "pre-commit",
    (422, "spending_invalid"): "pre-commit",
    (503, "spending_unavailable"): "post-commit",
}

# `_case_call`: ReviewWebError / ReviewApplicationError only. The committing
# calls raise neither after their commit: a cover retry's post-commit failure
# is a bare 500 (#1572, `test_review_web_read_models.py`), and a description
# retry's post-commit `_preparation.request` raises `ReviewPipelineError`,
# which `_case_call` does not catch.
_CASE_CALL: Row = {
    (400, "request"): "pre-commit",
    (409, "stale"): "pre-commit",
    (409, "already_decided"): "pre-commit",
    (404, "not_found"): "pre-commit",
    (404, "*"): "pre-commit",
}

# `_decision_call`. Every refusal is raised before the decision is written:
# by the decision transaction, which then rolls back
# (`adapters/persistence/decisions.py`), or, for `offer_changed` on a case that
# waits for its Book matching check, by `require_reconciled_case` after the
# rollback. That one commits a transaction first, but only to queue the case's
# check (`request_matching_check`): a background side effect, not owner state,
# and no decision is recorded (#1355, amendment 4). `offer_changed` with
# `digest_mismatch` is raised inside the decision transaction.
# `decision_written` refuses a withdrawal of a decision already written to the
# target. The pin refusals and a pinned field's refused withdrawal (#1346) are
# raised inside the decision transaction before any insert. A read after the
# commit is absorbed by `_decision_confirmation`; the `run` catch-all is
# `unavailable`.
_DECISION: Row = {
    **{
        (409, code): "pre-commit"
        for code in (
            "stale",
            "already_decided",
            "idempotency_conflict",
            "nothing_to_withdraw",
            "automatic_hold",
            "decision_written",
            "offer_changed",
            "pin_change_waiting",
            "already_pinned",
            "answer_changed",
            "not_pinned",
            "pinned",
            "restore_unavailable",
        )
    },
    **{
        (422, code): "pre-commit"
        for code in (
            "invalid",
            "invalid_selection",
            "invalid_choice",
            "cover_consideration_required",
            "unsupported",
            "owner_value_invalid",
            "owner_value_required",
            "owner_value_unchanged",
        )
    },
    (404, "not_found"): "pre-commit",
    (503, "persistence"): "post-commit",
    (503, "*"): "post-commit",
}

# `field_effect_call`: 404 `not_found`, 409 for `_FIELD_EFFECT_STATE_CONFLICT`,
# 503 for everything else. The conflict codes come from guards and from the
# claim transaction before it commits (`adapters/persistence/
# field_effect_activity.py` claim, `application/field_effects.py` apply).
# `transition_conflict` after a claim would need a second writer moving a
# claimed, applying or reconciling plan; supersede and revoke move only
# planned and retryable plans (`_FIELD_EFFECT_READY_STATES_SQL`), and one
# application slot runs apply and reconcile. It is recorded as bug-only here.
_FIELD_EFFECT_CONFLICT: Row = {
    (409, code): "pre-commit"
    for code in (
        "authority",
        "capability",
        "claim_conflict",
        "consent",
        "draining",
        "paused",
        "transition_conflict",
    )
}
_FIELD_EFFECT: Row = {
    (404, "not_found"): "pre-commit",
    **_FIELD_EFFECT_CONFLICT,
    (503, "unavailable"): "post-commit",
    (503, "*"): "post-commit",
}

# `_preparation_http_error`: 404 `library`, 409 `paused`/`stale`/`blocked`
# (and `retry` on retry), 503 `unavailable`, else 503 `persistence`. The 4xx
# codes come from pipeline and presentation refusals before their write
# (`application/review_pipeline.py` request, `review_application.py`
# `dismiss_preparation`); the read-back after the write answers 503.
_PREPARATION: Row = {
    (404, "library"): "pre-commit",
    (409, "paused"): "pre-commit",
    (409, "stale"): "pre-commit",
    (409, "blocked"): "pre-commit",
    (503, "unavailable"): "post-commit",
    (503, "persistence"): "post-commit",
}

# `_settings_write_error` (contract A5: settings 409/422 are refusals of the
# write itself; a fault after it is `settings_unavailable`).
_SETTINGS: Row = {
    (409, "settings_stale"): "pre-commit",
    (409, "settings_managed_by_file"): "pre-commit",
    (422, "settings_invalid"): "pre-commit",
    (503, "settings_unavailable"): "post-commit",
}

# `_policy_problem` codes for a `MetadataPolicyError` from profile validation.
_POLICY_PROBLEM: Row = {
    (422, code): "pre-commit"
    for code in (
        "policy_option_unavailable",
        "policy_destination_unavailable",
        "policy_explicit_unsupported",
    )
}

_AUTOMATIC_SAFETY: Row = {
    # The op's own `except Exception`. After its commit the op only publishes
    # a constant topic, which cannot raise (`live_updates.py` `publish`).
    (422, "request"): "pre-commit",
    # The op's store fault, or `_committed_automatic_safety_response`.
    (503, "persistence"): "post-commit",
    (503, "unavailable"): "post-commit",
}

# Find this book (#1477, `interfaces/web/find_this_book.py`). A search records
# nothing (S11); its refusals come from `OwnerSearchService.search`, and its
# 503s are the busy pacer, an unlisted code or a missing service.
_OWNER_SEARCH: Row = {
    (404, "work_not_found"): "no-commit",
    (409, "find_not_offered"): "no-commit",
    (409, "search_in_flight"): "no-commit",
    (422, "provider_not_offered"): "no-commit",
    (422, "title_invalid"): "no-commit",
    (422, "author_invalid"): "no-commit",
    (422, "isbn_invalid"): "no-commit",
    (422, "asin_invalid"): "no-commit",
    (429, "search_limit"): "no-commit",
    (429, "provider_deferred"): "no-commit",
    (502, "search_failed"): "no-commit",
    (503, "provider_busy"): "no-commit",
    (503, "unavailable"): "no-commit",
    (503, "*"): "no-commit",
}
# Choose and withdraw (S16): the replay check and every refusal are raised
# inside `serialized` before `_write_owner_link` commits, or by its own
# BEGIN IMMEDIATE transaction, which rolls back (`owner_links.py`). After the
# commit only the event, the swallowed scan request, the live topics and the
# answer's own validation run; a fault there is the catch-all 503.
_OWNER_LINK_WRITE: Row = {
    (404, "work_not_found"): "pre-commit",
    (409, "link_changed"): "pre-commit",
    (409, "idempotency_conflict"): "pre-commit",
    (503, "*"): "pre-commit",
    (503, "unavailable"): "post-commit",
}
# Identifiers file import (#1478, `interfaces/web/identifier_import.py`). The
# preview writes nothing: its media type is checked in the handler, its
# catalogue read is a deferred read, and its file is decided in memory. An
# import and a withdrawal raise every refusal inside `serialized`, before
# `record_identifier_import` or `withdraw_identifier_import` commit, or in
# their BEGIN IMMEDIATE transaction, which rolls back. After the commit only
# the event, the swallowed scan request, the live topics and the answer's own
# validation run; a fault there is the catch-all 503.
_IDENTIFIER_PREVIEW: Row = {
    (404, "library_not_found"): "no-commit",
    (415, "unsupported_media_type"): "no-commit",
    (422, "file_encoding"): "no-commit",
    (422, "file_control_character"): "no-commit",
    (422, "file_header"): "no-commit",
    (422, "file_too_many_rows"): "no-commit",
    (422, "file_no_rows"): "no-commit",
    (503, "library_unreadable"): "no-commit",
    (503, "unavailable"): "no-commit",
}
_IDENTIFIER_IMPORT_WRITE: Row = {
    (409, "idempotency_conflict"): "pre-commit",
    (503, "*"): "pre-commit",
    (503, "unavailable"): "post-commit",
}

INVENTORY: dict[tuple[str, str], Row] = {
    # --- session and operations -------------------------------------------
    ("POST", "/api/v1/session/logout"): {
        # `OwnerSessionService.logout` refuses inside its revoke transaction;
        # `unauthorized` is a session another request already revoked.
        (403, "csrf"): "pre-commit",
        (401, "unauthorized"): "pre-commit",
        (503, "persistence"): "post-commit",
    },
    ("POST", "/api/v1/session/password"): {
        # `OwnerSessionService.change_password`: the missing change port, the
        # snapshot re-authentication and the rule check all precede the
        # throttle; `_replace_password` refuses before `adopt` commits, and a
        # lost or failed compare-and-set revokes its own new session. The
        # swap and the purge after the commit cannot raise into the caller.
        (409, "settings_managed_by_file"): "pre-commit",
        (401, "unauthorized"): "pre-commit",
        (403, "csrf"): "pre-commit",
        (422, "invalid_password"): "pre-commit",
        (429, "throttled"): "pre-commit",
        (429, "throttled_all"): "pre-commit",
        (403, "current_password_invalid"): "pre-commit",
        (500, "runtime"): "pre-commit",
        (503, "persistence"): "pre-commit",
    },
    ("POST", "/api/v1/session/logout-others"): {
        # `OwnerSessionService.logout_others` refuses inside the one
        # `end_other_review_sessions` transaction, before anything is deleted;
        # `unauthorized` is this session ended meanwhile. A fault can follow a
        # raised COMMIT, as for logout.
        (403, "csrf"): "pre-commit",
        (401, "unauthorized"): "pre-commit",
        (503, "persistence"): "post-commit",
    },
    ("POST", "/api/v1/operations/support/export"): {
        (503, "support_unavailable"): "no-commit",
    },
    # --- settings ------------------------------------------------------------
    ("PATCH", "/api/v1/settings"): _SETTINGS,
    ("POST", "/api/v1/provider-recovery/retry"): {
        **_SETTINGS,
        # `retry_provider_recovery` compares the generation before writing.
        (409, "provider_recovery_stale"): "pre-commit",
    },
    # --- reviewer access -----------------------------------------------------
    ("PUT", "/api/v1/reviewer-access/openrouter"): {
        # The credential refusal is typed and raised before the probe; the
        # handler catches no plain `ValueError`, so a fault after the saved
        # key is a 500 (Amendment 1; `test_review_web_transport.py::
        # test_committed_openrouter_key_with_a_failed_view_is_a_server_error`).
        **_REVIEWER_COMMIT,
    },
    ("DELETE", "/api/v1/reviewer-access/openrouter"): _REVIEWER_COMMIT,
    # A probe failure is answered as a status in a 200 view; the status is
    # built outside the post-commit catch (`_refresh_openrouter` `else:`).
    ("POST", "/api/v1/reviewer-access/openrouter/refresh"): _REVIEWER_COMMIT,
    ("PUT", "/api/v1/reviewer-access/selection"): _REVIEWER_COMMIT,
    # The monthly limit and the owner's press (ADR-0120): a stale revision or
    # a bad amount is refused before the one transaction; a store fault can
    # follow its commit, as the answer is read after it.
    ("PUT", "/api/v1/reviewer-spending/limit"): _SPENDING_WRITE,
    ("POST", "/api/v1/reviewer-spending/ask"): _SPENDING_WRITE,
    # A lab's key check runs before its one write; the view after the commit
    # is built from that write's answer (`configure_lab`, `clear_lab`).
    ("PUT", "/api/v1/reviewer-access/anthropic"): _REVIEWER_COMMIT,
    ("DELETE", "/api/v1/reviewer-access/anthropic"): _REVIEWER_COMMIT,
    ("PUT", "/api/v1/reviewer-access/openai"): _REVIEWER_COMMIT,
    ("DELETE", "/api/v1/reviewer-access/openai"): _REVIEWER_COMMIT,
    # Price probes never write (`test_description_model`).
    ("POST", "/api/v1/reviewer-access/description-model/test"): _REVIEWER_NO_COMMIT,
    # `ReviewerAccessOperations.test_taste_model` probes and stores nothing,
    # for the taste build and the taste judge alike.
    ("POST", "/api/v1/reviewer-access/taste-model/test"): _REVIEWER_NO_COMMIT,
    ("POST", "/api/v1/reviewer-access/judge-model/test"): _REVIEWER_NO_COMMIT,
    # --- metadata policy -----------------------------------------------------
    ("POST", "/api/v1/metadata-policy/drafts"): {
        **_POLICY_PROBLEM,
        # Raised by `MetadataPolicyNotebook.create` before the draft insert.
        # A scope-release failure after `connection.commit()` (B-78,
        # `adapters/persistence/transactions.py` `commit`) is bug-only.
        (422, "policy_automatic_unqualified"): "pre-commit",
        (503, "persistence"): "post-commit",
    },
    # Validation and preview write nothing (`http.ts` `policyCommand` for validate,
    # `previewPolicy` for preview).
    ("POST", "/api/v1/metadata-policy/validate"): {
        **dict.fromkeys(_POLICY_PROBLEM, "no-commit"),
        (422, "policy_validation_is_invalid"): "no-commit",
        (422, "policy_automatic_unqualified"): "no-commit",
        (503, "active_policy_is_unavailable"): "no-commit",
    },
    ("POST", "/api/v1/metadata-policy/preview"): {
        **dict.fromkeys(_POLICY_PROBLEM, "no-commit"),
        (422, "policy_validation_is_invalid"): "no-commit",
        (422, "policy_preview_is_invalid"): "no-commit",
        (422, "policy_automatic_unqualified"): "no-commit",
        (503, "policy_preview_is_unavailable"): "no-commit",
        (503, "active_policy_is_unavailable"): "no-commit",
    },
    ("POST", "/api/v1/metadata-policy/activate"): {
        # `MetadataPolicyNotebook.activate`: argument checks and the draft
        # read precede the write; every `PolicyContentionError` is raised
        # inside the activation transaction before it commits
        # (`adapters/persistence/metadata_policy.py` `activate_metadata_policy`).
        (422, "policy_activation_is_invalid"): "pre-commit",
        (422, "policy_automatic_unqualified"): "pre-commit",
        (422, "policy_activation_is_unqualified"): "pre-commit",
        (409, "policy_activation_is_stale"): "pre-commit",
        (409, "policy_transition_is_processing"): "pre-commit",
        (404, "policy_draft_is_not_found"): "pre-commit",
        (503, "policy_draft_is_unavailable"): "pre-commit",
        (503, "policy_activation_is_unavailable"): "post-commit",
    },
    ("POST", "/api/v1/metadata-policy/transitions/{transition_id}/retry"): {
        (422, "policy_transition_is_invalid"): "pre-commit",
        # Contention is raised inside the retry transaction.
        (409, "policy_transition_is_stale"): "pre-commit",
        (503, "policy_transition_is_unavailable"): "post-commit",
    },
    (
        "POST",
        "/api/v1/metadata-policy/transitions/{transition_id}/acknowledge",
    ): {
        (422, "policy_transition_is_invalid"): "pre-commit",
        # Raised inside the acknowledgement's transaction, which rolls back.
        (409, "policy_transition_is_stale"): "pre-commit",
        (409, "policy_transition_is_processing"): "pre-commit",
        (503, "policy_transition_is_unavailable"): "post-commit",
    },
    ("POST", "/api/v1/metadata-policy/preview-mode/enter"): {
        # Refused by the activation that would reconcile leaving Automatic,
        # inside its transaction.
        (409, "policy_transition_is_processing"): "pre-commit",
        (503, "persistence"): "post-commit",
    },
    ("POST", "/api/v1/metadata-policy/preview-mode/confirm-automatic"): {
        # "automatic posture is unavailable" rolls back, except a
        # scope-release invariant failure after `connection.commit()` (B-78,
        # `adapters/persistence/transactions.py` `commit`), bug-only.
        (422, "automatic_unavailable"): "pre-commit",
        # "shadow posture is unavailable": activation committed and only the
        # read-back failed (`test_confirm_automatic_read_back_failure_is_
        # uncertain_not_refused`).
        (503, "persistence"): "post-commit",
    },
    ("POST", "/api/v1/metadata-policy/automatic-safety/pause"): _AUTOMATIC_SAFETY,
    ("POST", "/api/v1/metadata-policy/automatic-safety/recover"): _AUTOMATIC_SAFETY,
    ("POST", "/api/v1/metadata-policy/automatic-safety/suspend"): _AUTOMATIC_SAFETY,
    # --- activity and field effects -------------------------------------------
    ("POST", "/api/v1/activity/consent"): {
        # `ContinuousGuardedApplication.enable` checks every grant, backup and
        # readiness before `grant_field_effect_consent_matrix`.
        (409, "consent"): "pre-commit",
        (409, "capability"): "pre-commit",
        (503, "backup"): "pre-commit",
        (409, "not_ready"): "pre-commit",
        (503, "*"): "post-commit",
    },
    ("POST", "/api/v1/activity/{connection}/{library}/revoke"): {
        (409, "consent"): "pre-commit",
        (503, "*"): "post-commit",
    },
    ("POST", "/api/v1/field-effects/pause"): {(503, "*"): "post-commit"},
    ("POST", "/api/v1/field-effects/resume"): {(503, "*"): "post-commit"},
    ("POST", "/api/v1/field-effects/{plan_id}/apply"): {
        **_FIELD_EFFECT,
        (503, "claim_failed"): "pre-commit",
    },
    ("POST", "/api/v1/field-effects/{plan_id}/reconcile"): _FIELD_EFFECT,
    # `retry_stopped_field_effect` refuses a plan it cannot find or one that
    # has not stopped trying inside its one transaction, before its write;
    # without the continuous worker the application answers `unavailable`
    # before any read (review_application.py `_continuous_application`).
    ("POST", "/api/v1/field-effects/{plan_id}/retry"): {
        (404, "not_found"): "pre-commit",
        (409, "not_retryable"): "pre-commit",
        (503, "unavailable"): "pre-commit",
        (503, "*"): "post-commit",
    },
    (
        "POST",
        "/api/v1/review-cases/{review_case_id}/fields/{destination}/return-to-automatic",
    ): {
        **_FIELD_EFFECT,
        # Raised before the release when the case shows no hold, or when the
        # answer changed while the check it asked for was being requested: the
        # check is a background side effect, and the hold is left as it was.
        (409, "manual_hold"): "pre-commit",
    },
    # --- review cases --------------------------------------------------------
    ("POST", "/api/v1/review-cases/{review_case_id}/decisions"): _DECISION,
    (
        "POST",
        "/api/v1/review-cases/{review_case_id}/description-advice/selection",
    ): _DECISION,
    (
        "POST",
        "/api/v1/review-cases/{review_case_id}/cover-considerations/retry",
    ): _CASE_CALL,
    (
        "POST",
        "/api/v1/review-cases/{review_case_id}/description-advice/retry",
    ): _CASE_CALL,
    # --- covers ------------------------------------------------------------------
    # `retry_taste_build`: no service or a build that is not the latest failed
    # one refuses before `request_retry` inserts; the profile read that follows
    # the committed retry can answer `unavailable` (#1372).
    ("POST", "/api/v1/covers/taste/retry"): {
        (409, "stale"): "pre-commit",
        (503, "unavailable"): "post-commit",
    },
    # `retry_taste_judge`: no service, or a version that is not the one in
    # use, refuses before any retry is inserted; a repeat with nothing failed
    # succeeds; the profile read that follows the committed retries can
    # answer `unavailable` (#1372 PR 4b).
    ("POST", "/api/v1/covers/taste/suggestions/retry"): {
        (409, "stale"): "pre-commit",
        (503, "unavailable"): "post-commit",
    },
    # `edit_taste_rule`: every refusal is raised inside the edit transaction,
    # which rolls back; the profile read after the committed version can
    # answer `unavailable` (#1372 PR 2).
    ("POST", "/api/v1/covers/taste/rules"): {
        (409, "stale"): "pre-commit",
        (422, "rule_empty"): "pre-commit",
        (422, "rule_too_long"): "pre-commit",
        (422, "rule_text"): "pre-commit",
        (422, "rule_limit"): "pre-commit",
        (422, "profile_full"): "pre-commit",
        (503, "unavailable"): "post-commit",
    },
    # --- library -------------------------------------------------------------
    # `record_library_visit`: one transaction, then at most one live update
    # after it committed; any failure of either is the same 503 (#1351).
    ("POST", "/api/v1/library/visit"): {(503, "persistence"): "post-commit"},
    ("POST", "/api/v1/library/find/searches"): _OWNER_SEARCH,
    ("POST", "/api/v1/library/find/searches/{search_id}/choice"): {
        **_OWNER_LINK_WRITE,
        (404, "search_not_found"): "pre-commit",
        (409, "work_changed"): "pre-commit",
        (422, "card_not_choosable"): "pre-commit",
        (422, "scope_not_offered"): "pre-commit",
    },
    ("POST", "/api/v1/library/link/withdraw"): _OWNER_LINK_WRITE,
    # One genre list change (#1347): `GenreLists.change` checks the request's
    # shape, name and library before the store, and `record_genre_list_change`
    # refuses every other code inside its BEGIN IMMEDIATE transaction, which
    # rolls back; a code `_genre_call` does not map is 503 `persistence`. After
    # the commit only the owner event, the live topic and the answer's own
    # validation run; a store fault is `serialized`'s 503.
    ("POST", "/api/v1/library/genres/changes"): {
        (404, "library_unknown"): "pre-commit",
        (409, "idempotency_conflict"): "pre-commit",
        (409, "genre_list_changed"): "pre-commit",
        (409, "owner_rows_full"): "pre-commit",
        (409, "changes_full"): "pre-commit",
        (422, "invalid"): "pre-commit",
        (422, "name_too_long"): "pre-commit",
        (422, "name_unsafe"): "pre-commit",
        (422, "genre_exists"): "pre-commit",
        (422, "name_has_meaning"): "pre-commit",
        (503, "persistence"): "pre-commit",
        (503, "*"): "pre-commit",
        (503, "unavailable"): "post-commit",
    },
    # One press that applies a genre name's answer (#1347): every refusal is
    # raised by `GenreAnswers._apply` before or inside `begin`, the section
    # that records the press; a request sent again under its key finds that row
    # first. Each work then commits its own decision, so any fault after
    # `begin`, or in the closing status read, is a 503 that can follow one.
    ("POST", "/api/v1/library/genres/apply"): {
        (404, "library_unknown"): "pre-commit",
        (409, "idempotency_conflict"): "pre-commit",
        (409, "genre_list_changed"): "pre-commit",
        (409, "genre_group_changed"): "pre-commit",
        (409, "genres_ignored"): "pre-commit",
        (409, "writes_paused"): "pre-commit",
        (422, "not_applicable"): "pre-commit",
        (503, "persistence"): "post-commit",
        (503, "*"): "post-commit",
        (503, "unavailable"): "post-commit",
    },
    # `GenreAnswers.retry`: an unknown press and paused writes refuse before
    # the first write is queued again; each stopped write is then retried on
    # its own, so a later 503 can follow a committed retry.
    ("POST", "/api/v1/library/genres/applications/{application_id}/retry"): {
        (404, "not_found"): "pre-commit",
        (409, "writes_paused"): "pre-commit",
        (503, "persistence"): "post-commit",
        (503, "*"): "post-commit",
        (503, "unavailable"): "post-commit",
    },
    ("POST", "/api/v1/libraries/{connection}/{library}/identifier-previews"): (
        _IDENTIFIER_PREVIEW
    ),
    ("POST", "/api/v1/identifier-previews/{preview_id}/import"): {
        **_IDENTIFIER_IMPORT_WRITE,
        (404, "preview_not_found"): "pre-commit",
        (409, "preview_stale"): "pre-commit",
        (409, "preview_imported"): "pre-commit",
        (409, "nothing_to_link"): "pre-commit",
    },
    ("POST", "/api/v1/identifier-imports/{import_id}/withdraw"): {
        **_IDENTIFIER_IMPORT_WRITE,
        (404, "import_not_found"): "pre-commit",
        (409, "import_withdrawn"): "pre-commit",
        (409, "nothing_to_withdraw"): "pre-commit",
    },
    # --- upgrade notice (#2039) --------------------------------------------------
    # `dismiss_upgrade_notice`: 409 `stale` is the application's id check or
    # the store's refusal before its write (`review_application.py`
    # `dismiss_upgrade_notice`); a store fault answers 503.
    ("POST", "/api/v1/upgrade-notice/{regeneration_id}/dismiss"): {
        (409, "stale"): "pre-commit",
        (503, "persistence"): "post-commit",
    },
    # --- restore point (#2164) ----------------------------------------------------
    # `delete_restore_point`: a changed or unsafe restore point is refused
    # before the first unlink (`regeneration_backup.delete_restore_point`); a
    # failure once removal began answers 503, and older copies may be gone.
    ("DELETE", "/api/v1/restore-point"): {
        (409, "restore_point_changed"): "pre-commit",
        (409, "restore_point_unsafe"): "pre-commit",
        (503, "unavailable"): "post-commit",
    },
    # --- review preparation -----------------------------------------------------
    ("POST", "/api/v1/review-preparation/dismiss"): _PREPARATION,
    ("POST", "/api/v1/review-preparation/first-boot/acknowledge"): {
        (503, "persistence"): "post-commit",
    },
    ("POST", "/api/v1/review-preparation/pause"): _PREPARATION,
    ("POST", "/api/v1/review-preparation/resume"): _PREPARATION,
    ("POST", "/api/v1/review-preparation/{connection}/check-connection"): {
        **_PREPARATION,
        # The handler's own length check.
        (404, "connection"): "pre-commit",
    },
    ("POST", "/api/v1/review-preparation/{connection}/{library_name}/retry"): {
        **_PREPARATION,
        (409, "retry"): "pre-commit",
    },
    ("POST", "/api/v1/review-preparation/{connection}/{library_name}/scan"): (
        _PREPARATION
    ),
}

# The one refusal the browser has dedicated copy for after a commit: a
# same-key decision retry confirms rather than repeats (ADR-0091).
POST_COMMIT_REFUSAL_EXCEPTIONS = frozenset(
    {
        (
            ("POST", "/api/v1/review-cases/{review_case_id}/decisions"),
            (409, "decision_written"),
        )
    }
)


@pytest.fixture(scope="module")
def web() -> Iterator[ReviewWebContext[FakeReviewRepository]]:
    yield from review_web_context(FakeReviewRepository)


def unsafe_routes(app: FastAPI) -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.path.startswith("/api/v1/")
        and route.path != "/api/v1/session/login"
        for method in (route.methods or set()) & _UNSAFE
    }


def classified(route: tuple[str, str]) -> Row:
    return {**COMMON, **INVENTORY[route]}


def post_commit_refusals(
    inventory: dict[tuple[str, str], Row],
) -> list[tuple[tuple[str, str], tuple[int, str]]]:
    return [
        (route, answer)
        for route, row in inventory.items()
        for answer, when in {**COMMON, **row}.items()
        if answer[0] < 500
        and when == "post-commit"
        and (route, answer) not in POST_COMMIT_REFUSAL_EXCEPTIONS
    ]


def test_every_unsafe_route_is_classified_and_every_row_is_a_route(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    routes = unsafe_routes(cast("FastAPI", web.client.app))

    assert sorted(routes - set(INVENTORY)) == [], "classify the new unsafe route"
    assert sorted(set(INVENTORY) - routes) == [], "delete the removed route's row"


def test_no_refusal_follows_a_committed_write() -> None:
    assert post_commit_refusals(INVENTORY) == []


def test_allow_listed_server_codes_stay_pre_call_on_every_route() -> None:
    # `PRE_CALL_SERVER_CODES` in `frontend/src/api/http.ts`: the browser reads
    # these as refusals, so no route may answer them after its handler ran.
    for route in INVENTORY:
        assert classified(route)[(503, "react_assets_unavailable")] == "pre-call"
