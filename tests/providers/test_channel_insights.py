"""Channel-insight provider methods: request building and parsing (HTTP mocked)."""

from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from providers.exceptions import APIError
from providers.facebook import FacebookProvider
from providers.google_business import GoogleBusinessProvider, verification_state
from providers.instagram import InstagramProvider, online_followers_grid
from providers.threads import ThreadsProvider
from providers.tiktok import TikTokProvider
from providers.youtube import YouTubeProvider


def _response(body: dict) -> MagicMock:
    return MagicMock(json=MagicMock(return_value=body))


def _breakdown(dimension: str, results: list[tuple[str, int]]) -> dict:
    return {
        "data": [
            {
                "name": "follower_demographics",
                "total_value": {
                    "breakdowns": [
                        {
                            "dimension_keys": [dimension],
                            "results": [{"dimension_values": [k], "value": v} for k, v in results],
                        }
                    ]
                },
            }
        ]
    }


# ---------------------------------------------------------------------------
# Instagram
# ---------------------------------------------------------------------------


class TestInstagram:
    def _provider(self):
        return InstagramProvider({"app_id": "a", "app_secret": "s", "ig_user_id": "1784"})

    @patch.object(InstagramProvider, "_request")
    def test_profile_extras(self, mock_request):
        mock_request.return_value = _response(
            {
                "username": "droix",
                "biography": "Handhelds",
                "website": "https://droix.net",
                "followers_count": 1200,
                "follows_count": 80,
                "media_count": 312,
            }
        )
        out = self._provider().get_channel_profile_extras("tok")

        args, kwargs = mock_request.call_args
        assert args[1].endswith("/1784")
        assert "biography" in kwargs["params"]["fields"]
        assert out == {
            "profile_url": "https://www.instagram.com/droix/",
            "bio": "Handhelds",
            "website": "https://droix.net",
            "following_count": 80,
            "media_count": 312,
            "follower_count": 1200,
        }

    @patch.object(InstagramProvider, "_request")
    def test_demographics_one_call_per_breakdown_and_partial_failure(self, mock_request):
        def answer(method, url, *, access_token, params):
            assert params["metric"] == "follower_demographics"
            assert params["period"] == "lifetime"
            assert params["timeframe"] == "this_month"
            assert params["metric_type"] == "total_value"
            if params["breakdown"] == "city":
                raise APIError("(#100) not enough followers", status_code=400)
            return _response(_breakdown(params["breakdown"], [("GB", 10), ("US", 30)]))

        mock_request.side_effect = answer
        out = self._provider().get_channel_demographics("tok")

        assert [c.kwargs["params"]["breakdown"] for c in mock_request.call_args_list] == [
            "age",
            "gender",
            "country",
            "city",
        ]
        assert out["source"] == "followers" and out["unit"] == "count"
        assert out["country"][0] == {"key": "US", "label": "US", "value": 30}
        assert "city" not in out

    @patch.object(InstagramProvider, "_request")
    def test_demographics_all_failing_raises(self, mock_request):
        mock_request.side_effect = APIError("(#100) needs 100 followers", status_code=400)
        with pytest.raises(APIError):
            self._provider().get_channel_demographics("tok")

    def test_online_followers_grid_converts_pacific_hours_to_utc(self):
        # end_time 2026-11-03T08:00Z = 2026-11-03 00:00 PST, so the counts are
        # for Monday 2026-11-02 (PST, UTC-8). 00:00 PST Monday = 08:00 UTC Monday.
        values = [{"value": {"0": 10, "23": 40}, "end_time": "2026-11-03T08:00:00+0000"}]
        out = online_followers_grid(values)

        assert out["tz"] == "UTC"
        assert len(out["grid"]) == 7 and all(len(row) == 24 for row in out["grid"])
        assert out["grid"][0][8] == 10
        # 23:00 PST Monday = 07:00 UTC Tuesday.
        assert out["grid"][1][7] == 40

    def test_online_followers_grid_averages_and_handles_dst(self):
        values = [
            # Summer: Monday 2026-07-06 (PDT, UTC-7): 00:00 PDT = 07:00 UTC.
            {"value": {"0": 10}, "end_time": "2026-07-07T07:00:00+0000"},
            # Next Monday, same hour.
            {"value": {"0": 30}, "end_time": "2026-07-14T07:00:00+0000"},
        ]
        assert online_followers_grid(values)["grid"][0][7] == 20

    def test_online_followers_grid_empty_for_small_accounts(self):
        assert online_followers_grid([{"value": {}, "end_time": "2026-11-03T08:00:00+0000"}]) == {}
        assert online_followers_grid([]) == {}

    @patch.object(InstagramProvider, "_request")
    def test_online_followers_request(self, mock_request):
        mock_request.return_value = _response({"data": [{"name": "online_followers", "values": []}]})
        assert self._provider().get_channel_online_followers("tok") == {}
        params = mock_request.call_args.kwargs["params"]
        assert params["metric"] == "online_followers" and params["period"] == "lifetime"
        # The full 30-day window: without it Meta returns only the (usually
        # still empty) last two days (seen live).
        assert params["until"] - params["since"] == 29 * 86400


