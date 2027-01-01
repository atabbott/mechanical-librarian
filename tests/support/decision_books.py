"""Made-up books driven from what each source answers to what Automatic decides.

A `Book` is plain data: the library's current fields, what the file states, and
one list of records per source. `decide` answers the real source adapters from
those records without a network, publishes the report through
`GenerateMetadataReport`, and runs the same pure steps preparation runs after
it: proposals, review case, shadow decision and outcome set. A test changes one
thing in the plain data and compares the two decisions.

`generated_book` draws a book from a seed. Every name in it is invented.
"""

from __future__ import annotations

import json
import random
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import httpx

from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    AudibleCatalogMetadataProvider,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)
from mechanical_librarian.adapters.providers.google_books_metadata import (
    GoogleBooksMetadataProvider,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    AudioInspectionResult,
    GenerateMetadataReport,
    InspectionResult,
    MetadataProvider,
    ProviderBinding,
    ReportRepository,
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    cover_aware_qualified_policy_options,
)
from mechanical_librarian.domain.epub_inspection import (
    DateEvent,
    normalize_date_value,
)
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    LocalClaim,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
    claim_scope,
    default_target_fields,
    isbn_family,
    normalize_title,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAssessment,
    ProposalSet,
    evaluate_report,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.hardcover_evidence import hardcover_answer
from tests.support.metadata_report_doubles import (
    FakeAudioInspector,
    FakeInspector,
    FakeReportRepository,
    FakeTarget,
    audio_result,
)

EBOOK_SOURCES = ("google_books", "hardcover", "open_library")
AUDIOBOOK_SOURCES = ("audible_catalog", "audnexus", "hardcover", "open_library")
_ADAPTERS: dict[str, Any] = {
    "audible_catalog": AudibleCatalogMetadataProvider,
    "audnexus": AudnexusMetadataProvider,
    "google_books": GoogleBooksMetadataProvider,
    "hardcover": HardcoverMetadataProvider,
    "open_library": OpenLibraryMetadataProvider,
}

Series = tuple[str, str | None]
Value = str | tuple[str, ...] | tuple[Series, ...] | None


@dataclass(frozen=True)
class Record:
    """What one source states about one edition."""

    number: int
    title: str
    subtitle: str | None = None
    authors: tuple[str, ...] = ()
    narrators: tuple[str, ...] = ()
    publisher: str | None = None
    date: str | None = None
    first_published: str | None = None
    description: str | None = None
    language: str | None = None
    isbn: str | None = None
    asin: str | None = None
    series: tuple[Series, ...] = ()
    genres: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    minutes: int | None = None
    # What Audible and Audnexus state of every recording (#2797).
    cut: str | None = "unabridged"


@dataclass(frozen=True)
class Connection:
    """One configured source connection and every record it holds."""

    name: str
    authority: str
    records: tuple[Record, ...]


@dataclass(frozen=True)
class Book:
    media: str
    # The library's current values, by destination.
    current: tuple[tuple[str, Value], ...]
    # What the file itself states: claim kind, text, and role.
    stated: tuple[tuple[str, str, str | None], ...]
    sources: tuple[Connection, ...]
    options: tuple[tuple[str, str], ...] = ()
    destinations: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class FieldDecision:
    """What Automatic does with one field, and the value it does it with."""

    disposition: str
    destination: str
    reason: str
    value: object = None
    replaces: bool = False

    @property
    def writes(self) -> bool:
        """Whether Automatic writes the field, not keeps what it holds."""
        return (
            self.destination == "automatic"
            and self.disposition == "candidate"
            and self.replaces
        )


@dataclass(frozen=True)
class Decided:
    fields: dict[str, FieldDecision]
    report: MetadataReport = field(compare=False)
    proposal: ProposalSet = field(compare=False)
    outcome: ShadowOutcomeSet = field(compare=False)

    def written(self) -> dict[str, object]:
        return {
            name: value.value for name, value in self.fields.items() if value.writes
        }


# -- the sources, answered from records -------------------------------------


def _plain(value: str) -> str:
    """A server's own search is not under test, so it matches loosely."""
    folded = unicodedata.normalize("NFKD", value)
    return "".join(character for character in folded.casefold() if character.isalnum())


def _json(value: object, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": "application/json"},
        content=json.dumps(value, ensure_ascii=False).encode(),
    )


