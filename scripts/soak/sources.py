"""The fake metadata sources: one HTTP transport that answers for every source.

It keeps the published limits the way each source does, answers from the
synthetic library, fails when the plan says so, and counts every request.
Limits read on 24 December 2026: Hardcover 60 top-level fields a minute in
bursts of 10, and a count a day; Google Books a count a day for each project;
iTunes about 20 requests a minute. The others publish none that a paced client
can meet by accident, so they are only counted.
"""

from __future__ import annotations

import collections
import copy
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from scripts.soak import library

from mechanical_librarian.adapters.providers.remote_cover import (
    RemoteCover,
    RemoteCoverError,
)

DAY = 86_400
_HOSTS = {
    "openlibrary.org": "open_library",
    "www.googleapis.com": "google_books",
    "api.hardcover.app": "hardcover",
    "inventaire.io": "inventaire",
    "api.audible.com": "audible",
    "api.audible.co.uk": "audible",
    "api.audnex.us": "audnexus",
    "meta.audiosilo.app": "audiosilo",
    "itunes.apple.com": "itunes",
}
_COVER_HOSTS = {
    "covers.openlibrary.org": "open_library",
    "assets.hardcover.app": "hardcover",
    "m.media-amazon.com": "audible",
    "is1-ssl.mzstatic.com": "itunes",
}
# Hardcover counts each top-level field of a query.
_HARDCOVER_PRICES = {
    "MetadataEvidenceByIsbn": 3,
    "BooksByTitleAuthor": 2,
    "BookById": 2,
}
_HARDCOVER_BURST = 10.0
# iTunes says about 20 a minute; its throttle was met above twice that.
_ITUNES_REFUSES_ABOVE = 40
_SAMPLES = Path(__file__).parents[2] / "tests/support/audiobook_provider_payloads"
# The form of Google Books' own answer (#2662): only the unit names the day's count.
_GOOGLE_DAY_SPENT = {
    "error": {
        "code": 429,
        "message": "Quota exceeded for quota metric 'Queries' and limit "
        "'Queries per day' of service 'books.googleapis.com'.",
        "errors": [{"domain": "global", "reason": "rateLimitExceeded"}],
        "status": "RESOURCE_EXHAUSTED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "RATE_LIMIT_EXCEEDED",
                "domain": "googleapis.com",
                "metadata": {
                    "service": "books.googleapis.com",
                    "quota_limit": "defaultPerDayPerProject",
                    "quota_unit": "1/d/{project}",
                },
            }
        ],
    }
}
_COVER_ADDRESS = re.compile(
    r"/b/id/(\d+)-L|/edition/(\d+)/|/book/(\d+)\.jpg|00Soak(\d{6})|8000-(\d{12})"
)


@dataclass(frozen=True)
class Fault:
    """What one source, or every source for `*`, does between two days."""

    source: str
    kind: str
    start: float
    end: float


