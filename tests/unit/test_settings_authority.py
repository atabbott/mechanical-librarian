import json
import os
import re
from pathlib import Path
from typing import Any, get_args

import pytest

import mechanical_librarian.interfaces.web
from mechanical_librarian.application.configuration import (
    AUDIOBOOK_DISPATCH_ADAPTERS,
    AUDIOBOOK_PROVIDER_ADAPTERS,
    EBOOK_DISPATCH_ADAPTERS,
    ConfigurationError,
    ConfigurationFileInvalid,
    ProviderConnectionConfiguration,
    ReviewBootstrapUnavailable,
)
from mechanical_librarian.application.cover_consideration import (
    _COVER_EVIDENCE_STATEMENTS,
    _UNNAMED_COVER_EVIDENCE_STATEMENT,
)
from mechanical_librarian.application.owner_settings import file_settings_projection
from mechanical_librarian.application.review_web import _choice_source_label
from mechanical_librarian.domain.field_outcomes import (
    _ISO_639_ALIASES,
    MAX_LIBRARY_LANGUAGES,
    library_languages_valid,
)
from mechanical_librarian.domain.metadata_report import AUDIOBOOK_MARKETPLACES
from mechanical_librarian.domain.owner_settings import (
    LOCAL_SOURCE_LABELS,
    OWNER_SETTINGS_SCHEMA,
    PROVIDER_LABELS,
    AudibleCatalogProviderSettings,
    Marketplace,
    OwnerSettingsDocument,
    ProviderAdapter,
    SettingsView,
    names_a_host,
    opens_in_a_browser,
    provider_capabilities,
    provider_label,
)
from mechanical_librarian.domain.validation import OWNER_PASSWORD_MINIMUM_CHARACTERS
from mechanical_librarian.infrastructure.settings_authority import (
    BOTH_SOURCES,
    DEVELOPMENT_VARIABLES,
    HTTPS_WITHOUT_PROXY_OR_TLS,
    INVALID_MOUNT_NAME,
    INVALID_MOUNT_VALUE,
    INVALID_TRANSPORT,
    INVALID_VARIABLE,
    MISSING_ORIGIN,
    MOUNT_VARIABLE_PREFIX,
    ORIGIN_VARIABLE,
    REVIEW_BOOTSTRAP_SCHEMA,
    TLS_CERTIFICATE_VARIABLE,
    TLS_PRIVATE_KEY_VARIABLE,
    TOO_MANY_MOUNTS,
    TRUSTED_PROXIES_VARIABLE,
    UNCHECKED_PATH,
    UNKNOWN_VARIABLE,
    UNPRINTABLE_VARIABLE,
    VARIABLE_PREFIX,
    ReviewBootstrap,
    load_review_bootstrap,
    resolve_review_bootstrap,
    resolve_startup_configuration,
    review_bootstrap_from_environment,
    store_runtime_configuration,
)


def test_absent_file_selects_store(tmp_path: Path) -> None:
    assert (
        resolve_startup_configuration(tmp_path / "config.json", lambda: "store")
        == "store"
    )


def test_invalid_present_file_does_not_select_store(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(ConfigurationFileInvalid, match="configuration document"):
        resolve_startup_configuration(path, lambda: "store")


def test_bootstrap_is_strict_private_and_closed(tmp_path: Path) -> None:
    path = tmp_path / "review-bootstrap.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
                "canonical_origin": "https://review.example.invalid",
                "tls_certificate_file": "/run/secrets/tls.crt",
                "tls_private_key_file": "/run/secrets/tls.key",
                "unexpected": True,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    with pytest.raises(ReviewBootstrapUnavailable, match="bootstrap"):
        load_review_bootstrap(path)


def test_a_missing_bootstrap_is_the_unreadable_bootstrap(tmp_path: Path) -> None:
    """The container prints one line for it (#2379)."""
    with pytest.raises(ReviewBootstrapUnavailable):
        load_review_bootstrap(tmp_path / "review-bootstrap.json")


def test_store_projection_combines_only_deploy_bootstrap_and_store_authority() -> None:
    document = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [
                {
                    "name": "primary",
                    "endpoint": "https://library.example.invalid",
                    "browser_address": "https://books.example.net",
                }
            ],
            "providers": [
                {
                    "name": "google",
                    "adapter": "google_books",
                    "enabled": True,
                },
                {
                    "name": "hardcover",
                    "adapter": "hardcover",
                    "enabled": True,
                },
            ],
            "libraries": [
                {
                    "name": "books",
                    "connection": "primary",
                    "library_id": "library-1",
                    "media_kind": "ebook",
                    "mount": "books",
                    "provider_connections": ["google", "hardcover"],
                    "languages": ["de", "en"],
                }
            ],
            "cover_preferences": {
                "current_protection": "proposals_only",
                "prefer_edition": True,
                "taste_switching": "automatic",
            },
        }
    )
    settings = SettingsView(
        document=document,
        fields=(),
        secrets=(),
        authority="store",
    )
    bootstrap = ReviewBootstrap.model_validate(
        {
            "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
            "canonical_origin": "https://review.example.invalid",
            "tls_certificate_file": "/run/secrets/tls.crt",
            "tls_private_key_file": "/run/secrets/tls.key",
            "mounts": [
                {
                    "name": "books",
                    "container_path": "/media/books",
                    "service_path": "/library/books",
                    "read_only": True,
                }
            ],
        }
    )

    configuration = store_runtime_configuration(settings, bootstrap)
    assert configuration.review is not None
    # An earlier bootstrap may still name the Codex profile: it is accepted
    # and has no effect (#2056).
    legacy = ReviewBootstrap.model_validate(
        {
            **bootstrap.model_dump(),
            "cover_reviewer_profile_file": "/deployment/override.json",
        }
    )
    assert store_runtime_configuration(settings, legacy) == configuration
    assert not hasattr(configuration.review, "cover_reviewer_profile_file")

    assert configuration.connections[0].endpoint == "https://library.example.invalid"
    assert configuration.connections[0].secret_file is None
    # Where the owner opens it travels beside the endpoint, and a file-managed
    # deployment shows its own back read-only (#2876).
    assert configuration.connections[0].browser_address == "https://books.example.net"
    assert (
        file_settings_projection(configuration).document.connections
        == document.connections
    )
    assert all(provider.secret_file is None for provider in configuration.providers)
    assert ".store-credential" not in repr(configuration)
    assert configuration.mounts[0].container_path == "/media/books"
    assert configuration.review is not None
    assert configuration.review.canonical_origin == "https://review.example.invalid"
    # Matching reads the store's list exactly as it reads the file's, and a
    # file-managed deployment shows its own list back read-only.
    assert configuration.libraries[0].languages == ("de", "en")
    assert file_settings_projection(configuration).document.libraries[0].languages == [
        "de",
        "en",
    ]
    # Current covers reach the runtime from the store, and a file-managed
    # deployment shows them back read-only (#1363).
    assert (
        configuration.review.cover_current_protection,
        configuration.review.cover_prefer_edition,
        configuration.review.cover_taste_switching,
    ) == ("proposals_only", True, "automatic")
    projected = file_settings_projection(configuration)
    assert projected.authority == "file"
    assert projected.document.cover_preferences == document.cover_preferences


