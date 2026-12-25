"""A synthetic library, derived from each work's number alone."""

from __future__ import annotations

import functools
import hashlib
import io
import random
from dataclasses import dataclass
from xml.sax.saxutils import escape

from PIL import Image, ImageDraw
from tests.support.audio_containers import Mp4Fixture, mp4_audiobook
from tests.support.epub_packages import epub_bytes

_ADJECTIVES = (
    "Silent Hidden Broken Golden Winter Burning Distant Hollow Iron Paper Glass "
    "Scarlet Quiet Last First Lost Borrowed Northern Southern Drowned Bright Bitter "
    "Gentle Wild Crooked Salt Amber Ashen Midnight Morning Painted Stolen"
).split()
_NOUNS = (
    "Garden River Library Orchard Lantern Harbour Mountain Archive Daughter "
    "Cartographer Empire Season Machine Kingdom Letter Mirror Voyage Bridge Atlas "
    "Engine Island Republic Theorem Meadow Clockmaker Lighthouse Ferry Road Station "
    "Market Observatory Garrison Chronicle Almanac Province Estuary Foundry"
).split()
_ENDINGS = (
    "of Ash;of the North;at the Edge of the Map;of Small Hours;of the Tides;"
    "Without a Name;of Glass;Under Two Moons;of the Long Peace;by the Sea;"
    "of Quiet Rooms;Revisited;of Kessa;in the Rain;Beyond the Wall"
).split(";")
_GIVEN = (
    "Alma Bruno Clara Dmitri Elena Farid Greta Hugo Ines Jonas Kavya Lars Mira Nadir "
    "Odile Pavel Quentin Rosa Stellan Tamsin Ulrich Vera Wendell Xiomara Yusuf Zofia"
).split()
_FAMILY = (
    "Abernathy Bellweather Castellane Drummond Eastlake Fairweather Galloway Hartwell "
    "Ivanek Jorgensen Kestrel Lindqvist Marchetti Northcote Oyelaran Pemberton "
    "Ravensworth Sandoval Thistlewood Underhill Vanterpool Whitlock Yarborough"
).split()
_GENRES = (
    "Literary Fiction;Historical Fiction;Science Fiction;Fantasy;Mystery;Biography;"
    "Popular Science;Essays;Travel;Nature"
).split(";")
_PUBLISHERS = "Harrow & Finch;Larkspur House;Tidewater Press;Ninth Bridge Books"
_SENTENCES = (
    "It follows three generations through a town that keeps its records in a "
    "lighthouse.",
    "The narrator returns to settle an inheritance and finds an unfinished catalogue "
    "instead.",
    "Told in letters, ledgers and marginal notes, it is as much about remembering as "
    "about loss.",
    "A patient, exact book about measurement, error and the people who mind the "
    "instruments.",
    "What begins as a survey of rivers becomes an argument about who is allowed to "
    "draw the map.",
)
# How likely the library already holds each field, and each source the work.
_HELD = {
    "author": 0.95,
    "year": 0.6,
    "publisher": 0.5,
    "description": 0.6,
    "isbn": 0.4,
    "genres": 0.5,
    "language": 0.4,
    "cover": 0.85,
}
_KNOWN = {
    "open_library": 0.8,
    "google_books": 0.85,
    "hardcover": 0.7,
    "inventaire": 0.4,
    "audible": 0.9,
    "audnexus": 0.85,
    "audiosilo": 0.4,
    "itunes": 0.7,
}
_UNKNOWN_EVERYWHERE = 0.08
_AUDIOBOOKS = 0.2


@dataclass(frozen=True)
class Work:
    number: int
    title: str
    author: str
    narrator: str
    audio: bool
    year: str
    publisher: str
    isbn: str
    asin: str
    genres: tuple[str, ...]
    seconds: int
    description: str
    held: frozenset[str]
    file_states_isbn: bool
    known: frozenset[str]
    colour: tuple[int, int, int]

    @property
    def item(self) -> str:
        return f"li_{self.number:06d}"

    @property
    def library(self) -> str:
        return "audiobooks" if self.audio else "books"