def _with_family(records: tuple[Record, ...], isbn: str) -> tuple[Record, ...]:
    family = isbn_family(isbn)
    return tuple(
        value
        for value in records
        if value.isbn is not None and isbn_family(value.isbn) == family
    )


def _google(records: tuple[Record, ...], request: httpx.Request) -> httpx.Response:
    query = request.url.params["q"]
    if query.startswith("isbn:"):
        records = _with_family(records, query.removeprefix("isbn:"))
    items = []
    for record in records:
        info: dict[str, object] = {"title": record.title, "printType": "BOOK"}
        for key, value in (
            ("subtitle", record.subtitle),
            ("publisher", record.publisher),
            ("publishedDate", record.date),
            ("description", record.description),
            ("language", record.language),
        ):
            if value is not None:
                info[key] = value
        if record.authors:
            info["authors"] = list(record.authors)
        if record.genres:
            info["categories"] = list(record.genres)
        if record.isbn is not None:
            info["industryIdentifiers"] = [
                {
                    "type": "ISBN_10" if len(record.isbn) == 10 else "ISBN_13",
                    "identifier": record.isbn,
                }
            ]
        items.append({"id": f"volume_{record.number}", "volumeInfo": info})
    return _json({"totalItems": len(items), "items": items})


def _contributions(record: Record) -> list[dict[str, object]]:
    return [
        {"id": index, "contribution": role, "author": {"id": index, "name": name}}
        for index, (role, name) in enumerate(
            (
                *((None, name) for name in record.authors),
                *(("Narrator", name) for name in record.narrators),
            ),
            1,
        )
    ]