def test_settings_projects_absent_fixed_provider_capabilities() -> None:
    document = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [{"name": "primary", "endpoint": "https://library.invalid"}],
            "libraries": [
                {
                    "name": "books",
                    "connection": "primary",
                    "library_id": "books",
                    "media_kind": "book",
                }
            ],
        }
    )
    assert (
        "audible_catalog",
        "audiosilo",
        "audnexus",
        "google_books",
        "hardcover",
        "itunes_search",
        "inventaire",
        "open_library",
    ) == tuple(item.name for item in provider_capabilities(document))
    assert {item.credential for item in provider_capabilities(document)} == {
        "none",
        "contact_email",
        "api_key",
    }

    configured_value = document.model_dump()
    configured_value["providers"] = [
        {"name": "catalogue", "adapter": "google_books", "enabled": True}
    ]
    configured = OwnerSettingsDocument.model_validate(configured_value)
    assert (
        "audible_catalog",
        "audiosilo",
        "audnexus",
        "hardcover",
        "itunes_search",
        "inventaire",
        "open_library",
    ) == tuple(item.name for item in provider_capabilities(configured))


def _audiobook_document(**overrides: object) -> OwnerSettingsDocument:
    providers = overrides.pop(
        "providers",
        [
            {"name": "audible", "adapter": "audible_catalog", "enabled": True},
            {"name": "audiosilo", "adapter": "audiosilo", "enabled": True},
            {"name": "audnexus", "adapter": "audnexus", "enabled": True},
            {"name": "itunes", "adapter": "itunes_search", "enabled": True},
        ],
    )
    return OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [{"name": "primary", "endpoint": "https://library.invalid"}],
            "providers": providers,
            "libraries": [
                {
                    "name": "spoken",
                    "connection": "primary",
                    "library_id": "spoken",
                    "media_kind": "audiobook",
                }
            ],
            **overrides,
        }
    )


def test_an_enabled_audiobook_provider_needs_nothing_but_its_own_fields() -> None:
    document = _audiobook_document()

    assert [item.adapter for item in document.providers] == [
        "audible_catalog",
        "audiosilo",
        "audnexus",
        "itunes_search",
    ]
    # ADR-0061 admits them keyless: enabling one asks for no credential and
    # creates no secret field to hold, require, or admit to a runtime.
    assert document.secret_fields() == frozenset({"connection.primary.key"})
    assert document.required_secret_fields() == frozenset({"connection.primary.key"})
    assert document.runtime_secret_fields() == frozenset({"connection.primary.key"})


@pytest.mark.parametrize("field", ["secret_file", "contact_email", "unexpected"])
def test_no_audiobook_provider_admits_a_credential_surface(field: str) -> None:
    with pytest.raises(ValueError):
        _audiobook_document(
            providers=[
                {
                    "name": "audible",
                    "adapter": "audible_catalog",
                    "enabled": True,
                    field: "value",
                }
            ]
        )


def test_only_the_audible_catalogue_states_a_marketplace_order() -> None:
    document = _audiobook_document()
    audible, *others = document.providers

    assert isinstance(audible, AudibleCatalogProviderSettings)
    assert audible.marketplaces == list(AUDIOBOOK_MARKETPLACES)
    assert not any(hasattr(item, "marketplaces") for item in others)
    with pytest.raises(ValueError):
        _audiobook_document(
            providers=[
                {
                    "name": "audible",
                    "adapter": "audible_catalog",
                    "enabled": True,
                    "marketplaces": ["us", "us"],
                }
            ]
        )
    with pytest.raises(ValueError):
        _audiobook_document(
            providers=[
                {
                    "name": "audible",
                    "adapter": "audible_catalog",
                    "enabled": True,
                    "marketplaces": [],
                }
            ]
        )


def test_only_audible_and_itunes_may_carry_a_cover_switch() -> None:
    for adapter in ("audible_catalog", "itunes_search"):
        document = _audiobook_document(
            providers=[
                {
                    "name": "audio",
                    "adapter": adapter,
                    "enabled": True,
                    "cover_enabled": True,
                }
            ]
        )
        assert document.providers[0].cover_enabled is True
    for adapter in ("audiosilo", "audnexus"):
        with pytest.raises(ValueError):
            _audiobook_document(
                providers=[
                    {
                        "name": "audio",
                        "adapter": adapter,
                        "enabled": True,
                        "cover_enabled": True,
                    }
                ]
            )


def _settings_vocabulary() -> dict[str, Any]:
    return json.loads(
        (
            Path(mechanical_librarian.interfaces.web.__file__).parent
            / "settings_vocabulary.json"
        ).read_text(encoding="utf-8")
    )


def _cover_provider(adapter: str, *, cover_enabled: bool) -> dict[str, object]:
    provider: dict[str, object] = {
        "name": "source",
        "adapter": adapter,
        "enabled": True,
        "cover_enabled": cover_enabled,
    }
    if adapter == "open_library":
        provider["contact_email"] = "owner@example.invalid"
    return provider


def _contract_accepts_cover_evidence(adapter: str) -> bool:
    # The same provider with covers off is always valid, so a refusal of the
    # covers-on form is the contract refusing the field, not anything else.
    _audiobook_document(providers=[_cover_provider(adapter, cover_enabled=False)])
    try:
        document = _audiobook_document(
            providers=[_cover_provider(adapter, cover_enabled=True)]
        )
    except ValueError:
        return False
    assert document.providers[0].cover_enabled is True
    return True


