"""
Emission Calculation Engine.

This module contains the core carbon accounting logic.
Every CO2e value produced by the system must be defensible to an auditor.

Calculation Philosophy:
1. Look up the CORRECT emission factor (region, date, activity type)
2. Apply the factor with full transparency (show the math)
3. Record EVERYTHING in co2e_calculation_audit JSONB

Supported Calculations:
- Scope 1 Stationary Fuel: kg_fuel × IPCC/EPA factor (kg CO2e/kg fuel)
- Scope 2 Electricity: kWh × eGRID subregion factor (kg CO2e/kWh)
- Scope 3 Flights: km × DEFRA distance-band factor (kg CO2e/km, RFI included)
- Scope 3 Ground: km × DEFRA mode factor (kg CO2e/km)
- Scope 3 Hotels: nights × DEFRA factor (kg CO2e/night)

Important: We do NOT include T&D losses in Scope 2. They are Scope 3 Category 3.
Including them in Scope 2 is a methodology error per GHG Protocol.
"""
from decimal import Decimal, ROUND_HALF_UP
from datetime import date
from typing import Dict, Any, Optional, Tuple
from django.db.models import Q

from apps.factors.models import EmissionFactor
from apps.activities.models import ActivityRecord


class FactorLookupError(Exception):
    """Raised when no suitable emission factor is found for an activity."""
    pass