# ---------------------------------------------------------------------------
# Facebook
# ---------------------------------------------------------------------------


class TestFacebook:
    def _provider(self):
        return FacebookProvider({"app_id": "a", "app_secret": "s", "page_id": "99"})

    @patch.object(FacebookProvider, "_request")
    def test_profile_extras(self, mock_request):
        mock_request.return_value = _response(
            {
                "about": "Gaming handhelds",
                "link": "https://www.facebook.com/droix",
                "category": "Electronics",
                "website": "https://droix.net",
                "cover": {"source": "https://cdn/cover.jpg"},
                "followers_count": 5000,
                "verification_status": "blue_verified",
            }
        )
        out = self._provider().get_channel_profile_extras("tok")
        assert out == {
            "bio": "Gaming handhelds",
            "profile_url": "https://www.facebook.com/droix",
            "category": "Electronics",
            "website": "https://droix.net",
            "cover_url": "https://cdn/cover.jpg",
            "verified": True,
            "follower_count": 5000,
        }
        assert mock_request.call_args.args[1].endswith("/99")

    @patch.object(FacebookProvider, "_request")
    def test_profile_extras_retries_without_retired_field(self, mock_request):
        mock_request.side_effect = [
            APIError("(#100) Tried accessing nonexisting field (verification_status)", status_code=400),
            _response({"about": "x"}),
        ]
        out = self._provider().get_channel_profile_extras("tok")
        assert out == {"bio": "x"}
        assert "verification_status" not in mock_request.call_args.kwargs["params"]["fields"]

    @patch.object(FacebookProvider, "_request")
    def test_demographics_falls_back_to_older_metric_names(self, mock_request):
        def answer(method, url, *, access_token, params):
            if params["metric"] == "page_follows_country":
                raise APIError("(#100) invalid metric", status_code=400)
            if params["metric"] == "page_fans_country":
                return _response({"data": [{"values": [{"value": {"GB": 3, "US": 9}}]}]})
            return _response({"data": []})

        mock_request.side_effect = answer
        out = self._provider().get_channel_demographics("tok")
        assert out["country"] == [
            {"key": "US", "label": "US", "value": 9},
            {"key": "GB", "label": "GB", "value": 3},
        ]
        assert out["city"] == []

    @patch.object(FacebookProvider, "_request")
    def test_demographics_all_retired_raises(self, mock_request):
        mock_request.side_effect = APIError("(#100) invalid metric", status_code=400)
        with pytest.raises(APIError):
            self._provider().get_channel_demographics("tok")


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


