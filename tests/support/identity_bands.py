"""Author and series names in the bands that identity admission sorts them into."""

from __future__ import annotations

from mechanical_librarian.domain.work_identity import (
    WorkDispatchLineage,
    WorkDispatchRung,
    WorkTitleTransformationFamily,
    replay_provider_work_identity_admission,
    work_query_ladder,
)

_BAND_AUTHORS = ("Ada Example",)


# The product's own series, stating every decoration the band tests strip.
_BAND_SERIES: tuple[tuple[str, str | None], ...] = (("Example Saga", "2"),)


def _band_replay(
    local_title: str,
    provider_title: str,
    *,
    series: tuple[tuple[str, str | None], ...] = _BAND_SERIES,
    names: tuple[str, ...] = (),
    family: WorkTitleTransformationFamily | None = None,
    local_authors: tuple[str, ...] = _BAND_AUTHORS,
    provider_authors: tuple[str, ...] = _BAND_AUTHORS,
    runtime_tight: bool = True,
    audiobook: bool = True,
    narrowing: bool = False,
    rung: int = 0,
) -> object:
    ladder = work_query_ladder(local_title, local_authors, audiobook=True)
    dispatch = (
        WorkDispatchLineage.from_query(ladder[rung])
        if family is None
        else WorkDispatchLineage(WorkDispatchRung.NORMALIZED, (family,))
    )
    if narrowing:
        dispatch = WorkDispatchLineage(dispatch.rung, dispatch.transformations, True)
    admission = replay_provider_work_identity_admission(
        local_title=local_title,
        local_authors=local_authors,
        provider_title=provider_title,
        provider_authors=provider_authors,
        provider_work_identity="work-1",
        dispatch_lineage=dispatch,
        provider_series_memberships=series,
        provider_series_names=names,
        audiobook=audiobook,
        runtime_tight=runtime_tight,
    )
    return (
        None
        if not admission.admitted
        else "exact"
        if admission.transformation is None
        else admission.transformation.production
    )
