"""
Activity Record API Views.

Provides full CRUD + review workflow for ActivityRecords.

Endpoints:
- GET /api/v1/activities/ - List with filtering
- GET /api/v1/activities/{id}/ - Detail with full audit trail
- POST /api/v1/activities/{id}/approve/ - Approve record
- POST /api/v1/activities/{id}/reject/ - Reject record
- POST /api/v1/activities/{id}/flag/ - Flag record
- PATCH /api/v1/activities/{id}/edit/ - Edit record with audit trail
- POST /api/v1/activities/bulk_review/ - Bulk approve/reject/flag
"""
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from django.db.models import Q

from apps.activities.models import ActivityRecord
from apps.activities.services.review_service import ReviewService
from apps.activities.services.calculator import EmissionCalculator
from apps.audit.models import AuditLog
from .serializers import (
    ActivityRecordListSerializer,
    ActivityRecordDetailSerializer,
    ActivityRecordEditSerializer,
    BulkReviewSerializer,
)


class ActivityRecordViewSet(viewsets.ModelViewSet):
    """
    ViewSet for ActivityRecord management and review workflow.
    """
    queryset = ActivityRecord.objects.filter(is_deleted=False)
    filter_backends = [DjangoFilterBackend]
    filterset_fields = [
        "organization", "facility", "source_system", "scope",
        "activity_type", "review_status", "period_start", "period_end",
        "is_estimated", "fuel_type",
    ]

    def get_serializer_class(self):
        if self.action in ["list"]:
            return ActivityRecordListSerializer
        if self.action in ["edit_record"]:
            return ActivityRecordEditSerializer
        if self.action in ["bulk_review"]:
            return BulkReviewSerializer
        return ActivityRecordDetailSerializer

    def get_queryset(self):
        """Scope to user's organizations."""
        user_orgs = self.request.user.organization_memberships.values_list("organization_id", flat=True)
        return ActivityRecord.objects.filter(organization_id__in=user_orgs, is_deleted=False)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        """Approve a single activity record."""
        activity = self.get_object()
        notes = request.data.get("notes", "")

        service = ReviewService()
        service.approve(activity, request.user, notes)

        return Response({
            "status": "approved",
            "id": str(activity.id),
            "reviewed_at": activity.reviewed_at.isoformat() if activity.reviewed_at else None,
        })

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        """Reject a single activity record."""
        activity = self.get_object()
        notes = request.data.get("notes", "")

        service = ReviewService()
        service.reject(activity, request.user, notes)

        return Response({
            "status": "rejected",
            "id": str(activity.id),
            "reviewed_at": activity.reviewed_at.isoformat() if activity.reviewed_at else None,
        })

    @action(detail=True, methods=["post"])
    def flag(self, request, pk=None):
        """Flag a single activity record for attention."""
        activity = self.get_object()
        notes = request.data.get("notes", "")

        service = ReviewService()
        service.flag(activity, request.user, notes)

        return Response({
            "status": "flagged",
            "id": str(activity.id),
            "reviewed_at": activity.reviewed_at.isoformat() if activity.reviewed_at else None,
        })

    @action(detail=True, methods=["patch"])
    def edit_record(self, request, pk=None):
        """
        Edit an activity record with full audit trail.

        Request body:
        {
            "fuel_type": "diesel",
            "reason": "Corrected fuel type per invoice verification"
        }
        """
        activity = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Extract changes and reason
        changes = {}
        for field in ["activity_amount", "activity_unit", "fuel_type", "scope",
                      "scope_3_category", "region", "period_start", "period_end",
                      "distance_band", "travel_class"]:
            if field in serializer.validated_data:
                changes[field] = serializer.validated_data[field]

        reason = serializer.validated_data["reason"]

        if not changes:
            return Response({"error": "No changes provided."}, status=status.HTTP_400_BAD_REQUEST)

        service = ReviewService()
        service.edit(activity, request.user, changes, reason)

        # Recalculate CO2e if calculation inputs changed
        calc_fields = ["activity_amount", "activity_unit", "fuel_type", 
                      "distance_band", "travel_class", "region", "period_start", "period_end"]
        if any(f in changes for f in calc_fields):
            calculator = EmissionCalculator()
            try:
                calculator.recalculate(activity)
            except Exception as e:
                return Response({
                    "status": "edited_but_recalculation_failed",
                    "id": str(activity.id),
                    "error": str(e),
                    "message": "Record edited but CO2e recalculation failed. Please check emission factors.",
                }, status=status.HTTP_200_OK)

        return Response({
            "status": "edited",
            "id": str(activity.id),
            "changes": changes,
            "reason": reason,
            "new_co2e_kg": float(activity.co2e_kg) if activity.co2e_kg else None,
        })

    @action(detail=False, methods=["post"])
    def bulk_review(self, request):
        """
        Bulk approve/reject/flag multiple records.

        Request body:
        {
            "ids": ["uuid1", "uuid2", ...],
            "action": "approve",
            "notes": "Verified all during quarterly review"
        }
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        ids = serializer.validated_data["ids"]
        action = serializer.validated_data["action"]
        notes = serializer.validated_data.get("notes", "")

        # Scope to user's organizations
        user_orgs = request.user.organization_memberships.values_list("organization_id", flat=True)
        queryset = ActivityRecord.objects.filter(
            id__in=ids,
            organization_id__in=user_orgs,
            is_deleted=False,
        )

        service = ReviewService()
        processed = 0
        failed = []

        for activity in queryset:
            try:
                if action == "approve":
                    service.approve(activity, request.user, notes)
                elif action == "reject":
                    service.reject(activity, request.user, notes)
                elif action == "flag":
                    service.flag(activity, request.user, notes)
                processed += 1
            except Exception as e:
                failed.append({"id": str(activity.id), "error": str(e)})

        # Log bulk action
        AuditLog.objects.create(
            table_name="activities_activityrecord",
            record_id=None,
            action=f"bulk_{action}",
            changed_fields={
                "record_ids": [str(i) for i in ids],
                "processed_count": processed,
                "failed_count": len(failed),
                "notes": notes,
            },
            performed_by=request.user,
            organization_id=user_orgs[0] if user_orgs else None,
        )

        return Response({
            "action": action,
            "requested": len(ids),
            "processed": processed,
            "failed": failed,
        })

    @action(detail=True, methods=["get"])
    def audit_trail(self, request, pk=None):
        """Get complete audit trail for this activity record."""
        activity = self.get_object()
        from apps.audit.models import AuditLog
        logs = AuditLog.objects.filter(
            table_name="activities_activityrecord",
            record_id=activity.id,
        ).order_by("created_at")

        return Response({
            "activity_id": str(activity.id),
            "raw_data_row_id": str(activity.raw_data_row.id) if activity.raw_data_row else None,
            "audit_entries": [
                {
                    "action": log.action,
                    "changed_fields": log.changed_fields,
                    "performed_by": log.performed_by.email if log.performed_by else None,
                    "timestamp": log.created_at.isoformat(),
                }
                for log in logs
            ],
        })
