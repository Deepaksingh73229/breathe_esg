"""
Audit Log models.

Implements an append-only audit trail.

Design Decisions:
1. Separate table (not Django's built-in admin log) for full control
2. JSONB changed_fields for flexibility across different table schemas
3. IP address and user agent for security forensics
4. No foreign keys to business tables (uses UUID strings) to prevent cascade deletion issues
5. No soft deletion - audit logs are NEVER deleted

What gets logged:
- ActivityRecord edits (what changed, from what, to what)
- Review state transitions (pending -> approved, etc.)
- IngestionRun status changes
- Manual data entry
- Bulk operations
"""
from django.db import models
from django.contrib.auth import get_user_model
from apps.core.models import UUIDPrimaryKeyMixin, TimestampedMixin

User = get_user_model()


class AuditLog(UUIDPrimaryKeyMixin, TimestampedMixin, models.Model):
    """
    Immutable audit log entry.

    Every significant action in the system creates one of these.
    The table is append-only: records are INSERTed, never UPDATEd or DELETEd.

    Fields:
    - table_name: Which table was affected (e.g., "activities_activityrecord")
    - record_id: UUID of the affected record
    - action: Type of action (create, update, delete, review_transition, etc.)
    - changed_fields: JSON snapshot of what changed
    - performed_by: User who did it
    - ip_address: Client IP for security
    - user_agent: Browser/client info
    """

    ACTION_CHOICES = [
        ("create", "Create"),
        ("update", "Update"),
        ("delete", "Delete"),
        ("review_transition", "Review State Transition"),
        ("bulk_approve", "Bulk Approve"),
        ("bulk_reject", "Bulk Reject"),
        ("ingestion", "Data Ingestion"),
        ("recalculation", "Emission Recalculation"),
        ("login", "User Login"),
        ("logout", "User Logout"),
    ]

    table_name = models.CharField(
        max_length=100,
        help_text="Database table name. E.g., 'activities_activityrecord'"
    )
    record_id = models.UUIDField(
        help_text="UUID of the affected record. Not a ForeignKey to prevent cascade issues."
    )
    action = models.CharField(
        max_length=30,
        choices=ACTION_CHOICES,
        db_index=True,
        help_text="Category of action performed."
    )

    # JSONB containing the full change snapshot
    # For "update": {"original_values": {...}, "new_values": {...}, "reason": "..."}
    # For "review_transition": {"transition": "pending -> approved", "notes": "..."}
    # For "create": {"created_fields": {...}}
    changed_fields = models.JSONField(
        default=dict,
        help_text="Complete snapshot of what changed. Structure varies by action type."
    )

    performed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
        help_text="User who performed the action. NULL if system-initiated or user deleted."
    )

    # Request metadata for security forensics
    ip_address = models.GenericIPAddressField(
        null=True,
        blank=True,
        help_text="Client IP address at time of action."
    )
    user_agent = models.TextField(
        blank=True,
        help_text="HTTP User-Agent string. Helps identify browser/client."
    )

    # Organization context (for filtering)
    organization_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Organization context for the action. Enables per-client audit queries."
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Audit Log Entry"
        verbose_name_plural = "Audit Log Entries"
        indexes = [
            models.Index(fields=["table_name", "record_id"]),
            models.Index(fields=["organization_id", "action"]),
            models.Index(fields=["performed_by", "created_at"]),
        ]

    def __str__(self):
        return f"{self.action} on {self.table_name}:{self.record_id} by {self.performed_by}"


class AuditLogQuery:
    """
    Helper class for querying audit logs.

    Provides common audit queries that analysts and auditors need.
    """

    @staticmethod
    def get_record_history(table_name: str, record_id: str):
        """Get complete audit history for a specific record."""
        return AuditLog.objects.filter(table_name=table_name, record_id=record_id).order_by("created_at")

    @staticmethod
    def get_user_actions(user_id: str, start_date=None, end_date=None):
        """Get all actions performed by a user in a date range."""
        qs = AuditLog.objects.filter(performed_by_id=user_id)
        if start_date:
            qs = qs.filter(created_at__gte=start_date)
        if end_date:
            qs = qs.filter(created_at__lte=end_date)
        return qs

    @staticmethod
    def get_organization_audit(organization_id: str, action_type=None):
        """Get all audit entries for an organization."""
        qs = AuditLog.objects.filter(organization_id=organization_id)
        if action_type:
            qs = qs.filter(action=action_type)
        return qs