def test_the_browser_offers_a_cover_switch_on_every_source_that_can_supply_a_cover() -> (
    None
):
    """The browser list is exactly what the contract accepts, both ways.

    Settings renders the switch from this list alone, so an adapter that
    reaches it without the contract accepting `cover_enabled=True` would offer
    the owner a control whose save is refused (#967). The same list is the
    one guided setup and Settings use to turn cover evidence on (#2014), so
    an adapter the contract accepts but the list misses would start with its
    covers off and offer the owner no way to turn them on.
    """
    offered = _settings_vocabulary()["cover_switch_provider_adapters"]
    accepted = sorted(
        adapter
        for adapter in get_args(ProviderAdapter)
        if _contract_accepts_cover_evidence(adapter)
    )

    assert offered == accepted
    assert offered == [
        "audible_catalog",
        "hardcover",
        "inventaire",
        "itunes_search",
        "open_library",
    ]
    assert not set(offered) & {"google_books", "audnexus", "audiosilo"}


def test_the_browser_offers_a_source_to_the_libraries_it_is_asked_about() -> None:
    """The browser's source roles are exactly the adapters each kind of work is
    dispatched to, so Settings ticks no library a source is never asked about
    (#1495)."""
    assert _settings_vocabulary()["source_roles"] == {
        "ebook": sorted(EBOOK_DISPATCH_ADAPTERS),
        "audiobook": sorted(AUDIOBOOK_DISPATCH_ADAPTERS),
    }


@pytest.mark.parametrize("adapter", ["audible_catalog", "itunes_search"])
def test_a_disabled_audiobook_source_may_not_carry_cover_evidence(
    adapter: str,
) -> None:
    """Settings hides the control while the provider is off; this is why.

    Both authorities refuse the pair outright, so a value that reached the
    document past a stale draft, a hand-edited file, or a future surface is
    rejected rather than quietly consulted. This holds the claim in
    `docs/reference/configuration.md` that `cover_enabled` can never be true
    for a provider that is off (#967).
    """
    with pytest.raises(ValueError, match="settings document is invalid"):
        _audiobook_document(
            providers=[
                {
                    "name": "audio",
                    "adapter": adapter,
                    "enabled": False,
                    "cover_enabled": True,
                }
            ]
        )
    with pytest.raises(
        ConfigurationError, match="cover enablement requires provider enablement"
    ):
        ProviderConnectionConfiguration(
            name="audio",
            enabled=False,
            cover_enabled=True,
            secret_file=None,
            adapter=adapter,
        )
    # The same pair is accepted the moment the provider is enabled, so the
    # refusal is about enablement and nothing else. Only the enabled Audible
    # catalogue carries a marketplace order, and it must be non-empty.
    assert (
        ProviderConnectionConfiguration(
            name="audio",
            enabled=True,
            cover_enabled=True,
            secret_file=None,
            adapter=adapter,
            marketplaces=(
                AUDIOBOOK_MARKETPLACES if adapter == "audible_catalog" else ()
            ),
        ).cover_enabled
        is True
    )


def test_every_surface_states_one_canonical_provider_label() -> None:
    """One label table, every reader of it, and no leak into an identifier.

    The capability list, the browser vocabulary setup and Settings share, the
    review report's provider label, the choice-source label beside a proposed
    value and the cover-evidence source row all name a provider with the same
    word, and the closed adapter set is exactly what the table covers. The
    instance name stays the owner's own identifier (#967).

    Every reader now reads `PROVIDER_LABELS` directly rather than restating it,
    so this test proves one table rather than four agreeing copies; what it
    still holds is the fallback wording, which each surface owns.
    """
    assert set(PROVIDER_LABELS) == set(get_args(ProviderAdapter))
    assert _settings_vocabulary()["provider_labels"] == dict(PROVIDER_LABELS)

    document = _audiobook_document(providers=[])
    capabilities = provider_capabilities(document)
    assert {item.adapter: item.label for item in capabilities} == dict(PROVIDER_LABELS)
    assert {item.adapter: item.name for item in capabilities} == {
        adapter: adapter for adapter in PROVIDER_LABELS
    }
    for adapter, label in PROVIDER_LABELS.items():
        assert provider_label(adapter) == label
        assert (
            _choice_source_label({"provider": adapter, "source": "provider"}) == label
        )
    assert provider_label(None) == "Unnamed source"
    assert provider_label("unknown_adapter") == "Unnamed source"
    # A book's own file is named by where the value was read (#1797).
    for basis, label in LOCAL_SOURCE_LABELS.items():
        assert (
            _choice_source_label({"provider": None, "source": "local", "basis": basis})
            == label
        )
    assert _choice_source_label({"provider": None, "source": "provider"}) == (
        "Unnamed source"
    )
    cover_sources = {label for label, _, _ in _COVER_EVIDENCE_STATEMENTS.values()}
    assert {
        PROVIDER_LABELS["audible_catalog"],
        PROVIDER_LABELS["hardcover"],
        PROVIDER_LABELS["inventaire"],
        PROVIDER_LABELS["itunes_search"],
        PROVIDER_LABELS["open_library"],
    } < cover_sources
    assert "Unnamed source" == _UNNAMED_COVER_EVIDENCE_STATEMENT[0]


def test_store_authority_carries_the_order_only_while_audible_is_enabled() -> None:
    bootstrap = ReviewBootstrap.model_validate(
        {
            "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
            "canonical_origin": "https://review.example.invalid",
            "tls_certificate_file": "/run/secrets/tls.crt",
            "tls_private_key_file": "/run/secrets/tls.key",
        }
    )
    view = SettingsView(
        document=_audiobook_document(
            providers=[
                {
                    "name": "audible",
                    "adapter": "audible_catalog",
                    "enabled": True,
                    "marketplaces": ["uk", "us"],
                },
                {"name": "audnexus", "adapter": "audnexus", "enabled": False},
            ]
        ),
        fields=(),
        secrets=(),
        authority="store",
    )

    configuration = store_runtime_configuration(view, bootstrap)

    audible, audnexus = configuration.providers
    assert audible.marketplaces == ("uk", "us")
    assert audnexus.marketplaces == ()
    assert all(item.secret_file is None for item in configuration.providers)

    disabled = view.model_copy(
        update={
            "document": _audiobook_document(
                providers=[
                    {
                        "name": "audible",
                        "adapter": "audible_catalog",
                        "enabled": False,
                        "marketplaces": ["uk", "us"],
                    }
                ]
            )
        }
    )
    # The document keeps the recorded order; a disabled catalogue resolves no
    # ASIN, so the runtime value states none.
    assert (
        store_runtime_configuration(disabled, bootstrap).providers[0].marketplaces == ()
    )


