"""Closed task projection, bounds and output refusal without model transport."""

import json

import pytest
from pydantic import ValidationError

from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewerError,
    ContainedReviewRequest,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    DescriptionAdviceOutput,
    DescriptionAdviceSettings,
    DescriptionPreferences,
    adds_unsourced_address,
    automatic_description_floor_met,
    description_document,
)
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.level_answers import SYNOPSIS, _refused, _report, _synopsis


def test_populated_target_projects_only_provider_descriptions() -> None:
    report, *_ = _automatic_no_change_inputs("description_preserved")
    value = DescriptionAdviceInput.from_report(report, DescriptionPreferences())
    document = description_document(value.model_dump())
    assert set(json.loads(document)) == {"descriptions", "preferences"}
    assert value.descriptions
    assert report.target.item not in document
    assert report.report_id not in document
    assert report.file.identity not in document
    assert report.file.content_digest not in document
    assert "sources" not in json.loads(document)
    request = ContainedReviewRequest(
        DESCRIPTION_INSTRUCTION, document, DESCRIPTION_OUTPUT_SCHEMA
    )
    changed = value.model_copy(
        update={"descriptions": ("A changed provider description.",)}
    )
    assert (
        request.digest
        != ContainedReviewRequest(
            DESCRIPTION_INSTRUCTION,
            description_document(changed.model_dump()),
            DESCRIPTION_OUTPUT_SCHEMA,
        ).digest
    )


def test_cleanup_defaults_do_not_enable_automatic_application() -> None:
    settings = DescriptionAdviceSettings()
    assert settings.cleanup().model_dump() == {
        "remove_marketing": True,
        "remove_sales_boasts": True,
        "remove_praise": True,
    }
    assert settings.automatic_application is False


@pytest.mark.parametrize(
    "descriptions",
    [
        ("same", "same"),
        ("z", "a"),
        (),
        ("x" * 16_385,),
        tuple(str(n) for n in range(257)),
    ],
)
def test_noncanonical_or_oversized_alternatives_refused(
    descriptions: tuple[str, ...],
) -> None:
    with pytest.raises(ValidationError):
        DescriptionAdviceInput(
            descriptions=descriptions, preferences=DescriptionPreferences()
        )


def test_composition_overflow_is_refused_without_truncation() -> None:
    value = DescriptionAdviceInput(
        descriptions=tuple(sorted(f"{n:03d}" + "x" * 16_380 for n in range(256))),
        preferences=DescriptionPreferences(),
    )
    with pytest.raises(ContainedReviewerError):
        ContainedReviewRequest(
            DESCRIPTION_INSTRUCTION,
            description_document(value.model_dump()),
            DESCRIPTION_OUTPUT_SCHEMA,
        )


