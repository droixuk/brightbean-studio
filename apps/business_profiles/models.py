"""Cached Google Business Profile location data and the edits made from here."""

from django.conf import settings
from django.db import models

from apps.common.managers import WorkspaceScopedManager


class LocationSnapshot(models.Model):
    """The last copy of one GBP location fetched from Google.

    The page renders from this rather than calling Google on every view: the
    project's Business Profile quota is shared by every location and user.
    ``location`` is our (the merchant's) version; ``google_location`` is
    Google's, and ``diff_mask`` names the top-level fields where they differ.
    ``pending_mask`` names fields whose edits are still being moderated.
    """

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    social_account = models.OneToOneField(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="business_profile_snapshot",
    )
    location = models.JSONField(default=dict, blank=True)
    google_location = models.JSONField(default=dict, blank=True)
    diff_mask = models.JSONField(default=list, blank=True)
    pending_mask = models.JSONField(default=list, blank=True)
    attributes = models.JSONField(default=list, blank=True)
    # Metadata that changes rarely (valid attributes and more-hours types for
    # the location's categories), refreshed when stale or categories change.
    attribute_metadata = models.JSONField(default=list, blank=True)
    more_hours_types = models.JSONField(default=list, blank=True)
    metadata_category_key = models.CharField(max_length=1000, blank=True, default="")
    metadata_synced_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    sync_error = models.TextField(blank=True, default="")

    objects = WorkspaceScopedManager()

    class Meta:
        db_table = "business_profiles_location_snapshot"

    def __str__(self):
        return f"Snapshot of {self.social_account_id}"


class ProfileChange(models.Model):
    """One write to Google made from this app, and what Google did with it."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending with Google"
        ACCEPTED = "accepted", "Live"
        REJECTED = "rejected", "Not kept by Google"
        SUPERSEDED = "superseded", "Replaced by a later edit"
        ERROR = "error", "Failed"

    class Kind(models.TextChoices):
        HOURS = "hours", "Hours"
        HOLIDAYS = "holidays", "Holiday hours"
        INFO = "info", "Profile info"
        ATTRIBUTES = "attributes", "Attributes"
        ACCEPT_GOOGLE = "accept_google", "Accepted Google's value"
        KEEP_OURS = "keep_ours", "Kept our value"

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="business_profile_changes",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    fields = models.JSONField(default=list)
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = WorkspaceScopedManager()

    class Meta:
        db_table = "business_profiles_profile_change"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["social_account", "-created_at"])]

    def __str__(self):
        return f"{self.get_kind_display()} ({self.get_status_display()})"