@pytest.mark.parametrize("automatic", [True, False], ids=["on", "off"])
def test_store_authority_carries_the_owners_automatic_description_choice(
    automatic: bool,
) -> None:
    bootstrap = ReviewBootstrap.model_validate(
        {
            "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
            "canonical_origin": "https://review.example.invalid",
            "tls_certificate_file": "/run/secrets/tls.crt",
            "tls_private_key_file": "/run/secrets/tls.key",
        }
    )
    view = SettingsView(
        document=_audiobook_document(
            description_advice={"automatic_application": automatic}
        ),
        fields=(),
        secrets=(),
        authority="store",
    )

    configuration = store_runtime_configuration(view, bootstrap)

    assert configuration.review is not None
    assert configuration.review.description_automatic_application is automatic


def test_the_settings_marketplace_vocabulary_stays_one_closed_set() -> None:
    """Three restatements of one order, held together because none can import
    the others: the domain names it, the settings contract encodes it as a
    JSON-schema enum, and the browser vocabulary ships it to an added entry."""

    vocabulary = _settings_vocabulary()

    assert get_args(Marketplace) == AUDIOBOOK_MARKETPLACES
    assert tuple(vocabulary["audible_marketplace_order"]) == AUDIOBOOK_MARKETPLACES
    assert frozenset(
        vocabulary["keyless_provider_adapters"]
    ) == AUDIOBOOK_PROVIDER_ADAPTERS | {"inventaire"}
    assert not set(vocabulary["keyless_provider_adapters"]) & set(
        vocabulary["required_provider_keys"]
    )


@pytest.mark.parametrize(
    "endpoint",
    (
        "http://192.168.1.10:13378",
        "https://library.example.invalid/audiobookshelf/",
        "http://abs_server:13378",
        "http://[::1]:13378",
        "http://owner:pass@library.invalid",
        "http://library.invalid:",
        "http://b\u00fccher.invalid?a=b#c",
        "192.168.1.10:13378",
        "library.local",
        "ftp://127.0.0.1",
        "HTTP://127.0.0.1",
        "http:/127.0.0.1",
        "http://",
        "http:///path",
        "http://:13378",
        "http://owner@",
        "http://127.0.0.1:port",
        "http://127.0.0.1:1:2",
        "http://library example",
        "http://library.invalid/a b",
        "http://library.invalid\n",
        "http://library.invalid\u200b",
    ),
)
def test_settings_names_a_bad_address_exactly_where_saving_refuses_it(
    endpoint: str,
) -> None:
    """The page's rule for an address with no scheme or host is the domain's,
    restated as a pattern (#2576). Saving also refuses a few rarer shapes, such
    as an invalid IPv6 address, that the page lets through; the page must never
    refuse one saving accepts. The port's range is beside the pattern, as the
    page reads it."""
    vocabulary = _settings_vocabulary()["endpoint"]

    shown = re.match(vocabulary["pattern"], endpoint) is not None

    assert shown is names_a_host(endpoint)
    assert names_a_host(f"http://library.invalid:{vocabulary['maximum_port']}")
    assert not names_a_host(f"http://library.invalid:{vocabulary['maximum_port'] + 1}")


@pytest.mark.parametrize(
    ("address", "opens"),
    (
        ("https://books.example.net", True),
        ("https://books.example.net/audiobookshelf/", True),
        ("http://192.168.1.10:13378", True),
        ("books.example.net", False),
        ("javascript:alert(1)//http://x", False),
        ("https://owner:pass@books.example.net", False),
        ("https://owner@books.example.net", False),
        ("https://books.example.net?library=1", False),
        ("https://books.example.net/?", False),
        ("https://books.example.net/#/", False),
    ),
    ids=(
        "host",
        "path_behind_a_proxy",
        "address_and_port",
        "no_scheme",
        "another_scheme",
        "user_and_password",
        "user_name",
        "query",
        "empty_query",
        "fragment",
    ),
)
def test_settings_names_a_bad_browser_address_where_saving_refuses_it(
    address: str, opens: bool
) -> None:
    """The page's two rules together are the domain's one: the endpoint's rule
    for an address that names a host, and no mark that would swallow the work's
    path or show a sign-in in the link (#2876). As with the endpoint, saving
    also refuses a few rarer shapes the page lets through, never the reverse."""
    vocabulary = _settings_vocabulary()

    assert opens_in_a_browser(address) is opens
    assert opens is all(
        re.match(vocabulary[rule]["pattern"], address) is not None
        for rule in ("endpoint", "browser_address")
    )


def test_the_settings_language_picker_offers_only_what_the_domain_accepts() -> None:
    """Settings offers each favoured ISO 639 base the domain admits as a
    library language and nothing else, so no offered choice is refused on
    save (#1466); the limit and the alias map are the domain's own."""

    vocabulary = _settings_vocabulary()["library_languages"]

    assert vocabulary["maximum"] == MAX_LIBRARY_LANGUAGES
    assert vocabulary["codes"] == sorted(
        set(_ISO_639_ALIASES.values()) - {"und", "mul", "mis", "zxx"}
    )
    assert all(library_languages_valid((code,)) for code in vocabulary["codes"])
    # The browser groups a listed tag by the domain's own aliases, so a listed
    # `tgl` withholds `tl` exactly as the server would refuse the pair.
    assert vocabulary["aliases"] == {
        alias: base for alias, base in sorted(_ISO_639_ALIASES.items()) if alias != base
    }
    assert list(vocabulary["aliases"]) == sorted(vocabulary["aliases"])


def test_the_first_run_vocabulary_states_owner_rules_and_every_contribution() -> None:
    """The wizard states its password rule and each provider's relevance from
    the one shared vocabulary, so no copy is authored twice (#1008).

    The owner-password bound is the server's own rule in
    `domain.validation.owner_password`, a character minimum and a byte
    ceiling; the contribution map must cover exactly the closed adapter set,
    because the providers step reads it by adapter and a missing entry would
    render `undefined` beside a named provider.
    """
    vocabulary = _settings_vocabulary()

    assert vocabulary["owner_password"] == {
        "minimum_characters": OWNER_PASSWORD_MINIMUM_CHARACTERS,
        "maximum_bytes": 1024,
    }
    assert vocabulary["errors"]["owner_password"] == "Use at least 12 characters."
    assert vocabulary["errors"]["owner_password_long"].startswith(
        "That password is too long."
    )
    assert set(vocabulary["provider_contributions"]) == set(PROVIDER_LABELS)
    assert all(
        value.strip() == value and value.endswith(".")
        for value in vocabulary["provider_contributions"].values()
    )


