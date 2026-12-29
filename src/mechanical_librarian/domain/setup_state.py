"""Closed durable ledger for the one supported first-run journey."""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Annotated, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    LibrarySettings,
    OwnerSettingsDocument,
    ProviderSettings,
)

SetupStateSchemaVersion = Literal["setup-state-v5"]
SETUP_STATE_SCHEMA: Final[SetupStateSchemaVersion] = "setup-state-v5"

SetupStep = Literal[
    "claim", "connect", "libraries", "mounts", "providers", "reviewer", "kick_off"
]
_RECORDED_STEPS: tuple[SetupStep, ...] = (
    "claim",
    "connect",
    "libraries",
    "mounts",
    "providers",
    "reviewer",
)
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
# The minted token is `secrets.token_urlsafe(32)`; the bound admits only the
# URL-safe alphabet, so a presented value is checked before it is hashed.
_CLAIM_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CLAIM_TOKEN_DOMAIN = b"mechanical-librarian/setup-claim-token/v1\0"


class SetupStateError(ValueError):
    """Fixed, value-free refusal for the closed first-run state."""


class SetupClaimTokenError(SetupStateError):
    """The presented first-owner claim token is not the current one."""


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SetupConnection(_Closed):
    name: Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    endpoint: Annotated[StrictStr, Field(min_length=8, max_length=2048)]


class SetupMountResult(_Closed):
    library: Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    state: Literal["matched", "ambiguous", "missing", "unavailable"]


class SetupLibraryCandidate(_Closed):
    library_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    name: Annotated[StrictStr, Field(min_length=1, max_length=256)]
    media_kind: Literal["book", "unsupported"]
    # Read from the library's own settings to suggest providers; never stored.
    audiobooks_only: StrictBool = False
    service_paths: tuple[
        Annotated[StrictStr, Field(min_length=1, max_length=4096)], ...
    ] = Field(default=(), max_length=16, exclude=True)


