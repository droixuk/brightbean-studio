from django.urls import path

from . import views

app_name = "reputation"

urlpatterns = [
    path("", views.index, name="index"),
    path("settings/", views.settings_page, name="settings"),
    path("check/", views.check_now, name="check_now"),
    path("review-all/", views.review_all, name="review_all"),
    path("subreddits/add/", views.add_subreddit, name="add_subreddit"),
    path("threads/mute/", views.mute_thread, name="mute_thread"),
    path("threads/unmute/", views.unmute_thread, name="unmute_thread"),
    path("mentions/<uuid:mention_id>/status/", views.set_status, name="set_status"),
    path("mentions/<uuid:mention_id>/upvoted/", views.set_upvoted, name="set_upvoted"),
]
