"""YouTube settings (DROIX): the shared validator, the option lists, and the composer panel.

No test here talks to YouTube: ``YOUTUBE_LIVE_OPTIONS`` is off in test settings,
and the live-list tests turn it on with the provider mocked.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer import youtube_settings as ys
from apps.composer.models import PlatformPost, Post
from apps.composer.services import clone_post, publish_blocker
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email="yt-owner@example.com", password="testpass123", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="YT Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="YT Workspace")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="youtube",
            account_platform_id="UC-droix",
            account_name="DROIX",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.client.force_login(self.user)

    def _image(self, mime="image/jpeg", media_type="image", workspace=None):
        return MediaAsset.objects.create(
            organization=self.org,
            workspace=workspace or self.workspace,
            uploaded_by=self.user,
            file="test/thumb.jpg",
            filename="thumb.jpg",
            media_type=media_type,
            mime_type=mime,
        )


# ---------------------------------------------------------------------------
# clean_settings / settings_errors
# ---------------------------------------------------------------------------


class CleanSettingsTests(_Base):
    def test_every_field_maps_to_its_platform_extra_key(self):
        image = self._image()
        updates = ys.clean_settings(
            {
                "privacy_status": "unlisted",
                "made_for_kids": False,
                "tags": ["gpd", "win 5", "gpd"],
                "thumbnail_asset_id": str(image.id),
                "category_id": "28",
                "schedule_mode": "upload_now",
                "contains_synthetic_media": True,
                "has_paid_product_placement": False,
                "notify_subscribers": False,
                "license": "creativeCommon",
                "embeddable": True,
                "public_stats_viewable": False,
                "recording_date": "2026-11-30",
                "default_language": "en-GB",
                "default_audio_language": "en-GB",
                "localizations": {"de": {"title": "Titel", "description": "Beschreibung"}},
            },
            account=self.account,
            workspace=self.workspace,
        )
        assert updates == {
            "privacy_status": "unlisted",
            "self_declared_made_for_kids": False,
            "tags": ["gpd", "win 5"],
            "thumbnail_asset_id": str(image.id),
            "category_id": "28",
            "schedule_mode": "upload_now",
            "contains_synthetic_media": True,
            "has_paid_product_placement": False,
            "notify_subscribers": False,
            "license": "creativeCommon",
            "embeddable": True,
            "public_stats_viewable": False,
            "recording_date": "2026-11-30",
            "default_language": "en-GB",
            "default_audio_language": "en-GB",
            "localizations": {"de": {"title": "Titel", "description": "Beschreibung"}},
        }

    def test_null_means_remove(self):
        updates = ys.clean_settings({"category_id": None, "has_paid_product_placement": None}, account=self.account)
        assert updates == {"category_id": None, "has_paid_product_placement": None}
        merged = ys.apply_updates({"category_id": "28", "has_paid_product_placement": True, "tags": ["a"]}, updates)
        assert merged == {"tags": ["a"]}

    def test_language_codes_are_youtube_ids(self):
        for good in ("es", "en-GB", "de", "fr", "it", "ru"):
            assert ys.clean_settings({"default_language": good}, account=self.account) == {"default_language": good}
        with pytest.raises(ys.YouTubeSettingsError) as exc:
            ys.clean_settings({"default_language": "es-ES"}, account=self.account)
        assert "es-ES" in str(exc.value)
        with pytest.raises(ys.YouTubeSettingsError):
            ys.clean_settings({"default_audio_language": "english"}, account=self.account)
        with pytest.raises(ys.YouTubeSettingsError):
            ys.clean_settings({"localizations": {"es-ES": {"title": "Título"}}}, account=self.account)

    def test_localization_limits(self):
        with pytest.raises(ys.YouTubeSettingsError) as exc:
            ys.clean_settings(
                {
                    "localizations": {
                        "ja": {"title": "タイトル", "description": "日" * 1700},  # 5,100 bytes
                        "de": {"title": "<Titel>", "description": ""},
                        "fr": {"title": "", "description": "no title"},
                        "it": {"title": "t" * 101},
                    }
                },
                account=self.account,
            )
        errors = exc.value.errors
        assert any("localizations.ja.description" in e and "bytes" in e for e in errors)
        assert any("localizations.de.title" in e and "<" in e for e in errors)
        assert any("localizations.fr needs a title" in e for e in errors)
        assert any("localizations.it.title" in e and "100" in e for e in errors)

    def test_tags_are_counted_like_youtube(self):
        tags = [f"tag number {i:03d} long" for i in range(25)]  # 19 chars + 2 quotes each
        with pytest.raises(ys.YouTubeSettingsError) as exc:
            ys.clean_settings({"tags": tags}, account=self.account)
        assert "quotes" in str(exc.value)
        with pytest.raises(ys.YouTubeSettingsError):
            ys.clean_settings({"tags": ["<script>"]}, account=self.account)
        with pytest.raises(ys.YouTubeSettingsError):
            ys.clean_settings({"tags": "a,b"}, account=self.account)

    def test_category_must_be_assignable(self):
        with pytest.raises(ys.YouTubeSettingsError):
            ys.clean_settings({"category_id": "18"}, account=self.account)  # Short Movies: not assignable
        assert ys.clean_settings({"category_id": 28}, account=self.account) == {"category_id": "28"}

    def test_types_and_enums(self):
        with pytest.raises(ys.YouTubeSettingsError) as exc:
            ys.clean_settings(
                {
                    "privacy_status": "hidden",
                    "embeddable": "yes",
                    "license": "gpl",
                    "schedule_mode": "later",
                    "recording_date": "30/11/2026",
                    "nonsense": 1,
                },
                account=self.account,
            )
        assert len(exc.value.errors) == 6

    def test_thumbnail_must_be_a_jpeg_or_png_in_the_workspace(self):
        other_ws = Workspace.objects.create(organization=self.org, name="Other")
        foreign = self._image(workspace=other_ws)
        video = self._image(mime="video/mp4", media_type="video")
        webp = self._image(mime="image/webp")
        png = self._image(mime="image/png")
        for bad in (foreign, video, webp):
            with pytest.raises(ys.YouTubeSettingsError):
                ys.clean_settings({"thumbnail_asset_id": str(bad.id)}, account=self.account, workspace=self.workspace)
        with pytest.raises(ys.YouTubeSettingsError):
            ys.clean_settings({"thumbnail_asset_id": "not-a-uuid"}, account=self.account, workspace=self.workspace)
        assert ys.clean_settings(
            {"thumbnail_asset_id": str(png.id)}, account=self.account, workspace=self.workspace
        ) == {"thumbnail_asset_id": str(png.id)}

    def test_cross_field_rules(self):
        assert ys.settings_errors({"localizations": {"de": {"title": "T"}}}, self.account) == [
            "Translations need a video language: set the video language too."
        ]
        errors = ys.settings_errors({"default_language": "de", "localizations": {"de": {"title": "T"}}}, self.account)
        assert any("video language itself" in e for e in errors)
        errors = ys.settings_errors({"default_audio_language": "zh-Hans"}, self.account)
        assert errors and "zh-Hans" in errors[0]
        assert ys.settings_errors({"default_language": "en-GB", "category_id": "28"}, self.account) == []

    def test_updated_settings_only_for_youtube(self):
        tiktok = SocialAccount.objects.create(
            workspace=self.workspace, platform="tiktok", account_platform_id="tt", account_name="TT"
        )
        with pytest.raises(ys.YouTubeSettingsError):
            ys.updated_settings(tiktok, {}, {"category_id": "28"})
        with pytest.raises(ys.YouTubeSettingsError):
            ys.updated_settings(self.account, {}, {"localizations": {"de": {"title": "T"}}})
        assert ys.updated_settings(self.account, {"tags": ["a"]}, {"category_id": "28"}) == {
            "tags": ["a"],
            "category_id": "28",
        }

    def test_api_settings_shape(self):
        settings = ys.api_settings({"self_declared_made_for_kids": True, "schedule_mode": "upload_now"})
        assert list(settings) == list(ys.API_FIELDS)
        assert settings["made_for_kids"] is True
        assert settings["schedule_mode"] == "upload_now"
        assert settings["tags"] == []
        assert settings["category_id"] is None

    def test_json_schema_has_every_field_and_no_refs(self):
        schema = ys.json_schema()
        assert set(schema["properties"]) == set(ys.API_FIELDS)
        assert "$ref" not in str(schema)


# ---------------------------------------------------------------------------
# Option lists
# ---------------------------------------------------------------------------


class OptionListTests(_Base):
    def test_fallback_without_live_options(self):
        rows, source = ys.categories(self.account)
        assert source == "fallback"
        assert {"id": "28", "title": "Science & Technology"} in rows
        rows, source = ys.languages(self.account)
        assert source == "fallback"
        ids = {r["id"] for r in rows}
        assert {"es", "en-GB", "de", "fr", "it", "ru", "pt", "zh-CN"} <= ids
        assert "es-ES" not in ids

    @override_settings(YOUTUBE_LIVE_OPTIONS=True)
    def test_live_lists_are_read_once_and_cached(self):
        provider = MagicMock()
        provider.get_channel_country.return_value = "GB"
        provider.list_video_categories.return_value = [{"id": "28", "title": "Science & Technology"}]
        provider.list_i18n_languages.return_value = [{"id": "xx", "name": "Test language"}]
        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            for _ in range(2):
                assert ys.categories(self.account) == ([{"id": "28", "title": "Science & Technology"}], "youtube")
                assert ys.languages(self.account) == ([{"id": "xx", "name": "Test language"}], "youtube")
        provider.list_video_categories.assert_called_once_with("tok", region_code="GB", hl="en_GB")
        provider.list_i18n_languages.assert_called_once()
        provider.get_channel_country.assert_called_once_with("tok", "UC-droix")
        # The live language list is now the authority for validation.
        assert ys.clean_settings({"default_language": "xx"}, account=self.account) == {"default_language": "xx"}
        with pytest.raises(ys.YouTubeSettingsError):
            ys.clean_settings({"default_language": "de"}, account=self.account)

    @override_settings(YOUTUBE_LIVE_OPTIONS=True)
    def test_a_failed_read_falls_back_and_backs_off(self):
        with patch("apps.publisher.engine._provider_and_access_token", side_effect=RuntimeError("no token")) as token:
            assert ys.languages(self.account)[1] == "fallback"
            assert ys.languages(self.account)[1] == "fallback"
        assert token.call_count == 1

    def test_options_endpoint(self):
        url = reverse(
            "composer:youtube_options", kwargs={"workspace_id": self.workspace.id, "account_id": self.account.id}
        )
        body = self.client.get(url).json()
        assert body["source"] == {"categories": "fallback", "languages": "fallback"}
        assert {"id": "28", "title": "Science & Technology"} in body["categories"]
        assert any(row["id"] == "en-GB" for row in body["languages"])


# ---------------------------------------------------------------------------
# Composer save
# ---------------------------------------------------------------------------


class ComposerSaveTests(_Base):
    def setUp(self):
        super().setUp()
        self.save_url = reverse("composer:save_post", kwargs={"workspace_id": self.workspace.id})

    def _payload(self, **fields):
        acc = self.account.id
        payload = {
            "action": "save_draft",
            "title": "GPD Win 5 review",
            "caption": "body",
            "tags": "",
            "selected_accounts": str(acc),
            f"yt_privacy_status_{acc}": "public",
            f"yt_tags_{acc}": "gpd, win 5",
        }
        payload.update({key.format(acc=acc): value for key, value in fields.items()})
        return payload

    def _settings_fields(self, **overrides):
        fields = {
            "yt_settings_present_{acc}": "1",
            "yt_category_id_{acc}": "28",
            "yt_paid_promotion_{acc}": "no",
            "yt_notify_subscribers_{acc}": "true",
            "yt_license_{acc}": "youtube",
            "yt_embeddable_{acc}": "true",
            "yt_public_stats_viewable_{acc}": "true",
            "yt_contains_synthetic_media_{acc}": "true",
            "yt_recording_date_{acc}": "2026-11-30",
        }
        fields.update(overrides)
        return fields

    def _pp(self):
        post = Post.objects.filter(workspace=self.workspace).order_by("-created_at").first()
        return PlatformPost.objects.get(post=post, social_account=self.account)

    def test_more_settings_round_trip(self):
        response = self.client.post(self.save_url, data=self._payload(**self._settings_fields()))
        assert response.status_code in (200, 204, 302), response.content
        extra = self._pp().platform_extra
        assert extra["category_id"] == "28"
        assert extra["has_paid_product_placement"] is False
        assert extra["notify_subscribers"] is True
        assert extra["license"] == "youtube"
        assert extra["embeddable"] is True
        assert extra["public_stats_viewable"] is True
        assert extra["contains_synthetic_media"] is True
        assert extra["recording_date"] == "2026-11-30"

    def test_paid_promotion_is_tri_state_and_unset_by_default(self):
        self.client.post(self.save_url, data=self._payload(**self._settings_fields(**{"yt_paid_promotion_{acc}": ""})))
        assert "has_paid_product_placement" not in self._pp().platform_extra
        self.client.post(
            self.save_url, data=self._payload(**self._settings_fields(**{"yt_paid_promotion_{acc}": "yes"}))
        )
        assert self._pp().platform_extra["has_paid_product_placement"] is True

    def test_unchecked_boxes_store_false_and_blank_category_keeps_youtube_default(self):
        fields = self._settings_fields(
            **{"yt_category_id_{acc}": "", "yt_license_{acc}": "", "yt_recording_date_{acc}": ""}
        )
        for key in (
            "yt_notify_subscribers_{acc}",
            "yt_embeddable_{acc}",
            "yt_public_stats_viewable_{acc}",
            "yt_contains_synthetic_media_{acc}",
        ):
            fields.pop(key)
        self.client.post(self.save_url, data=self._payload(**fields))
        extra = self._pp().platform_extra
        assert extra["notify_subscribers"] is False
        assert extra["embeddable"] is False
        assert extra["public_stats_viewable"] is False
        assert extra["contains_synthetic_media"] is False
        for key in ("category_id", "license", "recording_date"):
            assert key not in extra

    def test_languages_round_trip(self):
        acc = self.account.id
        data = self._payload()
        data.update(
            {
                f"yt_languages_present_{acc}": "1",
                f"yt_default_language_{acc}": "en-GB",
                f"yt_default_audio_language_{acc}": "en-GB",
                f"yt_loc_lang_{acc}": ["de", "", "es"],
                f"yt_loc_title_{acc}": ["Titel", "", "Título"],
                f"yt_loc_description_{acc}": ["Beschreibung", "", "Descripción"],
            }
        )
        response = self.client.post(self.save_url, data=data)
        assert response.status_code in (200, 204, 302), response.content
        extra = self._pp().platform_extra
        assert extra["default_language"] == "en-GB"
        assert extra["default_audio_language"] == "en-GB"
        assert extra["localizations"] == {
            "de": {"title": "Titel", "description": "Beschreibung"},
            "es": {"title": "Título", "description": "Descripción"},
        }

    def test_unknown_language_is_refused_on_save(self):
        acc = self.account.id
        response = self.client.post(
            self.save_url,
            data=self._payload(
                **{f"yt_languages_present_{acc}": "1", f"yt_default_language_{acc}": "es-ES"},
            ),
        )
        assert response.status_code == 400
        assert "es-ES" in str(response.json()["errors"]["youtube"])
        assert not Post.objects.filter(workspace=self.workspace).exists()

    def test_translation_problems_are_refused(self):
        acc = self.account.id
        data = self._payload()
        data.update(
            {
                f"yt_languages_present_{acc}": "1",
                f"yt_default_language_{acc}": "en-GB",
                f"yt_loc_lang_{acc}": ["de", "de", ""],
                f"yt_loc_title_{acc}": ["A", "B", "orphan"],
                f"yt_loc_description_{acc}": ["", "", ""],
            }
        )
        response = self.client.post(self.save_url, data=data)
        assert response.status_code == 400
        errors = " ".join(response.json()["errors"]["youtube"])
        assert "two translations for 'de'" in errors
        assert "no language chosen" in errors

    def test_translations_without_a_video_language_are_refused(self):
        acc = self.account.id
        data = self._payload()
        data.update(
            {
                f"yt_languages_present_{acc}": "1",
                f"yt_loc_lang_{acc}": ["de"],
                f"yt_loc_title_{acc}": ["Titel"],
                f"yt_loc_description_{acc}": [""],
            }
        )
        response = self.client.post(self.save_url, data=data)
        assert response.status_code == 400
        assert "video language" in str(response.json()["errors"])

    def test_saves_without_the_markers_keep_api_set_values(self):
        self.client.post(self.save_url, data=self._payload())
        pp = self._pp()
        api_set = {
            "category_id": "28",
            "has_paid_product_placement": False,
            "notify_subscribers": False,
            "license": "creativeCommon",
            "embeddable": False,
            "public_stats_viewable": False,
            "recording_date": "2026-11-30",
            "default_language": "en-GB",
            "default_audio_language": "en-GB",
            "localizations": {"de": {"title": "T", "description": ""}},
            "contains_synthetic_media": True,
            "youtube_remote": {"platform_post": str(pp.id), "thumbnail": {"status": "set"}},
        }
        pp.platform_extra = {**pp.platform_extra, **api_set}
        pp.save(update_fields=["platform_extra"])
        edit_url = reverse("composer:save_post_edit", kwargs={"workspace_id": self.workspace.id, "post_id": pp.post_id})
        self.client.post(edit_url, data=self._payload(**{"yt_tags_{acc}": "changed"}))
        pp.refresh_from_db()
        for key, value in api_set.items():
            assert pp.platform_extra[key] == value, key
        assert pp.platform_extra["tags"] == ["changed"]

    def test_tags_count_quotes_around_spaces(self):
        acc = self.account.id
        tags = ",".join(f"tag number {i:03d} long" for i in range(25))
        self.client.post(self.save_url, data=self._payload(**{f"yt_tags_{acc}": tags}))
        from providers.youtube import youtube_tags_length

        stored = self._pp().platform_extra["tags"]
        assert youtube_tags_length(stored) <= 500
        assert len(stored) == 22  # 22 x 21 + 21 commas = 483; one more would be 505

    def test_compose_page_renders_the_panel_fields(self):
        self.client.post(self.save_url, data=self._payload(**self._settings_fields()))
        pp = self._pp()
        url = reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": pp.post_id})
        body = self.client.get(url).content.decode()
        for marker in ("yt_settings_present_", "yt_languages_present_", "yt_loc_lang_", "composer-youtube-options"):
            assert marker in body
        # The captions/playlists partial is optional until its branch lands.
        from apps.common.templatetags.common_extras import template_exists

        assert template_exists("composer/compose.html") is True
        assert template_exists("composer/partials/does-not-exist.html") is False


class PublishBlockerAndCloneTests(_Base):
    def test_unknown_language_blocks_publishing(self):
        reason = publish_blocker(
            self.account, media_types={"video"}, platform_extra={"default_language": "es-ES", "tags": []}
        )
        assert reason.startswith("YouTube:") and "es-ES" in reason
        assert publish_blocker(self.account, media_types={"video"}, platform_extra={"default_language": "es"}) == ""

    def test_clone_drops_the_video_record(self):
        post = Post.objects.create(workspace=self.workspace, author=self.user, title="T", caption="C")
        pp = PlatformPost.objects.create(
            post=post,
            social_account=self.account,
            status="published",
            platform_post_id="vid123",
            platform_extra={"category_id": "28", "youtube_remote": {"deleted_at": "2026-12-01T00:00:00+00:00"}},
        )
        pp.platform_extra["youtube_remote"]["platform_post"] = str(pp.id)
        pp.save(update_fields=["platform_extra"])
        clone = clone_post(post)
        extra = clone.platform_posts.get().platform_extra
        assert extra == {"category_id": "28"}
