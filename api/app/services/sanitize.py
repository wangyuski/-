"""Strict HTML whitelist sanitization for doc material body_html (T-11).

Only allows paragraphs, headings, lists, bold/emphasis, same-origin /img/ images,
and tables. Strips all scripts, styles, SVGs, iframes, objects, embeds, inline
styles, event handlers, and external/non-/img/ image sources.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

import nh3

ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        # Paragraphs & line breaks
        "p",
        "br",
        # Headings
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        # Lists
        "ul",
        "ol",
        "li",
        # Bold / emphasis
        "strong",
        "b",
        "em",
        "i",
        # Images (src strictly restricted to same-origin /img/...)
        "img",
        # Tables
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "colgroup",
        "col",
        "caption",
    }
)

# Tags removed along with ALL their inner content
CLEAN_CONTENT_TAGS: frozenset[str] = frozenset(
    {
        "script",
        "style",
        "iframe",
        "svg",
        "object",
        "embed",
        "math",
        "noscript",
        "template",
        "applet",
        "title",
        "head",
    }
)

ALLOWED_ATTRIBUTES: dict[str, set[str]] = {
    "img": {"src", "alt", "title"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
    "col": {"span"},
    "colgroup": {"span"},
}

# Only same-origin paths under /img/ with safe filename characters (no traversal, no protocol)
_SAFE_IMG_SRC_RE = re.compile(r"^/img/[A-Za-z0-9._/-]+$")


def is_safe_img_src(src: str | None) -> bool:
    """Return True iff src is a safe same-origin /img/... path without traversal."""
    if not src:
        return False
    value = src.strip()
    if not _SAFE_IMG_SRC_RE.match(value):
        return False
    if ".." in value or "//" in value or "\\" in value:
        return False
    rel = value[len("/img/") :]
    segments = rel.split("/")
    if not segments or any(seg in {"", ".", ".."} or seg.startswith(".") for seg in segments):
        return False
    return True


def _attribute_filter(tag: str, attr: str, value: str) -> str | None:
    if tag == "img" and attr == "src":
        cleaned = value.strip()
        return cleaned if is_safe_img_src(cleaned) else None
    if tag in ("td", "th") and attr in ("colspan", "rowspan"):
        cleaned = value.strip()
        if cleaned.isascii() and cleaned.isdigit() and 1 <= int(cleaned) <= 100:
            return cleaned
        return None
    if tag in ("col", "colgroup") and attr == "span":
        cleaned = value.strip()
        if cleaned.isascii() and cleaned.isdigit() and 1 <= int(cleaned) <= 100:
            return cleaned
        return None
    return value


_CLEANER = nh3.Cleaner(
    tags=set(ALLOWED_TAGS),
    clean_content_tags=set(CLEAN_CONTENT_TAGS),
    attributes={tag: set(attrs) for tag, attrs in ALLOWED_ATTRIBUTES.items()},
    attribute_filter=_attribute_filter,
    strip_comments=True,
    link_rel=None,
    url_schemes=set(),
)


class _DropSrcLessImgParser(HTMLParser):
    """Post-pass over nh3-canonicalized HTML to remove <img> tags whose src was stripped."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []

    def _keep_img(self, attrs: list[tuple[str, str | None]]) -> bool:
        for name, val in attrs:
            if name.lower() == "src":
                return is_safe_img_src(val)
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "img" and not self._keep_img(attrs):
            return
        raw = self.get_starttag_text()
        if raw:
            self._parts.append(raw)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "img" and not self._keep_img(attrs):
            return
        raw = self.get_starttag_text()
        if raw:
            self._parts.append(raw)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "img":
            return
        self._parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self._parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._parts.append(f"&#{name};")

    def get_html(self) -> str:
        return "".join(self._parts)


def sanitize_html(raw_html: str) -> str:
    """Sanitize rich-text HTML against the strict whitelist and drop invalid <img> tags."""
    if not raw_html:
        return ""
    cleaned = _CLEANER.clean(raw_html)
    if "<img" not in cleaned.lower():
        return cleaned
    parser = _DropSrcLessImgParser()
    parser.feed(cleaned)
    parser.close()
    return parser.get_html()