@pytest.mark.parametrize("mode", ["http", "direct", "proxy"])
def test_bootstrap_accepts_exact_browser_modes(tmp_path: Path, mode: str) -> None:
    source = {
        "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
        "canonical_origin": "http://review.test"
        if mode == "http"
        else "https://review.test",
        "tls_certificate_file": "/synthetic/review.crt" if mode == "direct" else None,
        "tls_private_key_file": "/synthetic/review.key" if mode == "direct" else None,
        "trusted_proxy_ips": ["127.0.0.1"] if mode == "proxy" else [],
    }
    path = tmp_path / "bootstrap.json"
    path.write_text(json.dumps(source))
    path.chmod(0o600)
    value = load_review_bootstrap(path)
    assert value.model_dump()["canonical_origin"] == source["canonical_origin"]
    assert value.tls_certificate_file == source["tls_certificate_file"]


@pytest.mark.parametrize(
    "amendment",
    [
        {"schema_version": "review-bootstrap-v99"},
        {"canonical_origin": "http://review.test"},
        {"tls_certificate_file": None},
        {"tls_certificate_file": None, "tls_private_key_file": None},
        {"trusted_proxy_ips": ["127.0.0.1", "127.0.0.1"]},
        {"trusted_proxy_ips": ["127.0.0.0/8"]},
        {"allow_http": True},
        {
            "mounts": [
                {
                    "name": "books",
                    "container_path": "/media/books",
                    "service_path": "/library/books",
                    "read_only": False,
                }
            ]
        },
        {},
    ],
)
def test_bootstrap_predecessor_and_invalid_modes_fail_closed(
    tmp_path: Path, amendment: dict[str, object]
) -> None:
    source = (
        Path(__file__).parents[1]
        / "support/configuration_predecessors/review-bootstrap-v1.json"
    )
    document = json.loads(source.read_bytes())
    if amendment:
        document.update({"schema_version": REVIEW_BOOTSTRAP_SCHEMA, **amendment})
    path = tmp_path / "bootstrap.json"
    payload = json.dumps(document).encode()
    path.write_bytes(payload)
    path.chmod(0o600)
    with pytest.raises(ConfigurationError):
        load_review_bootstrap(path)
    assert path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [path]


def _file_bootstrap(path: Path, **fields: object) -> Path:
    path.write_text(
        json.dumps({"schema_version": REVIEW_BOOTSTRAP_SCHEMA, **fields}),
        encoding="utf-8",
    )
    return path


def test_variables_state_the_same_bootstrap_as_the_file(tmp_path: Path) -> None:
    environment = {
        ORIGIN_VARIABLE: "https://review.test",
        TRUSTED_PROXIES_VARIABLE: " 127.0.0.1 , ::1",
        f"{MOUNT_VARIABLE_PREFIX}BOOKS": "/library/books:/media/books",
        f"{MOUNT_VARIABLE_PREFIX}AUDIO": "/media/audio",
        f"{MOUNT_VARIABLE_PREFIX}ODD": "/srv/a:b:/media/odd",
        f"{MOUNT_VARIABLE_PREFIX}AB": "/media/ab",
        f"{MOUNT_VARIABLE_PREFIX}A_B": "/media/a_b",
        "PATH": "/usr/bin",
    }
    mounts = [
        ("a_b", "/media/a_b", "/media/a_b"),
        ("ab", "/media/ab", "/media/ab"),
        ("audio", "/media/audio", "/media/audio"),
        ("books", "/library/books", "/media/books"),
        ("odd", "/srv/a:b", "/media/odd"),
    ]
    expected = _file_bootstrap(
        tmp_path / "bootstrap.json",
        canonical_origin="https://review.test",
        trusted_proxy_ips=["127.0.0.1", "::1"],
        mounts=[
            {
                "name": name,
                "service_path": service,
                "container_path": container,
                "read_only": True,
            }
            for name, service, container in mounts
        ],
    )
    assert review_bootstrap_from_environment(environment) == load_review_bootstrap(
        expected
    )
    blank = _file_bootstrap(
        tmp_path / "blank.json", canonical_origin="http://review.test"
    )
    assert review_bootstrap_from_environment(
        {ORIGIN_VARIABLE: "http://review.test", TRUSTED_PROXIES_VARIABLE: "  "}
    ) == load_review_bootstrap(blank)
    # The example the documentation ships is what compose.yaml's one
    # variable states.
    example = Path(__file__).parents[2] / "docs/examples/review-bootstrap.json"
    assert review_bootstrap_from_environment(
        {ORIGIN_VARIABLE: "http://localhost:8080"}
    ) == load_review_bootstrap(example)


def test_any_bootstrap_path_but_an_absent_one_follows_the_file_rules(
    tmp_path: Path,
) -> None:
    unrelated = {
        "PATH": "/usr/bin",
        "MLX": "1",
        "MECHANICAL_LIBRARIAN_X": "1",
        "ML_REACT_ASSET_DIR": "/tmp/assets",
    }
    valid = _file_bootstrap(
        tmp_path / "valid.json", canonical_origin="http://review.test"
    )
    assert resolve_review_bootstrap(unrelated, valid) == load_review_bootstrap(valid)
    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "nowhere.json")
    directory = tmp_path / "directory.json"
    directory.mkdir()
    for path in (dangling, directory):
        with pytest.raises(
            ConfigurationError, match="^review bootstrap is unavailable$"
        ):
            resolve_review_bootstrap(unrelated, path)
    assert resolve_review_bootstrap(
        {ORIGIN_VARIABLE: "http://review.test"}, tmp_path / "absent.json"
    ) == load_review_bootstrap(valid)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (ORIGIN_VARIABLE, "http://review.test"),
        (TRUSTED_PROXIES_VARIABLE, ""),
        (f"{VARIABLE_PREFIX}UNKNOWN", "anything"),
    ],
)
def test_a_variable_beside_a_bootstrap_file_is_refused(
    tmp_path: Path, name: str, value: str
) -> None:
    valid = _file_bootstrap(
        tmp_path / "valid.json", canonical_origin="http://review.test"
    )
    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "nowhere.json")
    payload = valid.read_bytes()
    for path in (valid, dangling):
        with pytest.raises(ConfigurationError) as refusal:
            resolve_review_bootstrap({name: value, "PATH": "/usr/bin"}, path)
        assert str(refusal.value) == BOTH_SOURCES.format(variable=name, path=path)
    assert valid.read_bytes() == payload
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        "dangling.json",
        "valid.json",
    ]


