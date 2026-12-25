"""A description's formatted copy and the one an alternative carries (#1995).

The copy is Mechanical Librarian's own serialisation of what a description's
markup shows, from a closed set of tags with no attributes (ADR-0107). Each
invariant below is checked over a synthetic corpus of benign and hostile
markup and over generated markup.
"""

from __future__ import annotations

import random
import re
from html.parser import HTMLParser

import pytest

from mechanical_librarian.adapters.providers.visible_text import (
    MAX_FORMATTED_DEPTH,
    read_description,
    visible_description,
)
from mechanical_librarian.domain.description_formatting import chosen_formatted
from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    _well_nested,
    cut_formatted_description,
    formatted_description_text,
    validate_formatted_description,
)
from mechanical_librarian.domain.metadata_report import MAX_DESCRIPTION_CHARACTERS

_WRITTEN = frozenset({"p", "br", "ul", "ol", "li", "b", "strong", "i", "em", "del"})
_INLINE = frozenset({"b", "strong", "i", "em", "del"})
_TAG = re.compile(r"<[^>]*>")

CORPUS = (
    "<p>A <b>bold</b> one.</p><p>Two &amp; three</p><ul><li>a</li><li>b</li></ul>",
    "<p>One<br>two<br/>three</p>",
    "<p>Fish &amp; chips &lt;3</p>",
    '<p>He said "yes" &quot;twice&quot;.</p>',
    "<ol><li>First</li><li>Second <em>point</em></li></ol>",
    "<ul><li>Outer<ul><li>Inner</li></ul></li></ul>",
    "<b><p>A paragraph in bold</p></b>",
    "<p>a<p>nested</p>b</p>",
    "a<div><p>b</p>c</div>d",
    "<div>Plain division</div><h2>Heading</h2><p>Body</p>",
    "<s>gone</s> and <strike>gone too</strike>",
    '<a href="https://example.org/">a link</a> stays as words',
    "<u>underlined</u> <span style='color:red'>styled</span> <font>old</font>",
    "<p>One</p>\n\n<p>Two</p>\n",
    "<p>Line one\nline two</p>",
    "<p> spaced text </p>",
    "<!-- note --><p>After a comment</p>",
    "<p></p>a<p>  </p>b<b></b>c",
    "<li>orphan item</li> text",
    "<ul> <li>a</li> <br> <li>b</li> </ul>",
    "text<hr>more",
    "<table><tr><td>cell</td><td>other</td></tr></table>",
    "<p>2 &lt; 3 and 3 &gt; 2</p>",
    "<p>café — résumé</p>",
)
HOSTILE = (
    '<a onclick="steal()">click</a>',
    '<img src=x onerror="alert(1)">Hi',
    "<script>alert(1)</script>words",
    "<p>unclosed",
    "<b><i>crossed</b></i>",
    "<p onmouseover=x>text</p>",
)


def _service_forms(copy: str) -> tuple[str, ...]:
    """Forms Audiobookshelf may store a copy in: a void tag closed, quotes
    escaped, and the copy itself."""
    return (copy, copy.replace("<br>", "<br />"), copy.replace('"', "&quot;"))