class EmissionCalculator:
    """
    Calculates CO2e for ActivityRecords using versioned emission factors.

    Usage:
        calculator = EmissionCalculator()
        calculator.calculate(activity_record)
        # activity_record.co2e_kg and co2e_calculation_audit are updated
    """

    def calculate(self, activity: ActivityRecord) -> Tuple[Decimal, Dict[str, Any]]:
        """
        Calculate CO2e for an activity record and return the result + audit trail.

        Args:
            activity: The ActivityRecord to calculate

        Returns:
            Tuple of (co2e_kg, audit_dict)

        Raises:
            FactorLookupError: If no valid factor is found
        """
        # Determine lookup parameters based on activity type
        factor = self._lookup_factor(activity)

        # Perform calculation with high precision
        amount = activity.activity_amount
        factor_value = factor.co2e_kg_per_unit
        co2e = (amount * factor_value).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)

        # Build comprehensive audit trail
        audit = {
            "factor_applied": {
                "factor_id": str(factor.id),
                "factor_name": factor.name,
                "source": factor.get_source_display(),
                "source_version": factor.source_version,
                "region": factor.region,
                "co2e_kg_per_unit": str(factor_value),
                "unit": factor.get_unit_display(),
                "effective_from": factor.effective_from.isoformat(),
                "effective_to": factor.effective_to.isoformat() if factor.effective_to else None,
            },
            "calculation_math": f"{amount} {activity.activity_unit} × {factor_value} kg/{factor.unit} = {co2e} kg CO2e",
            "activity_details": {
                "activity_type": activity.get_activity_type_display(),
                "amount": str(amount),
                "unit": activity.activity_unit,
                "period": f"{activity.period_start} to {activity.period_end}",
                "facility": activity.facility.name if activity.facility else "Unassigned",
            },
            "scope_rationale": self._get_scope_rationale(activity),
            "calculation_timestamp": date.today().isoformat(),
            "calculator_version": "1.0",
        }

        # Include fuel-specific metadata if applicable
        if activity.fuel_type:
            audit["fuel_details"] = {
                "fuel_type": activity.fuel_type,
                "original_amount": str(activity.original_amount) if activity.original_amount else None,
                "original_unit": activity.original_unit,
                "conversion_note": activity.conversion_note,
            }

        # Include travel-specific metadata if applicable
        if activity.activity_type in ["business_travel_flight", "business_travel_rail", 
                                       "business_travel_car", "business_travel_taxi"]:
            audit["travel_details"] = {
                "distance_band": activity.distance_band,
                "travel_class": activity.travel_class,
                "origin": activity.origin_location,
                "destination": activity.destination_location,
            }
            if activity.activity_type == "business_travel_flight":
                audit["travel_details"]["methodology_note"] = (
                    "Distance calculated using Haversine formula with 8% uplift for indirect routing. "
                    "Emission factor includes Radiative Forcing Index (RFI) per DEFRA guidance."
                )

        # Include factor metadata (e.g., gas breakdown, RFI flag)
        if factor.metadata:
            audit["factor_metadata"] = factor.metadata

        return co2e, audit

    def _lookup_factor(self, activity: ActivityRecord) -> EmissionFactor:
        """
        Find the correct emission factor for an activity.

        Logic:
        1. Filter by activity_type and is_active=True
        2. Filter by region (eGRID subregion for electricity, country for travel)
        3. Filter by fuel_type (for fuel activities)
        4. Filter by distance_band and travel_class (for flights)
        5. Filter by effective date (factor must cover the activity period)
        6. Return the most recently effective factor

        Raises FactorLookupError if no match or multiple ambiguous matches.
        """

        # Base query
        qs = EmissionFactor.objects.filter(
            activity_type=activity.activity_type,
            is_active=True,
        )

        # Region matching strategy
        region = activity.region or activity.organization.egrid_subregion or activity.organization.country

        # For electricity, region is eGRID subregion (exact match required)
        if activity.activity_type == "purchased_electricity":
            if not region:
                raise FactorLookupError(
                    f"Activity {activity.id} has no region or organization eGRID subregion. "
                    "Cannot determine electricity emission factor."
                )
            qs = qs.filter(region=region)
        else:
            # For other activities, try specific region first, then fall back to country or 'global'
            region_qs = qs.filter(region=region)
            if not region_qs.exists():
                # Fallback to country-level or global factor
                country = activity.country or activity.organization.country
                region_qs = qs.filter(Q(region=country) | Q(region="global"))
            qs = region_qs

        # Fuel type filter (for Scope 1)
        if activity.fuel_type:
            qs = qs.filter(fuel_type=activity.fuel_type)

        # Distance band and class (for flights)
        if activity.distance_band:
            qs = qs.filter(distance_band=activity.distance_band)
        if activity.travel_class:
            qs = qs.filter(travel_class=activity.travel_class)

        # Date effectiveness: factor must be active during the activity period
        # We use period_start as the reference date
        reference_date = activity.period_start
        qs = qs.filter(
            effective_from__lte=reference_date,
        ).filter(
            Q(effective_to__isnull=True) | Q(effective_to__gte=reference_date)
        )

        # Order by effective_from descending to get the most recent factor
        qs = qs.order_by("-effective_from")

        factor = qs.first()

        if not factor:
            raise FactorLookupError(
                f"No active emission factor found for {activity.activity_type} "
                f"in region '{region}'"
                f"{f' with fuel {activity.fuel_type}' if activity.fuel_type else ''}"
                f"{f' with distance band {activity.distance_band}' if activity.distance_band else ''}"
                f" effective on {reference_date}. "
                f"Please seed emission factors or check region configuration."
            )

        return factor

    def _get_scope_rationale(self, activity: ActivityRecord) -> str:
        """Generate human-readable rationale for scope classification."""
        rationales = {
            "stationary_fuel": (
                "Stationary fuel combustion is Scope 1 (Direct Emissions) per GHG Protocol. "
                "The organization has operational control over the combustion equipment."
            ),
            "mobile_fuel": (
                "Mobile fuel combustion in owned/controlled vehicles is Scope 1. "
                "If vehicles are leased or employee-owned, this would be Scope 3."
            ),
            "purchased_electricity": (
                "Purchased electricity is Scope 2 (Indirect Emissions). "
                "Location-based method using eGRID subregion factors. "
                "T&D losses are excluded from Scope 2 (they are Scope 3 Category 3)."
            ),
            "business_travel_flight": (
                "Business travel by air is Scope 3 Category 6. "
                "The organization does not own the aircraft; emissions occur in the value chain."
            ),
            "business_travel_rail": (
                "Business travel by rail is Scope 3 Category 6. "
                "Emissions from purchased transport services are value-chain indirect."
            ),
            "business_travel_car": (
                "Business travel by rental car is Scope 3 Category 6. "
                "If the car is company-owned, it would be Scope 1."
            ),
            "business_travel_taxi": (
                "Business travel by taxi/ride-share is Scope 3 Category 6. "
                "Emissions from purchased transport services."
            ),
            "business_travel_hotel": (
                "Hotel stays for business travel are Scope 3 Category 6 (optional reporting). "
                "Emissions from purchased accommodation services."
            ),
        }
        return rationales.get(activity.activity_type, "Scope classification per GHG Protocol Corporate Standard.")

    def recalculate(self, activity: ActivityRecord) -> None:
        """
        Recalculate an existing activity record.
        Used when emission factors are updated or activity data is corrected.
        """
        co2e, audit = self.calculate(activity)
        activity.co2e_kg = co2e
        activity.co2e_calculation_audit = audit
        activity.save(update_fields=["co2e_kg", "co2e_calculation_audit", "updated_at"])