def test_a_path_that_cannot_be_looked_up_is_not_absence(tmp_path: Path) -> None:
    """Only ENOENT selects the variables; ENOTDIR leaves the file in charge,
    and a variable beside it is refused without claiming a file is mounted."""
    parent = tmp_path / "file"
    parent.write_text("", encoding="utf-8")
    path = parent / "review-bootstrap.json"
    with pytest.raises(ConfigurationError, match="^review bootstrap is unavailable$"):
        resolve_review_bootstrap({}, path)
    with pytest.raises(ConfigurationError) as refusal:
        resolve_review_bootstrap({ORIGIN_VARIABLE: "http://review.test"}, path)
    assert str(refusal.value) == UNCHECKED_PATH.format(
        variable=ORIGIN_VARIABLE, path=path
    )
    assert str(refusal.value) == (
        f"{ORIGIN_VARIABLE} is set, but Mechanical Librarian cannot tell whether "
        f"a file is mounted at {path}. Remove what is mounted there, or correct "
        "that mount and remove the variables."
    )
    assert f"{path} is mounted" not in str(refusal.value)
    assert "review.test" not in str(refusal.value)
    assert refusal.value.__cause__ is None
    assert list(tmp_path.iterdir()) == [parent]


@pytest.mark.parametrize(
    "name",
    [
        VARIABLE_PREFIX,
        f"{VARIABLE_PREFIX}MOUNT",
        f"{VARIABLE_PREFIX}COVER_REVIEWER_PROFILE_FILE",
        f"{VARIABLE_PREFIX}ORIGINS",
    ],
)
def test_an_unknown_variable_under_the_prefix_is_refused(name: str) -> None:
    environment = {ORIGIN_VARIABLE: "http://review.test", name: "/secret"}
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(environment)
    assert str(refusal.value) == UNKNOWN_VARIABLE.format(variable=name)
    assert "secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None


@pytest.mark.parametrize(
    "name",
    [
        MOUNT_VARIABLE_PREFIX,
        f"{MOUNT_VARIABLE_PREFIX}books",
        f"{MOUNT_VARIABLE_PREFIX}Books",
        f"{MOUNT_VARIABLE_PREFIX}1BOOKS",
        f"{MOUNT_VARIABLE_PREFIX}_BOOKS",
        f"{MOUNT_VARIABLE_PREFIX}{'B' * 65}",
    ],
)
def test_a_mount_variable_with_a_name_outside_the_rule_is_told_the_rule(
    name: str,
) -> None:
    environment = {ORIGIN_VARIABLE: "http://review.test", name: "/secret"}
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(environment)
    assert str(refusal.value) == INVALID_MOUNT_NAME.format(
        variable=name, prefix=MOUNT_VARIABLE_PREFIX
    )
    assert str(refusal.value) == (
        f"Rename {name}. After ML_MOUNT_, write up to 64 "
        "capital letters, digits and underscores, starting with a letter, such "
        "as ML_MOUNT_BOOKS."
    )
    assert "secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None


@pytest.mark.parametrize(
    "suffix",
    ["BOOKS-2", "MOUNT_B\u00c9", "A B", "A\nB", "A=B", "\x1b[31mSECRET", "\u0661"],
    ids=["hyphen", "accent", "space", "newline", "equals", "escape", "arabic_digit"],
)
def test_a_name_that_cannot_be_printed_is_refused_without_it(
    tmp_path: Path, suffix: str
) -> None:
    name = f"{VARIABLE_PREFIX}{suffix}"
    environment = {ORIGIN_VARIABLE: "http://review.test", name: "/value"}
    mounted = _file_bootstrap(
        tmp_path / "mounted.json", canonical_origin="http://review.test"
    )
    for resolve in (
        lambda: review_bootstrap_from_environment(environment),
        lambda: resolve_review_bootstrap(environment, tmp_path / "absent.json"),
        lambda: resolve_review_bootstrap(environment, mounted),
    ):
        with pytest.raises(ConfigurationError) as refusal:
            resolve()
        assert str(refusal.value) == UNPRINTABLE_VARIABLE
        assert str(refusal.value) == (
            "An ML_ variable name has a character other than "
            "A to Z, 0 to 9 or an underscore. Correct the name or remove the "
            "variable."
        )
        assert "/value" not in str(refusal.value)
        assert suffix not in str(refusal.value)
        assert refusal.value.__cause__ is None


def test_names_outside_the_exact_prefix_are_not_read() -> None:
    bootstrap = review_bootstrap_from_environment(
        {
            ORIGIN_VARIABLE: "http://review.test",
            "PATH": "/usr/bin",
            "MLX": "1",
            "ml_mount_books": "/media/books",
            "MECHANICAL_LIBRARIAN_MOUNT_BOOKS": "/media/books",
        }
    )
    assert bootstrap.mounts == []


