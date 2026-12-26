"""An empty ebook ISBN the file states, read from real EPUB bytes (#2253).

These cases run the package, opening and rear readers and the inspector's
claim mapping before the election, so they catch what the labels the readers
give (or do not give) mean for ADR-0080's amendment conditions. The second
review of #2443 found that a back-of-book copyright page, a CIP form word
such as ``(pbk.)`` and an audiobook mention all reached the election as
unlabelled, and that a placeholder ISBN passed every condition.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from mechanical_librarian.adapters.evidence_extractors.isolated_epub import (
    IsolatedEpubInspector,
)
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.application.configuration import MediaMountConfiguration
from mechanical_librarian.application.metadata_report import (
    provider_isbn_applicability,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    ProviderCandidate,
    ProviderObservation,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.epub_packages import _opening_epub, _opening_package, _xhtml
from tests.support.proposal_evidence import _claim, _fields, _report, _result

H = "9780306406157"
H_PAGE = "978-0-306-40615-7"
E = "9780140328721"
E_PAGE = "978-0-140-32872-1"
FILE_REASONS = {("file_stated_isbn",), ("file_page_isbn",)}
_REAR = "<p>Copyright © 2016 Mick Herron. All rights reserved.</p>"
_UUID = '<dc:identifier id="pub-id">urn:uuid:00000000-0000-4000-8000-000000000007</dc:identifier>'


def _epub(package_isbns: tuple[str, ...], *, front: str = "", back: str = "") -> bytes:
    chapters = 12
    package = (
        _opening_package(
            items=(
                ("title", "title.xhtml", "application/xhtml+xml", ""),
                ("copyright", "copyright.xhtml", "application/xhtml+xml", ""),
                *(
                    (f"c{index}", f"c{index}.xhtml", "application/xhtml+xml", "")
                    for index in range(chapters)
                ),
                ("back", "back.xhtml", "application/xhtml+xml", ""),
            ),
            spine=(
                "title",
                "copyright",
                *(f"c{index}" for index in range(chapters)),
                "back",
            ),
        )
        .decode()
        .replace(
            _UUID,
            _UUID
            + "".join(
                f"<dc:identifier>urn:isbn:{value}</dc:identifier>"
                for value in package_isbns
            ),
        )
        .replace("Fixture Registry Title", "Real Tigers")
        .replace("<dc:language>", "<dc:creator>Mick Herron</dc:creator><dc:language>")
        .encode()
    )
    prose = "<p>" + "It was a dark night in Slough House. " * 40 + "</p>"
    return _opening_epub(
        package=package,
        entries=(
            (
                "EPUB/title.xhtml",
                _xhtml("<h1>Real Tigers</h1><p>Mick Herron</p>"),
                zipfile.ZIP_DEFLATED,
            ),
            (
                "EPUB/copyright.xhtml",
                _xhtml("<p>Copyright © 2016 Mick Herron.</p>" + front),
                zipfile.ZIP_DEFLATED,
            ),
            *(
                (
                    f"EPUB/c{index}.xhtml",
                    _xhtml(f"<h1>Chapter {index + 1}</h1>{prose}"),
                    zipfile.ZIP_DEFLATED,
                )
                for index in range(chapters)
            ),
            ("EPUB/back.xhtml", _xhtml(back), zipfile.ZIP_DEFLATED),
        ),
    )


def _claims(root: Path, payload: bytes) -> tuple[LocalClaim, ...]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "book.epub").write_bytes(payload)
    inspection = IsolatedEpubInspector(CoverArtifactStore(root / "artifacts")).inspect(
        MediaMountConfiguration("books", str(root), "/library", True),
        "book.epub",
        len(payload) + 1,
    )
    return inspection.claims


def _record(isbn: str, claims: tuple[LocalClaim, ...]) -> ProviderObservation:
    """A same-book record found by ``isbn``; it borrows the file's label."""
    return ProviderObservation(
        "catalogue",
        ProviderStatus.CANDIDATES,
        (),
        (
            ProviderCandidate(
                "edition-1",
                "catalogue-work",
                (
                    _claim(
                        "catalogue",
                        "edition-1",
                        ClaimKind.TITLE,
                        "Real Tigers",
                        scope=ClaimScope.WORK,
                    ),
                    _claim(
                        "catalogue",
                        "edition-1",
                        ClaimKind.CREATOR,
                        "Mick Herron",
                        scope=ClaimScope.WORK,
                        role="author",
                    ),
                    _claim(
                        "catalogue",
                        "edition-1",
                        ClaimKind.ISBN,
                        isbn,
                        scope=ClaimScope.EDITION,
                        applicability=provider_isbn_applicability(isbn, claims),
                    ),
                ),
            ),
        ),
    )


