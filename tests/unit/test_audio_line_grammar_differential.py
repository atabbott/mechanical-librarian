"""The NFO and CUE line grammars read what main's patterns read (#1481).

Main's two patterns are copied here as the oracle, exactly as they stood when a
padded line could be divided many ways.  The grammars in use may not be
divided that way, and over generated lines -- keys and values at their widths,
runs of every kind of space, missing and repeated separators -- they must
match the same lines and read the same key and value from each.  A grammar
that reads more, or less, fails the test.
"""

from __future__ import annotations

import re

from hypothesis import given, settings
from hypothesis import strategies as st

from mechanical_librarian.adapters.evidence_extractors import audio_local

# Main's patterns, verbatim (audio_local.py at 0b1290a).
_ORACLE_NFO = re.compile(r"^\s*([A-Za-z][\w .-]{0,63})\s*:\s*(.{1,512})$")
_ORACLE_CUE = re.compile(r"^\s*(REM\s+[A-Z_]{1,32}|PERFORMER|TITLE)\s+(.{1,512})$")

_SPACES = st.sampled_from(
    ("", " ", "  ", "\t", " \t ", "\u00a0", "\u2003", "\x0b", "\x1c", "\u3000")
    + tuple(" " * width for width in (62, 63, 64, 65, 600))
)
_KEYS = st.one_of(
    st.sampled_from(
        (
            "Title",
            "Narrator",
            "Read by",
            "a",
            "A.b-c d",
            "a" * 63,
            "a" * 64,
            "a" * 65,
            "a" + " " * 62 + "b",
            "a" + " " * 63,
            "a" + " " * 64,
            "\u00e9",
            "a\u00e9",
            "a_1",
            "1a",
            "a:b",
            "a\tb",
            "REM GENRE",
            "REM  GENRE",
            "REM\tGENRE",
            "REM " + "A" * 32,
            "REM " + "A" * 33,
            "REM a",
            "REM",
            "REM _",
            "PERFORMER",
            "TITLE",
            "TITLES",
            "title",
            "REM GENRE X",
        )
    ),
    st.text(st.sampled_from("aZ_9 .-:\t\u00a0\u00e9"), max_size=70),
)
_VALUES = st.one_of(
    st.sampled_from(
        (
            "",
            "x",
            '"x"',
            " x ",
            "x" * 511,
            "x" * 512,
            "x" * 513,
            " " * 511,
            " " * 512,
            " " * 513,
            "x" + " " * 600,
            " " * 600 + "x",
            "a:b",
            ":",
            "\u00a0",
            "\U0001d11e" * 512,
            "\U0001d11e" * 513,
        )
    ),
    st.text(st.sampled_from('x \t":\u00a0\u00e9'), max_size=20),
    st.builds(
        lambda unit, count, tail: unit * count + tail,
        st.sampled_from(("x", " ", "x ")),
        st.integers(500, 530),
        st.sampled_from(("", " ", "x", " x")),
    ),
)
_SEPARATORS = st.sampled_from((":", "", " ", " : ", ": ", " :", "::", "\t", "  ", "="))
_LINES = st.builds(
    "".join,
    st.tuples(_SPACES, _KEYS, _SPACES, _SEPARATORS, _SPACES, _VALUES, _SPACES),
)


def _reading(pattern: re.Pattern[str], line: str) -> tuple[str, str] | None:
    """The key and value `_line_sidecar_facts` takes from one line."""
    matched = pattern.match(line)
    if matched is None:
        return None
    return (
        " ".join(matched.group(1).split()).lower(),
        (matched.group(2) or "").strip().strip('"'),
    )


@settings(max_examples=500, deadline=None, derandomize=True, database=None)
@given(_LINES)
def test_each_line_is_read_as_mains_patterns_read_it(text: str) -> None:
    for line in text.splitlines():
        assert _reading(audio_local._NFO_LINE, line) == _reading(_ORACLE_NFO, line)
        assert _reading(audio_local._CUE_LINE, line) == _reading(_ORACLE_CUE, line)
