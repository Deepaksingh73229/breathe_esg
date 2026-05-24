"""
Ingestion Pipeline Orchestrator.

This is the conductor that coordinates the entire data flow:
1. Receive uploaded file
2. Validate file structure
3. Parse into RawDataRows (immutable source of truth)
4. Normalize into ActivityRecords (reviewable golden records)
5. Calculate CO2e using EmissionCalculator
6. Update IngestionRun statistics

The pipeline is idempotent: running it twice on the same file produces
the same results (because RawDataRow uses source_row_number as dedup key).

Error Handling Strategy:
- File-level errors (malformed CSV) -> IngestionRun.status = "failed"
- Row-level errors -> RawDataRow.parsed_status = "invalid", continue processing other rows
- Row-level warnings -> RawDataRow.parsed_status = "suspicious", create ActivityRecord anyway
"""
import hashlib
from typing import Dict, Any, Optional
from django.db import transaction
from django.core.files.uploadedfile import UploadedFile

from apps.ingestion.models import IngestionRun, RawDataRow
from apps.ingestion.parsers.base import BaseParser
from apps.ingestion.parsers.sap_parser import SAPParser
from apps.ingestion.parsers.utility_parser import UtilityParser
from apps.ingestion.parsers.travel_parser import TravelParser
from apps.activities.models import ActivityRecord
from apps.activities.services.calculator import EmissionCalculator, FactorLookupError
from apps.facilities.models import Facility


# Registry mapping source types to their parser classes
PARSER_REGISTRY = {
    "sap": SAPParser,
    "utility": UtilityParser,
    "travel": TravelParser,
}


