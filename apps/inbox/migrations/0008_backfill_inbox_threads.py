"""Backfill threads, direction and clean bodies on existing inbox rows.

For every account that has inbox rows, in one pass and without per-row
queries (one read of the account's rows, one read of its sent replies, then
``bulk_update`` in batches):

a. YouTube and Mastodon bodies: HTML (``<br>``, ``<a>``, ``&#39;``) becomes
   plain text; auto sentiment is re-run on changed bodies (the classifier is
   a local keyword match). ``api_refreshed_at`` is left alone.
b. ``direction``: the YouTube channel's own comments (author channel id ==
   the account's channel id) and platform copies of replies sent from
   Brightbean become outbound and are no longer unread/open.
c. ``parent_message`` = thread root: comments via ``extra.parent_id``
   (walking up a reply-of-a-reply chain); DMs grouped by
   ``extra.conversation_id`` / customer ``extra.sender_id``, root = earliest.
   A reply whose root is not stored stays NULL (adopted when it arrives).
d. ``last_activity_at`` on roots; NULL on non-roots.
   Also: YouTube ``sender_handle`` (was the opaque UC… channel id) becomes the
   display name, the id moving to ``extra.author_channel_id``;
   ``extra.post_id`` = ``video_id``; ``related_post`` is linked where the
   account has a PlatformPost with that id.
e. Deletes the fake "comment" rows the YouTube PubSubHubbub webhook used to
   store for new videos (sender "YouTube", ``extra.entry_id``), and their
   notification copies.

Backwards is a no-op: the schema migration before this one owns the columns.
"""

from django.db import migrations

BATCH_SIZE = 2000
_MAX_DEPTH = 5


def _parent_id(row) -> str:
    extra = row.extra if isinstance(row.extra, dict) else {}
    parent_id = str(extra.get("parent_id") or "")
    if parent_id in {
        "",
        row.platform_message_id,
        str(extra.get("post_id") or ""),
        str(extra.get("stored_post_id") or ""),
    }:
        return ""
    return parent_id


def _delete_fake_video_rows(message_model, notification_model) -> int:
    fake = message_model.objects.filter(
        social_account__platform="youtube", sender_name="YouTube", extra__has_key="entry_id"
    )
    ids = [str(pk) for pk in fake.values_list("pk", flat=True)]
    for offset in range(0, len(ids), 500):
        notification_model.objects.filter(data__message_id__in=ids[offset : offset + 500]).delete()
    deleted, _ = fake.delete()
    return deleted


def _dm_groups(dms) -> list[list]:
    """Union DM rows sharing a conversation id or a customer id."""
    parent: dict = {}

    def find(key):
        while parent.setdefault(key, key) != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def union(a, b):
        parent[find(a)] = find(b)

    for row in dms:
        extra = row.extra if isinstance(row.extra, dict) else {}
        keys = [("row", row.pk)]
        if extra.get("conversation_id"):
            keys.append(("conv", str(extra["conversation_id"])))
        if extra.get("sender_id"):
            keys.append(("sender", str(extra["sender_id"])))
        for key in keys[1:]:
            union(keys[0], key)
    groups: dict = {}
    for row in dms:
        groups.setdefault(find(("row", row.pk)), []).append(row)
    return list(groups.values())