def _hardcover(records: tuple[Record, ...], request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    operation, variables = body["operationName"], body["variables"]
    if operation == "AudioEditions":
        return _json(
            {
                "data": {
                    "editions": [
                        {
                            "id": record.number,
                            "book_id": record.number,
                            "asin": record.asin,
                            "audio_seconds": (record.minutes or 0) * 60 or None,
                            "image": None,
                            "language": None,
                            "contributions": _contributions(record),
                        }
                        for record in records
                        if record.number == variables["book"]
                        and record.minutes is not None
                    ]
                }
            }
        )
    if operation == "BooksByTitleAuthor":
        titles = {_plain(value) for value in variables["titles"]}
        authors = {_plain(value) for value in variables["authors"]}
        records = tuple(
            record
            for record in records
            if _plain(record.title) in titles
            and authors & {_plain(value) for value in record.authors}
        )
    else:
        found = {
            record.number: record
            for isbn in variables["isbns"]
            for record in _with_family(records, isbn)
        }
        records = tuple(found.values())
    rows: list[dict[str, object]] = []
    books: list[dict[str, object]] = []
    # Hardcover's own query orders by id.
    for record in sorted(records, key=lambda value: value.number):
        rows.append(
            {
                "id": record.number,
                "book_id": record.number,
                "isbn_10": record.isbn if len(record.isbn or "") == 10 else None,
                "isbn_13": record.isbn if len(record.isbn or "") == 13 else None,
                "title": record.title,
                "subtitle": record.subtitle,
                "release_date": record.date,
                "publisher": None
                if record.publisher is None
                else {"id": 1, "name": record.publisher, "parent_id": None},
                "language": None
                if record.language is None
                else {
                    "id": 1,
                    "code2": record.language,
                    "code3": None,
                    "language": None,
                },
                "contributions": _contributions(record),
            }
        )
        taxonomy = [
            *(("Genre", name) for name in record.genres),
            *(("Mood", name) for name in record.tags),
        ]
        books.append(
            {
                "id": record.number,
                "title": record.title,
                "description": record.description,
                "release_date": record.first_published,
                "contributions": _contributions(record),
                "book_series": [
                    {
                        "id": index,
                        "position": None if position is None else float(position),
                        "series": {"id": index, "name": name},
                    }
                    for index, (name, position) in enumerate(record.series, 1)
                ],
                "taggings": [
                    {
                        "id": index,
                        "tag": {
                            "id": record.number * 100 + index,
                            "tag": name,
                            "tag_category": {
                                "id": 1 if category == "Genre" else 2,
                                "category": category,
                            },
                        },
                    }
                    for index, (category, name) in enumerate(taxonomy, 1)
                ],
            }
        )
    return _json(hardcover_answer(request, rows, books))


_LANGUAGE_CODES = {"en": "eng", "fr": "fre", "de": "ger", "es": "spa"}


def _open_library(
    records: tuple[Record, ...], request: httpx.Request
) -> httpx.Response:
    path = request.url.path
    if path == "/search.json":
        query = request.url.params.get("q") or ""
        if query.startswith("isbn:"):
            records = _with_family(records, query.removeprefix("isbn:"))
        docs = [
            {
                "key": f"/works/OL{record.number}W",
                "title": record.title,
                "author_name": list(record.authors),
                "author_key": [
                    f"OL{int.from_bytes(_plain(name).encode()[:3])}A"
                    for name in record.authors
                ],
                "editions": {
                    "docs": [
                        {
                            "key": f"/books/OL{record.number}M",
                            **({} if record.isbn is None else {"isbn": [record.isbn]}),
                        }
                    ]
                },
            }
            for record in records
        ]
        return _json({"numFound": len(docs), "docs": docs})
    match = re.fullmatch(r"/(books|works)/OL(\d+)[MW]\.json", path)
    record = next(
        (
            value
            for value in records
            if match is not None and value.number == int(match[2])
        ),
        None,
    )
    if match is None or record is None:
        return _json({}, 404)
    if match[1] == "books":
        value: dict[str, object] = {
            "key": f"/books/OL{record.number}M",
            "works": [{"key": f"/works/OL{record.number}W"}],
            "title": record.title,
        }
        if record.subtitle is not None:
            value["subtitle"] = record.subtitle
        if record.isbn is not None:
            value["isbn_10" if len(record.isbn) == 10 else "isbn_13"] = [record.isbn]
        if record.date is not None:
            value["publish_date"] = record.date
        if record.publisher is not None:
            value["publishers"] = [record.publisher]
        if record.language in _LANGUAGE_CODES:
            code = _LANGUAGE_CODES[record.language]
            value["languages"] = [{"key": f"/languages/{code}"}]
        return _json(value)
    work: dict[str, object] = {
        "key": f"/works/OL{record.number}W",
        "title": record.title,
    }
    if record.subtitle is not None:
        work["subtitle"] = record.subtitle
    if record.description is not None:
        work["description"] = record.description
    if record.first_published is not None:
        work["first_publish_date"] = record.first_published
    if record.genres:
        work["subjects"] = list(record.genres)
    return _json(work)


def _audible(records: tuple[Record, ...], request: httpx.Request) -> httpx.Response:
    def product(record: Record) -> dict[str, object]:
        return {
            "asin": record.asin,
            "title": record.title,
            "subtitle": record.subtitle,
            "authors": [{"name": name} for name in record.authors],
            "narrators": [{"name": name} for name in record.narrators],
            "series": [
                {"title": name, "sequence": position or ""}
                for name, position in record.series
            ]
            or None,
            "publisher_summary": record.description,
            "language": record.language,
            "publisher_name": record.publisher,
            "release_date": record.date,
            "runtime_length_min": record.minutes,
            "format_type": record.cut,
            "is_adult_product": False,
        }

    leaf = request.url.path.rsplit("/", 1)[-1]
    if leaf != "products":
        for record in records:
            if record.asin == leaf:
                return _json({"product": product(record)})
        return _json({"product": {"asin": leaf}}, 404)
    return _json({"products": [product(record) for record in records]})


def _audnexus(records: tuple[Record, ...], request: httpx.Request) -> httpx.Response:
    parts = request.url.path.split("/")
    record = next((value for value in records if value.asin in parts), None)
    if record is None:
        return _json({}, 404)
    if parts[-1] == "chapters":
        seconds = (record.minutes or 1) * 60
        return _json(
            {
                "asin": record.asin,
                "chapters": [
                    {"lengthMs": seconds * 500},
                    {"lengthMs": seconds * 500},
                ],
                "runtimeLengthSec": seconds,
            }
        )
    series = [
        {"name": name, **({} if position is None else {"position": position})}
        for name, position in record.series
    ]
    return _json(
        {
            "asin": record.asin,
            "title": record.title,
            **({} if record.subtitle is None else {"subtitle": record.subtitle}),
            "authors": [{"name": name} for name in record.authors],
            "narrators": [{"name": name} for name in record.narrators],
            **({"seriesPrimary": series[0]} if series else {}),
            **({"seriesSecondary": series[1]} if series[1:] else {}),
            "summary": record.description or "",
            "language": record.language,
            "publisherName": record.publisher,
            "releaseDate": None
            if record.date is None
            else record.date + "T00:00:00.000Z",
            "isbn": record.isbn,
            "runtimeLengthMin": record.minutes,
            "formatType": record.cut,
            "isAdult": False,
            "genres": [
                *({"name": name, "type": "genre"} for name in record.genres),
                *({"name": name, "type": "tag"} for name in record.tags),
            ],
        }
    )


_SERVERS: dict[str, Callable[[tuple[Record, ...], httpx.Request], httpx.Response]] = {
    "audible_catalog": _audible,
    "audnexus": _audnexus,
    "google_books": _google,
    "hardcover": _hardcover,
    "open_library": _open_library,
}


def _provider(source: Connection) -> MetadataProvider:
    server = _SERVERS[source.authority]
    provider: MetadataProvider = _ADAPTERS[source.authority](
        source.name,
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: server(source.records, request)
            ),
            trust_env=False,
        ),
        262_144,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _seconds: None,
        jitter=lambda: 0.0,
        **(
            {"pacer": OpenLibraryPacer(sleep=lambda _seconds: None)}
            if source.authority == "open_library"
            else {}
        ),
    )
    return provider