class SetupStateDocument(_Closed):
    """The only incomplete authority admitted before the owner is established."""

    schema_version: SetupStateSchemaVersion
    revision: Annotated[StrictInt, Field(ge=1)]
    bootstrap_verifier_digest: StrictStr
    # Only the digest of the deployment-held token is kept, and only while the
    # instance is unclaimed (ADR-0086).
    claim_token_digest: StrictStr | None = None
    completed_steps: list[SetupStep] = Field(default_factory=list, max_length=6)
    claimed: StrictBool = False
    connection: SetupConnection | None = None
    providers: list[ProviderSettings] = Field(default_factory=list, max_length=32)
    libraries: list[LibrarySettings] = Field(default_factory=list, max_length=128)
    mounts: list[SetupMountResult] = Field(default_factory=list, max_length=128)
    reviewer_setup: Literal["skipped", "configured"] | None = None

    @model_validator(mode="after")
    def _validate_ledger(self) -> "SetupStateDocument":
        if _DIGEST.fullmatch(self.bootstrap_verifier_digest) is None:
            raise SetupStateError("setup state is unavailable")
        expected = list(_RECORDED_STEPS[: len(self.completed_steps)])
        if self.completed_steps != expected:
            raise SetupStateError("setup state is unavailable")
        if self.claimed != ("claim" in self.completed_steps):
            raise SetupStateError("setup state is unavailable")
        if self.claimed:
            if self.claim_token_digest is not None:
                raise SetupStateError("setup state is unavailable")
        elif (
            self.claim_token_digest is None
            or _DIGEST.fullmatch(self.claim_token_digest) is None
        ):
            raise SetupStateError("setup state is unavailable")
        if (self.connection is not None) != ("connect" in self.completed_steps):
            raise SetupStateError("setup state is unavailable")
        if (self.providers != []) != ("providers" in self.completed_steps):
            # A skipped provider step is represented by the empty list only
            # after it has completed; the preceding-state distinction is held
            # by the ledger rather than an extra flag.
            if not ("providers" in self.completed_steps and self.providers == []):
                raise SetupStateError("setup state is unavailable")
        if (self.libraries != []) != ("libraries" in self.completed_steps):
            raise SetupStateError("setup state is unavailable")
        if self.mounts and "libraries" not in self.completed_steps:
            raise SetupStateError("setup state is unavailable")
        if "mounts" in self.completed_steps and not self.mounts:
            raise SetupStateError("setup state is unavailable")
        if "providers" not in self.completed_steps and any(
            library.provider_connections for library in self.libraries
        ):
            # Sources are chosen after libraries, so no library names one
            # before that step completes.
            raise SetupStateError("setup state is unavailable")
        if (self.reviewer_setup is not None) != ("reviewer" in self.completed_steps):
            raise SetupStateError("setup state is unavailable")
        return self

    def next_step(self) -> SetupStep | None:
        if len(self.completed_steps) < len(_RECORDED_STEPS):
            return _RECORDED_STEPS[len(self.completed_steps)]
        return "kick_off"

    def invalidate_after(self, step: SetupStep) -> "SetupStateDocument":
        """A changed answer removes dependent recorded answers deterministically."""
        if step == "kick_off":
            return self
        index = _RECORDED_STEPS.index(step)
        values = self.model_dump()
        values["completed_steps"] = list(_RECORDED_STEPS[:index])
        values["claimed"] = index > 0
        if index <= 1:
            values["connection"] = None
        if index <= 2:
            values["libraries"] = []
        if index <= 3:
            values["mounts"] = []
        if index <= 4:
            values["providers"] = []
            for library in values["libraries"]:
                library["provider_connections"] = []
        if index <= 5:
            values["reviewer_setup"] = None
        return SetupStateDocument.model_validate(values)

    def secret_fields(self) -> frozenset[str]:
        """Return every secret field this setup document permits."""
        fields: set[str] = set()
        if self.connection is not None:
            fields.add(f"connection.{self.connection.name}.key")
        fields.update(
            f"provider.{item.name}.key"
            for item in self.providers
            if item.enabled and item.adapter in {"hardcover", "google_books"}
        )
        return frozenset(fields)

    def required_secret_fields(self) -> frozenset[str]:
        """Return secrets required before this document can be resumed or promoted."""
        fields = (
            set()
            if self.connection is None
            else {f"connection.{self.connection.name}.key"}
        )
        fields.update(
            f"provider.{item.name}.key"
            for item in self.providers
            if item.enabled and item.adapter in {"hardcover", "google_books"}
        )
        return frozenset(fields)

    def complete_owner_document(self) -> OwnerSettingsDocument:
        if self.completed_steps != list(_RECORDED_STEPS) or self.connection is None:
            raise SetupStateError("setup state is incomplete")
        return OwnerSettingsDocument.model_validate(
            {
                "schema_version": OWNER_SETTINGS_SCHEMA,
                "revision": 1,
                "connections": [self.connection.model_dump()],
                "providers": [item.model_dump() for item in self.providers],
                "libraries": [item.model_dump() for item in self.libraries],
                # A new install's Book matching level (ADR-0096, #1418). The
                # stored document's own default is part of its ledger format,
                # so a saved value never moves with this one.
                "matching": {"work_identity": "title_and_creator"},
                # Kept in the strict v1 document for exact compatibility, but
                # live generations leave no restart debt behind.
                "pending_restart": [],
            }
        )


def claim_token_digest(token: str) -> str:
    """Return the domain-separated digest that setup state keeps for a token."""
    if type(token) is not str or _CLAIM_TOKEN.fullmatch(token) is None:
        raise SetupStateError("setup claim token is unavailable")
    return hashlib.sha256(_CLAIM_TOKEN_DOMAIN + token.encode("ascii")).hexdigest()


def claim_token_matches(token: object, digest: str | None) -> bool:
    """Compare a presented token after its type and bounds, in constant time."""
    if (
        type(token) is not str
        or _CLAIM_TOKEN.fullmatch(token) is None
        or type(digest) is not str
    ):
        return False
    return hmac.compare_digest(claim_token_digest(token), digest)


__all__ = [
    "SetupClaimTokenError",
    "SetupConnection",
    "SetupLibraryCandidate",
    "SetupMountResult",
    "SetupStateDocument",
    "SetupStateError",
    "SetupStep",
    "claim_token_digest",
    "claim_token_matches",
]
