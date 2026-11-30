from django.urls import path

from . import views

app_name = "business_profiles"

urlpatterns = [
    path("<uuid:account_id>/", views.profile, name="profile"),
    path("<uuid:account_id>/sync/", views.sync_now, name="sync"),
    path("<uuid:account_id>/hours/", views.save_hours, name="save_hours"),
    path("<uuid:account_id>/holidays/", views.save_holidays, name="save_holidays"),
    path("<uuid:account_id>/info/", views.save_info, name="save_info"),
    path("<uuid:account_id>/attributes/", views.save_attributes, name="save_attributes"),
    path("<uuid:account_id>/resolve/", views.resolve_update, name="resolve"),
    path("<uuid:account_id>/categories/", views.category_search, name="category_search"),
]