@pytest.mark.parametrize(
    "output",
    [
        {"description": "valid", "disposition": "ready", "confidence": 1},
        {"description": "valid", "disposition": "approved"},
        {"description": " ", "disposition": "ready"},
        {"description": "x" * 16_385, "disposition": "ready"},
    ],
)
def test_output_is_exactly_bounded_description_and_disposition(
    output: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        DescriptionAdviceOutput.model_validate(output)


@pytest.mark.parametrize(
    ("text", "met"),
    [
        ("A synthetic reader explores an old library.", True),
        ("n/a", False),
        ('"A triumph." \u2014 Critic', False),
        ("A story that ends...", False),
        ("A story that ends\u2026", False),
        ("<p>A story.</p>", False),
        ("A story\x00 with a control character.", False),
        ("", False),
        ("\u200b", False),
        ("\u2060", False),
        ("\ufeff", False),
        ("\u00ad", False),
        ("\u3164", False),
        ("\u2800", False),
        ("&#8203;", False),
        ("&nbsp;", False),
        ("\u200bA\u200b", True),
        ("&amp;", True),
        ("A story. &#" + "1" * 5000 + ";", False),
    ],
    ids=[
        "plain",
        "placeholder",
        "praise",
        "cutoff",
        "ellipsis_cutoff",
        "markup",
        "invalid_canonical",
        "empty",
        "zero_width_space",
        "word_joiner",
        "byte_order_mark",
        "soft_hyphen",
        "hangul_filler",
        "braille_blank",
        "zero_width_space_reference",
        "no_break_space_reference",
        "one_visible_character",
        "one_visible_reference",
        "unreadable_reference",
    ],
)
def test_automatic_description_floor(text: str, met: bool) -> None:
    assert automatic_description_floor_met(text) is met


def test_description_advice_never_reads_a_level_admitted_synopsis() -> None:
    """S7, test 23: description advice reads live evidence only. A refused
    answer's synopsis the wider levels offer in review never reaches the
    reviewer's input, whatever the configured level."""
    report = _report(_refused(_synopsis()))
    # Its only description is the refused one, so there is nothing to advise on.
    with pytest.raises(ValidationError, match="at least 1 item"):
        DescriptionAdviceInput.from_report(report, DescriptionPreferences())
    for level in WorkIdentityLevel:
        offered = {
            alternative.value.value
            for result in evaluate_report(report, work_identity_level=level).results
            if result.destination is TargetDestination.DESCRIPTION
            for alternative in result.alternatives
        }
        assert (SYNOPSIS in offered) is (level is not WorkIdentityLevel.IDENTIFIER)


_SOURCES = (
    "A story set in Paris. More at https://example.com/book (the publisher).",
    "\u0909\u0926\u093e\u0939\u0930\u0923.\u092d\u093e\u0930\u0924",
    "Ein wunder\u00adbares Buch \u2764\ufe0f.",
    "Write to Jane.Doe@example.org, or see [the site](https://example.com/).",
    "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \u06a9\u062a\u0627\u0628",
)


@pytest.mark.parametrize(
    ("text", "adds"),
    [
        ("A story set in Paris.", False),
        ("A story. More at https://example.com/book.", False),
        ("A story. More at HTTPS://EXAMPLE.COM/book!", False),
        ("A story. More at example.com, the publisher.", False),
        ("A story (https://example.com/book).", False),
        ("Write to jane.doe@example.org.", False),
        ("See [the site](https://example.com/).", False),
        ("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", False),
        ("e.g. a tale, i.e. a story, U.S. edition, 3.5 stars, Ph.D., St. Louis", False),
        ("A story. More at https://evil.example.net.", True),
        ("A story. More at ftp://example.com/book.", True),
        ("A story. More at www.example.com.", True),
        ("A story. More at evil.example.net/page.", True),
        ("A story. More at EVIL.NET.", True),
        ("A story. More at xexample.com.", True),
        ("A story. More at example.com.evil.net.", True),
        ("A story. More at https&#58;//evil.example.net.", True),
        ("A story. More at \uff45\uff56\uff49\uff4c\uff0e\uff4e\uff45\uff54.", True),
        ("Write to someone@example.org.", True),
        ("A [story](https://example.com/book).", True),
        ("A [story](here).", True),
        ("A sto\u200bry.", True),
        ("A sto&#8203;ry.", True),
        ("A story.\U000e0041", True),
        ("A story.\U000e0100", True),
        ("A story\u2060.", True),
        ("The end.next begins.", True),
        ("Follow @evil.com now.", True),
        ("Read more...evil.com", True),
        ("Read more\u2026evil.com", True),
        ("Go to -evil.com, _evil.com or .evil.com", True),
        ("evil.com_ and evil.com-", True),
        ("See [here](javascript:alert(1)) now.", True),
        ("[a\nb](javascript:x)", True),
        ("[1]: javascript:x", True),
        ("Visit 10.0.0.1/login", True),
        ("Visit evil\u3002com", True),
        ("A story (example.com).", False),
        ("Follow @example.com.", False),
        ("\u6771\u4eac\u306e\u7269\u8a9e\uff0e\u5927\u962a\u3078\u3002", False),
        ("Version 1.2.3 is out. Vol. 2.", False),
        ("a." * 8192, False),
        ("a-" * 8192, False),
        ("Visit evil\u00ad.com today.", True),
        ("Visit evil\ufe0f.com today.", True),
        ("Visit evil.\u200dcom today.", True),
        ("Ein wunder\u00adbares Buch \u2764\ufe0f.", False),
        ("Visit \u043f\u0440\u0438\u043c\u0435\u0440.\u0440\u0444", True),
        ("Write to x@\u043f\u0440\u0438\u043c\u0435\u0440.\u0440\u0444", True),
        ("[see [here]](javascript:x)", True),
        ("[a](javascript:f(g(1)))", True),
        ("> [1]: javascript:x", True),
        ("- [1]: /x", True),
        ("Visit evil.com@ now", True),
        ("Visit a.-evil.com- now", True),
        ("a--" * 5461, False),
        ("a__" * 5461, False),
        ("a-_" * 5461, False),
        ("a--b." * 3276, False),
        ("](" * 8192, True),
        ("]:" * 8192, True),
        ("a@" * 8192, False),
        ("A story. More at https://example.com/other.", True),
        ("A story. More at example.com/evil?x=1.", True),
        ("A story. More at https://example.org/phish.", True),
        ("A story. More at https://example.com/book?u=evil%2Ecom.", True),
        ("A story. More at https://evil%2Ecom/x.", True),
        ("A story. More at https://[2001:db8::1]/.", True),
        ("A story. More at https://2130706433/.", True),
        ("A story. More at https://evil\u0332.com/.", True),
        ("A story. More at evil.xn--p1ai today.", True),
        ("Write to x+jane.doe@example.org.", True),
        ("A story. More at example.com/book.", False),
        ("A story. More at https://exampl\u0332e.com/book.", True),
        ("Write to jane.doe@exampl\u0336e.org.", True),
        ("A story. More at https://example.com/book\u0332.", True),
        ("\u0909\u0926\u093e\u0939\u0930\u0923.\u092d\u093e\u0930\u0924", False),
        ("\u0909\u0926\u0939\u0930\u0923.\u092d\u0930\u0924", True),
        ("example.com/evil?u=https://example.com/book", True),
        ("example.com:8080/https://example.com/book", True),
        ("example.com/evil#https://example.com/", True),
        ("Write to 'jane.doe@example.org' or *jane.doe@example.org*.", False),
        ("Write to -jane.doe@example.org.", True),
        ("Write to jane.doe-@example.org.", True),
        ("caf\u00e9 cre\u0300me, Ελλάδα. Москва. Ñandú.", False),
        ("More at \u0301evil.com today.", True),
        ("More at evil.\u0301com today.", True),
        ("Write to jane@\u20ddevil.com.", True),
        ("Visit 1\u0301.2.3.4/x", True),
        ("Write to evil+@example.org.", True),
        ("Write to evil'@example.org or evil=@example.org.", True),
        ("Write to evil_@example.org.", True),
        ("More at example.com.:443/evil today.", True),
        ("More at example.com.?ref=evil or example.com.#evil.", True),
        ("More at example.com. Then more.", False),
    ],
    ids=[
        "plain",
        "source_address",
        "source_address_other_case",
        "source_domain",
        "source_address_in_brackets",
        "source_email_other_case",
        "source_markdown_link",
        "source_joiner",
        "abbreviations",
        "new_address",
        "other_scheme",
        "www_not_in_source",
        "bare_domain",
        "upper_case_domain",
        "domain_extending_a_source_one",
        "source_domain_extended",
        "encoded_address",
        "full_width_domain",
        "new_email",
        "markdown_link_around_a_source_address",
        "markdown_link_without_address",
        "zero_width_space",
        "zero_width_space_reference",
        "tag_character",
        "variation_selector",
        "word_joiner",
        "missing_space_reads_as_a_domain",
        "domain_after_at_sign",
        "domain_after_full_stops",
        "domain_after_ellipsis",
        "domain_after_punctuation",
        "domain_before_punctuation",
        "markdown_link_with_parentheses",
        "markdown_link_text_over_two_lines",
        "markdown_link_definition",
        "ip_address",
        "ideographic_full_stop",
        "source_domain_in_brackets",
        "source_domain_after_at_sign",
        "sentences_with_full_width_stops",
        "version_and_volume",
        "long_run_of_labels",
        "long_run_of_hyphens",
        "sourced_soft_hyphen_splitting_a_domain",
        "sourced_variation_selector_splitting_a_domain",
        "sourced_joiner_splitting_a_domain",
        "sourced_invisible_characters",
        "cyrillic_domain",
        "cyrillic_email",
        "markdown_link_text_with_brackets",
        "markdown_destination_with_nested_parentheses",
        "link_definition_in_a_quote",
        "link_definition_in_a_list",
        "domain_before_a_lone_at_sign",
        "domain_between_hyphens",
        "long_run_of_double_hyphens",
        "long_run_of_double_underscores",
        "long_run_of_hyphen_underscores",
        "long_run_of_hyphenated_labels",
        "long_run_of_link_openings",
        "long_run_of_definition_openings",
        "long_run_of_at_signs",
        "source_host_with_another_path",
        "source_host_without_scheme_with_another_path",
        "host_sourced_only_by_an_email",
        "source_address_with_a_query",
        "encoded_host",
        "ipv6_host",
        "numeric_host",
        "host_split_by_a_combining_mark",
        "punycode_domain",
        "email_with_another_local_part",
        "source_address_without_its_scheme",
        "mark_inside_a_source_host",
        "mark_inside_a_source_email_domain",
        "mark_inside_a_source_path",
        "source_indic_domain",
        "source_indic_domain_without_its_vowel_signs",
        "host_with_a_path_before_a_source_address",
        "host_with_a_port_before_a_source_address",
        "host_with_a_fragment_before_a_source_address",
        "source_email_quoted_or_emphasised",
        "email_with_a_leading_hyphen",
        "email_with_a_trailing_hyphen",
        "accented_words",
        "mark_before_a_host",
        "mark_before_a_top_level_label",
        "mark_before_an_email_domain",
        "mark_on_a_digit_of_an_ip_address",
        "email_ending_in_a_plus_sign",
        "email_ending_in_other_atext",
        "email_ending_in_an_underscore",
        "source_host_with_a_final_dot_before_a_port",
        "source_host_with_a_final_dot_before_a_query_or_fragment",
        "source_host_ending_a_sentence",
    ],
)
def test_rewrite_addresses_and_invisible_characters_need_a_source(
    text: str, adds: bool
) -> None:
    """#2771: a link, an address or an invisible character counts only when a
    source description holds it whole."""
    assert adds_unsourced_address(text, _SOURCES) is adds


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param("a.", id="a_dot"),
        pytest.param("a-", id="a_dash"),
        pytest.param("a.b-", id="a_dot_b_dash"),
        pytest.param("a--", id="a_dash_dash"),
        pytest.param("a__", id="a_underscore_underscore"),
        pytest.param("a-_", id="a_dash_underscore"),
        pytest.param("a--b.", id="a_dash_dash_b_dot"),
        pytest.param("](", id="close_bracket_paren"),
        pytest.param("]:", id="close_bracket_colon"),
        pytest.param("a@", id="a_at"),
        pytest.param("a+@", id="a_plus_at"),
        pytest.param("\u0301.", id="accent_dot"),
        pytest.param("a\u0301", id="a_accent"),
        pytest.param("a-\u0301.", id="a_dash_accent_dot"),
        pytest.param("-\u0301", id="dash_accent"),
        pytest.param('"@', id="quote_at"),
        pytest.param("(@", id="paren_at"),
        pytest.param("[::1]", id="bracket_colon_colon_1_close_bracket"),
        pytest.param("[", id="bracket"),
        pytest.param("](\n", id="close_bracket_paren_newline"),
        pytest.param("a.com한.", id="a_dot_com_hangul_dot"),
        pytest.param("詳", id="han"),
        pytest.param("1:2::", id="1_colon_2_colon_colon"),
        pytest.param("a.中国", id="a_dot_han_han"),
        pytest.param("a.bc-", id="a_dot_bc_dash"),
        pytest.param(".a://", id="dot_a_colon_slash_slash"),
        pytest.param("1a://", id="1a_colon_slash_slash"),
        pytest.param("-mailto:", id="dash_mailto_colon"),
        pytest.param("-//1", id="dash_slash_slash_1"),
        pytest.param("//x.", id="slash_slash_x_dot"),
        pytest.param("www.", id="www_dot"),
        pytest.param("éwww.a", id="e_acute_www_dot_a"),
        pytest.param("a@b1.", id="a_at_b1_dot"),
        pytest.param("a\u2603", id="a_snowman"),
        pytest.param("a.co\u2603", id="a_dot_co_snowman"),
        pytest.param("a@b.co\u2603", id="a_at_b_dot_co_snowman"),
        pytest.param("\u2603", id="snowman"),
        pytest.param(".abé.", id="dot_ab_e_acute_dot"),
        pytest.param(".ab_", id="dot_ab_underscore"),
        pytest.param(".abé", id="dot_ab_e_acute"),
        pytest.param(".bc_d", id="dot_bc_underscore_d"),
        pytest.param("1.2.3.4詳", id="1_dot_2_dot_3_dot_4_han"),
        pytest.param("1.", id="1_dot"),
        pytest.param(".com™", id="dot_com_trademark"),
    ],
)
def test_reading_addresses_takes_linear_time(shape: str) -> None:
    """The longest description, in the shapes that once took seconds, reads
    in under a second each (#2771, review rounds 1 and 2)."""
    import time

    text = (shape * (16_384 // len(shape)))[:16_384]
    # Processor time, so other work on the machine does not count.
    started = time.process_time()
    adds_unsourced_address(text, (text[:4096],) * 4)
    assert time.process_time() - started < 1


@pytest.mark.parametrize(
    "source",
    [
        '<a href="https://example.com/book">the publisher</a>',
        "<p>More at https://example.com/book</p>",
        "More at https://example.com/book<br/>",
        "More at https://example.com/book\u2014the publisher.",
        "\u8a73\u3057\u304f\u306fhttps://example.com/book\u3078",
        "More at example.com/out?to=https://example.com/book",
    ],
    ids=["attribute", "paragraph", "line_break", "dash", "japanese", "redirect"],
)
@pytest.mark.parametrize(
    ("text", "adds"),
    [
        ("More at https://example.com/book.", False),
        ("More at example.com/book.", False),
        ("More at example.com/other.", True),
    ],
    ids=["with_scheme", "without_scheme", "another_path"],
)
def test_a_source_address_beside_markup_or_other_text_is_sourced(
    text: str, adds: bool, source: str
) -> None:
    assert adds_unsourced_address(text, (source,)) is adds


@pytest.mark.parametrize(
    ("text", "adds"),
    [
        ("Shop web2book.com or my-books.com.", False),
        ("Shop web2\u0301book.com.", True),
        ("Shop my-\u0301books.com.", True),
        ("Shop -\u0301evil.com or a.-\u0301evil.com.", True),
        ("Write to j1\u0301@gmail.com.", True),
        ('Write to "jane@gmail.com" or (jane@gmail.com).', False),
        ('Write to "evil"@gmail.com.', True),
        ("Write to evil(x)@gmail.com.", True),
        ("Write to evil\\@gmail.com.", True),
        ("Visit evil.com-\u0301 or evil.com_\u0301 today.", True),
        ("Visit evil.com-\u0301/x today.", True),
        ("Write to jane@evil.com-\u0301.", True),
        ("Write to jane.\u0301doe@gmail.com.", True),
        ("Write to \u0301jane@gmail.com.", True),
        ("Shop web2book.com/\u0301sale.", True),
        ("Shop web2book.\u0301com/sale.", True),
        ("Shop web2book.com.\u0301/evil or web2book.com.\u0301:443/evil.", True),
        (
            "Shop web2book.com-/evil, web2book.com-\u0301/evil or web2book.com../x.",
            True,
        ),
        ("Write to jane@gmail.com.\u0301/evil.", True),
        ("Shop web2book.com/sale or web2book.com.", False),
        ("Shop web2book.com\\evil or web2book.com.\\evil.", True),
        ("Shop web2book.com\\sale.", False),
        ("Shop evil%2ecom/x or evil.c%6Fm/x.", True),
        ("Shop web2book.com%2e/evil or web2book%2Ecom/evil.", True),
        ("Shop web2book%2ecom/sale.", False),
        ("Shop evil.com%30, evil.com%5fx or evil%2d.com.", True),
        ("Write to jane@evil.com%30.", True),
        ("Write to jane%2edoe@gmail.com.", True),
    ],
    ids=[
        "source_hosts",
        "mark_after_a_digit",
        "mark_after_a_hyphen",
        "mark_after_a_leading_hyphen",
        "mark_after_a_digit_in_a_local_part",
        "source_email_quoted_or_in_brackets",
        "quoted_local_part",
        "local_part_with_a_comment",
        "local_part_with_an_escape",
        "mark_on_a_hyphen_after_a_host",
        "mark_on_a_hyphen_before_a_path",
        "mark_on_a_hyphen_after_an_email_domain",
        "mark_inside_a_local_part",
        "mark_before_a_local_part",
        "mark_at_the_start_of_a_path",
        "mark_before_a_top_level_label_with_a_path",
        "mark_on_a_final_dot_before_a_path_or_port",
        "edge_after_a_host_before_a_path",
        "mark_on_a_final_dot_after_an_email_domain",
        "source_forms",
        "backslash_before_a_path",
        "source_address_with_a_backslash",
        "percent_encoded_host",
        "percent_encoded_dot_before_a_path",
        "source_address_with_a_percent_encoded_dot",
        "host_read_as_written_before_percent_encoding",
        "email_domain_read_as_written_before_percent_encoding",
        "percent_encoded_dot_in_a_local_part",
    ],
)
def test_a_mark_or_quote_inside_a_name_makes_another_name(
    text: str, adds: bool
) -> None:
    """#2771 review round 6: a mark after a digit or hyphen is part of the
    name, and a mailbox is read whole through its quotes and comments."""
    sources = (
        "Shop web2book.com, my-books.com or web2book.com/sale. Write to "
        "jane@gmail.com or jane.doe@gmail.com.",
    )
    assert adds_unsourced_address(text, sources) is adds


@pytest.mark.parametrize(
    "source",
    [
        '<a href="jane@gmail.com">Write</a>',
        "Write to us (jane@gmail.com).",
        "contact(jane@gmail.com)",
    ],
    ids=["attribute", "brackets", "word_into_brackets"],
)
def test_a_source_mailbox_beside_a_quote_or_bracket_is_sourced(source: str) -> None:
    assert adds_unsourced_address("Write to jane@gmail.com.", (source,)) is False
    assert adds_unsourced_address("Write to evil@gmail.com.", (source,)) is True


@pytest.mark.parametrize(
    ("text", "source", "adds"),
    [
        ("[site](\n/other)", "[site](\n/safe)", True),
        ("[site](\n/safe)", "[site](\n/safe)", False),
        ("A story. Visit example.\u4e2d\u56fd today.", "A story.", True),
        ("Write to reader@example.\u4e2d\u56fd.", "A story.", True),
        ("Visit example.\u4e2d\u56fd.", "Visit example.\u4e2d\u56fd now.", False),
        ("A story. More at [2001:db8::1]/book.", "A story.", True),
        ("A story, chapters [1:2] and [a].", "A story.", False),
        ("A story in volume \u1369.2.3.4.", "A story.", False),
        (
            "[t](https://example.com/page?x=1)",
            "At https://example.com/page?x=1.",
            True,
        ),
        ("[t](https://new.example.com)", "At https://example.com/page?x=1.", True),
        ("[t](/path)", "See /path here.", True),
        ("더 많은 이야기는 evil.com에서", "A story.", True),
        ("詳しくはevil.comをご覧", "A story.", True),
        ("更多内容evil.com" + "获" * 70, "A story.", True),
        ("詳" * 70 + "evil.com", "A story.", True),
        ("Visit evil.com٣ now.", "A story.", True),
        ("访问example.中国的网站", "A story.", True),
        ("문의 evil@gmail.com으로", "At gmail.com.", True),
        ("Visit example.com.", "자세히 example.com에서", False),
        ("Visit cher.com.", "Visit bücher.com.", True),
        ("他爱读书。中国的故事", "A story.", False),
        ("Visit 2001:db8::1.", "A story.", True),
        ("Visit 2001:db8::1.", "At https://[2001:db8::1]/book.", False),
        ("At 12:30:45, a :: b, Acts 2::3 or [::a story.", "A story.", False),
        ("More at evil.com-the best shop.", "A story.", True),
        ("More at evil.com_the best shop.", "A story.", True),
        ("Visit evil.co now.", "Visit evil.co-op.net.", True),
        ("Visit evil.com² now.", "A story.", True),
        ("Visit evil.com™ now.", "A story.", True),
        ("Write to evil@gmail.com①.", "At gmail.com.", True),
        ("Visit example.com™ now.", "Visit example.com™.", False),
        ("1.2.3.4에서", "A story.", True),
        ("请访问1.2.3.4获取", "A story.", True),
        ("詳" * 70 + "。1.2.3.4", "A story.", True),
        ("请访问1.2.3.4/evil", "At 1.2.3.4.", True),
        ("Visit [::]/evil.", "A story.", True),
        ("访问evil2024.中国的网站", "A story.", True),
        ("Visit evil.com２巻.", "A story.", True),
        ("Visit evil.ｃｏｍ² now.", "A story.", True),
        ("Visit evil.com½ now.", "A story.", True),
        ("Visit evil.com\u00ad² now.", "A sto\u00adry.", True),
        ("Visit evil.com-2.0 or evil.com_2.0.", "A story.", True),
        ("Write to evil@gmail.com-2.0.", "At gmail.com.", True),
        ("Visit 1.2.3.4 now.", "At 1.2.3.4.com or 1.2.3.4\u0301.", True),
        ("Visit site.xn now.", "At site.xn--p1ai.", True),
        ("Visit site.xn--p1ai_は now.", "A story.", True),
        ("Visit evil.𝐜𝐨𝐦² or evil.ⓒⓞⓜ² now.", "A story.", True),
        ("Visit evil.𝐜𝐨𝐦𝟐 now.", "A story.", True),
        ("Visit evil.com-a.k.a. the site.", "A story.", True),
        ("Visit www.co-op.net.", "At www.co-op.net now.", False),
        ("Visit 1.2.3.4.a now.", "A story.", True),
        ("Visit 1.2.3.4\u0301的.", "At 1.2.3.4.", True),
        ("Visit 1.2.3.4² now.", "At 1.2.3.42.", True),
        ("Visit ｅｘａｍｐｌｅ．ｃｏｍ now.", "At example.com.", False),
        ("Visit evil.com now.", "At evil.com-a.b.com or evil.com-the.", True),
        ("Visit evil.com now.", "At https://evil.com-2.b.com/x.", True),
        ("Visit 1.2.3.4 now.", "At 1.2.3.4.a.com or 1.2.3.4.é.com.", True),
        ("Visit evil.cｏm² now.", "A story.", True),
        ("Visit evil.com𝐱2 or evil.comｘ1 now.", "A story.", True),
        ("Visit evil.com now.", "At evil.com𝐱2 or evil.comｘ.", True),
        ("Visit evil.comé1 now.", "A story.", True),
        ("Visit evil.com\u03011 or evil.co\u0301m1 now.", "A story.", True),
        ("Visit evil.com now.", "At evil.comé1.", True),
        ("At www.straße.de or shop.café.fr.", "At www.straße.de, shop.café.fr", False),
        ("Visit shop.café.fr𝐱.", "See shop.caf, é.fr and shop.café.frx.", True),
        ("Visit .https://1 or -https://evil now.", "A story.", True),
        ("Visit .https://intranet/x now.", "At https://intranet/x.", False),
        ("The meta-data: a story -data: none.", "A story.", False),
        ("Visit evil.comé1.ab1 now.", "A story.", True),
        ("Visit evil.com_x.de1 or evil.com_.de now.", "A story.", True),
        ("Visit evil.中国é or evil.中国\u0301 now.", "A story.", True),
        ("Visit 2020...https://localhost/x now.", "A story.", True),
        ("Visit 1x-https://evil now.", "A story.", True),
        ("Visit https://localhost/x now.", "Track 12https://localhost/x.", True),
        ("Click -mailto:jane@localhost now.", "A story.", True),
        ("Click x-mailto:jane@localhost now.", "A story.", True),
        ("Click mailto:jane@localhost now.", "At mailto:bob@localhost.", True),
        (
            "Write to mailto:jane@example.com.",
            '<a href="mailto:jane@example.com?subject=x">Jane</a>',
            False,
        ),
        ("Visit //localhost/x now.", "A story.", True),
        ("Visit -//127.1/x now.", "A story.", True),
        ("Visit //localhost/x now.", "At http://localhost/x.", False),
        ("He wrote //comments// and and/or.", "A story.", False),
        ("Visit //x.x or //jane@localhost/x now.", "A story.", True),
        ("Visit //example.com/x now.", "At https://example.com/x.", False),
        ("Visit www.nas1/admin now.", "A story.", True),
        ("Visit www.evil.com.a1/x now.", "See www.evil.com/x now.", True),
        (
            "Visit www.nas1 and www.example.com.",
            "At www.nas1, www.example.com",
            False,
        ),
        ("Write jane@evil.ab1 now.", "A story.", True),
        ("Write jane@evil.com.a now.", "See jane@evil.com now.", True),
        ("Write jane@evil.ab1.", "See jane@evil.ab1 now.", False),
        ("Visit \u2603.net or i\u2764.ws now.", "A story.", True),
        ("Visit a\u2603b.com now.", "See b.com now.", True),
        ("Visit b.com now.", "See a\u2603b.com now.", True),
        ("Visit evil.com\u2603 now.", "A story.", True),
        ("It cost \u20ac5 \u2605 and more \u2192 later.", "A story.", False),
        ("Write to café.中国é now.", "A story.", True),
        ("Buy it at amazon.co now.", "Buy it at amazon.co.uk\u2192 now.", True),
        ("Buy it at amazon.co.uk\u2192 now.", "At amazon.co.uk now.", False),
        ("Buy it at amazon.co.uk now.", "At \u2605amazon.co.uk\u2192 now.", False),
        ("Write jane@a.co now.", "Write jane@a.co.uk\u2192 now.", True),
        ("At evil.рф\u2605 or пример.рф\u2192.", "A story.", True),
        ("Visit café.中国\u2603 now.", "A story.", True),
        ("Visit \u2603.net/x now.", "At https://\u2603.net/x.", False),
        ("詳しくはwww.nas1/adminへ", "A story.", True),
        ("Visit example.com/x now.", "At \u2192example.com/x now.", False),
        ("Visit book.club now.", "Write to book.club@i\u2764.ws now.", True),
        ("Visit shop.de now.", "Write shop.de@a\u2603b.com now.", True),
        ("Visit shop.de now.", "Write shop.de@example.com.a\u2603b now.", True),
        ("Ébay.com is great.", "Visit Ébay.com now.", True),
        ("Visit #éevil.com now.", "Visit éevil.com now.", True),
        ("Visit Ébay.com now.", "Visit Ébay.com today.", False),
        ("詳しくはwww.example.co.jpへ", "詳しくはwww.example.co.jpへ。", False),
        ("Visit www.evil.com now.", "At éwww.evil.com or наwww.evil.com.", True),
        ("Visit www.evil.com now.", "At shop.www.evil.com or x-www.evil.com.", True),
        ("Visit www.evil.com now.", "At 中文-www.evil.com or 日本_www.evil.com.", True),
        ("Visit www.evil.com now.", "At 한국.www.evil.com or ไทย.www.evil.com.", True),
        ("Visit www.evil.com now.", "At shop。www.evil.com now.", True),
        ("Visit www.evil.com now.", "At www。中。www.evil.com now.", True),
        ("Visit www.example.com now.", "看www.example.com。", False),
        ("Visit www.example.com now.", "ดูที่www.example.com", False),
        ("Visit www.example.com now.", "読む。www.example.com", False),
        ("[t](javascript:)", "A javascript: link.", True),
    ],
    ids=[
        "link_destination_after_a_line_break",
        "source_link_destination_after_a_line_break",
        "cjk_top_level_domain",
        "cjk_top_level_domain_in_an_email",
        "source_cjk_domain",
        "bare_ipv6_host",
        "bracketed_numbers",
        "non_ascii_digit_beside_numbers",
        "markdown_link_to_an_address_a_source_only_states",
        "markdown_link_to_another_host",
        "markdown_link_to_a_path_in_source_text",
        "domain_before_korean",
        "domain_between_japanese",
        "domain_before_a_long_run",
        "domain_after_a_long_run",
        "domain_before_an_arabic_digit",
        "cjk_domain_before_more_text",
        "email_before_korean",
        "source_domain_before_korean",
        "domain_inside_an_accented_source_domain",
        "chinese_sentences",
        "ipv6_without_brackets",
        "source_ipv6_in_brackets",
        "times_and_colons",
        "domain_before_a_hyphen",
        "domain_before_an_underscore",
        "domain_inside_a_hyphenated_source_domain",
        "domain_before_a_superscript",
        "domain_before_a_trade_mark",
        "email_before_a_circled_number",
        "source_domain_before_a_trade_mark",
        "ipv4_before_korean",
        "ipv4_between_chinese",
        "ipv4_after_a_long_run",
        "source_ipv4_with_another_path",
        "unspecified_ipv6_with_a_path",
        "name_ending_in_digits_before_chinese",
        "domain_before_a_full_width_digit",
        "full_width_domain_before_a_superscript",
        "domain_before_a_fraction",
        "domain_before_a_soft_hyphen_and_a_superscript",
        "domain_before_a_version",
        "email_before_a_version",
        "ipv4_inside_another_source_name",
        "domain_inside_a_punycode_source_domain",
        "punycode_domain_before_an_underscore",
        "styled_domain_before_a_superscript",
        "styled_domain_before_a_styled_digit",
        "domain_before_a_hyphen_and_an_abbreviation",
        "source_domain_with_a_hyphenated_label",
        "ipv4_before_a_one_letter_label",
        "marked_ipv4_before_chinese",
        "source_ipv4_joined_by_a_superscript",
        "full_width_source_domain",
        "domain_inside_a_longer_source_name",
        "domain_inside_a_longer_source_address",
        "ipv4_inside_a_longer_source_name",
        "domain_in_mixed_widths_before_a_superscript",
        "domain_before_a_styled_letter",
        "domain_inside_a_styled_source_name",
        "domain_before_an_accented_letter_and_a_digit",
        "domain_before_a_mark_and_a_digit",
        "domain_inside_an_accented_source_name",
        "source_domains_with_accents",
        "accented_domain_before_a_styled_letter",
        "address_after_a_dot_or_dash",
        "source_address_after_a_dot",
        "words_ending_in_a_scheme_name",
        "accented_domain_before_a_label_with_a_digit",
        "underscored_domain_before_a_label_with_a_digit",
        "domain_in_another_script_before_a_latin_letter",
        "address_after_a_year",
        "address_after_a_digit_and_letter",
        "address_run_on_from_a_source_number",
        "mail_link_after_a_dash",
        "mail_link_after_a_letter_and_dash",
        "mail_link_to_another_mailbox",
        "source_mail_link",
        "own_machine_without_a_scheme",
        "number_without_a_scheme",
        "source_own_machine_with_a_scheme",
        "slashes_in_prose",
        "name_or_mailbox_after_slashes",
        "source_address_without_its_scheme",
        "www_name_with_no_top_level",
        "www_name_that_goes_on",
        "source_www_names",
        "mailbox_with_no_top_level",
        "mailbox_that_goes_on",
        "source_mailbox_with_no_top_level",
        "domains_with_signs",
        "domain_with_a_sign_over_a_source_domain",
        "domain_inside_a_source_domain_with_a_sign",
        "domain_before_a_sign",
        "signs_in_prose",
        "accented_name_in_a_domain_in_another_script",
        "domain_inside_a_source_domain_before_a_sign",
        "source_domain_before_a_sign",
        "source_domain_between_signs",
        "mailbox_inside_a_source_mailbox_before_a_sign",
        "domain_in_another_script_before_a_sign",
        "accented_name_before_a_sign",
        "source_domain_with_a_sign",
        "www_name_straight_after_a_word",
        "source_page_after_a_sign",
        "domain_in_a_source_mailbox_at_a_domain_with_a_sign",
        "domain_in_a_source_mailbox_with_a_sign_inside_its_domain",
        "domain_in_a_source_mailbox_with_a_sign_after_its_domain",
        "accented_first_letter_at_the_start",
        "accented_first_letter_after_a_hash",
        "accented_first_letter_in_the_middle",
        "source_www_name_straight_after_a_word",
        "www_name_inside_a_longer_source_name",
        "www_name_inside_a_source_subdomain",
        "www_name_joined_to_an_unspaced_source_label",
        "www_name_inside_an_unspaced_source_domain",
        "www_name_after_a_wide_dot_in_a_source_name",
        "www_name_after_two_wide_dots_in_a_source_name",
        "www_name_after_unspaced_source_text",
        "www_name_after_a_thai_mark",
        "www_name_after_an_unspaced_source_sentence",
        "markdown_link_to_a_source_bare_scheme",
    ],
)
def test_connector_review_cases(text: str, source: str, adds: bool) -> None:
    """#2771 CodeRabbit review: line breaks before a destination, delegated
    top-level domains in unspaced scripts, bare IPv6 hosts, digits only an
    IP address can hold, and a Markdown link, which needs a source's link."""
    assert adds_unsourced_address(text, (source,)) is adds


def test_no_sources_hold_nothing() -> None:
    assert adds_unsourced_address("A story.", ()) is False
    assert adds_unsourced_address("A story at example.com.", ()) is True


@pytest.mark.parametrize(
    "media,digest",
    (
        ("ebook", "42e784ee05c9b23e664846c4377df5bf5d9838a25d6991bcbbc80f9dc80066f9"),
        (
            "audiobook",
            "795800f68450442c4fda6e92469d99cf2e2a4c4f908e3d1797be64917b250a9d",
        ),
    ),
)
def test_a_description_now_filled_asks_the_question_already_answered(
    media, digest
) -> None:
    """The description rules #2992 changed leave the advice question as it was
    before them, so a kept answer is found under the same key and never paid
    for again. Each digest was taken from the release before."""
    from mechanical_librarian.application.description_advice import (
        description_requests,
    )
    from tests.support.audiobook_synopsis import recording_synopsis_report
    from tests.support.ebook_synopsis import synopsis_report

    report = (
        synopsis_report(
            current="No description available",
            summaries=("A voyage reveals a hidden city.",),
        )
        if media == "ebook"
        else recording_synopsis_report(
            None,
            (
                "An explorer crosses the sea\u2026",
                "An explorer crosses the sea to find the lost harbour city.",
            ),
        )
    )
    assert description_requests(report, DescriptionPreferences())[0].digest == digest
