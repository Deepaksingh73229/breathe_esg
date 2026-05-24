"""
Utility Electricity Data Parser.

Real-World Context:
Facilities teams typically download CSV exports from utility portals.
The industry standard is "Green Button" (ESPI format), but most utilities
use proprietary CSV formats with these common columns:
- Account Number, Service Address, Meter Number
- Billing Period Start/End (often NOT calendar months!)
- Usage (kWh), Demand (kW), Cost
- Rate Schedule, Notes (estimated vs. actual reads)

Key Complexities We Handle:
1. Non-calendar billing periods (e.g., Jan 15 - Feb 14)
2. Estimated reads flagged in notes columns
3. Multiple meters per facility
4. Demand charges (kW peak) - stored but not used in Scope 2 calc
5. Time-of-use data (optional, stored in metadata)

Emissions Calculation Note:
- We use EPA eGRID subregion-specific factors (not national average)
- T&D losses (~5%) are Scope 3 Category 3, NOT Scope 2
- Including T&D in Scope 2 is a methodology error
"""
import io
from datetime import datetime, date
from decimal import Decimal, InvalidOperation
from typing import Generator, Dict, Any, List
import pandas as pd
from dateutil import parser as date_parser

from apps.facilities.models import Facility
from .base import BaseParser, ParseResult


# Header normalization for utility CSVs
UTILITY_HEADER_MAPPING = {
    # Account info
    "account number": "account_number",
    "account": "account_number",
    "acct": "account_number",
    "acct no": "account_number",
    "service": "service_type",
    "service type": "service_type",
    "type": "service_type",

    # Period
    "start date": "period_start",
    "start": "period_start",
    "from": "period_start",
    "bill start": "period_start",
    "end date": "period_end",
    "end": "period_end",
    "to": "period_end",
    "bill end": "period_end",
    "billing period start": "period_start",
    "billing period end": "period_end",

    # Usage
    "usage": "usage_kwh",
    "kwh": "usage_kwh",
    "consumption": "usage_kwh",
    "total usage": "usage_kwh",
    "total kwh": "usage_kwh",
    "energy": "usage_kwh",

    # Demand
    "demand": "demand_kw",
    "kw": "demand_kw",
    "peak demand": "demand_kw",
    "max demand": "demand_kw",

    # Cost
    "cost": "total_cost",
    "amount": "total_cost",
    "total amount": "total_cost",
    "bill amount": "total_cost",
    "total cost": "total_cost",

    # Units
    "units": "usage_unit",
    "unit": "usage_unit",
    "uom": "usage_unit",

    # Notes / flags
    "notes": "notes",
    "note": "notes",
    "description": "notes",
    "remarks": "notes",
    "read type": "read_type",
    "meter read": "read_type",
    "reading type": "read_type",
}

# Keywords that indicate an estimated read
ESTIMATED_KEYWORDS = ["estimated", "estimate", "calc", "calculated", "avg", "average", "proj", "projected"]


