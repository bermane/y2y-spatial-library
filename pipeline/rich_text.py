"""Simple formatting marks for the catalogue's long text fields.

The catalogue stores ``description`` and ``terms_of_use`` as plain
text carrying a small set of marks. ArcGIS Online stores the same two
fields as HTML. This module converts between the two:

* :func:`marks_to_html`: catalogue text to the HTML that is pushed.
* :func:`html_to_marks`: AGOL's HTML to catalogue text, plus a list of
  the styling that marks cannot hold and that was therefore dropped.
* :func:`matches_agol`: does the catalogue text already say what AGOL
  shows? Used to detect edits made on AGOL without false alarms.

The marks:

==================  ==================================  =============
Formatting          Typed in the cell                   HTML
==================  ==================================  =============
New paragraph       a blank line                        ``<p>``
Line break          a new line                          ``<br>``
Bold                ``**text**``                        ``<b>``
Italic              ``*text*``                          ``<i>``
Bullet list         lines starting with ``- `` or ``* ``  ``<ul><li>``
Numbered list       lines starting with ``1. ``         ``<ol><li>``
Link                ``[label](https://...)``            ``<a href>``
==================  ==================================  =============

A bare web address is sent as a clickable link. A backslash before
``*``, ``[`` or a list marker keeps that character literal.

HTML typed into a catalogue cell is not interpreted: it is escaped and
shows on AGOL exactly as typed.

``summary`` and ``acknowledgements`` are plain text on AGOL and never
pass through this module.

Standard library only.
"""
from __future__ import annotations

import re
from html import escape, unescape
from html.parser import HTMLParser
from typing import Any

__all__ = ["canonical_marks", "html_to_marks", "marks_to_html", "matches_agol"]


# ---------------------------------------------------------------------------
# Marks -> HTML
# ---------------------------------------------------------------------------

# "- " is the mark. "* " and a typed bullet are accepted too, because
# Excel reads a cell that starts with "-" as a formula.
_BULLET_RE = re.compile(r"^\s*[-*\u2022]\s+(.*)$")
_NUMBER_RE = re.compile(r"^\s*\d+[.)]\s+(.*)$")

# Inline tokens, tried in this order at each position.
_ESCAPE_RE = re.compile(r"\\([\\*\[\]\-.)0-9])")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+|mailto:[^\s)]+)\)")
_URL_RE = re.compile(r"https?://[^\s<>\"]+")
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC_RE = re.compile(r"\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?!\*)")

_URL_TRAILING = ".,;:!?)\"'"


