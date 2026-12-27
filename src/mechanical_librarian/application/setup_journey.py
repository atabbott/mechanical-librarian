"""Application operations for the closed first-run ledger."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Literal, Protocol

from mechanical_librarian.domain.owner_settings import (
    LibrarySettings,
    OwnerSettingsError,
    ProviderSettings,
    validate_provider_settings,
)
from mechanical_librarian.domain.setup_state import (
    SetupLibraryCandidate,
    SetupMountResult,
    SetupStateDocument,
    SetupStateError,
    SetupStep,
)


class SetupJourneyError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class SetupJourneyRepository(Protocol):
    def read(self, bootstrap_verifier: str) -> SetupStateDocument: ...

    def write(
        self,
        document: SetupStateDocument,
        expected_revision: int,
        bootstrap_verifier: str,
        secret_values: dict[str, str | None] | None = None,
    ) -> SetupStateDocument: ...

    def promote(
        self,
        bootstrap_verifier: str,
        owner_verifier: str,
        expected_revision: int | None = None,
    ) -> None: ...

    def transition_reviewer(
        self,
        document: SetupStateDocument,
        expected_revision: int,
        reviewer_revision: int,
        outcome: Literal["skipped", "configured"],
    ) -> SetupStateDocument: ...


class SetupLibraryDiscovery(Protocol):
    def __call__(
        self, document: SetupStateDocument
    ) -> tuple[SetupLibraryCandidate, ...]: ...


class SetupJourneyOperation:
    def __init__(
        self,
        repository: SetupJourneyRepository,
        bootstrap_verifier: str,
        discover_libraries: SetupLibraryDiscovery,
        mount_names: dict[str, tuple[str, ...]] | Callable[[str], tuple[str, ...]],
    ) -> None:
        self._repository = repository
        self._bootstrap_verifier = bootstrap_verifier
        self._discover_libraries = discover_libraries
        self._mount_names = (
            (lambda path: mount_names.get(path, ()))
            if isinstance(mount_names, dict)
            else mount_names
        )

    def libraries(
        self, expected_revision: int, libraries: Sequence[LibrarySettings]
    ) -> SetupStateDocument:
        current = self._current(expected_revision, "libraries")
        connection = current.connection
        if connection is None:
            raise SetupJourneyError("stale")
        available = {
            value.library_id: value for value in self.discover(expected_revision)
        }
        if (
            not libraries
            or len({value.name for value in libraries}) != len(libraries)
            or any(
                value.connection != connection.name
                or value.library_id not in available
                or available[value.library_id].media_kind != "book"
                # Sources are chosen on a later step.
                or value.provider_connections
                for value in libraries
            )
        ):
            raise SetupJourneyError("invalid_libraries")
        # Each library keeps the name Audiobookshelf gives it.
        canonical = sorted(
            (
                value.model_copy(
                    update={"display_name": available[value.library_id].name.strip()}
                )
                for value in libraries
            ),
            key=lambda value: value.name,
        )
        # One library carries one name everywhere, so two may not share one,
        # whatever its case.
        shown = [str(value.display_name).casefold() for value in canonical]
        if len(set(shown)) != len(shown):
            raise SetupJourneyError("invalid_library_display_name_duplicate")
        # The folders are compared with the paths Audiobookshelf reported in
        # this same write, so the folder step is asked only when one is not
        # found.
        compared, results = self._compare_folders(
            canonical, {value.name: None for value in canonical}, available
        )
        successor = SetupStateDocument.model_validate(
            {
                **current.model_dump(),
                "revision": current.revision + 1,
                "completed_steps": ["claim", "connect", "libraries"]
                + (["mounts"] if _all_matched(compared, results) else []),
                "libraries": [value.model_dump() for value in compared],
                "mounts": [value.model_dump() for value in results],
            }
        )
        return self._write(successor, current.revision)

    def mounts(
        self, expected_revision: int, service_paths: dict[str, str | None]
    ) -> SetupStateDocument:
        current = self._current(expected_revision, "mounts")
        if set(service_paths) != {value.name for value in current.libraries}:
            raise SetupJourneyError("invalid_mounts")
        discovered = {
            value.library_id: value for value in self._discover_libraries(current)
        }
        # The folder step hides a library once its folder is found, so it comes
        # back without a path. It keeps the folder it was found in, which may be
        # a path the owner entered, rather than going back to the reported one.
        recorded = {value.library: value.state for value in current.mounts}
        kept = {
            value.name
            for value in current.libraries
            if service_paths[value.name] is None
            and value.mount is not None
            and recorded.get(value.name) == "matched"
        }
        compared, compared_results = self._compare_folders(
            [value for value in current.libraries if value.name not in kept],
            service_paths,
            discovered,
        )
        checked = {
            library.name: (library, result)
            for library, result in zip(compared, compared_results, strict=True)
        }
        libraries: list[LibrarySettings] = []
        results: list[SetupMountResult] = []
        for value in current.libraries:
            library, result = checked.get(
                value.name,
                (value, SetupMountResult(library=value.name, state="matched")),
            )
            libraries.append(library)
            results.append(result)
        successor = SetupStateDocument.model_validate(
            {
                **current.model_dump(),
                "revision": current.revision + 1,
                "completed_steps": ["claim", "connect", "libraries"]
                + (["mounts"] if _all_matched(libraries, results) else []),
                "libraries": [value.model_dump() for value in libraries],
                "mounts": [value.model_dump() for value in results],
            }
        )
        return self._write(successor, current.revision)

    def providers(
        self,
        expected_revision: int,
        providers: Sequence[ProviderSettings],
        secret_delta: dict[str, str],
    ) -> SetupStateDocument:
        current = self._current(expected_revision, "providers")
        canonical = sorted(providers, key=lambda value: value.name)
        try:
            validate_provider_settings(canonical)
        except OwnerSettingsError:
            raise SetupJourneyError("invalid_providers") from None
        # Every library compares every enabled source.
        enabled = sorted(value.name for value in canonical if value.enabled)
        successor = SetupStateDocument.model_validate(
            {
                **current.model_dump(),
                "revision": current.revision + 1,
                "completed_steps": [
                    "claim",
                    "connect",
                    "libraries",
                    "mounts",
                    "providers",
                ],
                "providers": [value.model_dump() for value in canonical],
                "libraries": [
                    value.model_copy(
                        update={"provider_connections": enabled}
                    ).model_dump()
                    for value in current.libraries
                ],
            }
        )
        # Reopening this step cleared the keys it held, so every key it needs
        # comes with the answer.
        if any(
            field_id.startswith("provider.") and field_id not in secret_delta
            for field_id in successor.required_secret_fields()
        ):
            raise SetupJourneyError("missing_provider_key")
        values: dict[str, str | None] = {
            field_id: value for field_id, value in secret_delta.items()
        }
        return self._write(successor, current.revision, values)

    def discover(self, expected_revision: int) -> tuple[SetupLibraryCandidate, ...]:
        current = self._current(expected_revision)
        # Sources reads it too, to tick those that suit each library.
        if current.next_step() not in {"providers", "libraries", "mounts"}:
            raise SetupJourneyError("stale")
        try:
            return self._discover_libraries(current)
        except SetupJourneyError:
            raise
        except Exception as error:
            code = getattr(error, "code", "unavailable")
            if code not in {
                "unauthorized",
                "name_resolution",
                "refused",
                "tls",
                "timeout",
                "unavailable",
                "malformed",
                "oversize",
                "redirect",
            }:
                code = "unavailable"
            raise SetupJourneyError(code) from None

    def _compare_folders(
        self,
        libraries: Sequence[LibrarySettings],
        service_paths: dict[str, str | None],
        discovered: dict[str, SetupLibraryCandidate],
    ) -> tuple[list[LibrarySettings], list[SetupMountResult]]:
        """Compare each library's folder with the read-only bootstrap mounts.

        A supplied path replaces the paths Audiobookshelf reported; `None`
        uses the reported ones. Nothing is created or widened.
        """
        compared: list[LibrarySettings] = []
        results: list[SetupMountResult] = []
        for library in libraries:
            supplied = service_paths[library.name]
            evidence = discovered.get(library.library_id)
            paths = (
                (supplied,)
                if supplied is not None
                else ()
                if evidence is None
                else evidence.service_paths
            )
            path_matches = tuple(
                tuple(sorted(set(self._mount_names(path)))) for path in paths
            )
            state: Literal["matched", "ambiguous", "missing", "unavailable"] = (
                "unavailable"
                if not paths
                else "missing"
                if any(not matches for matches in path_matches)
                else "ambiguous"
                if any(len(matches) > 1 for matches in path_matches)
                or len({matches[0] for matches in path_matches}) > 1
                else "matched"
            )
            mount = path_matches[0][0] if state == "matched" else None
            compared.append(library.model_copy(update={"mount": mount}))
            results.append(SetupMountResult(library=library.name, state=state))
        return compared, results

    def change(self, expected_revision: int, step: SetupStep) -> SetupStateDocument:
        if step in {"claim", "kick_off"}:
            raise SetupJourneyError("invalid_change")
        current = self._current(expected_revision)
        # Only a recorded answer can be reopened: going back to a step not yet
        # answered would record the steps before it as done.
        if step not in current.completed_steps:
            raise SetupJourneyError("invalid_change")
        changed = current.invalidate_after(step).model_copy(
            update={"revision": current.revision + 1}
        )
        return self._write(changed, current.revision)

    def reviewer(
        self,
        expected_revision: int,
        reviewer_revision: int,
        outcome: Literal["skipped", "configured"],
    ) -> SetupStateDocument:
        current = self._current(expected_revision, "reviewer")
        successor = SetupStateDocument.model_validate(
            {
                **current.model_dump(),
                "revision": current.revision + 1,
                "completed_steps": [
                    "claim",
                    "connect",
                    "libraries",
                    "mounts",
                    "providers",
                    "reviewer",
                ],
                "reviewer_setup": outcome,
            }
        )
        try:
            return self._repository.transition_reviewer(
                successor, current.revision, reviewer_revision, outcome
            )
        except SetupStateError:
            raise SetupJourneyError("stale") from None

    def kick_off(self, expected_revision: int) -> None:
        current = self.validate_kick_off(expected_revision)
        try:
            self._repository.promote(
                self._bootstrap_verifier,
                self._bootstrap_verifier,
                current.revision,
            )
        except SetupStateError:
            raise SetupJourneyError("stale") from None

    def validate_kick_off(self, expected_revision: int) -> SetupStateDocument:
        """Validate the exact candidate without committing setup authority."""
        try:
            current = self._current(expected_revision, "kick_off")
        except SetupJourneyError as error:
            raise error from None
        mount_states = {value.library: value.state for value in current.mounts}
        if any(
            library.media_kind == "book" and mount_states.get(library.name) != "matched"
            for library in current.libraries
        ):
            raise SetupJourneyError("mounts_unready")
        return current

    def _current(
        self, expected_revision: int, expected_step: SetupStep | None = None
    ) -> SetupStateDocument:
        try:
            current = self._repository.read(self._bootstrap_verifier)
        except SetupStateError:
            raise SetupJourneyError("stale") from None
        if current.revision != expected_revision or (
            expected_step is not None and current.next_step() != expected_step
        ):
            raise SetupJourneyError("stale")
        return current

    def _write(
        self,
        document: SetupStateDocument,
        expected_revision: int,
        secret_delta: dict[str, str | None] | None = None,
    ) -> SetupStateDocument:
        try:
            return self._repository.write(
                document,
                expected_revision,
                self._bootstrap_verifier,
                secret_delta,
            )
        except SetupStateError:
            raise SetupJourneyError("stale") from None


def _all_matched(
    libraries: Sequence[LibrarySettings], results: Sequence[SetupMountResult]
) -> bool:
    return all(
        library.media_kind != "book" or result.state == "matched"
        for library, result in zip(libraries, results, strict=True)
    )


__all__ = [
    "SetupJourneyError",
    "SetupJourneyOperation",
    "SetupJourneyRepository",
    "SetupLibraryDiscovery",
]