def _plain(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", value.lower()).split())


def _json(status: int, body: Any, headers: dict[str, str] | None = None) -> Any:
    return httpx.Response(status, json=body, headers=headers)


class Sources(httpx.BaseTransport):
    def __init__(
        self,
        works: int,
        faults: list[Fault],
        start: float,
        hardcover_daily: int,
        google_daily: int,
        used: list[tuple[str, int, int]],
    ) -> None:
        self._works, self._faults, self._start = works, faults, start
        self._daily = {"hardcover": hardcover_daily, "google_books": google_daily}
        self._titles = {_plain(library.work(n).title): n for n in range(works)}
        self._samples = {
            path.stem: json.loads(path.read_text()) for path in _SAMPLES.glob("*.json")
        }
        self._lock = threading.Lock()
        self._used = collections.Counter({(s, day): cost for s, day, cost in used})
        self._burst = (_HARDCOVER_BURST, start)
        # Requests by source and second, and by day, source and outcome.
        self._seconds: dict[str, collections.Counter[int]] = {}
        self._days: dict[tuple[int, str], collections.Counter[str]] = {}

    @property
    def used(self) -> list[tuple[str, int, int]]:
        with self._lock:
            return [(source, day, cost) for (source, day), cost in self._used.items()]

    def take_day(self, day: int) -> list[dict[str, Any]]:
        """The counts of a finished day, which are then forgotten."""
        end, rows = self._start + (day + 1) * DAY, []
        with self._lock:
            for key in sorted(k for k in self._days if k[0] <= day):
                counts, source = self._days.pop(key), key[1]
                seconds = self._seconds.get(source, collections.Counter())
                window: collections.deque[tuple[int, int]] = collections.deque()
                total = peak = 0
                for second in sorted(s for s in seconds if s < end):
                    cost = seconds.pop(second)
                    window.append((second, cost))
                    total += cost
                    while window[0][0] <= second - 60:
                        total -= window.popleft()[1]
                    peak = max(peak, total)
                rows.append({"source": source, **counts, "most_in_a_minute": peak})
        return rows

    def _failing(self, source: str, at: float) -> str | None:
        day = (at - self._start) / DAY
        for fault in self._faults:
            if fault.source in {source, "*"} and fault.start <= day < fault.end:
                return fault.kind
        return None

    def _count(self, source: str, cost: int, outcome: str, at: float) -> None:
        day = int((at - self._start) // DAY)
        with self._lock:
            self._seconds.setdefault(source, collections.Counter())[int(at)] += cost
            counts = self._days.setdefault((day, source), collections.Counter())
            counts.update({"requests": 1, "cost": cost, outcome: 1})

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()
        at, source = time.time(), _HOSTS[request.url.host]
        operation = (
            json.loads(request.content)["operationName"]
            if source == "hardcover"
            else ""
        )
        cost = _HARDCOVER_PRICES.get(operation, 1)
        fault = self._failing(source, at)
        if fault is not None:
            self._count(source, cost, "failed", at)
            answer = self._failure(fault, request)
        else:
            refusal = self._over_limit(source, cost, at)
            self._count(source, cost, "refused" if refusal else "answered", at)
            answer = refusal or _ANSWERS[source](self, request)
        # A streamed body, as an answer from the network has.
        return httpx.Response(
            answer.status_code,
            headers=answer.headers,
            stream=httpx.ByteStream(answer.content),
            request=request,
        )

    @staticmethod
    def _failure(kind: str, request: httpx.Request) -> httpx.Response:
        if kind == "offline":
            raise httpx.ConnectError("offline", request=request)
        if kind == "timeout":
            time.sleep(25)
            raise httpx.ReadTimeout("slow", request=request)
        if kind == "garbage":
            return httpx.Response(200, text='{"results": [')
        return httpx.Response(int(kind), text="unavailable")

    def _over_limit(self, source: str, cost: int, at: float) -> httpx.Response | None:
        with self._lock:
            if source == "hardcover":
                return self._hardcover_limit(cost, at)
            if source == "google_books":
                # The day starts at midnight Pacific; the soak runs in winter.
                key = (source, int((at - 8 * 3600) // DAY))
                if self._used[key] >= self._daily[source]:
                    return _json(429, _GOOGLE_DAY_SPENT)
                self._used[key] += 1
            if source == "itunes":
                seconds = self._seconds.get(source, collections.Counter())
                recent = sum(n for second, n in seconds.items() if second > at - 60)
                if recent >= _ITUNES_REFUSES_ABOVE:
                    return httpx.Response(403)
        return None

    def _hardcover_limit(self, cost: int, at: float) -> httpx.Response | None:
        key = ("hardcover", int(at // DAY))
        left = self._daily["hardcover"] - self._used[key]
        tokens, last = self._burst
        tokens = min(_HARDCOVER_BURST, tokens + at - last)
        if left >= cost and tokens >= cost - 0.5:
            self._burst = (tokens - cost, at)
            self._used[key] += cost
            return None
        spent, reset = left < cost, int(DAY - at % DAY) + 1
        headers = {
            "Retry-After": str(reset if spent else 3),
            "RateLimit-Policy": (
                '"rate";q=60;w=60;burst=10, '
                f'"daily";q={self._daily["hardcover"]};w=86400'
            ),
            "RateLimit": (
                f'"daily";r=0;t={reset}'
                if spent
                else f'"rate";r=0;t=3, "daily";r={left};t={reset}'
            ),
        }
        return _json(429, {"error": "Too Many Requests"}, headers)

    # What each source answers.

    def _by_title(self, source: str, text: str) -> library.Work | None:
        """The work whose title starts the text, if the source knows it."""
        words = _plain(text).split()
        for length in range(len(words), 2, -1):
            number = self._titles.get(" ".join(words[:length]))
            if number is not None:
                return self._known(source, number)
        return None

    def _by_isbn(self, source: str, isbn: str) -> library.Work | None:
        found = re.fullmatch(r"97800(\d{7})\d", isbn)
        return self._known(source, int(found.group(1))) if found else None

    def _by_asin(self, source: str, asin: str) -> library.Work | None:
        found = re.fullmatch(r"B0(\d{8})", asin)
        work = self._known(source, int(found.group(1))) if found else None
        return work if work and work.audio else None

    def _known(self, source: str, number: int) -> library.Work | None:
        work = library.work(number) if number < self._works else None
        return work if work and source in work.known else None

    def _open_library(self, request: httpx.Request) -> httpx.Response:
        path, query = request.url.path, request.url.params
        if path == "/search.json":
            text = query.get("q", "")
            isbn = re.search(r"isbn:([0-9X]+)", text)
            quoted = re.search(r'"([^"]+)"', text)
            title = query.get("title") or (quoted.group(1) if quoted else text)
            work = (
                self._by_isbn("open_library", isbn.group(1))
                if isbn
                else self._by_title("open_library", title)
            )
            if work is None:
                return _json(200, {"numFound": 0, "docs": []})
            key = 100_000 + work.number
            edition = {"key": f"/books/OL{key}M", "isbn": [work.isbn]}
            document = {
                "key": f"/works/OL{key}W",
                "author_name": [work.author],
                "author_key": [f"OL{key}A"],
                "publisher": [work.publisher],
                "publish_date": [work.year],
                "language": ["eng"],
                "edition_key": [f"OL{key}M"],
                "editions": {"docs": [edition]},
            }
            return _json(200, {"numFound": 1, "docs": [document]})
        found = re.fullmatch(r"/(books|works|authors)/OL(\d+)[MWA]\.json", path)
        if found is None:
            return _json(404, {"error": "notfound"})
        key = int(found.group(2))
        work = library.work(key - 100_000)
        author = {"key": f"/authors/OL{key}A"}
        if found.group(1) == "authors":
            return _json(200, {**author, "name": work.author, "revision": 2})
        record: dict[str, Any] = {
            "title": work.title,
            "covers": [key],
            "revision": 3,
            "last_modified": {
                "type": "/type/datetime",
                "value": "2026-01-02T03:04:05.000000",
            },
        }
        if found.group(1) == "works":
            role = {"type": {"key": "/type/author_role"}}
            record |= {
                "key": f"/works/OL{key}W",
                "authors": [{"author": author, **role}],
                "first_publish_date": work.year,
                "description": work.description,
                "subjects": list(work.genres),
            }
        else:
            record |= {
                "key": f"/books/OL{key}M",
                "works": [{"key": f"/works/OL{key}W"}],
                "authors": [author],
                "publish_date": work.year,
                "publishers": [work.publisher],
                "languages": [{"key": "/languages/eng"}],
                "isbn_13": [work.isbn],
                "physical_format": "eBook",
            }
        return _json(200, record)

    def _google_books(self, request: httpx.Request) -> httpx.Response:
        text = request.url.params.get("q", "")
        isbn = re.search(r"isbn:([0-9X]+)", text)
        title = re.search(r'intitle:"?([^"+]+)', text)
        work = (
            self._by_isbn("google_books", isbn.group(1))
            if isbn
            else self._by_title("google_books", title.group(1) if title else text)
        )
        if work is None:
            return _json(200, {"totalItems": 0})
        volume = {
            "title": work.title,
            "authors": [work.author],
            "publishedDate": work.year,
            "publisher": work.publisher,
            "printType": "BOOK",
            "description": work.description,
            "categories": [work.genres[0]],
            "industryIdentifiers": [{"type": "ISBN_13", "identifier": work.isbn}],
            "language": "en",
        }
        row = {"id": f"gb{work.number}", "volumeInfo": volume}
        return _json(200, {"totalItems": 1, "items": [row]})

    def _hardcover(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name, asked = body["operationName"], body["variables"]
        if name in {"EditionCovers", "AudioEditions"}:
            return self._hardcover_editions(name, asked)
        by_isbn = name == "MetadataEvidenceByIsbn"
        work: library.Work | None
        if name == "BookById":
            work = library.work(asked["id"] - 1)
        else:
            look = self._by_isbn if by_isbn else self._by_title
            values = asked["isbns" if by_isbn else "titles"]
            work = next((w for v in values if (w := look("hardcover", v))), None)
        data: dict[str, Any] = {"books": [], "tags": []}
        if by_isbn:
            data["editions"] = []
        if work is not None:
            key = work.number + 1
            author = {"id": 9 * key, "name": work.author}
            credits = [{"id": key, "contribution": None, "author": author}]
            image = {"url": f"https://assets.hardcover.app/book/{key}.jpg"}
            released = f"{work.year}-01-01"
            shared = {"title": work.title, "release_date": released, "image": image}
            book = {
                "id": key,
                **shared,
                "description": work.description,
                "contributions": credits,
                "book_series": [],
                "taggings": [{"id": key, "tag_id": 1}],
                "users_count": 100,
                "genre_votes": [
                    {"tag": work.genres[0], "category": "Genre", "count": 5}
                ],
            }
            genre = {"id": 1, "category": "Genre"}
            tag = {"id": 1, "tag": work.genres[0], "tag_category": genre}
            data |= {"books": [book], "tags": [tag]}
            if by_isbn:
                publisher = {"id": 3, "name": work.publisher, "parent_id": None}
                edition = {
                    "id": key,
                    "book_id": key,
                    **shared,
                    "subtitle": None,
                    "isbn_10": None,
                    "isbn_13": work.isbn,
                    "asin": None,
                    "publisher": publisher,
                    "language": {"id": 1, **_ENGLISH, "language": "English"},
                    "contributions": credits,
                }
                data["editions"] = [edition]
            else:
                book |= {"canonical_id": None, "compilation": False}
        return _json(200, {"data": data})

    @staticmethod
    def _hardcover_editions(name: str, asked: dict[str, Any]) -> httpx.Response:
        work = library.work(asked["book"] - 1)
        key, audio = work.number + 1, name == "AudioEditions"
        address = f"https://assets.hardcover.app/edition/{work.number}/cover.jpg"
        size = {"width": 500 if audio else 400, "height": 500 if audio else 600}
        row: dict[str, Any] = {
            "id": key,
            "book_id": key,
            "image": {"url": address, **size},
            "language": _ENGLISH,
        }
        if audio:
            narrator = {"id": 5, "name": work.narrator}
            credit = {"id": 1, "contribution": "Narrator", "author": narrator}
            row |= {"asin": work.asin, "audio_seconds": work.seconds}
            row["contributions"] = [credit]
        return _json(200, {"data": {"editions": [] if asked["offset"] else [row]}})

    def _inventaire(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params
        if request.url.path == "/api/search":
            work = self._by_title("inventaire", query.get("search", ""))
            entity = f"Q{work.number + 1}" if work else ""
            row = {"id": entity, "uri": f"wd:{entity}", "type": "works"}
            return _json(200, {"results": [row] if work else []})
        entities: dict[str, Any] = {}
        for address in query.get_list("uris"):
            if address.startswith("wd:Q9000"):
                labels = {"en": library.work(int(address[8:])).author}
                entities[address] = {"uri": address, "labels": labels}
            else:
                work = library.work(int(address[4:]) - 1)
                claims = {
                    "wdt:P1476": [work.title],
                    "wdt:P50": [f"wd:Q9000{work.number}"],
                }
                labels = {"en": work.title}
                entities[address] = {"uri": address, "labels": labels, "claims": claims}
        return _json(200, {"entities": entities, "redirects": {}})

    def _audible(self, request: httpx.Request) -> httpx.Response:
        path, american = request.url.path, request.url.host == "api.audible.com"
        lookup, last = self._samples["audible_lookup"], path.rsplit("/", 1)[1]
        if last == "products":
            work = self._by_title("audible", request.url.params.get("title", ""))
            found = [self._product(work)] if work and work.audio and american else []
            answer = {**self._samples["audible_search"], "products": found}
            return _json(200, {**answer, "total_results": len(found)})
        work = self._by_asin("audible", last) if american else None
        if work is None:
            groups = lookup["response_groups"]
            return _json(200, {"product": {"asin": last}, "response_groups": groups})
        return _json(200, {**lookup, "product": self._product(work)})

    def _product(self, work: library.Work) -> dict[str, Any]:
        product = copy.deepcopy(self._samples["audible_lookup"]["product"])
        for absent in ("asset_details", "subtitle", "series"):
            product.pop(absent, None)
        released = f"{work.year}-05-04"
        art = f"https://m.media-amazon.com/images/I/00Soak{work.number:06d}._SL500_.jpg"
        product |= {
            "asin": work.asin,
            "title": work.title,
            "authors": [{"asin": f"B0A{work.number:07d}", "name": work.author}],
            "narrators": [{"name": work.narrator}],
            "issue_date": released,
            "release_date": released,
            "publication_datetime": f"{released}T07:00:00Z",
            "publisher_name": work.publisher,
            "runtime_length_min": work.seconds // 60,
            "publisher_summary": f"<p>{work.description}</p>",
            "merchandising_summary": f"<p>{work.description[:80]}</p>",
            "product_images": {"500": art},
        }
        return dict(product)

    def _audnexus(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        work = self._by_asin("audnexus", parts[2])
        if work is None:
            error = {"code": "NOT_FOUND", "message": "Item not available"}
            return _json(404, {"error": error, "statusCode": 404})
        length = {"lengthMs": work.seconds * 1000}
        if parts[-1] == "chapters":
            chapter = {**length, "startOffsetMs": 0, "startOffsetSec": 0}
            answer = {
                "asin": work.asin,
                "brandIntroDurationMs": 0,
                "brandOutroDurationMs": 0,
                "isAccurate": True,
                "region": "us",
                "runtimeLengthMs": work.seconds * 1000,
                "runtimeLengthSec": work.seconds,
                "chapters": [{**chapter, "title": "Chapter 1"}],
            }
            return _json(200, answer)
        book = copy.deepcopy(self._samples["audnexus_book"])
        for absent in ("isbn", "seriesPrimary", "seriesSecondary", "subtitle"):
            book.pop(absent, None)
        book |= {
            "asin": work.asin,
            "title": work.title,
            "authors": [{"asin": f"B0A{work.number:07d}", "name": work.author}],
            "narrators": [{"name": work.narrator}],
            "publisherName": work.publisher,
            "releaseDate": f"{work.year}-05-04T00:00:00.000Z",
            "runtimeLengthMin": work.seconds // 60,
            "summary": f"<p>{work.description}</p>",
            "description": work.description,
            "image": f"https://m.media-amazon.com/images/I/00Soak{work.number:06d}.jpg",
        }
        return _json(200, book)

    def _audiosilo(self, request: httpx.Request) -> httpx.Response:
        path, work = request.url.path, None
        if path.endswith("/lookup"):
            work = self._by_asin("audiosilo", request.url.params.get("asin", ""))
        elif found := re.search(r"/works/work-(\d+)$", path):
            work = library.work(int(found.group(1)))
        if work is None:
            return _json(404, {"error": "not found"})
        number = work.number
        named = {
            "id": f"work-{number}",
            "title": work.title,
            "authors": [{"id": f"a-{number}", "name": work.author}],
        }
        if path.endswith("/lookup"):
            added = {"cover_url": None, "added_at": "2026-07-11T16:49:50+01:00"}
            answer = {"work": {**named, "series": None, **added}}
            return _json(200, {**answer, "recording_id": f"rec-{number}"})
        released = f"{work.year}-05-04"
        sample = copy.deepcopy(self._samples["audiosilo_work"])
        recording = {
            **sample["recordings"][0],
            "id": f"rec-{number}",
            "narrators": [{"id": f"n-{number}", "name": work.narrator}],
            "runtime_min": work.seconds // 60,
            "release_date": released,
            "publisher": work.publisher,
            "asin": [{"region": "us", "asin": work.asin}],
            "purchase_links": [],
            "chapter_count": 0,
            "cover_url": None,
        }
        sample |= {**named, "first_published": released, "series": []}
        return _json(200, {**sample, "recordings": [recording]})

    def _itunes(self, request: httpx.Request) -> httpx.Response:
        work = self._by_title("itunes", request.url.params.get("term", ""))
        if work is None:
            return _json(200, {"resultCount": 0, "results": []})
        rows = self._samples["itunes_search"]["results"]
        row = next(row for row in rows if row["wrapperType"] == "audiobook")
        art = (
            "https://is1-ssl.mzstatic.com/image/thumb/Music221/v4/00/00/00/00000000-"
            f"0000-4000-8000-{work.number:012d}/rm_image.jpg/100x100bb.jpg"
        )
        found = {
            **row,
            "artistName": work.author,
            "collectionName": work.title,
            "collectionCensoredName": work.title,
            "artistId": 100_000_000 + work.number,
            "collectionId": 200_000_000 + work.number,
            "artworkUrl100": art,
            "artworkUrl60": art.replace("100x100", "60x60"),
            "releaseDate": f"{work.year}-05-04T07:00:00Z",
            "description": work.description,
        }
        return _json(200, {"resultCount": 1, "results": [found]})

    def cover(self, address: str, **_: Any) -> RemoteCover:
        """In place of `fetch_remote_cover`, which does not use this transport."""
        at, host = time.time(), httpx.URL(address).host
        failing = self._failing(_COVER_HOSTS[host], at)
        # By host: the source's published limit is for its API, not its covers.
        self._count(host, 1, "failed" if failing else "answered", at)
        found = _COVER_ADDRESS.search(address)
        if failing or found is None:
            raise RemoteCoverError("remote cover unavailable")
        open_library, edition, book, amazon, apple = found.groups()
        if open_library:
            number = int(open_library) - 100_000
        elif book:
            number = int(book) - 1
        else:
            number = int(edition or amazon or apple)
        return RemoteCover(address, "image/jpeg", library.cover(number, source=True))


_ENGLISH = {"code2": "en", "code3": "eng"}
_ANSWERS: dict[str, Callable[[Sources, httpx.Request], httpx.Response]] = {
    "open_library": Sources._open_library,
    "google_books": Sources._google_books,
    "hardcover": Sources._hardcover,
    "inventaire": Sources._inventaire,
    "audible": Sources._audible,
    "audnexus": Sources._audnexus,
    "audiosilo": Sources._audiosilo,
    "itunes": Sources._itunes,
}