def _inline_to_html(text: str) -> str:
    """Convert the inline marks in one line of text to HTML."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            m = _ESCAPE_RE.match(text, i)
            if m:
                out.append(escape(m.group(1), quote=False))
                i = m.end()
                continue
        elif ch == "[":
            m = _LINK_RE.match(text, i)
            if m:
                out.append(
                    f'<a href="{escape(m.group(2), quote=True)}">'
                    f"{_inline_to_html(m.group(1))}</a>"
                )
                i = m.end()
                continue
        elif ch == "h":
            m = _URL_RE.match(text, i)
            if m and (i == 0 or not text[i - 1].isalnum()):
                url = m.group(0)
                while url and url[-1] in _URL_TRAILING:
                    url = url[:-1]
                # Do not swallow a closing mark that follows the address.
                url = url.rstrip("*")
                if len(url) > len("https://"):
                    out.append(
                        f'<a href="{escape(url, quote=True)}">'
                        f"{escape(url, quote=False)}</a>"
                    )
                    i += len(url)
                    continue
        elif ch == "*":
            m = _BOLD_RE.match(text, i)
            if m:
                out.append(f"<b>{_inline_to_html(m.group(1))}</b>")
                i = m.end()
                continue
            m = _ITALIC_RE.match(text, i)
            if m:
                out.append(f"<i>{_inline_to_html(m.group(1))}</i>")
                i = m.end()
                continue
        out.append(escape(ch, quote=False))
        i += 1
    return "".join(out)


def _clean_lines(text: str) -> list[str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    return [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]


def marks_to_html(text: Any) -> str:
    """Catalogue text with marks -> the HTML pushed to AGOL.

    ``None`` and blank text give ``""``.
    """
    if text is None:
        return ""
    lines = _clean_lines(str(text))
    out: list[str] = []
    para: list[str] = []
    items: list[str] = []
    list_tag: str | None = None

    def flush_para() -> None:
        if para:
            out.append("<p>" + "<br>".join(_inline_to_html(p) for p in para) + "</p>")
            para.clear()

    def flush_list() -> None:
        nonlocal list_tag
        if items:
            body = "".join(f"<li>{_inline_to_html(it)}</li>" for it in items)
            out.append(f"<{list_tag}>{body}</{list_tag}>")
            items.clear()
        list_tag = None

    for line in lines:
        if not line:
            flush_para()
            flush_list()
            continue
        bullet = _BULLET_RE.match(line)
        number = None if bullet else _NUMBER_RE.match(line)
        if bullet or number:
            tag = "ul" if bullet else "ol"
            flush_para()
            if list_tag and list_tag != tag:
                flush_list()
            list_tag = tag
            items.append((bullet or number).group(1).strip())
        else:
            flush_list()
            para.append(line)
    flush_para()
    flush_list()
    return "".join(out)


# ---------------------------------------------------------------------------
# HTML -> marks
# ---------------------------------------------------------------------------

_BOLD_TAGS = frozenset({"b", "strong"})
_ITALIC_TAGS = frozenset({"i", "em"})
_BLOCK_TAGS = frozenset({
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre",
    "section", "article", "header", "footer", "figure", "figcaption",
})
_TABLE_BLOCK_TAGS = frozenset({"table", "tr", "caption"})
_TABLE_CELL_TAGS = frozenset({"td", "th"})
_IGNORED_CONTENT_TAGS = frozenset({"script", "style"})
# Wrappers that carry no formatting of their own.
_NEUTRAL_TAGS = frozenset({
    "span", "html", "body", "head", "tbody", "thead", "tfoot", "colgroup",
    "col", "font", "center", "wbr",
})

_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# A heading is not lost outright: its line is kept as bold.
_HEADING_NOTE = "heading style (kept as bold)"

# Tag -> the plain-language name reported when it is dropped.
_DROPPED_TAG_NAMES: dict[str, str] = {
    "u": "underline", "ins": "underline",
    "s": "strikethrough", "strike": "strikethrough", "del": "strikethrough",
    "img": "image", "picture": "image", "svg": "image",
    "table": "table layout",
    "h1": _HEADING_NOTE, "h2": _HEADING_NOTE, "h3": _HEADING_NOTE,
    "h4": _HEADING_NOTE, "h5": _HEADING_NOTE, "h6": _HEADING_NOTE,
    "sup": "superscript", "sub": "subscript",
    "blockquote": "indent", "center": "alignment",
    "font": "font size or colour",
    "iframe": "embedded content", "video": "embedded content",
    "audio": "embedded content", "object": "embedded content",
    "embed": "embedded content", "hr": "horizontal line",
    "code": "code font", "pre": "code font", "mark": "highlight",
    "big": "font size", "small": "font size",
}

# CSS property -> reported name. Checked against ``style`` attributes.
_DROPPED_STYLE_NAMES: tuple[tuple[str, str], ...] = (
    ("background", "highlight"),
    ("color", "text colour"),
    ("font-size", "font size"),
    ("font-family", "font face"),
    ("text-align", "alignment"),
    ("text-decoration", "underline or strikethrough"),
    ("margin-left", "indent"),
    ("padding-left", "indent"),
    ("text-indent", "indent"),
)

_BOLD_WEIGHT_RE = re.compile(r"font-weight\s*:\s*(bold|bolder|[6-9]00)", re.IGNORECASE)
_ITALIC_STYLE_RE = re.compile(r"font-style\s*:\s*italic", re.IGNORECASE)

_BOLD_ON, _BOLD_OFF = "", ""
_ITAL_ON, _ITAL_OFF = "", ""
_LINE_BREAK = ""

_LITERAL_ESCAPE_RE = re.compile(r"([\\*])")
_LITERAL_LINK_RE = re.compile(r"\[(?=[^\]\n]*\]\()")
_LEADING_MARKER_RE = re.compile(r"^(\s*)(-|\u2022|\d+[.)])(\s)")


def _escape_literal(text: str) -> str:
    text = _LITERAL_ESCAPE_RE.sub(r"\\\1", text)
    return _LITERAL_LINK_RE.sub(r"\\[", text)


class _MarksBuilder(HTMLParser):
    """Walk AGOL's HTML and build catalogue text with marks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self.dropped: list[str] = []
        self._buf: list[str] = []
        # Stack of ("ul" | "ol", next item number).
        self._lists: list[list[Any]] = []
        self._in_item = False
        self._list_lines: list[str] = []
        # One entry per open element: the closing tokens it owes.
        self._open: list[tuple[str, list[str]]] = []
        self._bold = 0
        self._italic = 0
        self._link: dict[str, Any] | None = None
        self._skip = 0

    # -- helpers ----------------------------------------------------------

    def _note(self, name: str) -> None:
        if name not in self.dropped:
            self.dropped.append(name)

    def _text(self) -> str:
        return _finish_inline("".join(self._buf))

    def _flush_block(self) -> None:
        text = self._text()
        self._buf = []
        if text:
            self.blocks.append(text)

    def _flush_item(self) -> None:
        text = self._text().replace("\n", " ")
        self._buf = []
        if not self._lists:
            if text:
                self.blocks.append(text)
            return
        kind, number = self._lists[-1]
        if not text:
            return
        if kind == "ol":
            self._list_lines.append(f"{number}. {text}")
            self._lists[-1][1] = number + 1
        else:
            self._list_lines.append(f"- {text}")

    def _flush_list(self) -> None:
        if self._list_lines:
            self.blocks.append("\n".join(self._list_lines))
            self._list_lines = []

    def _style_notes(self, style: str) -> None:
        lowered = style.lower()
        for prop, name in _DROPPED_STYLE_NAMES:
            if prop == "color":
                # "color" also appears inside "background-color".
                if re.search(r"(?<![-\w])color\s*:", lowered):
                    self._note(name)
            elif prop in lowered:
                if prop == "text-decoration" and "none" in lowered:
                    continue
                if prop == "text-align" and re.search(
                    r"text-align\s*:\s*(left|start|initial|inherit)", lowered
                ):
                    continue
                self._note(name)

    # -- parser callbacks -------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip:
            if tag in _IGNORED_CONTENT_TAGS:
                self._skip += 1
            return
        if tag in _IGNORED_CONTENT_TAGS:
            self._skip = 1
            return
        attr = {k: (v or "") for k, v in attrs}
        closers: list[str] = []
        style = attr.get("style", "")
        if style:
            self._style_notes(style)
        if tag == "font" and (attr.get("color") or attr.get("size") or attr.get("face")):
            self._note(_DROPPED_TAG_NAMES["font"])
        if attr.get("align") and attr["align"].lower() not in ("left", ""):
            self._note("alignment")
        if tag in _DROPPED_TAG_NAMES and tag != "font":
            self._note(_DROPPED_TAG_NAMES[tag])

        if tag == "br":
            self._buf.append(_LINE_BREAK)
            return
        if tag in ("img", "hr", "wbr", "col", "input", "embed"):
            return

        if tag in ("ul", "ol"):
            if self._in_item:
                self._flush_item()
                self._note("nested list")
            else:
                self._flush_block()
            start = 1
            if tag == "ol" and attr.get("start", "").isdigit():
                start = int(attr["start"])
            self._lists.append([tag, start])
        elif tag == "li":
            if self._in_item:
                self._flush_item()
            elif not self._lists:
                self._flush_block()
            self._in_item = True
        elif tag in _BLOCK_TAGS or tag in _TABLE_BLOCK_TAGS:
            if self._in_item:
                if "".join(self._buf).strip():
                    self._buf.append(" ")
            else:
                self._flush_block()
        elif tag in _TABLE_CELL_TAGS and "".join(self._buf).strip():
            self._buf.append(" ")

        bold = (
            tag in _BOLD_TAGS or tag in _HEADING_TAGS
            or bool(_BOLD_WEIGHT_RE.search(style))
        )
        italic = tag in _ITALIC_TAGS or bool(_ITALIC_STYLE_RE.search(style))
        if bold:
            self._bold += 1
            if self._bold == 1:
                self._buf.append(_BOLD_ON)
            closers.append("bold")
        if italic:
            self._italic += 1
            if self._italic == 1:
                self._buf.append(_ITAL_ON)
            closers.append("italic")
        if tag == "a" and self._link is None:
            href = attr.get("href", "").strip()
            if href.lower().startswith(("http://", "https://", "mailto:")):
                self._link = {"href": href, "at": len(self._buf)}
                closers.append("link")
            elif href:
                self._note("link that is not a web address")
        self._open.append((tag, closers))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in ("br", "img", "hr", "wbr", "col", "input", "embed"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if tag in _IGNORED_CONTENT_TAGS:
                self._skip -= 1
            return
        if tag in ("br", "img", "hr", "wbr", "col", "input", "embed"):
            return
        # Close back to the matching open element (tolerates bad nesting).
        index = None
        for pos in range(len(self._open) - 1, -1, -1):
            if self._open[pos][0] == tag:
                index = pos
                break
        if index is None:
            return
        while len(self._open) > index:
            open_tag, closers = self._open.pop()
            self._close(open_tag, closers)

    def _close(self, tag: str, closers: list[str]) -> None:
        for closer in reversed(closers):
            if closer == "link" and self._link is not None:
                href = self._link["href"]
                label = "".join(self._buf[self._link["at"]:])
                del self._buf[self._link["at"]:]
                plain = _finish_inline(label)
                if not plain or unescape(plain).replace("\\", "") == href:
                    self._buf.append(href)
                else:
                    self._buf.append(f"[{label.strip()}]({href})")
                self._link = None
            elif closer == "italic":
                self._italic -= 1
                if self._italic == 0:
                    self._buf.append(_ITAL_OFF)
            elif closer == "bold":
                self._bold -= 1
                if self._bold == 0:
                    self._buf.append(_BOLD_OFF)
        if tag == "li":
            self._flush_item()
            self._in_item = False
        elif tag in ("ul", "ol"):
            if self._in_item:
                self._flush_item()
                self._in_item = False
            if self._lists:
                self._lists.pop()
            if not self._lists:
                self._flush_list()
            else:
                self._in_item = False
        elif (tag in _BLOCK_TAGS or tag in _TABLE_BLOCK_TAGS) and not self._in_item:
            self._flush_block()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        data = data.replace(" ", " ")
        self._buf.append(_escape_literal(re.sub(r"\s+", " ", data)))

    def finish(self) -> None:
        while self._open:
            open_tag, closers = self._open.pop()
            self._close(open_tag, closers)
        if self._in_item:
            self._flush_item()
        else:
            self._flush_block()
        self._flush_list()


def _finish_inline(text: str) -> str:
    """Turn the builder's placeholder tokens into marks and tidy spacing."""
    # Marks must hug their text: move spaces outside the tokens.
    for on, off in ((_BOLD_ON, _BOLD_OFF), (_ITAL_ON, _ITAL_OFF)):
        text = re.sub(f"{on}(\\s+)", f"\\1{on}", text)
        text = re.sub(f"(\\s+){off}", f"{off}\\1", text)
        text = text.replace(on + off, "")
        # Adjacent runs (</b><b>) merge into one.
        text = text.replace(off + on, "")
    text = text.replace(_BOLD_ON, "**").replace(_BOLD_OFF, "**")
    text = text.replace(_ITAL_ON, "*").replace(_ITAL_OFF, "*")
    lines = [re.sub(r" +", " ", ln).strip() for ln in text.split(_LINE_BREAK)]
    # Leading and trailing breaks carry nothing; inner blank lines would
    # read as a new paragraph, so runs of breaks collapse to one.
    lines = [ln for ln in lines if ln]
    lines = [_LEADING_MARKER_RE.sub(r"\1\\\2\3", ln) for ln in lines]
    return "\n".join(lines)


def html_to_marks(html: Any) -> tuple[str, list[str]]:
    """AGOL's HTML -> ``(catalogue text with marks, dropped styling)``.

    ``dropped`` lists, in plain words and without repeats, the styling
    that marks cannot hold (colour, font size, underline, images,
    tables and so on). The words themselves are always kept.
    """
    if html is None or str(html).strip() == "":
        return "", []
    raw = str(html)
    if "<" not in raw and "&" not in raw:
        # Plain text as stored by an older push: keep its line breaks.
        lines = [ln for ln in _clean_lines(raw)]
        text = "\n".join(lines)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return "\n".join(
            _LEADING_MARKER_RE.sub(r"\1\\\2\3", _escape_literal(ln))
            for ln in text.split("\n")
        ), []
    builder = _MarksBuilder()
    try:
        builder.feed(raw)
        builder.close()
        builder.finish()
    except Exception:  # noqa: BLE001 - never let odd HTML stop a sync
        text = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]*>", " ", raw))).strip()
        return _escape_literal(text), ["formatting that could not be read"]
    return "\n\n".join(builder.blocks), builder.dropped


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def canonical_marks(text: Any) -> str:
    """The one spelling of catalogue text used for comparison.

    Pushes the text through both converters, so two texts that give
    the same formatting on AGOL compare equal however they were typed.
    """
    return html_to_marks(marks_to_html(text))[0]


