"""Startup authority selection for file and owner-managed configuration."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Final, Literal, TypeVar

from pydantic import (
    Field,
    StrictStr,
    ValidationError,
    model_validator,
)

from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    ConfigurationError,
    LibraryConfiguration,
    MediaMountConfiguration,
    ProviderConnectionConfiguration,
    ReportLimits,
    ReviewBootstrapUnavailable,
    ReviewWebConfiguration,
    StartupVariablesRefused,
    TargetConnectionConfiguration,
)
from mechanical_librarian.domain.owner_settings import SettingsView
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from mechanical_librarian.infrastructure.configuration import (
    _Closed,
    _read_regular,
    _reject_number,
    _unique_object,
    load_configuration_file,
)

ReviewBootstrapSchemaVersion = Literal["review-bootstrap-v2"]
REVIEW_BOOTSTRAP_SCHEMA: Final[ReviewBootstrapSchemaVersion] = "review-bootstrap-v2"
REVIEW_BOOTSTRAP_PATH: Final = Path("/run/secrets/review-bootstrap.json")

# The store-mode bootstrap as environment variables, read only when no
# bootstrap file is mounted. The prefix is a closed set: a name under it that
# is not one of these is refused rather than ignored.
VARIABLE_PREFIX: Final = "ML_"
ORIGIN_VARIABLE: Final = VARIABLE_PREFIX + "ORIGIN"
TRUSTED_PROXIES_VARIABLE: Final = VARIABLE_PREFIX + "TRUSTED_PROXIES"
TLS_CERTIFICATE_VARIABLE: Final = VARIABLE_PREFIX + "TLS_CERTIFICATE_FILE"
TLS_PRIVATE_KEY_VARIABLE: Final = VARIABLE_PREFIX + "TLS_PRIVATE_KEY_FILE"
MOUNT_VARIABLE_PREFIX: Final = VARIABLE_PREFIX + "MOUNT_"
_MOUNT_NAME: Final = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_PRINTABLE_NAME: Final = re.compile(r"[A-Za-z0-9_]*")
# The repository's own build and test harness names, which a developer's
# shell or CI may export where the application also runs. They are not
# settings and never reach a container from the supplied compose.yaml, so the
# closed set passes over them rather than refusing them. A test keeps this
# list equal to the ML_ names the repository uses.
DEVELOPMENT_VARIABLES: Final = frozenset(
    {
        "ML_BROWSER_SCREENSHOT_DIR",
        "ML_FRONTEND_OUT_DIR",
        "ML_FRONTEND_PREBUILT_DIR",
        "ML_GENERATED_DTO_PATH",
        "ML_OPENAPI_PATH",
        "ML_PROBE_TOKEN",
        "ML_RACE_ORDERS",
        "ML_RACE_SEEDS",
        "ML_REACT_ASSET_DIR",
        "ML_SCREENSHOT_DIR",
        "ML_VISUAL_CAPTURE_DIR",
        "ML_WRITE_WIRE_FIXTURES",
    }
)
_TRANSPORT_VARIABLES: Final = (
    ORIGIN_VARIABLE,
    TRUSTED_PROXIES_VARIABLE,
    TLS_CERTIFICATE_VARIABLE,
    TLS_PRIVATE_KEY_VARIABLE,
)
_FIELD_VARIABLES: Final = {
    "canonical_origin": ORIGIN_VARIABLE,
    "trusted_proxy_ips": TRUSTED_PROXIES_VARIABLE,
    "tls_certificate_file": TLS_CERTIFICATE_VARIABLE,
    "tls_private_key_file": TLS_PRIVATE_KEY_VARIABLE,
}

# Each names a variable and never its value: pydantic's own text quotes the
# input, so it is never shown or chained.
#
# One refusal is raised, the first of these that applies:
#   1. a name under the prefix that cannot be printed (UNPRINTABLE_VARIABLE);
#   2. a variable beside the bootstrap path (BOTH_SOURCES, or UNCHECKED_PATH
#      when the path could not be looked up);
#   3. in name order, a name the prefix does not hold (INVALID_MOUNT_NAME
#      under the mount prefix, UNKNOWN_VARIABLE otherwise);
#   4. in mount-name order, a mount value that is not one or two absolute
#      paths (INVALID_MOUNT_VALUE);
#   5. the model's first complaint about one field (MISSING_ORIGIN,
#      TOO_MANY_MOUNTS or INVALID_VARIABLE);
#   6. the transport rule across the address variables: the proxies alone
#      when the address is usable and they are not (INVALID_VARIABLE), an
#      https address with neither proxies nor TLS files (HTTPS_WITHOUT_PROXY_OR_TLS),
#      then the only variable present (INVALID_VARIABLE) or all of them
#      (INVALID_TRANSPORT).
UNKNOWN_VARIABLE: Final = (
    "{variable} is not a setting Mechanical Librarian reads, so correct its "
    "name or remove it."
)
INVALID_MOUNT_NAME: Final = (
    "Rename {variable}. After {prefix}, write up to 64 capital letters, digits "
    "and underscores, starting with a letter, such as {prefix}BOOKS."
)
INVALID_MOUNT_VALUE: Final = (
    "Write {variable} as the path Audiobookshelf reports, a colon, then the "
    "path in the container, such as /library/books:/media/books. Leave :ro off."
)
HTTPS_WITHOUT_PROXY_OR_TLS: Final = (
    "{origin} is an https:// address. Also set {proxies} for a reverse proxy, "
    "or both {certificate} and {key} for direct HTTPS."
)
MISSING_ORIGIN: Final = (
    "Set {variable} in compose.yaml to the exact address your browser uses for "
    "Mechanical Librarian."
)
INVALID_VARIABLE: Final = (
    "Mechanical Librarian cannot use the value of {variable}, so check it "
    "against docs/reference/configuration.md."
)
INVALID_TRANSPORT: Final = (
    "Mechanical Librarian cannot use its address settings as they are, so "
    "check each of these against docs/reference/configuration.md: {variables}."
)
TOO_MANY_MOUNTS: Final = "Set at most 32 {prefix}<NAME> variables."
BOTH_SOURCES: Final = (
    "{variable} is set and {path} is mounted, so keep the variables or the "
    "file and remove the other."
)
UNCHECKED_PATH: Final = (
    "{variable} is set, but Mechanical Librarian cannot tell whether a file is "
    "mounted at {path}. Remove what is mounted there, or correct that mount and "
    "remove the variables."
)
# Fixed, because a name that cannot be printed is not echoed.
UNPRINTABLE_VARIABLE: Final = (
    f"An {VARIABLE_PREFIX} variable name has a character other than A to Z, "
    "0 to 9 or an underscore. Correct the name or remove the variable."
)

_Configuration = TypeVar("_Configuration")


class BootstrapMount(_Closed):
    name: Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    container_path: Annotated[StrictStr, Field(min_length=1, max_length=1024)]
    service_path: Annotated[StrictStr, Field(min_length=1, max_length=1024)]
    read_only: Literal[True]


class ReviewBootstrap(_Closed):
    schema_version: ReviewBootstrapSchemaVersion
    canonical_origin: Annotated[StrictStr, Field(min_length=8, max_length=512)]
    tls_certificate_file: (
        Annotated[StrictStr, Field(min_length=1, max_length=1024)] | None
    ) = None
    tls_private_key_file: (
        Annotated[StrictStr, Field(min_length=1, max_length=1024)] | None
    ) = None
    trusted_proxy_ips: Annotated[
        list[Annotated[StrictStr, Field(min_length=1, max_length=64)]],
        Field(max_length=16),
    ] = []
    mounts: Annotated[list[BootstrapMount], Field(max_length=32)] = []
    # Accepted so an earlier bootstrap still loads; nothing reads it since
    # Codex was removed (ADR-0109), and the owner may delete it.
    cover_reviewer_profile_file: (
        Annotated[StrictStr, Field(min_length=1, max_length=1024)] | None
    ) = None

    @model_validator(mode="after")
    def validate_transport(self) -> ReviewBootstrap:
        ReviewWebConfiguration(
            canonical_origin=self.canonical_origin,
            owner_password_hash_file="/data/.owner-verifier-store",
            tls_certificate_file=self.tls_certificate_file,
            tls_private_key_file=self.tls_private_key_file,
            trusted_proxy_ips=tuple(sorted(self.trusted_proxy_ips)),
        )
        return self


def load_review_bootstrap(path: Path) -> ReviewBootstrap:
    try:
        source = json.loads(
            _read_regular(path).decode("utf-8", "strict"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_number,
        )
        return ReviewBootstrap.model_validate(source)
    except (OSError, UnicodeError, ValueError, ValidationError, RecursionError):
        raise ReviewBootstrapUnavailable("review bootstrap is unavailable") from None


def _prefixed_names(environment: Mapping[str, str]) -> list[str]:
    """The names under the prefix, sorted; refuses one that cannot be printed.

    The repository's development names are left out, as if unset.
    """
    names = sorted(
        name
        for name in environment
        if name.startswith(VARIABLE_PREFIX) and name not in DEVELOPMENT_VARIABLES
    )
    if any(not _PRINTABLE_NAME.fullmatch(name) for name in names):
        raise StartupVariablesRefused(UNPRINTABLE_VARIABLE)
    return names


def _transport_accepts(origin: str, proxies: tuple[str, ...]) -> bool:
    """Whether the transport rule takes this address behind these proxies."""
    try:
        ReviewWebConfiguration(
            canonical_origin=origin,
            owner_password_hash_file="/data/.owner-verifier-store",
            trusted_proxy_ips=proxies,
        )
    except ConfigurationError:
        return False
    return True


def _transport_refusal(
    environment: Mapping[str, str], proxies: Sequence[str], present: Sequence[str]
) -> str:
    """Which address variable the transport rule refused, as far as one is.

    Decided by asking the rule about the address and the proxies apart, never
    from the text of its refusal.
    """
    origin = environment[ORIGIN_VARIABLE]
    if _transport_accepts(origin, ("127.0.0.1",)):
        if proxies and not _transport_accepts(
            "http://localhost", tuple(sorted(proxies))
        ):
            return INVALID_VARIABLE.format(variable=TRUSTED_PROXIES_VARIABLE)
        if (
            origin.startswith("https://")
            and not proxies
            and TLS_CERTIFICATE_VARIABLE not in present
            and TLS_PRIVATE_KEY_VARIABLE not in present
        ):
            return HTTPS_WITHOUT_PROXY_OR_TLS.format(
                origin=ORIGIN_VARIABLE,
                proxies=TRUSTED_PROXIES_VARIABLE,
                certificate=TLS_CERTIFICATE_VARIABLE,
                key=TLS_PRIVATE_KEY_VARIABLE,
            )
    if len(present) == 1:
        return INVALID_VARIABLE.format(variable=present[0])
    return INVALID_TRANSPORT.format(variables=", ".join(present))


def review_bootstrap_from_environment(
    environment: Mapping[str, str],
) -> ReviewBootstrap:
    """The bootstrap the container's variables state, under the file's rules.

    Beyond the file's rules, both paths of a mount must be absolute, so a
    value such as ``/library/books:/media/books:ro`` is refused here rather
    than read with ``ro`` as its container path.
    """
    names = _prefixed_names(environment)
    # Ordered by the mount name each one becomes, which "_" sorts differently
    # once lowercased.
    mounts = sorted(
        (
            name
            for name in names
            if name.startswith(MOUNT_VARIABLE_PREFIX)
            and _MOUNT_NAME.fullmatch(name.removeprefix(MOUNT_VARIABLE_PREFIX))
        ),
        key=str.lower,
    )
    for name in names:
        if name in _TRANSPORT_VARIABLES or name in mounts:
            continue
        if name.startswith(MOUNT_VARIABLE_PREFIX):
            raise StartupVariablesRefused(
                INVALID_MOUNT_NAME.format(variable=name, prefix=MOUNT_VARIABLE_PREFIX)
            )
        raise StartupVariablesRefused(UNKNOWN_VARIABLE.format(variable=name))
    source: dict[str, object] = {"schema_version": REVIEW_BOOTSTRAP_SCHEMA}
    for field, name in _FIELD_VARIABLES.items():
        if name in environment:
            source[field] = environment[name]
    # The proxies are one comma-separated value; only a blank one is none.
    stated = environment.get(TRUSTED_PROXIES_VARIABLE, "")
    proxies = [item.strip() for item in stated.split(",")] if stated.strip() else []
    if TRUSTED_PROXIES_VARIABLE in environment:
        source["trusted_proxy_ips"] = proxies
    entries = []
    for name in mounts:
        service_path, separator, container_path = environment[name].rpartition(":")
        if not separator:
            service_path = container_path
        if not (service_path.startswith("/") and container_path.startswith("/")):
            raise StartupVariablesRefused(INVALID_MOUNT_VALUE.format(variable=name))
        entries.append(
            {
                "name": name.removeprefix(MOUNT_VARIABLE_PREFIX).lower(),
                "service_path": service_path,
                "container_path": container_path,
                "read_only": True,
            }
        )
    if entries:
        source["mounts"] = entries
    try:
        return ReviewBootstrap.model_validate(source)
    except ValidationError as error:
        first = error.errors()[0]
        location = first["loc"]
        present = [name for name in _TRANSPORT_VARIABLES if name in names]
        if not location:
            message = _transport_refusal(environment, proxies, present)
        elif location == ("mounts",):
            message = TOO_MANY_MOUNTS.format(prefix=MOUNT_VARIABLE_PREFIX)
        elif location[0] == "mounts":
            message = INVALID_VARIABLE.format(variable=mounts[int(location[1])])
        elif first["type"] == "missing":
            message = MISSING_ORIGIN.format(variable=ORIGIN_VARIABLE)
        else:
            message = INVALID_VARIABLE.format(
                variable=_FIELD_VARIABLES[str(location[0])]
            )
        raise StartupVariablesRefused(message) from None


def resolve_review_bootstrap(
    environment: Mapping[str, str], path: Path = REVIEW_BOOTSTRAP_PATH
) -> ReviewBootstrap:
    """The mounted bootstrap file, or the variables when nothing is there.

    Only a genuinely absent path selects the variables; any other answer,
    a dangling link or an unreadable directory included, leaves the file in
    charge, where its own checks refuse it. A variable beside a file is
    refused before the file is read, so neither silently wins; when the path
    could not be looked up at all, the refusal says only that.
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return review_bootstrap_from_environment(environment)
    except OSError:
        checked = False
    else:
        checked = True
    names = _prefixed_names(environment)
    if names:
        refusal = BOTH_SOURCES if checked else UNCHECKED_PATH
        raise StartupVariablesRefused(refusal.format(variable=names[0], path=path))
    return load_review_bootstrap(path)


