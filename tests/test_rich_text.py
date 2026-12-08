"""Formatting marks <-> AGOL HTML (pipeline/rich_text.py)."""
from __future__ import annotations

import pytest

from pipeline.rich_text import (
    canonical_marks,
    html_to_marks,
    marks_to_html,
    matches_agol,
)

# ----- marks -> HTML ---------------------------------------------------------


@pytest.mark.parametrize(
    ("marks", "html"),
    [
        ("One paragraph.", "<p>One paragraph.</p>"),
        ("First.\n\nSecond.", "<p>First.</p><p>Second.</p>"),
        ("Line one\nLine two", "<p>Line one<br>Line two</p>"),
        ("**Title**", "<p><b>Title</b></p>"),
        ("An *italic* word", "<p>An <i>italic</i> word</p>"),
        ("- a\n- b", "<ul><li>a</li><li>b</li></ul>"),
        ("1. a\n2. b", "<ol><li>a</li><li>b</li></ol>"),
        (
            "[Y2Y](https://y2y.net)",
            '<p><a href="https://y2y.net">Y2Y</a></p>',
        ),
        (
            "See https://y2y.net/data.",
            '<p>See <a href="https://y2y.net/data">https://y2y.net/data</a>.</p>',
        ),
    ],
)
def test_each_mark_converts_to_html(marks: str, html: str) -> None:
    assert marks_to_html(marks) == html


def test_star_and_typed_bullet_also_start_a_list() -> None:
    """Excel reads a cell starting with "-" as a formula, so a list at
    the very start of a description can use "* " instead."""
    assert marks_to_html("* a\n* b") == "<ul><li>a</li><li>b</li></ul>"
    assert marks_to_html("\u2022 a\n\u2022 b") == "<ul><li>a</li><li>b</li></ul>"
    assert canonical_marks("* a\n* b") == "- a\n- b"


def test_literal_list_markers_round_trip() -> None:
    marks, _ = html_to_marks("<p>1. not a list<br>- nor this<br>* or this</p>")
    assert marks == "\\1. not a list\n\\- nor this\n\\* or this"
    assert marks_to_html(marks) == (
        "<p>1. not a list<br>- nor this<br>* or this</p>"
    )


def test_title_line_then_list_then_paragraph() -> None:
    marks = "**Sources**\n- Alberta\n- BC\n\nUpdated yearly."
    assert marks_to_html(marks) == (
        "<p><b>Sources</b></p><ul><li>Alberta</li><li>BC</li></ul>"
        "<p>Updated yearly.</p>"
    )


def test_blank_and_none_give_empty_html() -> None:
    assert marks_to_html(None) == ""
    assert marks_to_html("") == ""
    assert marks_to_html("  \n \n") == ""


def test_html_typed_in_the_cell_is_shown_literally() -> None:
    assert marks_to_html("<b>x</b> & y") == "<p>&lt;b&gt;x&lt;/b&gt; &amp; y</p>"


def test_stray_asterisks_stay_literal() -> None:
    assert marks_to_html("p < 0.05* and 5 * 3") == "<p>p &lt; 0.05* and 5 * 3</p>"
    assert marks_to_html(r"a \*literal\* star") == "<p>a *literal* star</p>"


def test_windows_line_endings_and_excel_spacing() -> None:
    assert marks_to_html("A\r\n\r\nB  \r\nC") == "<p>A</p><p>B<br>C</p>"


# ----- HTML -> marks ---------------------------------------------------------


def test_agol_editor_spellings_convert_to_the_same_marks() -> None:
    spellings = [
        "<p><b>Title</b></p><p>Body text</p>",
        "<p><strong>Title</strong></p><p>Body text</p>",
        ("<div><p><span><strong>Title</strong></span></p>"
        "<p>Body&nbsp;text</p></div>"),
        '<p><span style="font-weight:bold;">Title</span></p>\n<p>Body text</p>',
    ]
    for html in spellings:
        assert html_to_marks(html) == ("**Title**\n\nBody text", [])


def test_lists_links_and_breaks_come_back_as_marks() -> None:
    html = (
        "<p>Intro<br />next line</p><ul><li>a</li><li><p>b</p></li></ul>"
        '<ol><li>one</li><li>two</li></ol>'
        '<p><a href="https://a.b/c">label</a> and '
        '<a href="https://a.b">https://a.b</a></p>'
    )
    marks, dropped = html_to_marks(html)
    assert dropped == []
    assert marks == (
        "Intro\nnext line\n\n- a\n- b\n\n1. one\n2. two\n\n"
        "[label](https://a.b/c) and https://a.b"
    )