# -- from a book to its decision --------------------------------------------


def _target_fields(book: Book) -> tuple[TargetField, ...]:
    current = dict(book.current)
    fields = []
    for value in default_target_fields(cast("str | None", current.get("title"))):
        stated = current.get(value.destination.value)
        if value.destination is TargetDestination.TITLE or not stated:
            fields.append(value)
            continue
        if value.destination is TargetDestination.SERIES:
            fields.append(
                TargetField(
                    value.destination,
                    TargetFieldState.VALUE,
                    tuple(
                        TargetSeries(name, position)
                        for name, position in cast("tuple[Series, ...]", stated)
                    ),
                )
            )
            continue
        fields.append(
            TargetField(
                value.destination,
                TargetFieldState.VALUE,
                cast("str | tuple[str, ...]", stated),
            )
        )
    return tuple(fields)


def _ebook_claims(book: Book) -> tuple[LocalClaim, ...]:
    claims = []
    for occurrence, (kind, text, role) in enumerate(book.stated, 1):
        claim = ClaimKind(kind)
        isbn = claim is ClaimKind.ISBN
        dated = claim is ClaimKind.PUBLICATION_DATE
        claims.append(
            LocalClaim.create(
                kind=claim,
                observed=text,
                canonical=normalize_title(text)
                if claim in {ClaimKind.TITLE, ClaimKind.SUBTITLE}
                else unicodedata.normalize("NFC", text),
                excerpt=text,
                applicability="ebook" if isbn else "not_applicable",
                basis="package_metadata",
                checksum=f"valid_isbn_{len(text)}" if isbn else "not_applicable",
                applicability_basis="ebook" if isbn else "not_applicable",
                scope=claim_scope(claim),
                role=role,
                occurrence=occurrence,
                date_event=DateEvent.MANIFESTATION_PUBLICATION if dated else None,
                date_precision=normalize_date_value(text)[1] if dated else None,
            )
        )
    return tuple(claims)