def _reasons(
    root: Path, payload: bytes, *, record: str | None = None
) -> tuple[str, ...]:
    claims = _claims(root, payload)
    report = _report(
        title="Real Tigers",
        fields=_fields(
            "Real Tigers",
            authors=TargetField(
                TargetDestination.AUTHORS, TargetFieldState.VALUE, ("Mick Herron",)
            ),
            isbn=TargetField(TargetDestination.ISBN, TargetFieldState.MISSING),
        ),
        local_claims=claims,
        providers=(_record(record, claims),) if record else (),
    )
    return _result(evaluate_report(report), TargetDestination.ISBN).reasons


@pytest.mark.parametrize("record", [None, H], ids=["page", "source"])
def test_the_file_isbn_read_from_real_epub_bytes_is_elected(
    tmp_path: Path, record: str | None
) -> None:
    payload = _epub((H,), front=f"<p>ISBN {H_PAGE}</p>")

    assert _reasons(tmp_path, payload, record=record) == (
        ("file_page_isbn",) if record is None else ("file_stated_isbn",)
    )


@pytest.mark.parametrize(
    "front",
    [
        f"<p>ISBN {H_PAGE} (ebook)</p>",
        f"<p>ISBN {H_PAGE}</p><p>Printed in Great Britain on acid-free paper.</p>",
    ],
    ids=["ebook_label", "printing_notice"],
)
def test_an_ebook_label_or_a_printing_notice_keeps_the_election(
    tmp_path: Path, front: str
) -> None:
    assert _reasons(tmp_path, _epub((H,), front=front)) == ("file_page_isbn",)


@pytest.mark.parametrize(
    ("front", "back"),
    [
        ("", f"<p>Hardcover ISBN: {H_PAGE}</p><p>eBook ISBN: {E_PAGE}</p>"),
        (f"<p>ISBN {H_PAGE}</p>", f"<p>Hardcover ISBN: {H_PAGE}</p>"),
        (f"<p>ISBN {H_PAGE}</p>", f"<p>eBook ISBN: {E_PAGE}</p>"),
        (f"<p>ISBN {H_PAGE}</p>", f"<p>Hardcover</p><p>ISBN {H_PAGE}</p>"),
        (
            f"<p>ISBN {H_PAGE}</p>",
            "<p>Hardcover edition first published in Great Britain in 2016 by"
            f" a small and careful publisher of fine books</p><p>ISBN {H_PAGE}</p>",
        ),
        (f"<p>ISBN {H_PAGE}</p>", f"<p>ISBN {E_PAGE}</p>"),
    ],
    ids=[
        "rear_labels_both",
        "rear_labels_it_hardcover",
        "rear_names_another",
        "rear_label_on_the_line_before",
        "rear_label_early_on_a_long_line_before",
        "rear_bare_other_isbn",
    ],
)
@pytest.mark.parametrize("record", [None, H], ids=["page", "source"])
def test_an_isbn_stated_at_the_back_of_the_book_stops_the_election(
    tmp_path: Path, front: str, back: str, record: str | None
) -> None:
    # The back of the book is read without telling which edition a label
    # names, so a labelled ISBN there, or another ISBN, stops the election.
    claims = _claims(tmp_path / "read", _epub((H,), front=front, back=_REAR + back))
    assert any(claim.rear_provenance is not None for claim in claims)

    payload = _epub((H,), front=front, back=_REAR + back)
    assert _reasons(tmp_path, payload, record=record) not in FILE_REASONS


@pytest.mark.parametrize("record", [None, H], ids=["page", "source"])
def test_the_same_bare_isbn_at_the_back_keeps_the_election(
    tmp_path: Path, record: str | None
) -> None:
    payload = _epub(
        (H,), front=f"<p>ISBN {H_PAGE}</p>", back=f"{_REAR}<p>ISBN {H_PAGE}</p>"
    )

    assert _reasons(tmp_path, payload, record=record) == (
        ("file_page_isbn",) if record is None else ("file_stated_isbn",)
    )


