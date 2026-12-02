"""Template helpers for a YouTube post's video (DROIX).

``{% youtube_video_state pp as yt %}`` then
``{% include "partials/_youtube_video_state.html" with yt=yt %}`` shows the
state badge, Watch/Studio links and copyable URL and embed code wherever a
YouTube post is listed. The publish time is shown in ``display_timezone``
when the page has one (the calendar), else in the workspace's time zone.
"""

from __future__ import annotations

from django import template
from django.utils.html import format_html, format_html_join

register = template.Library()


@register.simple_tag(takes_context=True)
def youtube_video_state(context, pp):
    """:func:`apps.publisher.youtube_readback.video_state` for ``pp``, or None."""
    from apps.publisher.youtube_readback import video_state

    try:
        social_account = pp.social_account
    except Exception:
        return None
    if getattr(social_account, "platform", "") != "youtube":
        return None
    tz = context.get("display_timezone")
    if not tz:
        cache = context.render_context.setdefault("youtube_video_tz", {})
        workspace_id = getattr(pp.post, "workspace_id", None)
        if workspace_id not in cache:
            try:
                cache[workspace_id] = pp.post.workspace.effective_timezone
            except Exception:
                cache[workspace_id] = None
        tz = cache[workspace_id]
    try:
        return video_state(pp, tz=tz)
    except Exception:
        return None


@register.filter
def yt_number(value) -> str:
    """1234567 -> 1,234,567; None -> —."""
    if value is None or value == "":
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{int(number):,}" if number == int(number) else f"{number:,.1f}"


@register.filter
def yt_bytes(value) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


@register.filter
def yt_bitrate(value) -> str:
    try:
        bps = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{bps / 1_000_000:.1f} Mbps" if bps >= 1_000_000 else f"{bps / 1000:.0f} kbps"


@register.filter
def yt_seconds(value) -> str:
    """3723 -> 1:02:03; 95 -> 1:35."""
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return "—"
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


@register.filter
def yt_percent(value, digits: int = 1) -> str:
    try:
        return f"{float(value):.{int(digits)}f}%"
    except (TypeError, ValueError):
        return "—"


@register.filter
def yt_ratio_percent(value) -> str:
    """0.1234 -> 12.3% (a ratio the API reports as 0..1)."""
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


@register.simple_tag
def retention_chart(points, width: int = 320, height: int = 120):
    """Inline SVG of the audience retention curve.

    ``points`` are the report's ``retention`` rows (``ratio`` 0.01..1 along the
    video, ``watch_ratio`` the share still watching, which can exceed 1 when
    parts are re-watched). The y axis runs from 0 to at least 100 %, so curves
    from different videos read the same.
    """
    rows = [p for p in points or [] if isinstance(p, dict)]
    if not rows:
        return ""
    pad_l, pad_b, pad_t = 28, 14, 4
    inner_w, inner_h = width - pad_l - 2, height - pad_b - pad_t
    top = max(1.0, max(float(p.get("watch_ratio") or 0) for p in rows))

    def xy(ratio, value):
        return pad_l + float(ratio) * inner_w, pad_t + inner_h - (float(value) / top) * inner_h

    coords = [xy(p.get("ratio") or 0, p.get("watch_ratio") or 0) for p in rows]
    line = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(coords))
    fill = f"{line} L{coords[-1][0]:.1f},{pad_t + inner_h} L{coords[0][0]:.1f},{pad_t + inner_h} Z"
    grid = format_html_join(
        "",
        '<line x1="{}" x2="{}" y1="{}" y2="{}" stroke="var(--neutral-100, #F5F5F4)" stroke-width="1"/>'
        '<text x="{}" y="{}" font-size="9" text-anchor="end" fill="var(--text-tertiary, #A8A29E)">{}%</text>',
        (
            (pad_l, width - 2, y, y, pad_l - 4, y + 3, int(level * 100))
            for level in (0, 0.5, 1.0)
            for y in [pad_t + inner_h - (level / top) * inner_h]
        ),
    )
    x_labels = format_html_join(
        "",
        '<text x="{}" y="{}" font-size="9" text-anchor="{}" fill="var(--text-tertiary, #A8A29E)">{}</text>',
        (
            (pad_l + r * inner_w, height - 2, anchor, label)
            for r, anchor, label in ((0, "start", "0%"), (0.5, "middle", "50%"), (1, "end", "100%"))
        ),
    )
    return format_html(
        '<svg viewBox="0 0 {w} {h}" width="100%" height="{h}" preserveAspectRatio="none" role="img" '
        'aria-label="Audience retention" style="display:block">{grid}{xl}'
        '<path d="{fill}" fill="var(--primary, #F97316)" fill-opacity="0.12" stroke="none"/>'
        '<path d="{line}" fill="none" stroke="var(--primary, #F97316)" stroke-width="1.8" '
        'stroke-linejoin="round"/></svg>',
        w=width,
        h=height,
        grid=grid,
        xl=x_labels,
        fill=fill,
        line=line,
    )
