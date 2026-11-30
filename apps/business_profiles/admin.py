from django.contrib import admin

from .models import LocationSnapshot, ProfileChange


@admin.register(LocationSnapshot)
class LocationSnapshotAdmin(admin.ModelAdmin):
    list_display = ("social_account", "workspace", "last_synced_at", "sync_error")
    readonly_fields = [f.name for f in LocationSnapshot._meta.fields]


@admin.register(ProfileChange)
class ProfileChangeAdmin(admin.ModelAdmin):
    list_display = ("social_account", "kind", "status", "user", "created_at")
    list_filter = ("kind", "status")
    readonly_fields = [f.name for f in ProfileChange._meta.fields]