def store_runtime_configuration(
    settings: SettingsView,
    bootstrap: ReviewBootstrap,
) -> ApplicationConfiguration:
    """Project one already validated store snapshot into the runtime graph."""
    document = settings.document
    mounts = tuple(
        sorted(
            (MediaMountConfiguration(**item.model_dump()) for item in bootstrap.mounts),
            key=lambda item: item.name,
        )
    )
    review = ReviewWebConfiguration(
        canonical_origin=bootstrap.canonical_origin,
        owner_password_hash_file="/data/.owner-verifier-store",
        tls_certificate_file=bootstrap.tls_certificate_file,
        tls_private_key_file=bootstrap.tls_private_key_file,
        trusted_proxy_ips=tuple(sorted(bootstrap.trusted_proxy_ips)),
        session_lifetime_seconds=document.server.session_lifetime_seconds,
        library_polling_interval_seconds=document.server.library_polling_interval_seconds,
        graceful_shutdown_seconds=document.server.graceful_shutdown_seconds,
        diagnostic_timings_enabled=document.server.diagnostic_timings_enabled,
        cover_avoid_promotional_text=document.cover_preferences.avoid_promotional_text,
        cover_avoid_tie_in_branding=document.cover_preferences.avoid_tie_in_branding,
        cover_prefer_minimal_composition=document.cover_preferences.prefer_minimal_composition,
        cover_current_protection=document.cover_preferences.current_protection,
        cover_prefer_edition=document.cover_preferences.prefer_edition,
        cover_taste_switching=document.cover_preferences.taste_switching,
        description_remove_marketing=document.description_advice.remove_marketing,
        description_remove_sales_boasts=document.description_advice.remove_sales_boasts,
        description_remove_praise=document.description_advice.remove_praise,
        description_automatic_application=document.description_advice.automatic_application,
        work_identity=WorkIdentityLevel(document.matching.work_identity),
    )
    return ApplicationConfiguration(
        connections=tuple(
            TargetConnectionConfiguration(
                name=item.name,
                endpoint=item.endpoint,
                secret_file=None,
                adapter=item.adapter,
                browser_address=item.browser_address,
            )
            for item in document.connections
        ),
        libraries=tuple(
            LibraryConfiguration(
                name=item.name,
                connection=item.connection,
                library_id=item.library_id,
                media_kind=item.media_kind,
                mount=item.mount,
                provider_connections=tuple(item.provider_connections),
                policy_override=item.policy_override,
                languages=tuple(item.languages),
            )
            for item in document.libraries
        ),
        mounts=mounts,
        providers=tuple(
            ProviderConnectionConfiguration(
                name=item.name,
                adapter=item.adapter,
                enabled=item.enabled,
                cover_enabled=item.cover_enabled,
                contact_email=getattr(item, "contact_email", None),
                secret_file=None,
                # A resolution order belongs to the enabled Audible catalogue
                # and to nothing else, so a disabled entry keeps its recorded
                # order in the document and states none to the runtime.
                marketplaces=(
                    tuple(getattr(item, "marketplaces", ())) if item.enabled else ()
                ),
            )
            for item in document.providers
        ),
        limits=ReportLimits(**document.limits.model_dump()),
        provider_recovery_generation=document.provider_recovery_generation,
        review=review,
    )


def resolve_startup_configuration(
    config_path: Path, load_store: Callable[[], _Configuration]
) -> _Configuration:
    """Use store authority only when the protected file is genuinely absent.

    ``load_configuration_file`` owns the no-follow regular-file check.  Its
    validation or filesystem failures intentionally remain failures: treating
    them as absence would let an unsafe file silently switch authority.
    """
    try:
        return load_configuration_file(config_path)  # type: ignore[return-value]
    except FileNotFoundError:
        try:
            return load_store()
        except ConfigurationError:
            raise


__all__ = [
    "ReviewBootstrap",
    "load_review_bootstrap",
    "resolve_review_bootstrap",
    "resolve_startup_configuration",
    "review_bootstrap_from_environment",
    "store_runtime_configuration",
]