def _plain_words(html: Any) -> tuple[str, bool]:
    """``(whitespace-collapsed words, is it one unformatted block?)``."""
    raw = "" if html is None else str(html)
    simple = True
    blocks = 0
    for m in re.finditer(r"<\s*(/?)\s*([a-zA-Z0-9]+)([^>]*)>", raw):
        closing, tag, rest = m.group(1), m.group(2).lower(), m.group(3)
        if tag not in ("p", "div", "span") or "style" in rest.lower():
            simple = False
        elif tag != "span" and not closing:
            blocks += 1
    if blocks > 1:
        simple = False
    words = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]*>", " ", raw)))
    return words.replace(" ", " ").strip(), simple


def matches_agol(catalogue_text: Any, agol_html: Any) -> bool:
    """True when AGOL already shows what the catalogue text says.

    Two ways to match:

    * the HTML AGOL holds converts to the same marks as the catalogue
      text, with no styling that marks cannot hold (a heading counts
      as such styling, so it is picked up and rewritten as bold); or
    * AGOL holds a single unformatted block (plain text from a push
      made before formatting existed, possibly wrapped in one ``<p>``
      by AGOL's own editor) with the same words as the catalogue text.
    """
    agol_marks, dropped = html_to_marks(agol_html)
    if not dropped and canonical_marks(catalogue_text) == canonical_marks(agol_marks):
        return True
    words, simple = _plain_words(agol_html)
    if simple:
        cat = "" if catalogue_text is None else str(catalogue_text)
        cat_words = re.sub(r"\s+", " ", cat.replace(" ", " ")).strip()
        return cat_words == words
    return False