def _read(text: str) -> str:
    """File text in the form the audio reader gives it."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def _audio_facts(book: Book) -> AudioInspectionResult:
    return audio_result(
        tuple(
            (ClaimKind(kind), _read(text), "embedded_tag", role)
            for kind, text, role in book.stated
        )
    )


def report_for(book: Book) -> MetadataReport:
    """The report preparation publishes for `book`, through the real adapters."""
    audio = book.media == "audiobook"
    repository = FakeReportRepository()
    suffix = "m4b" if audio else "epub"
    snapshot = TargetSnapshot(
        book.media,
        cast("str | None", dict(book.current).get("title")),
        (TargetFile("a" * 64, f"book.{suffix}", suffix),),
        fields=_target_fields(book),
    )
    document = GenerateMetadataReport(
        target=FakeTarget([snapshot, snapshot]),
        inspector=FakeInspector(
            InspectionResult("c" * 64, () if audio else _ebook_claims(book))
        ),
        repository_factory=lambda: cast(ReportRepository, repository),
        providers=tuple(
            ProviderBinding(
                source.name,
                True,
                lambda source=source: _provider(source),  # type: ignore[misc]
                source.authority,
            )
            for source in book.sources
        ),
        connection=TargetConnectionConfiguration(
            "primary", "https://example.invalid", "/private/target"
        ),
        library=LibraryConfiguration(
            "books",
            "primary",
            "library-id",
            book.media,
            "mount",
            tuple(sorted(source.name for source in book.sources)),
        ),
        mount=MediaMountConfiguration("mount", "/media", "/library", True),
        limits=ReportLimits(),
        audio_inspector=FakeAudioInspector(_audio_facts(book)) if audio else None,
    ).run("item-1", 0)
    return MetadataReport.from_json(document)


def policy_profile(book: Book) -> MetadataPolicyProfile:
    """The policy the book is decided under: the built-in one and its changes."""
    builtin = MetadataPolicyProfile.builtin()
    return MetadataPolicyProfile.create(
        "Generated",
        {**dict(builtin.options), **dict(book.options)},
        {**dict(builtin.destinations), **dict(book.destinations)},
    )


def decide(book: Book) -> Decided:
    """What Automatic does with every field of `book`."""
    report = report_for(book)
    policy = resolve_policy(policy_profile(book), report.target.library)
    proposal = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    case = ReviewCase.create(proposal, report)
    decisions = decide_shadow_packet(
        ShadowReviewPacket.create(case, proposal, report, include_policy_ignored=True)
    )
    outcome = ShadowOutcomeSet.create(
        case,
        decisions,
        policy,
        1,
        report,
        proposal,
        media_kind=case.media_kind,
        genre_list=starter_genre_list(),
    )
    alternatives = {
        alternative.alternative_id: alternative
        for result in proposal.results
        for alternative in result.alternatives
    }
    fields = {}
    for item in outcome.outcomes:
        chosen = alternatives.get(item.candidate_id or "")
        fields[item.destination] = FieldDecision(
            item.disposition,
            item.policy_destination,
            item.reason_code,
            None if chosen is None else chosen.value.to_data()["value"],
            chosen is not None
            and chosen.assessment is not ProposalAssessment.PRESERVES_TARGET,
        )
    return Decided(
        fields,
        report,
        proposal,
        outcome,
    )


# -- made-up books -----------------------------------------------------------

_TITLES = (
    "The Glass Harbour",
    "A Café at Low Tide",
    "The Naïve Cartographer",
    "Ember & Ash",
    "Winter's Ledger",
    "An Orchard of Bells",
    "Salt Roads",
    "The Señora of Quill Street",
    "Nightjar",
    "Twenty-One Lanterns",
    "Où Dort la Rivière",
    "The Clockmaker's Second Daughter",
)
_SUBTITLES = (
    "A Novel",
    "A Harbour Mystery",
    "The True Story of a Vanished Coast",
    "How Small Towns Remember",
    "Essays on Salt and Water",
)
_PEOPLE = (
    "Ada Marlowe",
    "José Núñez",
    "J. R. Penhallow",
    "Éloise Brânford",
    "Søren Kjærgaard",
    "Mary-Anne O'Dell",
    "Tomas de la Fuente",
    "Wren Achterberg",
    "Lucy Ng",
    "Harold Finch Jr.",
)
_NARRATORS = ("Ned Quill", "Imogen Strauß", "Zoë Castellane", "T. L. Fennimore-Oake")
_SERIES = (
    "Harbour Tales",
    "The Salt Cycle",
    "Chronicles of Évora",
    "Quill Street",
    "The Lantern Trilogy",
)
_PUBLISHERS = (
    "Pinfold Press",
    "Møller & Daughters",
    "Quillfeather",
    "Tideline Books",
)
_GENRES = (
    "Fantasy",
    "Mystery",
    "Historical Fiction",
    "Science Fiction",
    "Biography",
    "Adventure",
    "Literary Fiction",
)
_TAGS = ("dark", "hopeful", "slow-paced", "funny")
_LANGUAGES = {
    "en": ("en", "eng", "English", "english", "en-US"),
    "fr": ("fr", "fre", "French", "french", "fr-FR"),
    "de": ("de", "ger", "German", "german", "de-DE"),
}
_PROSE = (
    "The harbour freezes on the first night of autumn, and nobody can say why.",
    "Three sisters keep a ledger of every ship that never came home.",
    "A mapmaker who has never seen the sea is asked to draw its far shore.",
    "When the bells stop, the café on the quay becomes the only warm room left.",
    "What they find under the ice will change both families for good.",
    "It is a story about debts, weather and the people who outlast them.",
)


def _isbn(draw: random.Random) -> str:
    body = "978" + "".join(str(draw.randrange(10)) for _ in range(9))
    total = sum(
        int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(body)
    )
    return body + str(-total % 10)


def _asin(draw: random.Random) -> str:
    return "B0" + "".join(
        draw.choice("0123456789BCDFGHJKLMNPQRSTVWXYZ") for _ in range(8)
    )


def _unaccented(value: str) -> str:
    return "".join(
        character
        for character in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(character)
    )


def _person_as(draw: random.Random, name: str) -> str:
    """A person's name the way one more source might spell it."""
    choice = draw.random()
    if choice < 0.72:
        return name
    if choice < 0.80:
        return name.replace(". ", ".")
    if choice < 0.86:
        return name.replace(".", "")
    if choice < 0.92:
        return _unaccented(name)
    if choice < 0.95:
        return name.upper()
    first, _, last = name.rpartition(" ")
    return f"{last}, {first}"