def test_heading_comes_back_as_bold_and_is_reported() -> None:
    marks, dropped = html_to_marks("<h2>Overview</h2><p>Body</p>")
    assert marks == "**Overview**\n\nBody"
    assert dropped == ["heading style (kept as bold)"]


def test_unsupported_styling_is_dropped_and_listed_words_kept() -> None:
    html = (
        '<p><span style="color:#ff0000;font-size:18px">Red</span> '
        "<u>under</u></p>"
        '<p style="text-align:center"><img src="x.png" alt="pic"></p>'
        "<table><tr><td>c1</td><td>c2</td></tr></table>"
    )
    marks, dropped = html_to_marks(html)
    assert marks == "Red under\n\nc1 c2"
    assert dropped == [
        "text colour", "font size", "underline", "alignment", "image",
        "table layout",
    ]


def test_literal_marks_in_agol_text_are_escaped() -> None:
    marks, _ = html_to_marks("<p>- not a list, 5 * 3, **not bold**</p>")
    assert marks == r"\- not a list, 5 \* 3, \*\*not bold\*\*"
    assert marks_to_html(marks) == "<p>- not a list, 5 * 3, **not bold**</p>"


def test_empty_agol_values() -> None:
    assert html_to_marks(None) == ("", [])
    assert html_to_marks("") == ("", [])
    assert html_to_marks("<p></p>") == ("", [])


def test_script_content_is_not_kept() -> None:
    assert html_to_marks("<p>a</p><script>alert(1)</script>")[0] == "a"


def test_malformed_html_does_not_raise() -> None:
    marks, _ = html_to_marks("<p>oops<b>bold")
    assert "oops" in marks and "bold" in marks


# ----- round trip ------------------------------------------------------------

_ALL_MARKS = (
    "**Overview**\n"
    "This layer shows *grizzly* habitat. See https://y2y.net/data or "
    "[the report](https://example.com/r?a=1&b=2).\n\n"
    "- first item\n- second **item**\n\n"
    "1. one\n2. two\n\n"
    "R&D <notes>, p < 0.05."
)


def test_all_marks_round_trip_unchanged() -> None:
    html = marks_to_html(_ALL_MARKS)
    marks, dropped = html_to_marks(html)
    assert dropped == []
    assert marks == _ALL_MARKS
    assert marks_to_html(marks) == html


def test_plain_text_round_trips_unchanged() -> None:
    plain = "A plain description with no marks at all."
    assert html_to_marks(marks_to_html(plain)) == (plain, [])
    assert canonical_marks(plain) == plain


def test_round_trip_is_stable_for_awkward_agol_html() -> None:
    html = (
        "<div><h3>T</h3><p>x <b>y </b>z [q](https://a.b)</p>"
        "<ul><li>a<ul><li>b</li></ul></li></ul></div>"
    )
    once = html_to_marks(html)[0]
    assert html_to_marks(marks_to_html(once)) == (once, [])


# ----- matches_agol ----------------------------------------------------------


@pytest.mark.parametrize(
    ("catalogue", "agol", "expected"),
    [
        # What y2y pushed, read back unchanged or respelled by AGOL.
        ("**T**\n\nBody", "<p><b>T</b></p><p>Body</p>", True),
        ("**T**\n\nBody", "<div><p><strong>T</strong></p><p>Body</p></div>", True),
        ("a\n\nb", "<p>a</p>\n<p>b</p>", True),
        # Plain text from a push made before formatting existed.
        ("Description.", "Description.", True),
        ("a\nb", "a\nb", True),
        ("a\nb", "<p>a b</p>", True),
        ("**T** x", "**T** x", True),
        (None, None, True),
        ("", "<p></p>", True),
        # Real edits on AGOL.
        ("Description.", "<p>Different words.</p>", False),
        ("a b", "<p>a</p><p>b</p>", False),
        ("Title\n\nBody", "<p><b>Title</b></p><p>Body</p>", False),
        ("x", "<ul><li>x</li></ul>", False),
        # Styling the catalogue cannot hold is picked up so it can be removed.
        ("x", '<p><span style="color:red">x</span></p>', False),
        ("**Title**\n\nBody", "<h2>Title</h2><p>Body</p>", False),
    ],
)
def test_matches_agol(catalogue, agol, expected) -> None:
    assert matches_agol(catalogue, agol) is expected