class TestThreads:
    @patch.object(ThreadsProvider, "_request")
    def test_profile_extras_with_followers(self, mock_request):
        mock_request.side_effect = [
            _response({"username": "droix", "threads_biography": "Hi", "is_verified": False}),
            _response({"data": [{"name": "followers_count", "total_value": {"value": 321}}]}),
        ]
        out = ThreadsProvider({}).get_channel_profile_extras("tok")
        assert out == {
            "profile_url": "https://www.threads.com/@droix",
            "bio": "Hi",
            "verified": False,
            "follower_count": 321,
        }
        assert mock_request.call_args.kwargs["params"] == {"metric": "followers_count"}

    @patch.object(ThreadsProvider, "_request")
    def test_profile_extras_survive_refused_follower_insight(self, mock_request):
        mock_request.side_effect = [
            _response({"username": "droix"}),
            APIError("insights unavailable", status_code=400),
        ]
        assert ThreadsProvider({}).get_channel_profile_extras("tok") == {
            "profile_url": "https://www.threads.com/@droix"
        }

    @patch.object(ThreadsProvider, "_request")
    def test_demographics(self, mock_request):
        mock_request.side_effect = lambda method, url, *, access_token, params: _response(
            _breakdown(params["breakdown"], [("x", 1)])
        )
        out = ThreadsProvider({}).get_channel_demographics("tok")
        assert {"country", "city", "age", "gender"} <= set(out)
        assert mock_request.call_args.args[1].endswith("/me/threads_insights")


# ---------------------------------------------------------------------------
# YouTube
# ---------------------------------------------------------------------------


def _report(columns: list[str], rows: list[list]) -> dict:
    return {"columnHeaders": [{"name": c} for c in columns], "rows": rows}


START, END = date(2026, 11, 1), date(2026, 11, 28)


class TestYouTube:
    @patch.object(YouTubeProvider, "_request")
    def test_profile_extras(self, mock_request):
        mock_request.return_value = _response(
            {
                "items": [
                    {"id": "UCother", "snippet": {}},
                    {
                        "id": "UCdroix",
                        "snippet": {"customUrl": "@droix", "description": "Reviews"},
                        "statistics": {"viewCount": "1000", "videoCount": "12", "subscriberCount": "77"},
                        "brandingSettings": {"image": {"bannerExternalUrl": "https://yt/banner"}},
                    },
                ]
            }
        )
        out = YouTubeProvider({}).get_channel_profile_extras("tok", "UCdroix")
        assert out == {
            "profile_url": "https://www.youtube.com/@droix",
            "bio": "Reviews",
            "banner_url": "https://yt/banner",
            "view_count": 1000,
            "video_count": 12,
            "follower_count": 77,
        }
        assert "brandingSettings" in mock_request.call_args.kwargs["params"]["part"]

    @patch.object(YouTubeProvider, "_request")
    def test_content_split(self, mock_request):
        mock_request.return_value = _response(
            _report(
                ["creatorContentType", "views", "estimatedMinutesWatched"],
                # The API answers in camelCase despite the docs (seen live).
                [["videoOnDemand", 50, 300], ["shorts", 900, 120]],
            )
        )
        out = YouTubeProvider({}).get_channel_content_split("tok", "UCdroix", START, END)
        params = mock_request.call_args.kwargs["params"]
        assert params["ids"] == "channel==UCdroix"
        assert params["dimensions"] == "creatorContentType"
        assert params["startDate"] == "2026-11-01" and params["endDate"] == "2026-11-28"
        assert out == {
            "range_days": 28,
            "metric": "views",
            "rows": [
                {"key": "SHORTS", "label": "Shorts", "views": 900, "watch_minutes": 120},
                {"key": "VIDEO_ON_DEMAND", "label": "Long videos", "views": 50, "watch_minutes": 300},
            ],
        }

    @patch.object(YouTubeProvider, "_request")
    def test_traffic_sources_have_readable_labels(self, mock_request):
        mock_request.return_value = _response(
            _report(["insightTrafficSourceType", "views"], [["YT_SEARCH", 40], ["RELATED_VIDEO", 60], ["NEW_X", 1]])
        )
        out = YouTubeProvider({}).get_channel_traffic_sources("tok", None, START, END)
        assert mock_request.call_args.kwargs["params"]["ids"] == "channel==MINE"
        assert [(r["key"], r["label"], r["views"]) for r in out["rows"]] == [
            ("RELATED_VIDEO", "Suggested videos", 60),
            ("YT_SEARCH", "YouTube search", 40),
            ("NEW_X", "New x", 1),
        ]

    @patch.object(YouTubeProvider, "_request")
    def test_demographics(self, mock_request):
        mock_request.side_effect = [
            _response(
                _report(
                    ["ageGroup", "gender", "viewerPercentage"],
                    [["age18-24", "male", 30.0], ["age18-24", "female", 10.0], ["age65-", "male", 60.0]],
                )
            ),
            _response(_report(["country", "views"], [["GB", 75], ["US", 25]])),
        ]
        out = YouTubeProvider({}).get_channel_demographics("tok", "UC", START, END)
        assert out["source"] == "viewers" and out["unit"] == "percent"
        assert out["age"] == [
            {"key": "age65-", "label": "65+", "value": 60.0},
            {"key": "age18-24", "label": "18-24", "value": 40.0},
        ]
        assert out["gender"][0] == {"key": "male", "label": "Male", "value": 90.0}
        assert out["country"] == [
            {"key": "GB", "label": "GB", "value": 75.0},
            {"key": "US", "label": "US", "value": 25.0},
        ]

    @patch.object(YouTubeProvider, "_request")
    def test_demographics_empty_channel(self, mock_request):
        mock_request.side_effect = [_response({"columnHeaders": []}), _response({"columnHeaders": []})]
        out = YouTubeProvider({}).get_channel_demographics("tok", "UC", START, END)
        assert out == {"source": "viewers", "unit": "percent", "country": []}

    @patch.object(YouTubeProvider, "_request")
    def test_top_content_joins_titles_from_one_videos_list(self, mock_request):
        mock_request.side_effect = [
            _response(_report(["video", "views", "likes", "comments"], [["v1", 100, 5, 2], ["v2", 50, 1, 0]])),
            _response(
                {
                    "items": [
                        {
                            "id": "v1",
                            "snippet": {"title": "Review &amp; test", "thumbnails": {"medium": {"url": "t1"}}},
                        }
                    ]
                }
            ),
        ]
        out = YouTubeProvider({}).get_channel_top_content("tok", "UC", START, END)
        report_params = mock_request.call_args_list[0].kwargs["params"]
        assert report_params["sort"] == "-views" and report_params["maxResults"] == 10
        assert mock_request.call_args_list[1].kwargs["params"] == {"part": "snippet", "id": "v1,v2"}
        assert out["rows"][0] == {
            "id": "v1",
            "title": "Review & test",
            "thumbnail_url": "t1",
            "url": "https://www.youtube.com/watch?v=v1",
            "views": 100,
            "likes": 5,
            "comments": 2,
        }
        assert out["rows"][1]["title"] == ""