def _title_as(
    draw: random.Random, title: str, subtitle: str | None, series: tuple[Series, ...]
) -> tuple[str, str | None]:
    """A title and subtitle the way one more source might state them."""
    name, position = series[0] if series else (None, None)
    choice = draw.random()
    if choice < 0.55:
        return title, subtitle if draw.random() < 0.7 else None
    if choice < 0.65 and subtitle is not None:
        return f"{title}: {subtitle}", None
    if choice < 0.71:
        return re.sub("^(The|An?) ", "", title), subtitle
    if choice < 0.77 and name is not None and position is not None:
        return (
            draw.choice(
                (
                    f"{title} ({name} Book {position})",
                    f"{title} ({name}, #{position})",
                    f"{name} {position} - {title}",
                    f"{title}: {name}, Book {position}",
                )
            ),
            None,
        )
    if choice < 0.82:
        return title.upper(), subtitle
    if choice < 0.86:
        return title.replace("'", "\u2019"), subtitle
    if choice < 0.89:
        return title.replace("&", "and"), subtitle
    if choice < 0.92:
        return _unaccented(title), subtitle
    if choice < 0.95 and name is not None and position is not None:
        return title, f"{name}, Book {position}"
    if choice < 0.97:
        return f"{title} (Unabridged)", subtitle
    return draw.choice(_TITLES), None


def _series_as(draw: random.Random, series: tuple[Series, ...]) -> tuple[Series, ...]:
    if draw.random() < 0.15:
        return ()
    stated = []
    for name, position in series:
        choice = draw.random()
        if choice < 0.08:
            name = name.removeprefix("The ")
        elif choice < 0.14:
            name = name + " Series"
        elif choice < 0.18:
            name = name.upper()
        elif choice < 0.22:
            name = _unaccented(name)
        if position is not None and draw.random() < 0.06:
            position = str(int(float(position)) + 1)
        elif draw.random() < 0.06:
            position = None
        stated.append((name, position))
    if len(stated) > 1 and draw.random() < 0.3:
        stated.reverse()
    if len(stated) > 1 and draw.random() < 0.2:
        stated.pop()
    if draw.random() < 0.05:
        stated.append((draw.choice(_SERIES), str(draw.randrange(1, 9))))
    return tuple(dict(stated).items())


def _date_as(draw: random.Random, date: str) -> str | None:
    choice = draw.random()
    if choice < 0.55:
        return date
    if choice < 0.75:
        return date[:4]
    if choice < 0.82:
        return date[:7]
    if choice < 0.92:
        return str(int(date[:4]) + draw.choice((-1, 1))) + date[4:]
    return None


def _maybe(draw: random.Random, chance: float, value: str | None) -> str | None:
    return value if draw.random() < chance else None


