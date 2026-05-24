"""
Base model abstractions for the entire Breathe ESG platform.

Design Principles:
1. UUID Primary Keys: Prevent enumeration attacks, support distributed systems.
2. Timestamped: Every record knows when it was created and last modified.
3. User Trackable: Every record knows WHO created and last modified it.
4. Soft Deletable: Records are never truly deleted (preserves audit trails).
5. Tenant Scoped: All business data belongs to an Organization.
"""
import uuid
from django.db import models
from django.conf import settings  # Use settings.AUTH_USER_MODEL to avoid circular imports


class UUIDPrimaryKeyMixin(models.Model):
    """Replaces auto-incrementing ID with UUID4 for security and portability."""
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier generated as UUID4. Never exposed sequentially."
    )

    class Meta:
        abstract = True


class TimestampedMixin(models.Model):
    """Adds created_at and updated_at timestamps. Critical for emission factor vintage tracking."""
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text="Timestamp when this record was first created. Immutable."
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="Timestamp when this record was last modified."
    )

    class Meta:
        abstract = True


class UserTrackableMixin(models.Model):
    """Tracks which user created and last modified each record. Required for audit defense."""
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_created",
        help_text="User who created this record. SET_NULL preserves record if user is deleted."
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_updated",
        help_text="User who last modified this record."
    )

    class Meta:
        abstract = True


class SoftDeletableMixin(models.Model):
    """Implements soft deletion. Carbon data is never truly deleted - it may have been reported historically."""
    is_deleted = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Soft deletion flag. True means logically deleted but physically preserved."
    )
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when this record was soft-deleted."
    )
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_deleted",
        help_text="User who performed the soft deletion."
    )

    class Meta:
        abstract = True


class BaseManager(models.Manager):
    """Custom manager that automatically excludes soft-deleted records from default queries."""
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)


class BaseModel(UUIDPrimaryKeyMixin, TimestampedMixin, UserTrackableMixin, SoftDeletableMixin, models.Model):
    """Universal base model combining UUID, timestamps, user tracking, and soft deletion."""
    objects = BaseManager()
    all_objects = models.Manager()

    class Meta:
        abstract = True
        ordering = ["-created_at"]


class TenantModel(BaseModel):
    """
    Base model for all data belonging to a specific client organization.

    Multi-tenancy: Single Database, Shared Schema with application-level isolation.
    Every query MUST filter by organization_id. Database indexes ensure performance.
    """
    # Use string reference to avoid circular import with organizations app
    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="%(class)s_set",
        db_index=True,
        help_text="The client organization that owns this record."
    )

    class Meta:
        abstract = True