# ---------------------------------------------------------------------------
# Google Business Profile
# ---------------------------------------------------------------------------


class TestGoogleBusiness:
    def _provider(self):
        return GoogleBusinessProvider(
            {"client_id": "c", "client_secret": "s", "account_id": "accounts/1", "location_id": "locations/2"}
        )

    @patch.object(GoogleBusinessProvider, "_request")
    def test_profile_extras(self, mock_request):
        def answer(method, url, *, access_token, params=None):
            if url.endswith("/reviews"):
                assert url == "https://mybusiness.googleapis.com/v4/accounts/1/locations/2/reviews"
                assert params == {"pageSize": 1}
                return _response({"averageRating": 4.66667, "totalReviewCount": 31})
            if "mybusinessverifications" in url:
                assert url.endswith("/v1/locations/2/VoiceOfMerchantState")
                return _response({"hasVoiceOfMerchant": True})
            assert params == {"readMask": "metadata"}
            return _response({"metadata": {"mapsUri": "https://maps.google.com/?cid=1"}})

        mock_request.side_effect = answer
        assert self._provider().get_channel_profile_extras("tok") == {
            "rating": 4.67,
            "review_count": 31,
            "maps_url": "https://maps.google.com/?cid=1",
            "verification_state": "verified",
        }

    @patch.object(GoogleBusinessProvider, "_request")
    def test_unverified_location_keeps_what_answers(self, mock_request):
        def answer(method, url, *, access_token, params=None):
            if url.endswith("/reviews"):
                raise APIError("403 The caller does not have permission", status_code=403)
            if "mybusinessverifications" in url:
                return _response({"verify": {"hasPendingVerification": True}})
            return _response({})

        mock_request.side_effect = answer
        assert self._provider().get_channel_profile_extras("tok") == {"verification_state": "pending"}

    @patch.object(GoogleBusinessProvider, "_request")
    def test_everything_refused_raises(self, mock_request):
        mock_request.side_effect = APIError("403", status_code=403)
        with pytest.raises(APIError):
            self._provider().get_channel_profile_extras("tok")

    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            ({"hasVoiceOfMerchant": True}, "verified"),
            ({"complyWithGuidelines": {"recommendationReason": "BUSINESS_LOCATION_SUSPENDED"}}, "suspended"),
            ({"waitForVoiceOfMerchant": {}}, "pending"),
            ({"verify": {"hasPendingVerification": False}}, "unverified"),
            ({}, "unverified"),
        ],
    )
    def test_verification_state(self, state, expected):
        assert verification_state(state) == expected


