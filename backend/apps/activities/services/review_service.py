"""
Analyst Review Workflow Service.

Implements the four-state review machine:
- pending -> flagged (analyst wants more info)
- pending -> approved (analyst signs off)
- pending -> rejected (data is bad)
- flagged -> approved (issue resolved)
- flagged -> rejected (confirmed bad)

Every state transition is logged to the AuditLog for compliance.
Edits to ActivityRecords create snapshots and require a reason.
"""
from typing import Dict, Any, Optional
from django.db import transaction
from django.contrib.auth import get_user_model

from apps.activities.models import ActivityRecord
from apps.audit.models import AuditLog

User = get_user_model()


class ReviewService:
    """
    Service class for analyst review operations.

    All methods are atomic transactions to prevent partial state changes.
    Every action creates an AuditLog entry.
    """

    @transaction.atomic
    def approve(self, activity: ActivityRecord, user: User, notes: str = "") -> ActivityRecord:
        """
        Approve an activity record for reporting.

        Once approved, the record is considered "locked" for that reporting period.
        Analysts can still edit it, but the edit is explicitly tracked.
        """
        old_status = activity.review_status

        activity.review_status = "approved"
        activity.reviewed_by = user
        activity.reviewed_at = activity.updated_at
        activity.review_notes = notes
        activity.updated_by = user
        activity.save(update_fields=["review_status", "reviewed_by", "reviewed_at", 
                                     "review_notes", "updated_by", "updated_at"])

        self._log_transition(activity, user, "approve", old_status, "approved", notes)
        return activity

    @transaction.atomic
    def reject(self, activity: ActivityRecord, user: User, notes: str = "") -> ActivityRecord:
        """
        Reject an activity record.

        Rejected records are excluded from all reporting totals.
        The raw data is preserved (RawDataRow still exists) but the normalized
        ActivityRecord is marked as invalid.
        """
        old_status = activity.review_status

        activity.review_status = "rejected"
        activity.reviewed_by = user
        activity.reviewed_at = activity.updated_at
        activity.review_notes = notes
        activity.updated_by = user
        activity.save(update_fields=["review_status", "reviewed_by", "reviewed_at",
                                     "review_notes", "updated_by", "updated_at"])

        self._log_transition(activity, user, "reject", old_status, "rejected", notes)
        return activity

    @transaction.atomic
    def flag(self, activity: ActivityRecord, user: User, notes: str = "") -> ActivityRecord:
        """
        Flag an activity record for attention.

        Flagged records remain in the pending queue but are highlighted.
        Common reasons: "Verify with facilities team", "Check plant code mapping",
        "Confirm estimated read correction".
        """
        old_status = activity.review_status

        activity.review_status = "flagged"
        activity.reviewed_by = user
        activity.reviewed_at = activity.updated_at
        activity.review_notes = notes
        activity.updated_by = user
        activity.save(update_fields=["review_status", "reviewed_by", "reviewed_at",
                                     "review_notes", "updated_by", "updated_at"])

        self._log_transition(activity, user, "flag", old_status, "flagged", notes)
        return activity

    @transaction.atomic
    def edit(self, activity: ActivityRecord, user: User, changes: Dict[str, Any], reason: str) -> ActivityRecord:
        """
        Edit an activity record with full audit trail.

        This is the ONLY way to modify ActivityRecord data after creation.
        It creates a snapshot of original values before applying changes.

        Args:
            activity: The record to edit
            user: The analyst making the edit
            changes: Dict of field_name -> new_value
            reason: Human-readable reason for the edit (required)

        Example:
            edit(activity, user, {"fuel_type": "diesel", "activity_amount": "450.00"}, 
                 "Corrected fuel type per invoice verification")
        """
        if not reason:
            raise ValueError("Edit reason is required for audit compliance.")

        # Capture original values for fields being changed
        original_values = {}
        for field_name in changes.keys():
            original_values[field_name] = getattr(activity, field_name)
            if hasattr(original_values[field_name], "isoformat"):
                original_values[field_name] = original_values[field_name].isoformat()

        # Apply changes
        for field_name, new_value in changes.items():
            setattr(activity, field_name, new_value)

        # Mark as edited
        activity.is_edited = True
        activity.edited_by = user
        activity.edited_at = activity.updated_at
        activity.original_values = original_values
        activity.edit_reason = reason
        activity.updated_by = user

        # If the edit affects calculation inputs, reset review status to pending
        # so the analyst must re-approve after seeing the recalculated value
        calculation_fields = ["activity_amount", "activity_unit", "fuel_type", 
                             "distance_band", "travel_class", "region", "period_start", "period_end"]
        if any(f in changes for f in calculation_fields):
            old_status = activity.review_status
            activity.review_status = "pending"
            activity.review_notes = f"Auto-reset to pending after edit: {reason}"
            # Log the status change too
            self._log_transition(activity, user, "auto_reset", old_status, "pending", 
                               f"Calculation input changed: {reason}")

        activity.save()

        # Log the edit
        AuditLog.objects.create(
            table_name="activities_activityrecord",
            record_id=activity.id,
            action="update",
            changed_fields={
                "original_values": original_values,
                "new_values": changes,
                "reason": reason,
            },
            performed_by=user,
        )

        return activity

    def _log_transition(self, activity: ActivityRecord, user: User, action: str,
                       old_status: str, new_status: str, notes: str) -> None:
        """Internal helper to log review state transitions."""
        AuditLog.objects.create(
            table_name="activities_activityrecord",
            record_id=activity.id,
            action="review_transition",
            changed_fields={
                "transition": f"{old_status} -> {new_status}",
                "action": action,
                "notes": notes,
            },
            performed_by=user,
        )