_SEVENTEEN = ",".join(f"10.0.0.{index}" for index in range(17))


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({}, MISSING_ORIGIN.format(variable=ORIGIN_VARIABLE)),
        (
            {ORIGIN_VARIABLE: ""},
            INVALID_VARIABLE.format(variable=ORIGIN_VARIABLE),
        ),
        (
            {ORIGIN_VARIABLE: "https://secret-host.test"},
            HTTPS_WITHOUT_PROXY_OR_TLS.format(
                origin=ORIGIN_VARIABLE,
                proxies=TRUSTED_PROXIES_VARIABLE,
                certificate=TLS_CERTIFICATE_VARIABLE,
                key=TLS_PRIVATE_KEY_VARIABLE,
            ),
        ),
        (
            {
                ORIGIN_VARIABLE: "https://secret-host.test",
                TRUSTED_PROXIES_VARIABLE: " ",
            },
            HTTPS_WITHOUT_PROXY_OR_TLS.format(
                origin=ORIGIN_VARIABLE,
                proxies=TRUSTED_PROXIES_VARIABLE,
                certificate=TLS_CERTIFICATE_VARIABLE,
                key=TLS_PRIVATE_KEY_VARIABLE,
            ),
        ),
        # An https address that is itself unusable is still the one refused.
        (
            {ORIGIN_VARIABLE: "https://secret-host.test/"},
            INVALID_VARIABLE.format(variable=ORIGIN_VARIABLE),
        ),
        (
            {ORIGIN_VARIABLE: "https://secret-host.test/secret"},
            INVALID_VARIABLE.format(variable=ORIGIN_VARIABLE),
        ),
        (
            {ORIGIN_VARIABLE: "http://secret-host.test/"},
            INVALID_VARIABLE.format(variable=ORIGIN_VARIABLE),
        ),
        (
            {
                ORIGIN_VARIABLE: "https://secret-host.test",
                TLS_CERTIFICATE_VARIABLE: "/secret/review.crt",
            },
            INVALID_TRANSPORT.format(
                variables=f"{ORIGIN_VARIABLE}, {TLS_CERTIFICATE_VARIABLE}"
            ),
        ),
        (
            {
                ORIGIN_VARIABLE: "https://secret-host.test",
                TLS_CERTIFICATE_VARIABLE: "",
                TLS_PRIVATE_KEY_VARIABLE: "/secret/review.key",
            },
            INVALID_VARIABLE.format(variable=TLS_CERTIFICATE_VARIABLE),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                TRUSTED_PROXIES_VARIABLE: "secret-proxy",
            },
            INVALID_VARIABLE.format(variable=TRUSTED_PROXIES_VARIABLE),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                TRUSTED_PROXIES_VARIABLE: "10.9.8.7,10.9.8.7",
            },
            INVALID_VARIABLE.format(variable=TRUSTED_PROXIES_VARIABLE),
        ),
        (
            {
                ORIGIN_VARIABLE: "https://secret-host.test",
                TRUSTED_PROXIES_VARIABLE: "10.9.8.7;10.9.8.6",
            },
            INVALID_VARIABLE.format(variable=TRUSTED_PROXIES_VARIABLE),
        ),
        (
            {
                ORIGIN_VARIABLE: "https://secret-host.test",
                TRUSTED_PROXIES_VARIABLE: "10.9.8.7;10.9.8.6",
                TLS_CERTIFICATE_VARIABLE: "/secret/review.crt",
                TLS_PRIVATE_KEY_VARIABLE: "/secret/review.key",
            },
            INVALID_VARIABLE.format(variable=TRUSTED_PROXIES_VARIABLE),
        ),
        # When the address is unusable too, the proxies are not singled out.
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test/",
                TRUSTED_PROXIES_VARIABLE: "secret-proxy",
            },
            INVALID_TRANSPORT.format(
                variables=f"{ORIGIN_VARIABLE}, {TRUSTED_PROXIES_VARIABLE}"
            ),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                TLS_CERTIFICATE_VARIABLE: "/secret/review.crt",
                TLS_PRIVATE_KEY_VARIABLE: "/secret/review.key",
            },
            INVALID_TRANSPORT.format(
                variables=(
                    f"{ORIGIN_VARIABLE}, {TLS_CERTIFICATE_VARIABLE}, "
                    f"{TLS_PRIVATE_KEY_VARIABLE}"
                )
            ),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                TRUSTED_PROXIES_VARIABLE: "10.9.8.7,",
            },
            INVALID_VARIABLE.format(variable=TRUSTED_PROXIES_VARIABLE),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                TRUSTED_PROXIES_VARIABLE: _SEVENTEEN,
            },
            INVALID_VARIABLE.format(variable=TRUSTED_PROXIES_VARIABLE),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                f"{MOUNT_VARIABLE_PREFIX}A": "/secret/a",
                f"{MOUNT_VARIABLE_PREFIX}B": ":/secret/b",
            },
            INVALID_MOUNT_VALUE.format(variable=f"{MOUNT_VARIABLE_PREFIX}B"),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                f"{MOUNT_VARIABLE_PREFIX}A": "/secret/a:",
            },
            INVALID_MOUNT_VALUE.format(variable=f"{MOUNT_VARIABLE_PREFIX}A"),
        ),
        # A path too long for the model is not a question of shape.
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                f"{MOUNT_VARIABLE_PREFIX}A": "/secret" + "a" * 1024,
            },
            INVALID_VARIABLE.format(variable=f"{MOUNT_VARIABLE_PREFIX}A"),
        ),
        (
            {
                ORIGIN_VARIABLE: "http://secret-host.test",
                **{
                    f"{MOUNT_VARIABLE_PREFIX}M{index}": "/secret" for index in range(33)
                },
            },
            TOO_MANY_MOUNTS.format(prefix=MOUNT_VARIABLE_PREFIX),
        ),
        *(
            (
                {
                    ORIGIN_VARIABLE: "http://secret-host.test",
                    f"{MOUNT_VARIABLE_PREFIX}A": "/secret/a",
                    f"{MOUNT_VARIABLE_PREFIX}B": value,
                },
                INVALID_MOUNT_VALUE.format(variable=f"{MOUNT_VARIABLE_PREFIX}B"),
            )
            for value in (
                "/library/secret:/media/books:ro",
                "secret:/media/books",
                "/library/secret:media/books",
                "secret",
                "./secret:/media/books",
            )
        ),
    ],
)
def test_a_refused_variable_is_named_without_its_value(
    environment: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(environment)
    assert str(refusal.value) == message
    assert "secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None
    # Nothing that quotes the value is chained or shown.
    assert refusal.value.__context__ is None or refusal.value.__suppress_context__


def test_the_fixed_refusals_read_as_written() -> None:
    """The owner reads these in the container log; none carries a value."""
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(
            {
                ORIGIN_VARIABLE: "http://review.test",
                f"{MOUNT_VARIABLE_PREFIX}BOOKS": "/library/secret:/media/secret:ro",
            }
        )
    assert str(refusal.value) == (
        "Write ML_MOUNT_BOOKS as the path Audiobookshelf "
        "reports, a colon, then the path in the container, such as "
        "/library/books:/media/books. Leave :ro off."
    )
    assert "secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment({ORIGIN_VARIABLE: "https://secret.test"})
    assert str(refusal.value) == (
        "ML_ORIGIN is an https:// address. Also set "
        "ML_TRUSTED_PROXIES for a reverse proxy, or both "
        "ML_TLS_CERTIFICATE_FILE and "
        "ML_TLS_PRIVATE_KEY_FILE for direct HTTPS."
    )
    assert "secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(
            {
                ORIGIN_VARIABLE: "https://secret.test",
                TRUSTED_PROXIES_VARIABLE: "10.9.8.7;10.9.8.6",
            }
        )
    assert str(refusal.value) == (
        "Mechanical Librarian cannot use the value of "
        "ML_TRUSTED_PROXIES, so check it against "
        "docs/reference/configuration.md."
    )
    assert ORIGIN_VARIABLE not in str(refusal.value)
    assert "10.9.8" not in str(refusal.value)
    assert refusal.value.__cause__ is None


def test_the_absolute_mount_rule_is_the_variables_alone(tmp_path: Path) -> None:
    """The file's own rules are unchanged: only a variable is split at its
    last colon, so only there is a relative path a misread value."""
    mount = {
        "name": "books",
        "service_path": "/library/books:/media/books",
        "container_path": "ro",
        "read_only": True,
    }
    path = _file_bootstrap(
        tmp_path / "file.json", canonical_origin="http://review.test", mounts=[mount]
    )
    assert load_review_bootstrap(path).mounts[0].container_path == "ro"
    once = review_bootstrap_from_environment(
        {
            ORIGIN_VARIABLE: "http://review.test",
            f"{MOUNT_VARIABLE_PREFIX}BOOKS": "/media/books",
        }
    )
    assert once.mounts[0].service_path == "/media/books"