# ---------------------------------------------------------------------------
# TikTok
# ---------------------------------------------------------------------------


def _tiktok_user(**user) -> MagicMock:
    return _response({"data": {"user": user}, "error": {"code": "ok", "message": ""}})


SCOPE_ERROR = APIError(
    "TikTok API error 401",
    status_code=401,
    raw_response={"error": {"code": "scope_not_authorized", "message": "scope not authorized"}},
)


class TestTikTok:
    def _provider(self):
        return TikTokProvider({"client_key": "k", "client_secret": "s"})

    @patch.object(TikTokProvider, "_request")
    def test_profile_extras_full_grant(self, mock_request):
        mock_request.return_value = _tiktok_user(
            open_id="o",
            username="droix",
            bio_description="Handhelds",
            is_verified=True,
            profile_deep_link="https://vm.tiktok.com/x",
            follower_count=900,
            following_count=10,
            likes_count=5000,
            video_count=40,
        )
        out = self._provider().get_channel_profile_extras("tok")
        assert out == {
            "bio": "Handhelds",
            "verified": True,
            "profile_url": "https://www.tiktok.com/@droix",
            "following_count": 10,
            "likes_count": 5000,
            "video_count": 40,
            "follower_count": 900,
        }
        fields = mock_request.call_args.kwargs["params"]["fields"].split(",")
        assert {"follower_count", "bio_description", "is_verified", "profile_deep_link"} <= set(fields)

    @patch.object(TikTokProvider, "_request")
    def test_old_grant_falls_back_to_the_fields_it_allows(self, mock_request):
        def answer(method, url, *, access_token, params):
            fields = params["fields"].split(",")
            if "follower_count" in fields and "username" in fields:
                raise SCOPE_ERROR  # the full request
            if "username" in fields:
                raise SCOPE_ERROR  # user.info.profile not granted
            if "follower_count" in fields:
                return _tiktok_user(open_id="o", follower_count=12)
            return _tiktok_user(open_id="o")

        mock_request.side_effect = answer
        assert self._provider().get_channel_profile_extras("tok") == {"follower_count": 12}

    @patch.object(TikTokProvider, "_request")
    def test_basic_only_grant(self, mock_request):
        mock_request.side_effect = [SCOPE_ERROR, SCOPE_ERROR, SCOPE_ERROR, _tiktok_user(open_id="o")]
        assert self._provider().get_channel_profile_extras("tok") == {}
        assert mock_request.call_args.kwargs["params"]["fields"] == "open_id,avatar_url,display_name"

    @patch.object(TikTokProvider, "_request")
    def test_non_scope_error_propagates(self, mock_request):
        mock_request.side_effect = APIError("TikTok API error 500", status_code=500)
        with pytest.raises(APIError):
            self._provider().get_channel_profile_extras("tok")

    @patch.object(TikTokProvider, "_request")
    def test_error_in_200_body_is_raised(self, mock_request):
        mock_request.return_value = _response({"data": {}, "error": {"code": "access_token_invalid"}})
        with pytest.raises(APIError, match="access_token_invalid"):
            self._provider().get_channel_profile_extras("tok")

    def test_profile_scopes_are_analytics_only(self, settings):
        settings.TIKTOK_REQUEST_PROFILE_SCOPES = True
        provider = self._provider()
        assert {"user.info.profile", "user.info.stats"} <= set(provider.analytics_only_scopes)
        provider.include_analytics_scopes = False
        assert provider.required_scopes == ["user.info.basic", "video.publish", "video.upload"]
