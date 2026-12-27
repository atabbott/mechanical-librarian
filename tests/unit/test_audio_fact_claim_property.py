"""Every fact the audio domain admits becomes a claim.

`domain/audio_inspection.py` restates `LocalClaim`'s widths "so a fact this
domain admits can never be refused when it becomes a claim": the parent turns
each fact into a claim with no way to drop one, so a single fact the claim
refuses denies the whole item.  The property generates facts directly -- every
field, surface and state, values at the widths, and the shapes a claim treats
specially -- keeps the ones the domain admits, and builds the claim exactly as
`IsolatedAudioInspector.inspect` does.
"""

from __future__ import annotations

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from mechanical_librarian.domain.audio_inspection import (
    AudioEvidenceSurface,
    AudioInspectionFact,
    AudioInspectionField,
    AudioPerformanceType,
)
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FieldState,
    LocalClaim,
)

_SOURCE = Fingerprint("sha256", SchemaVersion("local-file-v1"), "a" * 64)
_MARKERS = (
    "unsafe-source-text-sha256:" + "0" * 64,
    "oversized-source-text-sha256:" + "ab" * 32,
    "unsafe-source-text-sha256:" + "0" * 63,
    "Unsafe-source-text-sha256:" + "0" * 64,
    "oversized-source-text-sha256:",
)
_STATED = st.sampled_from(
    (
        *_MARKERS,
        "3",
        "03",
        "3.5",
        "0",
        "-1",
        "\u0663",
        "4.000",
        "3600",
        "0.001",
        "604800",
        "604800.001",
        "eng",
        "en",
        "und",
        "English",
        "B0SYNTH001",
        "b0synth001",
        "0306406152",
        "unabridged",
        "Unabridged",
        "2019",
        "2019-05-04",
        "The Synthetic Voyage",
        "Example Narrator",
        "a" * 280,
        "a" * 281,
        "a" * 512,
        "\u00e9" * 280,
        "\U0001d11e" * 280,
    )
)
_OBSERVED = st.one_of(_STATED, st.text(max_size=40))
_STATES = ("valid", "malformed", "oversized", "unsupported", "untyped", "inapplicable")
_ROLES = st.sampled_from((None, "narrator", "author", "other", "", "x" * 65, *_MARKERS))


@st.composite
def _admitted_facts(draw: st.DrawFn) -> AudioInspectionFact:
    field = draw(st.sampled_from(tuple(AudioInspectionField)))
    state = draw(st.sampled_from(("valid", "valid", *_STATES)))
    observed = draw(_OBSERVED)
    canonical: str | None = None
    if state == "valid":
        canonical = draw(
            st.one_of(
                st.sampled_from((observed, observed.upper(), observed.strip())),
                _STATED,
                st.sampled_from(tuple(value.value for value in AudioPerformanceType)),
            )
        )
    support = draw(st.sampled_from((observed, f"narrator: {observed}")))
    role = draw(_ROLES) if field is AudioInspectionField.CONTRIBUTOR else None
    try:
        return AudioInspectionFact(
            field,
            _SOURCE,
            observed,
            canonical,
            support,
            draw(st.sampled_from(tuple(AudioEvidenceSurface))),
            state,
            role,
        )
    except ValueError:
        assume(False)
        raise


@settings(max_examples=400, deadline=None, derandomize=True, database=None)
@given(_admitted_facts(), st.integers(1, 256))
def test_an_admitted_fact_always_becomes_a_claim(
    fact: AudioInspectionFact, occurrence: int
) -> None:
    claim = LocalClaim.create(
        kind=ClaimKind(fact.field.value),
        observed=fact.observed_value,
        canonical=fact.canonical_value,
        excerpt=fact.supporting_context,
        applicability="not_applicable",
        basis=fact.basis,
        checksum="not_applicable",
        applicability_basis="not_applicable",
        state=FieldState(fact.state),
        role=fact.role,
        occurrence=occurrence,
    )

    assert claim.observed == fact.observed_value
