import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def highlight_terms(text, terms):
    """``text`` escaped, with every one of ``terms`` wrapped in ``<mark>``."""
    escaped = escape(text or "")
    wanted = sorted({escape(str(term)) for term in (terms or []) if term}, key=len, reverse=True)
    if not wanted:
        return escaped
    pattern = re.compile("|".join(re.escape(term) for term in wanted), re.IGNORECASE)
    return mark_safe(  # noqa: S308 - the text and the terms are escaped above
        pattern.sub(lambda match: f'<mark class="reputation-mark">{match.group(0)}</mark>', escaped)
    )
