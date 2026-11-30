from django.urls import path

from . import views

app_name = "channels"

urlpatterns = [
    # ?tab=overview|queue|posts|analytics|audience|business
    path("<uuid:account_id>/", views.detail, name="detail"),
    path("<uuid:account_id>/kpis/", views.kpis, name="kpis"),
    path("<uuid:account_id>/goal/", views.save_goal, name="save_goal"),
    path("<uuid:account_id>/pause/", views.set_paused, name="set_paused"),
    path("<uuid:account_id>/copy-schedule/", views.copy_schedule, name="copy_schedule"),
]