class _Nesting(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.depth = 0
        self.valid = True
        self.attributes = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.attributes += len(attrs)
        parent = self.stack[-1] if self.stack else ""
        allowed = (
            tag == "li"
            if parent in {"ul", "ol"}
            else tag in _INLINE | {"br"}
            if parent in _INLINE | {"p"}
            else tag in _WRITTEN - {"li"}
        )
        self.valid = self.valid and tag in _WRITTEN and allowed
        if tag != "br":
            self.stack.append(tag)
            self.depth = max(self.depth, len(self.stack))

    def handle_endtag(self, tag: str) -> None:
        self.valid = self.valid and bool(self.stack) and self.stack.pop() == tag

    def handle_data(self, data: str) -> None:
        if self.stack and self.stack[-1] in {"ul", "ol"} and data.strip():
            self.valid = False


def _assert_copy_invariants(value: str) -> None:
    plain, _, copy, _ = read_description(value)
    if copy is None:
        return
    assert type(plain) is str
    # It shows exactly the visible text, which stays the only value compared,
    # and the domain reads it the same way when a holder admits it.
    assert visible_description(copy) == plain
    assert formatted_description_text(copy) == plain
    # It reads as itself again, also in each form the service stores it in.
    for form in _service_forms(copy):
        assert read_description(form)[:3] == (plain, True, copy)
    # Only bare tags of the closed set, validly nested, never too deep.
    assert {tag.strip("</>") for tag in _TAG.findall(copy)} <= _WRITTEN
    nesting = _Nesting()
    nesting.feed(copy)
    nesting.close()
    assert nesting.valid and not nesting.stack and nesting.attributes == 0
    assert nesting.depth <= MAX_FORMATTED_DEPTH
    # Text is escaped: nothing but a tag of the set uses a bracket, and an
    # ampersand only starts the three references escaping writes.
    bare = _TAG.sub("", copy)
    assert "<" not in bare and ">" not in bare
    assert not re.search(r"&(?!amp;|lt;|gt;)", bare)
    assert validate_formatted_description(copy, "copy", MAX_DESCRIPTION_CHARACTERS) == (
        copy
    )


@pytest.mark.parametrize("value", CORPUS + HOSTILE)
def test_every_copy_meets_its_invariants(value: str) -> None:
    _assert_copy_invariants(value)


def test_generated_markup_meets_the_copy_invariants() -> None:
    generator = random.Random(1995)
    tags = (*sorted(_WRITTEN - {"br"}), "div", "h3", "s", "a", "u", "span", "q")
    texts = ("word", " ", "\n", "a & b", "2 < 3", '"quoted"', "x y", "")

    def fragment(depth: int) -> str:
        parts = []
        for _ in range(generator.randint(1, 3)):
            choice = generator.random()
            if choice < 0.4 or depth > 5:
                parts.append(
                    generator.choice(texts).replace("&", "&amp;").replace("<", "&lt;")
                )
            elif choice < 0.5:
                parts.append(generator.choice(("<br>", "<br/>", "<hr>")))
            else:
                tag = generator.choice(tags)
                attribute = ' title="t"' if generator.random() < 0.1 else ""
                parts.append(f"<{tag}{attribute}>{fragment(depth + 1)}</{tag}>")
        return "".join(parts)

    copies = 0
    for _ in range(2_000):
        value = fragment(0)
        _assert_copy_invariants(value)
        copies += read_description(value)[2] is not None
    # The corpus exercises copies, not only refusals.
    assert copies > 500


@pytest.mark.parametrize(
    ("value", "plain", "copy", "lossless"),
    (
        (
            "<p>A <b>bold</b> one.</p><p>Two &amp; three</p><ul><li>a</li></ul>",
            "A bold one. • Two & three • a",
            "<p>A <b>bold</b> one.</p><p>Two &amp; three</p><ul><li>a</li></ul>",
            True,
        ),
        # A raw line break in text is a break, as the renderer reads it.
        (
            "<p>Line one\nline two</p>",
            "Line one • line two",
            "<p>Line one<br>line two</p>",
            True,
        ),
        # Mapped and dropped tags keep their words; nothing is an attribute.
        ("<s>gone</s>", "gone", "<del>gone</del>", False),
        (
            "<h2>Head</h2><div>Body</div>",
            "Head • Body",
            "<p>Head</p><p>Body</p>",
            False,
        ),
        (
            '<p>See <a href="https://example.org/">this</a>.</p>',
            "See this.",
            "<p>See this.</p>",
            False,
        ),
        ('<p class="lead">Lead</p>', "Lead", "<p>Lead</p>", False),
        # A paragraph in bold keeps the paragraph; a dropped block keeps its line.
        (
            "<b><p>Bold paragraph</p></b>",
            "Bold paragraph",
            "<p>Bold paragraph</p>",
            False,
        ),
        ("a<div><p>b</p>c</div>d", "a • b • c • d", "a<p>b</p>c<br>d", False),
        # Empty elements are dropped.
        ("<p>a</p><p></p><p>b<b></b></p>", "a • b", "<p>a</p><p>b</p>", False),
        # A dropped element keeps the break or the space it stood for.
        pytest.param("a<p></p>b", "a • b", "a<br>b", False, id="empty_paragraph"),
        pytest.param(
            "<p>a</p><p><br></p><p>b</p>",
            "a • b",
            "<p>a</p><p>b</p>",
            False,
            id="paragraph_of_one_break",
        ),
        pytest.param(
            "a<b> </b><i>b</i>", "a b", "a <i>b</i>", False, id="space_in_bold"
        ),
        pytest.param(
            "<ul><li>a</li><li> </li></ul>",
            "a",
            "<ul><li>a</li></ul>",
            False,
            id="blank_list_item",
        ),
        # One boundary is one break, however many ways the markup states it.
        pytest.param(
            "<p>a<br>\nb</p>", "a • b", "<p>a<br>b</p>", True, id="break_then_line"
        ),
        pytest.param("<p>a</p><hr>b", "a • b", "<p>a</p>b", False, id="paragraph_rule"),
        # Space between a list's items is layout, not text.
        pytest.param(
            "<ul>\n  <li>a</li>\n  <li>b</li>\n</ul>",
            "a • b",
            "<ul><li>a</li><li>b</li></ul>",
            True,
            id="indented_list",
        ),
        # A self-closed element is opened and closed.
        pytest.param("a<p/>b", "a • b", "a<br>b", False, id="self_closed_paragraph"),
        # The deepest nesting a copy may have.
        pytest.param(
            "<b>" * MAX_FORMATTED_DEPTH + "a" + "</b>" * MAX_FORMATTED_DEPTH,
            "a",
            "<b>" * MAX_FORMATTED_DEPTH + "a" + "</b>" * MAX_FORMATTED_DEPTH,
            True,
            id="deepest_nesting",
        ),
    ),
)
def test_a_copy_is_our_own_serialisation(
    value: str, plain: str, copy: str, lossless: bool
) -> None:
    assert read_description(value) == (plain, True, copy, lossless)


@pytest.mark.parametrize(
    "value",
    (
        # The renderer's refusals still refuse; nothing is copied from them.
        *HOSTILE,
        # Plain text, or markup that keeps no tag once read, has no copy.
        "Fish &amp; chips",
        "<span>Only a span</span>",
        # Text directly in a list can't be nested validly.
        "<ul>loose<li>item</li></ul>",
        # Nesting deeper than the bound.
        "<i>" * (MAX_FORMATTED_DEPTH + 1) + "deep" + "</i>" * (MAX_FORMATTED_DEPTH + 1),
        # Markup nested deeper than the bound, though its kept tags are not.
        pytest.param(
            "<span>" * MAX_FORMATTED_DEPTH
            + "<b>deep</b>"
            + "</span>" * MAX_FORMATTED_DEPTH,
            id="deep_in_dropped_tags",
        ),
        # Text that shows nothing once decoded.
        pytest.param("&nbsp;", id="shows_nothing"),
        # A copy over the bound is dropped, never cut: each `&` grows to `&amp;`.
        "<p>" + "&" * (MAX_DESCRIPTION_CHARACTERS // 2) + "</p>",
        # A copy failing the description checks once its tags are removed.
        "<p>/home/<b>someone</b>/library</p>",
    ),
)
def test_no_copy_where_one_cannot_meet_its_rules(value: str) -> None:
    assert read_description(value)[2] is None
    # Nor does a copy that is not there keep every piece of the markup.
    assert read_description(value)[3] is False


@pytest.mark.parametrize(
    "value",
    (
        pytest.param("<p>Two < three.</p>", id="bare_bracket"),
        pytest.param("<p>Two</p> <", id="unended_tag"),
    ),
)
def test_markup_the_renderer_cannot_read_whole_is_refused(value: str) -> None:
    assert read_description(value) == (None, True, None, False)


def test_the_visible_text_never_changes() -> None:
    # The plain reading is the one `visible_description` gives, byte for byte.
    for value in CORPUS:
        assert read_description(value)[0] == visible_description(value)


@pytest.mark.parametrize(
    "value",
    (
        "no tag at all",
        "<p>A <a>link</a></p>",
        '<p class="x">attribute</p>',
        "<p>unescaped < bracket</p>",
        "<P>upper</P>",
    ),
)
def test_a_stored_copy_carries_only_bare_tags_of_the_set(value: str) -> None:
    with pytest.raises(EvidenceValueError):
        validate_formatted_description(value, "copy", MAX_DESCRIPTION_CHARACTERS)


@pytest.mark.parametrize(
    ("copies", "chosen"),
    (
        ((), None),
        ((None, None), None),
        (("<p>A</p>",), "<p>A</p>"),
        (("<p>A</p>", None, "<p>A</p>"), "<p>A</p>"),
        # Two different copies behind the same words: plain only.
        (("<p>A</p>", "<p><b>A</b></p>"), None),
    ),
)
def test_an_alternative_carries_a_copy_only_when_its_claims_agree(
    copies: tuple[str | None, ...], chosen: str | None
) -> None:
    assert chosen_formatted(copies) == chosen


def test_a_copy_beside_other_words_is_refused_where_it_is_held() -> None:
    # A copy is admitted only beside the visible text it reads as, so a
    # stored report or plan holding another description's copy is refused
    # when it is read, not later at a write (#1995).
    from mechanical_librarian.domain.metadata_report import (
        ClaimKind,
        ClaimScope,
        FieldState,
        ProviderClaim,
        ReportValueError,
        TargetDestination,
        TargetField,
        TargetFieldState,
    )

    def target(formatted: str) -> TargetField:
        return TargetField(
            TargetDestination.DESCRIPTION,
            TargetFieldState.VALUE,
            "Expected • words & more",
            formatted=formatted,
        )

    def claim(formatted: str) -> ProviderClaim:
        return ProviderClaim(
            "provider_" + "0" * 64,
            ClaimKind.DESCRIPTION,
            "Expected • words & more",
            FieldState.VALID,
            ClaimScope.WORK,
            "not_applicable",
            formatted=formatted,
        )

    for holder in (target, claim):
        assert holder("<p>Expected</p><p><b>words</b> &amp; more</p>")
        for other in ("<p>Other</p>", "<p>Expected words &amp; more</p>"):
            with pytest.raises(ReportValueError):
                holder(other)


@pytest.mark.parametrize(
    "copy",
    (
        "<p><b>Words.</p></b>",
        "<b>Words.</p>",
        "</b>Words.<b>",
        "<p>Words.",
        "<ul>Words.</ul>",
        "<ul><li>Words.</li> </ul>",
        "<li>Words.</li>",
        "<p><p>Words.</p></p>",
        "<b><p>Words.</p></b>",
        "<p><ul><li>Words.</li></ul></p>",
        "<p></p>Words.",
        "<p> </p>Words.",
        "Words.<br></br>",
        "<ul><br><li>Words.</li></ul>",
        "<b>" * 33 + "Words." + "</b>" * 33,
    ),
)
def test_a_copy_that_does_not_nest_as_a_copy_is_refused(copy: str) -> None:
    # Only bare tags of the set is not enough: a copy also nests as the
    # serialiser writes one, so a stored report or plan can't hold a copy
    # the reader would refuse (#1995).
    with pytest.raises(EvidenceValueError):
        validate_formatted_description(copy, "copy", MAX_DESCRIPTION_CHARACTERS)


@pytest.mark.parametrize(
    "copy",
    (
        f"<p>Words &#{'1' * 5_000};</p>",
        # Removing the inline tag joins the digits, as reading the text does.
        f"<p>Words &#{'1' * 3_000}<b>{'1' * 3_000}</b>;</p>",
    ),
    ids=("whole", "split_by_a_tag"),
)
def test_a_copy_holding_a_reference_that_cannot_be_decoded_is_refused(
    copy: str,
) -> None:
    # Python reads no decimal number this long, so the copy has no visible
    # text to compare; the reader writes no such copy (#2495).
    from mechanical_librarian.domain.metadata_report import (
        ReportValueError,
        TargetDestination,
        TargetField,
        TargetFieldState,
    )

    with pytest.raises(EvidenceValueError, match="copy is not a formatted copy"):
        validate_formatted_description(copy, "copy", MAX_DESCRIPTION_CHARACTERS)
    with pytest.raises(ReportValueError):
        TargetField(
            TargetDestination.DESCRIPTION,
            TargetFieldState.VALUE,
            "Words",
            formatted=copy,
        )


def test_the_deepest_copy_the_serialiser_writes_is_admitted() -> None:
    copy = "<b>" * MAX_FORMATTED_DEPTH + "Words." + "</b>" * MAX_FORMATTED_DEPTH
    assert validate_formatted_description(copy, "copy", MAX_DESCRIPTION_CHARACTERS)


def _copies() -> list[str]:
    """Every copy the corpus reads to, and one long copy of each shape."""
    copies = [copy for value in CORPUS if (copy := read_description(value)[2])]
    long = (
        "<p>Fish &amp; chips. " + "<b>Bold words</b> and plain words. " * 20 + "</p>"
        "<ul><li>2 &lt; 3 &gt; 1</li><li>Two <em>items</em></li></ul>"
        "<ol><li>Outer<ul><li>Inner <strong>deep</strong></li></ul></li></ol>"
        "<p>Line<br>break &amp; end</p>"
    )
    assert read_description(long)[2] == long
    return [*copies, long]


def _letters(text: str) -> str:
    return re.sub(r"[\s•]", "", text)


def test_a_cut_copy_stays_a_well_nested_copy_within_its_bound() -> None:
    """Activity cuts a copy as a copy (#2003): whole tags, whole references,
    no empty element, `…` inside the last element open, within the bound."""
    for copy in _copies():
        assert cut_formatted_description(copy, len(copy)) == copy
        for limit in range(1, len(copy)):
            cut = cut_formatted_description(copy, limit)
            assert len(cut) <= limit
            assert cut == "…" or _well_nested(cut), (copy, limit, cut)
            assert re.sub(r"(</[a-z]+>)+$", "", cut).endswith("…")
            assert not re.search(r"&(?!amp;|lt;|gt;)", cut), cut
            assert {tag.strip("</>") for tag in _TAG.findall(cut)} <= _WRITTEN
            # It reads as the start of the copy's own text.
            assert _letters(formatted_description_text(copy)).startswith(
                _letters(formatted_description_text(cut).removesuffix("…"))
            )


def test_a_cut_at_activity_bound_keeps_the_copy_whole_when_it_fits() -> None:
    copy = "<p>A <b>bold</b> one.</p>"
    assert cut_formatted_description(copy, 512) == copy
    long = "<p>" + "word " * 200 + "<b>late</b></p>"
    cut = cut_formatted_description(long.replace(" <b>", "<b>"), 512)
    assert len(cut) <= 512 and cut.endswith("…</p>") and "<b>" not in cut


def test_a_naive_cut_breaks_the_copy() -> None:
    """Negative control: cutting a copy as text, as a plain value is cut,
    splits tags and references and leaves elements open."""
    broken = 0
    for copy in _copies():
        for limit in range(2, len(copy)):
            naive = copy[: limit - 1].rstrip() + "…"
            broken += not _well_nested(naive)
    assert broken > 100
    assert cut_formatted_description("<p>Fish &amp; chips</p>", 13) == "<p>Fish…</p>"
