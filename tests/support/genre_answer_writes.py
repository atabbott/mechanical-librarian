"""The application's own write worker over a fake Audiobookshelf for a
genre store, with genres consented, for the tests that follow a genre answer
press through its writes (#1347)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeDependencyCurrentness,
    FakeForwardReevaluation,
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import PersistedEffectConsent
from mechanical_librarian.application.configuration import LibraryConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    GuardedFieldApplication,
    TargetObservation,
)
from mechanical_librarian.domain.field_effect import FieldEffectPlan
from tests.support.genre_list_store import LIBRARY

CAPABILITY = "c" * 64


class GenreLibrary(FakeTargetService):
    """A fake Audiobookshelf whose works hold the genres their plans read."""

    def read(self, plan: FieldEffectPlan) -> TargetObservation:
        with self._lock:
            if self._key(plan) not in self._values:
                self.seed(plan)
        return super().read(plan)


def genre_writer(
    repository: Any, root: Path, target: FakeTargetService, now: int
) -> ContinuousGuardedApplication:
    """The write worker over `target`, with genres consented for the store's
    library."""
    repository.bind_consent_library_ids(
        (LibraryConfiguration(LIBRARY, "primary", "library-id", "ebook", LIBRARY, ()),)
    )
    repository.grant_field_effect_consents("primary", (LIBRARY,), ("genres",), now)
    ticks = [now]

    def clock() -> int:
        ticks[0] += 1
        return ticks[0]

    observer = FakeCapabilityObserver(CAPABILITY)
    authority = PersistedFieldEffectAuthority(repository)
    served = ("primary", LIBRARY)
    return ContinuousGuardedApplication(
        repository,
        {
            served: GuardedFieldApplication(
                repository,
                target,
                FakeBackupReadiness(),
                observer,
                authority,
                FakeDependencyCurrentness(),
                PersistedEffectConsent(repository),
                PrivateCoverRecoveryStore(root / "recovery", lambda _: b""),
                FakeForwardReevaluation(),
                clock,
            )
        },
        {served: observer},
        authority,
        (served,),
        clock,
        lambda *_: None,
    )
