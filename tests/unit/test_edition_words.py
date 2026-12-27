"""Edition words of other languages refuse what the English ones do (#2784)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.adapters.evidence_extractors.audio_local import (
    _performance_type,
)
from mechanical_librarian.domain.audio_inspection import AudioPerformanceType
from mechanical_librarian.domain.edition_words import (
    closing_edition_cut,
    has_closing_edition_label,
)
from mechanical_librarian.domain.evidence_bounds import SPELLING_MARKS
from mechanical_librarian.domain.field_value_comparison import (
    audiobook_format_only_genres,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    ProviderCandidate,
    ProviderEvidence,
    ProviderEvidenceKind,
    TargetDestination,
    TargetField,
    TargetFieldState,
    _matched_audiobook_variant,
    canonical_provider_evidence,
    recording_variant_conflict,
    target_performance_claims,
)
from mechanical_librarian.domain.work_identity import (
    PRODUCER_CREDIT_SUFFIXES,
    _states_recording_format,
    admit_provider_work_identity,
    split_credit_suffix,
    without_unabridged_suffix,
    work_title_has_variant_marker,
)
from tests.support.audiobook_providers import audio_claim
from tests.support.audiobook_reports import audio_local_claims, audiobook_candidate
from tests.support.decision_books import Book, Connection, Record, decide


def _recording(statement: str) -> ProviderCandidate:
    candidate = audiobook_candidate(audio_local_claims())
    evidence = ProviderEvidence(
        ProviderEvidenceKind.EDITION_STATEMENT, statement, ClaimScope.EDITION
    )
    return replace(
        candidate,
        evidence=tuple(
            sorted(
                (*candidate.evidence, evidence),
                key=lambda value: (value.scope.value, value.kind.value, value.value),
            )
        ),
    )


@pytest.mark.parametrize(
    "title,kind",
    (
        ("Der Turm (Gekürzte Lesung)", "abridged"),
        ("Der Turm [GEKÜRZT]", "abridged"),
        ("Der Turm, gekürzte Ausgabe", "abridged"),
        ("La Tour (Version abrégée)", "abridged"),
        ("La Tour - version abre\u0301ge\u0301e", "abridged"),
        ("La Torre (Versión abreviada)", "abridged"),
        ("石の塔（抄訳）", "abridged"),
        ("Башня (сокращённая версия)", "abridged"),
        ("Der Turm (Gekürz\u00adte Lesung)", "abridged"),
        ("Der Turm (Gekürzte Lesung)\u200f", "abridged"),
        ("Der Turm (Ungekürzt)", "unabridged"),
        ("La Tour (Version intégrale)", "unabridged"),
        ("Gekürzte Lesung", None),
        ("Das Hörspiel vom Turm", None),
        ("Der Turm (Hörspiel) Teil 2", None),
        ("Mein gekürztes Leben", None),
        ("The Tower (Abridged)", None),
    ),
)
def test_only_a_closing_label_states_the_edition(title: str, kind: str | None) -> None:
    assert closing_edition_cut(title) == kind
    assert kind is None or has_closing_edition_label(title)


@pytest.mark.parametrize(
    "title,statement,reason",
    (
        ("Der Turm (Gekürzte Lesung)", "unabridged", "recording_variant_conflict"),
        ("Der Turm (Gekürzte Lesung)", "abridged", None),
        ("Der Turm (Gekürzte Lesung)", "Gekürzt", None),
        ("Der Turm (Ungekürzt)", "abridged", "recording_variant_conflict"),
        ("Der Turm (Ungekürzt)", "unabridged", None),
        ("The Tower (Abridged)", "Ungekürzte Lesung", "recording_variant_conflict"),
        # Audible's German catalogue lists a radio play as unabridged.
        ("Der Turm (Hörspiel)", "unabridged", None),
        ("Der Turm (Hörspiel)", "Hörspiel", None),
        ("Der Turm (Ungekürzt)", "Hörspiel", "recording_dramatization_conflict"),
        ("De Toren (Onverkort)", "Hoorspel", "recording_dramatization_conflict"),
        ("Der Turm (Gekürzte Lesung)", "Hoorspel", "recording_dramatization_conflict"),
        ("Der Turm", "Gekürzte Lesung", None),
        # An invisible spelling mark hides no English word either (#2819).
        ("The Tower (Abridged)\u200f", "unabridged", "recording_variant_conflict"),
        ("The Tower (Abri\u00addged)", "unabridged", "recording_variant_conflict"),
        ("The Tower (Abridged) \u200e", "unabridged", "recording_variant_conflict"),
        ("The Tower (Abridged)", "Unabridged\u200e", "recording_variant_conflict"),
        ("The Tower (Unabridged)\u200f", "Unabridged", None),
        (
            "The Tower (Abridged)\u200f",
            "Dramatized\u200e",
            "recording_dramatization_conflict",
        ),
    ),
)
def test_a_label_refuses_a_recording_cut_another_way(
    title: str, statement: str, reason: str | None
) -> None:
    assert recording_variant_conflict(_recording(statement), (), title) == reason


def _listed(cut: str) -> ProviderCandidate:
    """A recording whose Audible listing states only its cut."""
    candidate = audiobook_candidate(audio_local_claims())
    return replace(
        candidate,
        evidence=canonical_provider_evidence(
            [
                *candidate.evidence,
                ProviderEvidence(
                    ProviderEvidenceKind.RECORDING_CUT, cut, ClaimScope.EDITION
                ),
            ]
        ),
    )


@pytest.mark.parametrize(
    "title,cut,refused",
    (
        ("The Tower (Abridged)", "unabridged", True),
        ("The Tower (Abridged)", "abridged", False),
        ("The Tower (Unabridged)", "abridged", True),
        ("The Tower (Unabridged)", "unabridged", False),
        ("Der Turm (Gekürzte Lesung)", "unabridged", True),
        ("Der Turm (Ungekürzt)", "abridged", True),
        ("The Tower", "abridged", False),
        # Audible lists a dramatised recording as unabridged (#2787).
        ("The Tower (Full Cast)", "unabridged", False),
        ("Der Turm (Hörspiel)", "unabridged", False),
    ),
)
def test_a_listed_cut_is_compared_with_the_titles_own_label_only(
    title: str, cut: str, refused: bool
) -> None:
    assert recording_variant_conflict(_listed(cut), (), title) == (
        "recording_variant_conflict" if refused else None
    )


def test_a_listed_cut_never_contradicts_a_dramatised_file() -> None:
    dramatised = audio_claim(ClaimKind.PERFORMANCE_TYPE, "dramatized", 9)
    assert (
        recording_variant_conflict(_listed("unabridged"), (dramatised,), "The Tower")
        is None
    )


_DRAMATISED = audio_claim(ClaimKind.PERFORMANCE_TYPE, "dramatized", 9)


def _product(
    cut: str,
    *,
    title: str = "The Tower",
    subtitle: str | None = None,
    publisher: str = "Example Audio",
) -> ProviderCandidate:
    """An Audnexus-shaped product stating its cut, title and publisher."""
    candidate = _recording(cut)
    stated = [(ClaimKind.PUBLISHER, publisher)]
    if subtitle is not None:
        stated.append((ClaimKind.SUBTITLE, subtitle))
    claims = [
        replace(claim, value=title) if claim.kind is ClaimKind.TITLE else claim
        for claim in candidate.claims
    ]
    last = claims[-1].raw_order
    claims += [
        replace(
            claims[0],
            reference=f"provider_{number:064x}",
            kind=kind,
            value=value,
            raw_order=last + number,
        )
        for number, (kind, value) in enumerate(stated, 1)
    ]
    return replace(candidate, claims=tuple(claims))


@pytest.mark.parametrize(
    "stated",
    (
        {"publisher": "GraphicAudio"},
        {"publisher": "Graphic  AUDIO"},
        {"publisher": "Graphic\u00adAudio"},
        {"title": "The Tower (Dramatized Adaptation)"},
        {"title": "The Tower: A BBC Radio Drama"},
        {"title": "Der Turm: Das Ho\u0308rspiel zum Buch"},
        {"title": "De Toren (Hoorspel)"},
        {"subtitle": "A Full-Cast Audio  Drama"},
        {"subtitle": "The Dramatisation"},
        {"subtitle": "Dramatised by Ben Writer"},
        {"subtitle": "A Dramati\u200dzation"},
        {"subtitle": "Hoorspel"},
    ),
)
@pytest.mark.parametrize("cut", ("unabridged", "abridged", "Ungekürzt"))
def test_a_dramatised_file_keeps_a_product_that_says_it_is_one(
    stated: dict[str, str], cut: str
) -> None:
    """Stores list dramatised recordings as unabridged (#2787)."""
    product = _product(cut, **stated)
    assert recording_variant_conflict(product, (_DRAMATISED,), "The Tower") is None


@pytest.mark.parametrize(
    "stated",
    (
        {},
        {"publisher": "Graphic Audio Books"},
        {"publisher": "Radio Drama"},
        {"title": "The Tower: Undramatized"},
        {"title": "Radio Dramas of the Tower"},
        {"title": "The Hoorspel Tower"},
        {"title": "Hoorspel"},
        {"subtitle": "A Dramatic Reading"},
        {"subtitle": "With a Full Cast"},
    ),
)
@pytest.mark.parametrize("cut", ("unabridged", "abridged"))
def test_a_dramatised_file_refuses_a_product_that_does_not_say_so(
    stated: dict[str, str], cut: str
) -> None:
    assert (
        recording_variant_conflict(_product(cut, **stated), (_DRAMATISED,), "The Tower")
        == "recording_dramatization_conflict"
    )


def test_a_product_saying_it_is_dramatised_still_meets_every_other_refusal() -> None:
    reading = audio_claim(ClaimKind.PERFORMANCE_TYPE, "unabridged", 9)
    product = _product("dramatized", publisher="GraphicAudio")
    assert (
        recording_variant_conflict(product, (reading,), "The Tower")
        == "recording_dramatization_conflict"
    )
    product = _product("unabridged", publisher="GraphicAudio")
    assert (
        recording_variant_conflict(product, (_DRAMATISED,), "The Tower (Abridged)")
        == "recording_variant_conflict"
    )


@pytest.mark.parametrize(
    "publisher,minutes,written",
    (
        ("GraphicAudio", 600, True),
        ("Example Audio", 600, False),
        ("GraphicAudio", 500, False),
    ),
)
def test_a_dramatised_book_is_filled_from_its_own_listing(
    publisher: str, minutes: int, written: bool
) -> None:
    """The whole path: the record's genre against Audnexus's `unabridged`."""
    record = Record(
        1,
        "Twenty-One Lanterns",
        authors=("Ada Example",),
        narrators=("Ben Reader",),
        publisher=publisher,
        asin="B000000001",
        minutes=minutes,
    )
    decision = decide(
        Book(
            "audiobook",
            (
                ("title", "Twenty-One Lanterns"),
                ("authors", ("Ada Example",)),
                ("genres", ("Radio Drama",)),
                ("asin", "B000000001"),
            ),
            (
                ("title", "Twenty-One Lanterns", None),
                ("creator", "Ada Example", "author"),
                ("duration", "36000.000", None),
                ("asin", "B000000001", None),
            ),
            (Connection("audnexus", "audnexus", (record,)),),
        )
    )
    assert (decision.written().get("publisher") == publisher) is written


@pytest.mark.parametrize("genre", ("Radio Drama", "Drama"))
@pytest.mark.parametrize("minutes", (None, 500))
def test_a_dramatised_listing_no_running_time_confirms_is_not_another_version(
    minutes: int | None, genre: str
) -> None:
    """The report keeps such a listing without its publisher (#2787)."""

    def listed(narrator: str, length: int | None) -> tuple[Record, ...]:
        return (
            Record(
                1,
                "Twenty-One Lanterns",
                subtitle="A Radio Drama",
                authors=("Ada Example",),
                narrators=(narrator,),
                publisher="GraphicAudio",
                asin="B000000001",
                minutes=length,
            ),
        )

    decision = decide(
        Book(
            "audiobook",
            (
                ("title", "Twenty-One Lanterns"),
                ("authors", ("Ada Example",)),
                ("genres", (genre,)),
            ),
            (
                ("title", "Twenty-One Lanterns", None),
                ("creator", "Ada Example", "author"),
                ("duration", "36000.000", None),
            ),
            (
                Connection("audible_catalog", "audible_catalog", listed("Ben", 600)),
                Connection("audnexus", "audnexus", listed("Ben", minutes)),
            ),
        )
    )
    (kept,) = (
        candidate
        for provider in decision.report.providers
        if provider.provider == "audnexus"
        for candidate in provider.candidates
    )
    assert ClaimKind.PUBLISHER not in {claim.kind for claim in kept.claims}
    assert "recording_dramatization_conflict" != recording_variant_conflict(
        kept, decision.report.local_claims, "Twenty-One Lanterns"
    )
    # The cut still meets a title's own label.
    assert (
        recording_variant_conflict(kept, (), "Twenty-One Lanterns (Abridged)")
        == "recording_variant_conflict"
    )


def _decided(title: str, cut: str) -> dict[str, object]:
    record = Record(
        1,
        "Twenty-One Lanterns",
        authors=("Ada Example",),
        narrators=("Ben Reader",),
        publisher="Example Audio",
        asin="B000000001",
        minutes=600,
        cut=cut,
    )
    return decide(
        Book(
            "audiobook",
            (("title", title), ("authors", ("Ada Example",))),
            (
                ("title", title, None),
                ("creator", "Ada Example", "author"),
                ("duration", "36000.000", None),
                ("asin", "B000000001", None),
            ),
            (Connection("audible_catalog", "audible_catalog", (record,)),),
        )
    ).written()


@pytest.mark.parametrize(
    "title,cut,written",
    (
        ("Twenty-One Lanterns (Abridged)", "unabridged", False),
        ("Twenty-One Lanterns (Gekürzte Lesung)", "unabridged", False),
        ("Twenty-One Lanterns (Unabridged)", "abridged", False),
        ("Twenty-One Lanterns (Abridged)", "abridged", True),
        ("Twenty-One Lanterns", "abridged", True),
        ("Twenty-One Lanterns (Full Cast)", "unabridged", True),
        ("Twenty-One Lanterns (Hörspiel)", "unabridged", True),
        ("Twenty-One Lanterns (Abridged)\u200f", "unabridged", False),
        ("Twenty-One Lanterns (Un\u00adabridged)", "unabridged", True),
    ),
)
def test_automatic_writes_nothing_from_an_audible_recording_cut_another_way(
    title: str, cut: str, written: bool
) -> None:
    values = _decided(title, cut)
    assert (values.get("publisher") == "Example Audio") is written
    assert written or not values


def test_only_an_abridged_label_marks_a_title_variant() -> None:
    assert work_title_has_variant_marker("Der Turm (Gekürzte Lesung)")
    assert not work_title_has_variant_marker("Der Turm (Ungekürzte Lesung)")
    assert not work_title_has_variant_marker("Der Turm (Hörspiel)")
    assert work_title_has_variant_marker("The Tower (Abri\u00addged)")
    assert work_title_has_variant_marker("The Tower: an adap\u200ctation")


def test_a_mark_that_alone_separates_two_words_hides_neither() -> None:
    for mark in sorted(SPELLING_MARKS - {"\u00ad"}):
        assert work_title_has_variant_marker(f"The Tower{mark}Adapted")
        assert _states_recording_format(f"Radio{mark}Play")
        title = f"The Tower{mark}Abridged"
        assert _states_recording_format(title)
        assert not _admitted(title, title)
    assert not work_title_has_variant_marker("The Tower (Un\u00adabridged)")


@pytest.mark.parametrize(
    "title", ("Der Turm (Hörspiel)", "Der Turm: Hörspiel", "De Toren (Hoorspel)")
)
def test_a_radio_play_is_a_label_but_no_cut(title: str) -> None:
    assert has_closing_edition_label(title)
    assert closing_edition_cut(title) is None


def _admitted(local: str, provider: str) -> bool:
    return admit_provider_work_identity(
        local_title=local,
        local_authors=("Ada Example",),
        provider_title=provider,
        provider_authors=("Ada Example",),
        provider_work_identity="work-1",
        audiobook=True,
    ).admitted


def test_a_label_is_never_ignored_to_match_a_title() -> None:
    assert _admitted("Der Turm (Unabridged)", "Der Turm")
    assert not _admitted("Der Turm (Ungekürzt)", "Der Turm")
    assert not _admitted("Der Turm (Gekürzt)", "Der Turm")
    assert _admitted("Der Turm (Ungekürzt)", "Der Turm (ungekürzt)")


@pytest.mark.parametrize(
    "title",
    (
        "The Tower (Unabridged)\u200f",
        "The Tower (Un\u00adabridged)",
        "The Tower\u200e (Unabridged)",
        "The Tower (Unabridged) \u200e",
    ),
)
def test_a_marked_unabridged_label_is_ignored_as_the_plain_one_is(title: str) -> None:
    assert _admitted(title, "The Tower")
    assert not _admitted(title, "The Tower of Glass")
    assert without_unabridged_suffix(title) == "The Tower"


def test_two_titles_with_one_abridged_label_match_whichever_holds_a_mark() -> None:
    candidate = audiobook_candidate(audio_local_claims())
    authors = ("Ada Example",)
    for local, listed in (
        ("The Tower (Abridged)\u200f", "The Tower (Abridged)"),
        ("The Tower (Abridged)", "The To\u00adwer (Abridged)"),
    ):
        assert _matched_audiobook_variant(candidate, local, authors, listed, authors)
    assert not _matched_audiobook_variant(
        candidate, "The Tower\u200f", authors, "The Tower", authors
    )


def test_a_marked_label_keeps_a_decoration_from_admitting() -> None:
    assert _states_recording_format("The Tower (Dra\u00admatised)")


def test_a_files_performance_tag_is_read_in_other_languages() -> None:
    assert _performance_type("performancetype", "Gekürzte Lesung") == (
        "Gekürzte Lesung",
        "abridged",
    )
    assert _performance_type("performancetype", "Hörspiel") is None
    assert _performance_type("performancetype", "Un\u00adabridged\u200e") == (
        "Un\u00adabridged\u200e",
        "unabridged",
    )
    assert _performance_type("performancetype", "Taschenbuch") is None


def test_a_marked_drama_genre_or_producer_credit_is_a_dramatisation() -> None:
    fields = (
        TargetField(
            TargetDestination.AUTHORS,
            TargetFieldState.VALUE,
            ("Ada Example - Graphic\u00adAudio\u200f",),
        ),
        TargetField(
            TargetDestination.GENRES, TargetFieldState.VALUE, ("Radio\u00ad Drama",)
        ),
    )
    # Each claim keeps the value as the record stores it.
    assert [claim.observed for claim in target_performance_claims(fields)] == [
        "Ada Example - Graphic\u00adAudio\u200f",
        "Radio\u00ad Drama",
    ]


@pytest.mark.parametrize("mark", sorted(SPELLING_MARKS))
def test_a_mark_beside_the_dash_hides_no_producer_credit(mark: str) -> None:
    for credit in (
        f"Ada {mark}- Graphic Audio",
        f"Ada -{mark} Graphic Audio",
        f"Ada {mark}\u2014{mark}{mark} Graphic Audio",
    ):
        split = split_credit_suffix(credit, PRODUCER_CREDIT_SUFFIXES)
        assert split == ("Ada", AudioPerformanceType.DRAMATIZED)
    # The name keeps its own marks, and the last spaced dash still splits.
    assert split_credit_suffix(
        f"A{mark}da - B {mark}- Graphic Audio", PRODUCER_CREDIT_SUFFIXES
    ) == (f"A{mark}da - B", AudioPerformanceType.DRAMATIZED)
    assert split_credit_suffix(
        f"Ada{mark}-Graphic Audio", PRODUCER_CREDIT_SUFFIXES
    ) is (None)


def test_a_marked_format_word_is_still_no_genre() -> None:
    assert audiobook_format_only_genres(["Un\u00adabridged", "Audiobook\u200e"])
    assert not audiobook_format_only_genres(["Un\u00adabridged", "Fantasy\u200e"])