class UtilityParser(BaseParser):
    """
    Parser for utility electricity CSV exports.

    Handles Green Button and proprietary utility portal formats.
    Maps utility account numbers to facilities for automatic attribution.
    """

    def validate_file(self, file_obj) -> bool:
        try:
            file_obj.seek(0)
            df = pd.read_csv(file_obj, nrows=5, encoding=self.detect_encoding(file_obj))
            # Must have at least period and usage columns
            has_period = any("date" in c.lower() for c in df.columns)
            has_usage = any(k in " ".join(df.columns).lower() for k in ["usage", "kwh", "consumption"])
            return has_period and has_usage
        except Exception:
            return False

    def parse_rows(self, file_obj) -> Generator[ParseResult, None, None]:
        file_obj.seek(0)
        encoding = self.detect_encoding(file_obj)

        try:
            df = pd.read_csv(file_obj, encoding=encoding, dtype=str, keep_default_na=False)
        except Exception as e:
            yield ParseResult("invalid", {}, [f"Failed to parse utility CSV: {str(e)}"])
            return

        # Normalize headers
        normalized_headers = {}
        for col in df.columns:
            clean = col.strip().lower()
            canonical = UTILITY_HEADER_MAPPING.get(clean, clean)
            normalized_headers[col] = canonical
        df.rename(columns=normalized_headers, inplace=True)

        # Pre-load facility lookup by utility account number
        facilities_by_account = {}
        for f in Facility.objects.filter(organization=self.organization, is_active=True):
            for acct in f.utility_account_numbers:
                facilities_by_account[acct.strip()] = f

        for idx, row in df.iterrows():
            row_num = idx + 2
            raw_payload = row.to_dict()

            # Skip empty rows
            if all(str(v).strip() == "" for v in raw_payload.values()):
                yield ParseResult("skipped", raw_payload, ["Empty row"])
                continue

            errors = []
            warnings = []
            normalized = {}

            # === ACCOUNT NUMBER & FACILITY RESOLUTION ===
            account = str(raw_payload.get("account_number", "")).strip()
            if account:
                normalized["account_number"] = account
                facility = facilities_by_account.get(account)
                if facility:
                    normalized["facility_id"] = str(facility.id)
                    normalized["facility_name"] = facility.name
                else:
                    warnings.append(f"Account '{account}' not linked to any facility. "
                                  "Electricity will be attributed to organization level only.")
            else:
                warnings.append("Missing account number. Cannot link to facility automatically.")

            # === BILLING PERIOD PARSING ===
            # This is CRITICAL: billing periods rarely align with calendar months
            start_str = str(raw_payload.get("period_start", "")).strip()
            end_str = str(raw_payload.get("period_end", "")).strip()

            period_start = None
            period_end = None

            for date_str, field_name in [(start_str, "period_start"), (end_str, "period_end")]:
                if not date_str:
                    continue
                parsed = None
                for fmt in ["%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%m-%d-%Y", "%d-%m-%Y", "%Y%m%d"]:
                    try:
                        parsed = datetime.strptime(date_str, fmt).date()
                        break
                    except ValueError:
                        continue
                if not parsed:
                    try:
                        parsed = date_parser.parse(date_str).date()
                    except Exception:
                        errors.append(f"Cannot parse {field_name} date '{date_str}'.")

                if field_name == "period_start":
                    period_start = parsed
                else:
                    period_end = parsed

            if period_start and period_end:
                if period_end < period_start:
                    errors.append(f"Billing period end ({period_end}) is before start ({period_start}).")
                else:
                    normalized["period_start"] = period_start.isoformat()
                    normalized["period_end"] = period_end.isoformat()

                    # Flag long billing periods (possible missed meter read)
                    days = (period_end - period_start).days
                    if days > 35:
                        warnings.append(f"Billing period is {days} days (typical is 28-31). "
                                      "Possible missed meter read or merged bills.")
                    if days < 20:
                        warnings.append(f"Billing period is only {days} days. Verify this is a complete period.")
            else:
                errors.append("Missing billing period dates. Cannot determine emission period.")

            # === USAGE (kWh) ===
            usage_str = str(raw_payload.get("usage_kwh", "")).strip()
            if not usage_str:
                # Try to find usage in other columns
                for key in raw_payload:
                    if "kwh" in key.lower() or "usage" in key.lower():
                        usage_str = str(raw_payload[key]).strip()
                        if usage_str:
                            break

            usage = None
            if usage_str:
                try:
                    clean_usage = usage_str.replace(",", "").replace("$", "")
                    usage = Decimal(clean_usage)
                    if usage < 0:
                        # Negative could be solar export - flag it
                        warnings.append(f"Negative usage ({usage} kWh). Possible solar export or credit. "
                                      "Scope 2 should report net consumption, but verify with facility team.")
                    normalized["activity_amount"] = str(abs(usage))  # Use absolute for Scope 2
                    normalized["activity_unit"] = "kwh"
                    normalized["activity_type"] = "purchased_electricity"
                    normalized["scope"] = "2"
                except (InvalidOperation, ValueError):
                    errors.append(f"Cannot parse usage '{usage_str}' as a number.")
            else:
                errors.append("Missing electricity usage (kWh). Cannot calculate emissions.")

            # === DEMAND (kW) - stored for context but not used in CO2e calc ===
            demand_str = str(raw_payload.get("demand_kw", "")).strip()
            if demand_str:
                try:
                    demand = Decimal(demand_str.replace(",", ""))
                    normalized["demand_kw"] = str(demand)
                except:
                    pass  # Demand is optional

            # === COST - stored for spend analysis ===
            cost_str = str(raw_payload.get("total_cost", "")).strip()
            if cost_str:
                try:
                    cost = Decimal(cost_str.replace(",", "").replace("$", ""))
                    normalized["total_cost"] = str(cost)
                except:
                    pass

            # === ESTIMATED READ DETECTION ===
            notes = str(raw_payload.get("notes", "")).lower()
            read_type = str(raw_payload.get("read_type", "")).lower()
            combined = notes + " " + read_type

            is_estimated = any(kw in combined for kw in ESTIMATED_KEYWORDS)
            if is_estimated:
                warnings.append("This bill contains an ESTIMATED meter read, not actual. "
                              "Emissions may need correction when actual read is available.")
                normalized["is_estimated"] = True
            else:
                normalized["is_estimated"] = False

            # === SANITY CHECKS ===
            if usage and usage > 50_000_000:  # 50 GWh - only massive data centers approach this
                warnings.append(f"Usage {usage} kWh is extremely high. Verify unit is kWh not MWh. "
                              "(50M kWh = 50 GWh, typical for large industrial or data center)")

            if usage and usage > 0 and period_start and period_end:
                days = (period_end - period_start).days or 1
                daily_avg = usage / days
                if daily_avg > 500_000:  # 500MWh/day = huge factory
                    warnings.append(f"Daily average consumption is {daily_avg:.0f} kWh. "
                                  "Verify meter is not aggregated across multiple facilities.")

            # === SOURCE IDENTIFIER ===
            if account and period_start:
                normalized["source_identifier"] = f"{account}_{period_start.isoformat()}"
            elif account:
                normalized["source_identifier"] = account

            # Determine status
            if errors:
                status = "invalid"
            elif warnings:
                status = "suspicious"
            else:
                status = "valid"

            yield ParseResult(status, raw_payload, errors + warnings, normalized)