def test_refusals_follow_one_precedence(tmp_path: Path) -> None:
    present = _file_bootstrap(tmp_path / "present.json", canonical_origin="")
    unknown = f"{VARIABLE_PREFIX}ZZZ"
    with pytest.raises(ConfigurationError) as refusal:
        resolve_review_bootstrap({unknown: "", ORIGIN_VARIABLE: ""}, present)
    assert str(refusal.value) == BOTH_SOURCES.format(
        variable=ORIGIN_VARIABLE, path=present
    )
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(
            {unknown: "", f"{VARIABLE_PREFIX}AAA": "", ORIGIN_VARIABLE: ""}
        )
    assert str(refusal.value) == UNKNOWN_VARIABLE.format(
        variable=f"{VARIABLE_PREFIX}AAA"
    )
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(
            {ORIGIN_VARIABLE: "", TRUSTED_PROXIES_VARIABLE: "10.9.8.7,"}
        )
    assert str(refusal.value) == INVALID_VARIABLE.format(variable=ORIGIN_VARIABLE)
    # A mount path is checked before the model's own rules, the missing
    # origin included.
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(
            {f"{MOUNT_VARIABLE_PREFIX}BOOKS": "/library/books:/media/books:ro"}
        )
    assert str(refusal.value) == INVALID_MOUNT_VALUE.format(
        variable=f"{MOUNT_VARIABLE_PREFIX}BOOKS"
    )
    # A name outside the rule is refused before any value is read, in name
    # order with the names the prefix does not hold.
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(
            {
                f"{MOUNT_VARIABLE_PREFIX}books": "",
                f"{MOUNT_VARIABLE_PREFIX}BOOKS": "/library/books:/media/books:ro",
                unknown: "",
            }
        )
    assert str(refusal.value) == INVALID_MOUNT_NAME.format(
        variable=f"{MOUNT_VARIABLE_PREFIX}books", prefix=MOUNT_VARIABLE_PREFIX
    )
    # The proxies are singled out before the https address is asked for more.
    with pytest.raises(ConfigurationError) as refusal:
        review_bootstrap_from_environment(
            {ORIGIN_VARIABLE: "https://review.test", TRUSTED_PROXIES_VARIABLE: "x"}
        )
    assert str(refusal.value) == INVALID_VARIABLE.format(
        variable=TRUSTED_PROXIES_VARIABLE
    )


_VARIABLES = (
    ORIGIN_VARIABLE,
    TRUSTED_PROXIES_VARIABLE,
    TLS_CERTIFICATE_VARIABLE,
    TLS_PRIVATE_KEY_VARIABLE,
    f"{MOUNT_VARIABLE_PREFIX}<NAME>",
)


def test_the_shipped_compose_file_sets_the_origin_variable() -> None:
    compose = (Path(__file__).parents[2] / "compose.yaml").read_text(encoding="utf-8")
    assert f"{ORIGIN_VARIABLE}: http://localhost:8080" in compose


def test_every_variable_is_documented() -> None:
    """No hidden environment-variable behaviour (AGENTS.md)."""
    reference = (
        Path(__file__).parents[2] / "docs/reference/configuration.md"
    ).read_text(encoding="utf-8")
    assert [name for name in _VARIABLES if name not in reference] == []


def test_the_repository_development_names_are_passed_over_in_both_modes(
    tmp_path: Path,
) -> None:
    development = dict.fromkeys(DEVELOPMENT_VARIABLES, "/tmp/value")
    valid = _file_bootstrap(
        tmp_path / "valid.json", canonical_origin="http://review.test"
    )
    assert resolve_review_bootstrap(development, valid) == load_review_bootstrap(valid)
    assert resolve_review_bootstrap(
        {**development, ORIGIN_VARIABLE: "http://review.test"},
        tmp_path / "absent.json",
    ) == load_review_bootstrap(valid)
    with pytest.raises(ConfigurationError, match=f"^Set {ORIGIN_VARIABLE} "):
        resolve_review_bootstrap(development, tmp_path / "absent.json")


_EXAMPLE_UNKNOWN_NAMES = frozenset({"ML_X"})


def test_development_names_are_exactly_the_ml_names_the_repository_uses() -> None:
    root = Path(__file__).parents[2]
    pattern = re.compile(r"\bML_[A-Z0-9_]+")
    skipped = {"node_modules", "dist", ".git", ".venv"}
    found: set[str] = set()
    for directory in ("src", "scripts", "tests", "frontend", ".github"):
        for path in (root / directory).rglob("*"):
            if skipped.intersection(path.relative_to(root).parts) or not path.is_file():
                continue
            # The list itself, and this file's uses of it, would make every
            # entry look used, so a stale one could never be noticed.
            if path.name in {"settings_authority.py", "test_settings_authority.py"}:
                continue
            if path.suffix not in {".py", ".ts", ".tsx", ".mjs", ".js", ".yml"}:
                continue
            found.update(pattern.findall(path.read_text(encoding="utf-8")))
    found.update(pattern.findall((root / "Dockerfile").read_text(encoding="utf-8")))
    settings = {
        ORIGIN_VARIABLE,
        TRUSTED_PROXIES_VARIABLE,
        TLS_CERTIFICATE_VARIABLE,
        TLS_PRIVATE_KEY_VARIABLE,
    }
    others = {
        name
        for name in found
        if name not in settings
        and not name.startswith(MOUNT_VARIABLE_PREFIX)
        and name != MOUNT_VARIABLE_PREFIX
    }
    assert others - _EXAMPLE_UNKNOWN_NAMES == DEVELOPMENT_VARIABLES


@pytest.mark.parametrize("read_only", [True, 1, 1.0], ids=["true", "1", "1.0"])
def test_a_bootstrap_mount_is_read_only_by_the_boolean_alone(
    tmp_path: Path, read_only: object
) -> None:
    """A mount's `read_only` is the constant `true`, and 1 == True."""
    path = tmp_path / "bootstrap.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
                "canonical_origin": "http://review.test",
                "mounts": [
                    {
                        "name": "books",
                        "container_path": "/synthetic/books",
                        "service_path": "/synthetic/library/books",
                        "read_only": read_only,
                    }
                ],
            }
        )
    )
    path.chmod(0o600)
    if read_only is True:
        assert load_review_bootstrap(path).mounts[0].read_only is True
    else:
        with pytest.raises(ConfigurationError, match="bootstrap"):
            load_review_bootstrap(path)
