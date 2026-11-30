"""Plain-text helpers for message bodies that platforms deliver as HTML."""

import html
import re

# Only the tags platforms actually put in comment/status HTML. A blanket
# ``<[^>]+>`` would also eat plain text such as "a <b and c> d" or "<3 you>".
_BREAK_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_PARAGRAPH_RE = re.compile(r"</p>\s*<p[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"</?(?:a|b|i|s|u|p|span|strong|em|del|ins|code|pre)(?:\s[^>]*)?/?>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"<[^>]+>")


def html_to_text(value: str | None, *, is_html: bool = False) -> str:
    """Turn comment HTML (``<br>``, ``<a>``, ``&#39;``) into the text it shows.

    Line breaks and paragraph boundaries become newlines, known inline tags
    are dropped and entities are decoded. Safe to run on text that is already
    plain: it has no tags to drop and, at worst, decodes a literal entity.

    ``is_html=True`` is for input known to be HTML (a literal ``<`` arrives
    as ``&lt;``), where every tag can be dropped safely.
    """
    if not value:
        return ""
    text = _PARAGRAPH_RE.sub("\n\n", value)
    text = _BREAK_RE.sub("\n", text)
    text = (_ANY_TAG_RE if is_html else _TAG_RE).sub("", text)
    return html.unescape(text)