def backfill_threads(apps, batch_size: int = BATCH_SIZE) -> dict:
    from apps.inbox.sentiment import analyze_sentiment
    from providers.text import html_to_text

    InboxMessage = apps.get_model("inbox", "InboxMessage")
    InboxReply = apps.get_model("inbox", "InboxReply")
    SocialAccount = apps.get_model("social_accounts", "SocialAccount")
    Notification = apps.get_model("notifications", "Notification")
    PlatformPost = apps.get_model("composer", "PlatformPost")

    stats = {"deleted_fake": _delete_fake_video_rows(InboxMessage, Notification), "updated": 0}

    account_ids = InboxMessage.objects.values_list("social_account_id", flat=True).distinct()
    for account in SocialAccount.objects.filter(pk__in=list(account_ids)).only("id", "platform", "account_platform_id"):
        rows = list(
            InboxMessage.objects.filter(social_account_id=account.pk)
            .only(
                "id",
                "platform_message_id",
                "message_type",
                "body",
                "sentiment",
                "sentiment_source",
                "status",
                "direction",
                "parent_message_id",
                "last_activity_at",
                "extra",
                "sender_handle",
                "sender_name",
                "related_post_id",
                "received_at",
                "created_at",
            )
            .iterator(chunk_size=batch_size)
        )
        if not rows:
            continue
        sent = list(
            InboxReply.objects.filter(inbox_message__social_account_id=account.pk, status="sent").values_list(
                "inbox_message_id", "platform_reply_id", "sent_at"
            )
        )
        reply_ids = {pid for _, pid, _ in sent if pid}
        reply_activity: dict = {}
        for message_id, _, sent_at in sent:
            if sent_at and (message_id not in reply_activity or sent_at > reply_activity[message_id]):
                reply_activity[message_id] = sent_at

        def snapshot(row):
            return (
                row.body,
                row.sentiment,
                row.direction,
                row.status,
                row.parent_message_id,
                row.last_activity_at,
                row.sender_handle,
                row.related_post_id,
                dict(row.extra) if isinstance(row.extra, dict) else row.extra,
            )

        changed: dict = {}
        original = {row.pk: snapshot(row) for row in rows}
        posts = dict(
            PlatformPost.objects.filter(social_account_id=account.pk)
            .exclude(platform_post_id="")
            .values_list("platform_post_id", "id")
        )

        # a + b: bodies and direction.
        own_channel = str(account.account_platform_id or "") if account.platform == "youtube" else ""
        for row in rows:
            extra = row.extra if isinstance(row.extra, dict) else {}
            if account.platform in ("youtube", "mastodon") and row.body:
                body = html_to_text(row.body)
                if body != row.body:
                    row.body = body
                    if row.sentiment_source == "auto":
                        row.sentiment = analyze_sentiment(body)
            author = str(extra.get("author_channel_id") or "")
            own = bool(own_channel) and own_channel in {row.sender_handle, author}
            if own or row.platform_message_id in reply_ids:
                row.direction = "outbound"
                if row.status in ("unread", "open"):
                    row.status = "resolved"
                if row.sentiment_source == "auto":
                    row.sentiment = "neutral"
            if account.platform == "youtube" and isinstance(row.extra, dict):
                # The handle used to be the opaque channel id; keep that as
                # author_channel_id and show the display name instead.
                handle = row.sender_handle or ""
                if handle.startswith("UC") and len(handle) == 24 and " " not in handle:
                    row.extra.setdefault("author_channel_id", handle)
                    row.sender_handle = row.sender_name or handle
                if row.extra.get("video_id") and not row.extra.get("post_id"):
                    row.extra["post_id"] = row.extra["video_id"]
            if not row.related_post_id and posts:
                key = str(extra.get("stored_post_id") or extra.get("post_id") or extra.get("video_id") or "")
                if key in posts:
                    row.related_post_id = posts[key]

        # c: threading.
        by_pmid = {row.platform_message_id: row for row in rows}
        dms = []
        for row in rows:
            extra = row.extra if isinstance(row.extra, dict) else {}
            if row.message_type == "dm" and (extra.get("conversation_id") or extra.get("sender_id")):
                dms.append(row)
                continue
            parent_id = _parent_id(row)
            root = None
            node = row
            for _ in range(_MAX_DEPTH):
                if not parent_id:
                    root = node
                    break
                parent = by_pmid.get(parent_id)
                if parent is None or parent.pk == row.pk:
                    root = None if parent is None else row
                    break
                node = parent
                parent_id = _parent_id(parent)
            else:
                root = None
            row.parent_message_id = None if root is None or root.pk == row.pk else root.pk
        for group in _dm_groups(dms):
            group.sort(key=lambda r: (r.received_at, r.created_at, str(r.pk)))
            root = group[0]
            root.parent_message_id = None
            for row in group[1:]:
                row.parent_message_id = root.pk

        # d: last activity on roots.
        activity: dict = {}
        for row in rows:
            key = row.parent_message_id or row.pk
            candidates = [row.received_at, reply_activity.get(row.pk)]
            for ts in candidates:
                if ts is not None and (key not in activity or ts > activity[key]):
                    activity[key] = ts
        for row in rows:
            row.last_activity_at = None if row.parent_message_id else activity.get(row.pk, row.received_at)

        for row in rows:
            if snapshot(row) != original[row.pk]:
                changed[row.pk] = row
        if changed:
            InboxMessage.objects.bulk_update(
                list(changed.values()),
                [
                    "body",
                    "sentiment",
                    "direction",
                    "status",
                    "parent_message",
                    "last_activity_at",
                    "sender_handle",
                    "related_post",
                    "extra",
                ],
                batch_size=batch_size,
            )
            stats["updated"] += len(changed)
    return stats


def forwards(apps, schema_editor):
    backfill_threads(apps)


class Migration(migrations.Migration):
    dependencies = [
        ("inbox", "0007_inbox_threads"),
        ("composer", "0023_platformpost_youtube_video_checked_at"),
        ("notifications", "0005_notificationdelivery_batch_claimed_at"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