class IngestionPipeline:
    """
    Main orchestrator for the data ingestion pipeline.

    Usage:
        pipeline = IngestionPipeline()
        result = pipeline.process(ingestion_run, uploaded_file)
        # result contains statistics about the ingestion
    """

    def __init__(self):
        self.calculator = EmissionCalculator()

    @transaction.atomic
    def process(self, ingestion_run: IngestionRun, file_obj: UploadedFile) -> Dict[str, Any]:
        """
        Process a single ingestion run end-to-end.

        Args:
            ingestion_run: The IngestionRun instance (already created with org, source_type, etc.)
            file_obj: The uploaded file object

        Returns:
            Dict with statistics: total_rows, valid_rows, invalid_rows, suspicious_rows, errors
        """
        organization = ingestion_run.organization
        source_type = ingestion_run.source_type

        # 1. Compute and store file checksum
        ingestion_run.compute_checksum()

        # 2. Get the appropriate parser
        parser_class = PARSER_REGISTRY.get(source_type)
        if not parser_class:
            raise ValueError(f"Unknown source type: {source_type}. Available: {list(PARSER_REGISTRY.keys())}")

        parser = parser_class(organization, ingestion_run)

        # 3. Validate file structure
        file_obj.seek(0)
        is_valid = parser.validate_file(file_obj)
        if not is_valid:
            ingestion_run.status = "failed"
            ingestion_run.error_summary = {"file_validation": "File structure does not match expected format for source type"}
            ingestion_run.save(update_fields=["status", "error_summary"])
            return {
                "status": "failed",
                "reason": "File validation failed",
                "total_rows": 0,
                "valid_rows": 0,
                "invalid_rows": 0,
                "suspicious_rows": 0,
            }

        # 4. Parse rows and create RawDataRow + ActivityRecord
        stats = {
            "total_rows": 0,
            "valid_rows": 0,
            "invalid_rows": 0,
            "suspicious_rows": 0,
            "errors_by_type": {},
        }

        # Track period bounds for ingestion_run summary
        period_starts = []
        period_ends = []

        file_obj.seek(0)
        for parse_result in parser.parse_rows(file_obj):
            stats["total_rows"] += 1

            # Create RawDataRow (immutable evidence)
            raw_row = RawDataRow.objects.create(
                organization=organization,
                ingestion_run=ingestion_run,
                source_row_number=stats["total_rows"],
                raw_payload=parse_result.raw_payload,
                parsed_status=parse_result.status,
                parse_errors=parse_result.errors,
                source_identifier=parse_result.normalized_data.get("source_identifier", ""),
            )

            # Aggregate error types for dashboard
            for error in parse_result.errors:
                error_type = error.split(":")[0] if ":" in error else "general"
                stats["errors_by_type"][error_type] = stats["errors_by_type"].get(error_type, 0) + 1

            # Skip invalid rows - no ActivityRecord created
            if parse_result.status == "invalid":
                stats["invalid_rows"] += 1
                continue

            # Skip skipped rows (headers, summaries)
            if parse_result.status == "skipped":
                continue

            # For valid and suspicious rows: create ActivityRecord
            if parse_result.status in ["valid", "suspicious"]:
                activity = self._create_activity_record(
                    ingestion_run, raw_row, parse_result.normalized_data, organization
                )

                if activity:
                    raw_row.activity_record = activity
                    raw_row.raw_period_start = activity.period_start
                    raw_row.raw_period_end = activity.period_end
                    raw_row.save(update_fields=["activity_record", "raw_period_start", "raw_period_end"])

                    if parse_result.status == "valid":
                        stats["valid_rows"] += 1
                    else:
                        stats["suspicious_rows"] += 1

                    # Track periods
                    if activity.period_start:
                        period_starts.append(activity.period_start)
                    if activity.period_end:
                        period_ends.append(activity.period_end)

        # 5. Update IngestionRun with final statistics
        ingestion_run.status = "parsed" if stats["invalid_rows"] == 0 else "partial"
        if stats["invalid_rows"] == stats["total_rows"]:
            ingestion_run.status = "failed"

        ingestion_run.total_rows = stats["total_rows"]
        ingestion_run.valid_rows = stats["valid_rows"]
        ingestion_run.invalid_rows = stats["invalid_rows"]
        ingestion_run.suspicious_rows = stats["suspicious_rows"]
        ingestion_run.error_summary = stats["errors_by_type"]

        if period_starts and period_ends:
            ingestion_run.period_start = min(period_starts)
            ingestion_run.period_end = max(period_ends)

        ingestion_run.save()

        return {
            "status": ingestion_run.status,
            "ingestion_run_id": str(ingestion_run.id),
            "total_rows": stats["total_rows"],
            "valid_rows": stats["valid_rows"],
            "invalid_rows": stats["invalid_rows"],
            "suspicious_rows": stats["suspicious_rows"],
            "errors_by_type": stats["errors_by_type"],
        }

    def _create_activity_record(self, ingestion_run: IngestionRun, raw_row: RawDataRow,
                                normalized: Dict[str, Any], organization) -> Optional[ActivityRecord]:
        """
        Create an ActivityRecord from normalized parser output.

        Args:
            ingestion_run: Parent ingestion run
            raw_row: The source RawDataRow
            normalized: Dict of normalized fields from the parser
            organization: The Organization

        Returns:
            ActivityRecord or None if creation fails
        """
        try:
            # Resolve facility if facility_id is present
            facility = None
            facility_id = normalized.get("facility_id")
            if facility_id:
                try:
                    facility = Facility.objects.get(id=facility_id, organization=organization)
                except Facility.DoesNotExist:
                    pass  # Will be unassigned, flagged by parser warning

            # Build ActivityRecord
            activity = ActivityRecord(
                organization=organization,
                ingestion_run=ingestion_run,
                raw_data_row=raw_row,
                source_system=ingestion_run.source_type,
                source_identifier=normalized.get("source_identifier", ""),
                facility=facility,
                scope=normalized.get("scope", ""),
                scope_3_category=normalized.get("scope_3_category", ""),
                activity_type=normalized.get("activity_type", ""),
                activity_amount=normalized.get("activity_amount", 0),
                activity_unit=normalized.get("activity_unit", ""),
                period_start=normalized.get("period_start"),
                period_end=normalized.get("period_end"),
                country=normalized.get("country", organization.country),
                region=normalized.get("region", ""),
                fuel_type=normalized.get("fuel_type", ""),
                original_amount=normalized.get("original_amount"),
                original_unit=normalized.get("original_unit", ""),
                conversion_note=normalized.get("conversion_note", ""),
                distance_band=normalized.get("distance_band", ""),
                travel_class=normalized.get("travel_class", ""),
                origin_location=normalized.get("origin_airport", normalized.get("origin_station", "")),
                destination_location=normalized.get("destination_airport", normalized.get("destination_station", "")),
                is_estimated=normalized.get("is_estimated", False),
                metadata={
                    k: v for k, v in normalized.items()
                    if k not in [
                        "facility_id", "facility_name", "source_identifier", "scope",
                        "scope_3_category", "activity_type", "activity_amount", "activity_unit",
                        "period_start", "period_end", "country", "region", "fuel_type",
                        "original_amount", "original_unit", "conversion_note", "distance_band",
                        "travel_class", "origin_airport", "destination_airport", "origin_station",
                        "destination_station", "is_estimated",
                    ]
                },
                review_status="pending",  # All new records start in pending
            )

            # Set region from facility if available
            if facility and not activity.region:
                activity.region = facility.get_egrid_subregion() or ""

            activity.save()

            # Calculate CO2e
            try:
                co2e, audit = self.calculator.calculate(activity)
                activity.co2e_kg = co2e
                activity.co2e_calculation_audit = audit
                activity.save(update_fields=["co2e_kg", "co2e_calculation_audit"])
            except FactorLookupError as e:
                # Factor not found - mark as suspicious and add to parse errors
                raw_row.parsed_status = "suspicious"
                raw_row.parse_errors.append(f"Factor lookup failed: {str(e)}")
                raw_row.save(update_fields=["parsed_status", "parse_errors"])
                activity.review_status = "flagged"
                activity.review_notes = f"Auto-flagged: {str(e)}"
                activity.save(update_fields=["review_status", "review_notes"])

            return activity

        except Exception as e:
            # Catch-all for unexpected creation errors
            raw_row.parsed_status = "invalid"
            raw_row.parse_errors.append(f"ActivityRecord creation failed: {str(e)}")
            raw_row.save(update_fields=["parsed_status", "parse_errors"])
            return None