def _description_as(draw: random.Random, text: str) -> str | None:
    choice = draw.random()
    if choice < 0.6:
        return text
    if choice < 0.7:
        return "<p>" + text.replace(". ", ".</p><p>", 1) + "</p>"
    if choice < 0.76:
        return text[: len(text) // 2].rstrip() + "…"
    if choice < 0.88:
        return " ".join(draw.sample(_PROSE, 3))
    return None


def generated_book(seed: int, media: str) -> Book:
    """One made-up book, its library entry, its file and its sources."""
    draw = random.Random(f"{media}:{seed}")
    audio = media == "audiobook"
    title = draw.choice(_TITLES)
    subtitle = _maybe(draw, 0.4, draw.choice(_SUBTITLES))
    authors = tuple(draw.sample(_PEOPLE, draw.choice((1, 1, 1, 1, 2, 2, 3))))
    narrators = (
        tuple(draw.sample(_NARRATORS, draw.choice((1, 1, 1, 2)))) if audio else ()
    )
    series: tuple[Series, ...] = tuple(
        (name, draw.choice(("1", "2", "3", "4", "2.5", None)))
        for name in draw.sample(_SERIES, draw.choice((0, 0, 1, 1, 1, 2)))
    )
    publisher = draw.choice(_PUBLISHERS)
    date = f"{draw.randrange(1985, 2024)}-{draw.randrange(1, 13):02d}-{draw.randrange(1, 28):02d}"
    language = draw.choice(("en", "en", "en", "en", "fr", "de"))
    genres = tuple(draw.sample(_GENRES, draw.choice((1, 2, 3))))
    description = " ".join(draw.sample(_PROSE, 4))
    isbn, asin = _isbn(draw), _asin(draw)
    minutes = draw.randrange(180, 1500)

    def record(number: int, authority: str, *, other: bool) -> Record:
        stated_title, stated_subtitle = _title_as(draw, title, subtitle, series)
        people = tuple(dict.fromkeys(_person_as(draw, name) for name in authors))
        if len(people) > 1 and draw.random() < 0.15:
            people = people[:-1]
        elif len(people) > 1 and draw.random() < 0.1:
            people = people[::-1]
        elif draw.random() < 0.05:
            people = (*people, "Corin Vale")
        adapter_language = (
            draw.choice(_LANGUAGES[language][2:])
            if authority in {"audible_catalog", "audnexus"}
            else language
        )
        if draw.random() < 0.05:
            adapter_language = "es" if len(adapter_language) == 2 else "Spanish"
        elsewhere = other and draw.random() < 0.8
        return Record(
            number,
            stated_title,
            stated_subtitle,
            people,
            tuple(_person_as(draw, name) for name in narrators)
            if audio and authority != "open_library"
            else (),
            draw.choice(_PUBLISHERS)
            if draw.random() < 0.15
            else _maybe(draw, 0.85, publisher),
            _date_as(draw, date)
            if authority not in {"audible_catalog", "audnexus", "hardcover"}
            else date
            if draw.random() < 0.8
            else str(int(date[:4]) + 1) + date[4:],
            _maybe(draw, 0.7, date if authority == "hardcover" else date[:4]),
            _description_as(draw, description),
            _maybe(draw, 0.85, adapter_language),
            _isbn(draw) if elsewhere else _maybe(draw, 0.85, isbn),
            None
            if not audio
            else _asin(draw)
            if other or draw.random() < 0.05
            else asin,
            _series_as(draw, series),
            tuple(
                draw.sample(genres, draw.randrange(1, len(genres) + 1))
                if draw.random() < 0.8
                else draw.sample(_GENRES, 2)
            )
            if draw.random() < 0.8
            else (),
            tuple(draw.sample(_TAGS, draw.randrange(0, 3))),
            minutes + (draw.choice((0, 0, 0, 1, -1, 45)) if not elsewhere else 90)
            if audio
            else None,
        )

    sources = tuple(
        Connection(
            authority,
            authority,
            tuple(
                record(index * 10 + offset, authority, other=offset > 1)
                for offset in range(1, draw.choice((0, 1, 1, 1, 1, 1, 1, 2, 2, 3)) + 1)
            ),
        )
        for index, authority in enumerate(
            AUDIOBOOK_SOURCES if audio else EBOOK_SOURCES, 1
        )
    )

    # The file states the book plainly most of the time; the library entry is
    # what a folder name, an import or an earlier tool left behind.
    file_title, file_subtitle = _title_as(draw, title, subtitle, series)
    stated: list[tuple[str, str, str | None]] = []
    if audio:
        # The audio reader reports no title, subtitle, author or publisher.
        stated.extend(
            ("contributor", _person_as(draw, name), "narrator")
            for name in narrators
            if draw.random() < 0.6
        )
        if draw.random() < 0.55:
            stated.append(("asin", asin, None))
        if draw.random() < 0.95:
            stated.append(
                ("duration", f"{minutes * 60 + draw.randrange(-20, 21)}.000", None)
            )
        if series and draw.random() < 0.3:
            name, position = series[0]
            stated.append(("series", name, None))
            if position is not None:
                stated.append(("series_sequence", position, None))
    else:
        stated.append(("title", file_title, None))
        if file_subtitle is not None and draw.random() < 0.5:
            stated.append(("subtitle", file_subtitle, None))
        stated.extend(
            ("creator", _person_as(draw, name), "author")
            for name in authors
            if draw.random() < 0.95
        )
        if draw.random() < 0.75:
            stated.append(("isbn", isbn, None))
        if draw.random() < 0.7:
            stated.append(("publication_date", _date_as(draw, date) or date[:4], None))
        if draw.random() < 0.6:
            stated.append(("publisher", publisher, None))
    if draw.random() < 0.5:
        stated.append(("description", description, None))
    if draw.random() < 0.6:
        stated.append(("language", draw.choice(_LANGUAGES[language]), None))

    held_title = title
    choice = draw.random()
    if choice < 0.35:
        held_title, _ = _title_as(draw, title, subtitle, series)
    elif choice < 0.55:
        held_title = draw.choice(
            (
                f"{title} [retail]",
                f"{title} (epub)",
                title.replace(" ", "_"),
                f"{title} [{isbn}]",
                f"01 - {title}",
                title.lower(),
            )
        )
    current: list[tuple[str, Value]] = [("title", held_title)]
    if draw.random() < 0.9:
        current.append(
            (
                "authors",
                tuple(dict.fromkeys(_person_as(draw, name) for name in authors)),
            )
        )
    if audio and draw.random() < 0.5:
        current.append(("narrators", narrators))
    if subtitle is not None and draw.random() < 0.4:
        current.append(("subtitle", subtitle))
    if series and draw.random() < 0.4:
        current.append(("series", _series_as(draw, series)))
    if draw.random() < 0.25:
        current.append(("genres", tuple(draw.sample(_GENRES, 2))))
    if draw.random() < 0.2:
        current.append(("tags", tuple(draw.sample(_TAGS, 1))))
    for name, chance, value in (
        ("publishedYear", 0.5, date[:4]),
        ("publishedDate", 0.15, date),
        ("publisher", 0.4, draw.choice((publisher, publisher, _PUBLISHERS[0]))),
        ("description", 0.3, _description_as(draw, description)),
        ("isbn", 0.3, isbn),
        ("asin", 0.3 if audio else 0.0, asin),
        ("language", 0.5, draw.choice(_LANGUAGES[language])),
    ):
        if value is not None and draw.random() < chance:
            current.append((name, value))

    options: tuple[tuple[str, str], ...] = ()
    destinations: tuple[tuple[str, str], ...] = ()
    if draw.random() < 0.6:
        # An owner who opened every field Settings lets them open, with their
        # own options. An ebook has no explicit-content reading.
        options = tuple(
            (
                name,
                "unsupported"
                if name == "explicit" and not audio
                else draw.choice(choices),
            )
            for name, choices in OPTION_CATALOGUE.items()
        )
        offered = cover_aware_qualified_policy_options()
        destinations = tuple(
            (
                name,
                "unsupported"
                if choice == "unsupported"
                else "automatic"
                if f"{name}:{choice}" in offered
                else "ask",
            )
            for name, choice in options
        )
    return Book(media, tuple(current), tuple(stated), sources, options, destinations)


__all__ = [
    "AUDIOBOOK_SOURCES",
    "EBOOK_SOURCES",
    "Book",
    "Connection",
    "Decided",
    "FieldDecision",
    "Record",
    "decide",
    "generated_book",
    "report_for",
]