@pytest.mark.parametrize(
    "notice",
    [
        "No part of this publication may be reproduced, stored in a retrieval"
        " system, or transmitted, in any form or by any means, electronic,"
        " mechanical, photocopying, recording or otherwise, without the prior"
        " permission of the publisher.",
        "No part of this book may be reproduced in any form or by any electronic"
        " or mechanical means without permission in writing from the publisher.",
        "The scanning, uploading, and electronic sharing of any part of this"
        " book without permission is unlawful piracy. Please purchase only"
        " authorized electronic editions.",
        "No part may be reproduced by any means, digital, electronic or"
        " mechanical, without permission.",
        "Thank you for buying only an authorized electronic edition.",
    ],
    ids=["comma_list", "or_list", "electronic_sharing", "digital_list", "buy_only"],
)
@pytest.mark.parametrize("record", [None, H], ids=["page", "source"])
def test_a_rights_notice_above_the_same_isbn_at_the_back_keeps_the_election(
    tmp_path: Path, notice: str, record: str | None
) -> None:
    # "Electronic" in a reproduction notice names no edition (#2525).
    back = f"{_REAR}<p>{notice}</p><p>ISBN {H_PAGE}</p>"
    claims = _claims(
        tmp_path / "read", _epub((H,), front=f"<p>ISBN {H_PAGE}</p>", back=back)
    )
    assert any(claim.rear_provenance is not None for claim in claims)

    payload = _epub((H,), front=f"<p>ISBN {H_PAGE}</p>", back=back)
    assert _reasons(tmp_path, payload, record=record) == (
        ("file_page_isbn",) if record is None else ("file_stated_isbn",)
    )


@pytest.mark.parametrize(
    "back",
    [
        f"<p>Electronic edition ISBN {E_PAGE}</p>",
        f"<p>Digital edition published 2016</p><p>ISBN {H_PAGE}</p>",
        f"<p>No part may be reproduced by electronic means. Hardcover</p><p>ISBN {H_PAGE}</p>",
        f"<p>Electronic/digital edition ISBN {H_PAGE}</p>",
        f"<p>ISBN {H_PAGE} (electronic or digital)</p>",
        f"<p>Authorized electronic edition ISBN {H_PAGE}</p>",
        f"<p>The only authorized electronic edition ISBN {H_PAGE}</p>",
        "<p>Also available in print, electronic, and digital editions</p>"
        f"<p>ISBN {H_PAGE}</p>",
    ],
    ids=[
        "electronic_edition",
        "digital_edition_line_before",
        "notice_then_form",
        "ebook_words_joined",
        "ebook_words_in_brackets",
        "authorized_electronic_edition",
        "only_authorized_electronic_edition",
        "other_editions_line_before",
    ],
)
def test_a_format_named_beside_a_rights_notice_still_stops_the_election(
    tmp_path: Path, back: str
) -> None:
    payload = _epub((H,), front=f"<p>ISBN {H_PAGE}</p>", back=_REAR + back)
    assert _reasons(tmp_path, payload) not in FILE_REASONS


@pytest.mark.parametrize(
    "form",
    [
        "(pbk.)",
        "(hbk.)",
        "(cloth)",
        "(softcover)",
        "(large print)",
        "(library binding)",
        "(mass market)",
        "(alk. paper)",
        "(print)",
        "(paper)",
        "(audio)",
        "(audiobook)",
        "(audio CD)",
        "(Kindle)",
        "(MP3)",
    ],
)
@pytest.mark.parametrize("record", [None, H], ids=["page", "source"])
def test_an_isbn_the_page_gives_another_form_is_not_elected(
    tmp_path: Path, form: str, record: str | None
) -> None:
    payload = _epub((H,), front=f"<p>ISBN {H_PAGE} {form}</p>")

    assert _reasons(tmp_path, payload, record=record) not in FILE_REASONS


@pytest.mark.parametrize(
    ("form", "label"),
    [("(pbk.)", "paperback"), ("(cloth)", "hardcover"), ("(print)", "print")],
)
def test_a_print_form_word_labels_the_isbn_print(
    tmp_path: Path, form: str, label: str
) -> None:
    claims = _claims(tmp_path, _epub((), front=f"<p>ISBN {H_PAGE} {form}</p>"))

    (claim,) = (claim for claim in claims if claim.kind is ClaimKind.ISBN)
    assert (claim.applicability, claim.applicability_basis) == ("print", label)


@pytest.mark.parametrize("record", [None, H], ids=["page", "source"])
def test_an_isbn_the_page_says_is_the_audiobooks_is_not_elected(
    tmp_path: Path, record: str | None
) -> None:
    payload = _epub((H,), front=f"<p>Also available as an audiobook, ISBN {H_PAGE}</p>")

    assert _reasons(tmp_path, payload, record=record) not in FILE_REASONS


@pytest.mark.parametrize(
    ("package", "page"),
    [
        ("0000000000", "ISBN 0000000000"),
        ("1111111111", "ISBN 1-111-11111-1"),
        ("123456789X", "ISBN 123456789X"),
        ("9780000000002", "ISBN 978-0-00-000000-2"),
        ("0000000000000", "ISBN 000-0-00-000000-0"),
    ],
)
def test_a_placeholder_isbn_is_never_elected(
    tmp_path: Path, package: str, page: str
) -> None:
    payload = _epub((package,), front=f"<p>{page}</p>")

    assert _reasons(tmp_path, payload) not in FILE_REASONS
