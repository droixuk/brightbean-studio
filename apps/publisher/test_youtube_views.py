"""Composer panel for YouTube captions and playlists (DROIX): views and the include partial."""

import shutil
import tempfile
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.publisher.models import YouTubeCaptionTrack, YouTubePlaylistItem
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nCiao\n"


class PanelViewTest(TestCase):
    def setUp(self):
        cache.clear()
        media = tempfile.mkdtemp()
        media_override = override_settings(MEDIA_ROOT=media)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, media, True)

        self.user = User.objects.create_user(
            email="owner@example.com", password="pw", name="Owner", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="Org")
        self.ws = Workspace.objects.create(organization=self.org, name="WS")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user, workspace=self.ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        self.account = SocialAccount.objects.create(
            workspace=self.ws,
            platform="youtube",
            account_platform_id="UC1",
            account_name="DROIX",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.post = Post.objects.create(workspace=self.ws, author=self.user, title="Review", caption="c")
        self.pp = PlatformPost.objects.create(post=self.post, social_account=self.account, status="draft")
        self.client.force_login(self.user)

        self.provider = MagicMock()
        self.provider.list_playlists.return_value = [
            {"id": "PLreviews", "title": "Reviews", "privacy_status": "public", "item_count": 4}
        ]
        provider_patch = patch("apps.publisher.engine._provider_and_access_token", return_value=(self.provider, "tok"))
        provider_patch.start()
        self.addCleanup(provider_patch.stop)
        enqueue_patch = patch("apps.publisher.youtube_followups.enqueue")
        self.enqueue = enqueue_patch.start()
        self.addCleanup(enqueue_patch.stop)

    def _url(self, name, **extra):
        kwargs = {"workspace_id": self.ws.id, "post_id": self.post.id, "account_id": self.account.id, **extra}
        return reverse(f"youtube_followups:{name}", kwargs=kwargs)

    def test_panel_lists_tracks_and_channel_playlists(self):
        YouTubeCaptionTrack.objects.create(
            platform_post=self.pp,
            language="it",
            original_filename="it.srt",
            file="x/it.srt",
            status="failed",
            error="YouTube rejected the Italian caption track: bad file.",
        )
        YouTubePlaylistItem.objects.create(platform_post=self.pp, playlist_id="PLreviews", playlist_title="Reviews")

        r = self.client.get(self._url("panel"))

        self.assertEqual(r.status_code, 200)
        body = r.content.decode()
        self.assertIn(f'id="ytcp-panel-{self.pp.id}"', body)
        self.assertIn("Italian", body)
        self.assertIn("YouTube rejected the Italian caption track: bad file.", body)
        self.assertIn("Waits for the upload", body)  # the playlist, video not uploaded yet
        self.assertIn('value="PLreviews"', body)
        self.assertIn("checked", body)
        self.assertIn('form="ytcp-detached"', body)
        self.assertIn('hx-params="caption_language,caption_name,caption_file"', body)

    def test_panel_for_an_unsaved_channel_says_so(self):
        other = SocialAccount.objects.create(
            workspace=self.ws,
            platform="youtube",
            account_platform_id="UC2",
            account_name="Second",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        r = self.client.get(self._url("panel", account_id=other.id))
        self.assertEqual(r.status_code, 200)
        self.assertIn("Save the post with this YouTube channel selected", r.content.decode())

    def test_upload_replace_and_errors_render_in_the_panel(self):
        r = self.client.post(
            self._url("caption_upload"),
            {"caption_language": "it", "caption_name": "", "caption_file": SimpleUploadedFile("it.srt", SRT)},
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Caption track added.", r.content.decode())
        track = YouTubeCaptionTrack.objects.get()
        self.assertEqual((track.language, track.status), ("it", "pending"))

        r = self.client.post(
            self._url("caption_upload"),
            {"caption_language": "pt-BR", "caption_file": SimpleUploadedFile("pt.srt", SRT)},
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Use &#x27;pt&#x27;", r.content.decode())
        self.assertEqual(YouTubeCaptionTrack.objects.count(), 1)

    def test_delete_and_playlists(self):
        self.client.post(
            self._url("caption_upload"),
            {"caption_language": "it", "caption_file": SimpleUploadedFile("it.srt", SRT)},
        )
        track = YouTubeCaptionTrack.objects.get()

        r = self.client.post(self._url("caption_delete", track_id=track.id))
        self.assertIn("Caption track removed.", r.content.decode())
        self.assertFalse(YouTubeCaptionTrack.objects.exists())

        r = self.client.post(self._url("playlists_set"), {"playlist_ids": ["PLreviews"]})
        self.assertIn("Playlists saved.", r.content.decode())
        self.assertEqual(list(YouTubePlaylistItem.objects.values_list("playlist_id", flat=True)), ["PLreviews"])

        self.client.post(self._url("playlists_set"), {})
        self.assertFalse(YouTubePlaylistItem.objects.exists())

    def test_viewers_can_look_but_not_change(self):
        viewer = User.objects.create_user(
            email="viewer@example.com", password="pw", name="Viewer", tos_accepted_at=timezone.now()
        )
        OrgMembership.objects.create(user=viewer, organization=self.org, org_role=OrgMembership.OrgRole.MEMBER)
        WorkspaceMembership.objects.create(
            user=viewer, workspace=self.ws, workspace_role=WorkspaceMembership.WorkspaceRole.VIEWER
        )
        self.client.force_login(viewer)

        r = self.client.get(self._url("panel"))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Upload caption", r.content.decode())
        r = self.client.post(
            self._url("caption_upload"),
            {"caption_language": "it", "caption_file": SimpleUploadedFile("it.srt", SRT)},
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client.post(self._url("playlists_set"), {"playlist_ids": ["PLx"]}).status_code, 403)

    def test_other_workspaces_are_refused(self):
        stranger = User.objects.create_user(
            email="stranger@example.com", password="pw", name="S", tos_accepted_at=timezone.now()
        )
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(self._url("panel")).status_code, 403)


class IncludePartialTest(TestCase):
    def test_saved_post_loads_the_panel_for_the_alpine_account(self):
        org = Organization.objects.create(name="Org")
        ws = Workspace.objects.create(organization=org, name="WS")
        post = Post.objects.create(workspace=ws, caption="c")

        html = render_to_string("composer/partials/youtube_captions_playlists.html", {"workspace": ws, "post": post})

        self.assertIn(f"/workspace/{ws.id}/youtube/posts/{post.id}/accounts/", html)
        self.assertIn(".replace('00000000-0000-0000-0000-000000000000', accId)", html)
        self.assertIn("htmx.ajax('GET'", html)

    def test_unsaved_post_explains_instead(self):
        html = render_to_string("composer/partials/youtube_captions_playlists.html", {"workspace": None, "post": None})
        self.assertIn("Save the post to add caption files", html)
