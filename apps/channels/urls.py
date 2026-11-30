from django.urls import path

from . import views

app_name = "channels"

urlpatterns = [
    # ?tab=overview|queue|posts|analytics|audience|business
    path("<uuid:account_id>/", views.detail, name="detail"),
]