def _isbn13(number: int) -> str:
    digits = f"97800{number:07d}"
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(digits))
    return digits + str(-total % 10)


@functools.lru_cache(maxsize=None)
def work(number: int) -> Work:
    digest = hashlib.sha256(b"soak%d" % number).digest()
    pick = random.Random(int.from_bytes(digest[:8], "big"))
    combinations = len(_ADJECTIVES) * len(_NOUNS) * len(_ENDINGS)
    rest, adjective = divmod(number * 7919 % combinations, len(_ADJECTIVES))
    ending, noun = divmod(rest, len(_NOUNS))

    def person() -> str:
        return f"{pick.choice(_GIVEN)} {pick.choice(_FAMILY)}"

    def chosen(chances: dict[str, float]) -> frozenset[str]:
        return frozenset(k for k, chance in chances.items() if pick.random() < chance)

    known = chosen(_KNOWN)
    return Work(
        number=number,
        title=f"The {_ADJECTIVES[adjective]} {_NOUNS[noun]} {_ENDINGS[ending]}",
        author=person(),
        narrator=person(),
        audio=pick.random() < _AUDIOBOOKS,
        year=str(pick.randint(1950, 2025)),
        publisher=pick.choice(_PUBLISHERS.split(";")),
        isbn=_isbn13(number),
        asin=f"B0{number:08d}",
        genres=tuple(pick.sample(_GENRES, 2)),
        seconds=pick.randint(300, 900),
        description=" ".join(pick.sample(_SENTENCES, 4)),
        held=chosen(_HELD),
        file_states_isbn=pick.random() < 0.8,
        known=known if pick.random() >= _UNKNOWN_EVERYWHERE else frozenset(),
        colour=(pick.randrange(220), pick.randrange(220), pick.randrange(220)),
    )


@functools.lru_cache(maxsize=256)
def cover(number: int, *, source: bool = False) -> bytes:
    """One cover, a little larger from a source than the library's own can be."""
    item, pick = work(number), random.Random(number)
    size = (500, 500) if item.audio else (400, 600)
    image = Image.new("RGB", size, item.colour)
    draw = ImageDraw.Draw(image)
    for _ in range(14):
        x, y, r = pick.randrange(size[0]), pick.randrange(size[1]), pick.randrange(160)
        shade = (pick.randrange(256), pick.randrange(256), pick.randrange(256))
        draw.ellipse((x - r, y - r, x + r, y + r), fill=shade)
    if not source and number % 3 == 0:
        image = image.resize((size[0] // 3, size[1] // 3))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def media_file(number: int, revision: int = 0) -> tuple[str, bytes]:
    """The name and bytes of a small real EPUB or MP4 audiobook."""
    item = work(number)
    if item.audio:
        return f"{item.title}.m4b", mp4_audiobook(
            Mp4Fixture(
                milliseconds=item.seconds * 1000 + revision,
                well_known={
                    "\xa9nam": item.title,
                    "\xa9ART": item.author,
                    "\xa9wrt": item.narrator,
                    "\xa9day": item.year,
                },
                freeform={("com.apple.iTunes", "ASIN"): item.asin},
            )
        )
    identifier = (
        f"urn:isbn:{item.isbn}"
        if item.file_states_isbn
        else f"urn:uuid:00000000-0000-4000-8000-{number:012d}"
    )
    package = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">{identifier}</dc:identifier>
    <dc:title>{item.title}</dc:title>
    <dc:creator>{item.author}</dc:creator>
    <dc:language>en</dc:language>
    <dc:date>{item.year}</dc:date>
    <dc:publisher>{escape(item.publisher)}</dc:publisher>
    <dc:description>Revision {revision}</dc:description>
    <meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml"
      properties="nav"/>
    <item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="chapter"/></spine>
</package>"""
    return f"{item.title}.epub", epub_bytes(package=package.encode())
