"""
SAP Fuel & Procurement Data Parser.

Real-World Context:
SAP exports for fuel/procurement are typically flat-file CSV dumps from SAP ECC/S4HANA.
They are NOT standardized. Every client's BASIS team configures the extract differently.
Common characteristics:
- German column headers in European deployments (Buchungskreis, Werk, Belegdatum)
- Mixed units: liters, gallons, kg, m³ depending on plant location and material master
- Plant codes (Werk) that are meaningless without a lookup table
- Document numbers (Belegnummer) as the source identifier
- Dates in DD.MM.YYYY or YYYYMMDD format

Our Strategy:
1. Header normalization: Map known German/English/SAP field names to canonical names
2. Unit detection: Infer unit from column name suffixes or material descriptions
3. Plant code resolution: Look up sap_plant_code in Facility table
4. Fuel classification: Map material descriptions to standard fuel types
5. Sanity checks: Flag quantities that exceed reasonable bounds
"""
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Generator, Dict, Any, List, Optional
import pandas as pd
from dateutil import parser as date_parser

from apps.facilities.models import Facility
from .base import BaseParser, ParseResult


# Mapping of SAP field names (various languages) to canonical internal names
# This is built from real-world SAP export samples and IDoc documentation.
HEADER_MAPPING = {
    # German headers
    "buchungskreis": "company_code",
    "werk": "plant_code",
    "belegnummer": "document_number",
    "belegdatum": "document_date",
    "buchungsdatum": "posting_date",
    "material": "material_code",
    "menge": "quantity",
    "meinh": "unit",
    "menge_meinh": "quantity",
    "wert": "value",
    "währung": "currency",
    "gjahr": "fiscal_year",
    "kostenstelle": "cost_center",
    "lieferant": "vendor",
    "einkäufer": "buyer",

    # English headers
    "company_code": "company_code",
    "plant": "plant_code",
    "plant_code": "plant_code",
    "document_number": "document_number",
    "document_no": "document_number",
    "doc_no": "document_number",
    "document_date": "document_date",
    "posting_date": "posting_date",
    "material": "material_code",
    "material_code": "material_code",
    "quantity": "quantity",
    "qty": "quantity",
    "unit": "unit",
    "uom": "unit",
    "unit_of_measure": "unit",
    "value": "value",
    "amount": "value",
    "currency": "currency",
    "fiscal_year": "fiscal_year",
    "year": "fiscal_year",
    "cost_center": "cost_center",
    "vendor": "vendor",
    "supplier": "vendor",

    # Common abbreviations
    "cc": "company_code",
    "plant": "plant_code",
    "doc": "document_number",
    "mat": "material_code",
}

# Material description -> fuel type mapping
# Real SAP material masters use client-specific codes, but descriptions often contain keywords
FUEL_KEYWORDS = {
    "diesel": ["diesel", "gasoil", "derv", "dieseloel"],
    "gasoline": ["gasoline", "petrol", "benzin", "essence"],
    "natural_gas": ["natural gas", "erdgas", "gas nat", "lng", "cng", "m³ gas"],
    "lpg": ["lpg", "propane", "butane", "flüssiggas"],
    "fuel_oil": ["fuel oil", "heating oil", "brennstoff", "fueloil"],
    "jet_kerosene": ["jet", "kerosene", "aviation", "turbine fuel"],
    "coal": ["coal", "anthracite", "bituminous", "kohle"],
}

# Unit normalization: convert various unit strings to canonical units
UNIT_MAPPING = {
    # Volume
    "l": "liter", "ltr": "liter", "litre": "liter", "liters": "liter",
    "gal": "gal", "gallon": "gal", "gallons": "gal", "us gal": "gal",
    "m3": "m3", "m³": "m3", "cbm": "m3", "cubic meter": "m3",
    # Mass
    "kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg",
    "t": "kg", "ton": "kg", "tons": "kg", "tonne": "kg", "tonnes": "kg",
    # Energy (for electricity, though SAP usually doesn't have electricity)
    "kwh": "kwh", "kw/h": "kwh", "kilowatt hour": "kwh",
    # Distance (rare in SAP but possible for fleet fuel)
    "km": "km", "kilometer": "km", "kilometers": "km",
    "mi": "km", "mile": "km", "miles": "km",
}

# Fuel density for unit conversion (kg per liter at 15°C)
# Source: IPCC / EPA emission factor documentation
FUEL_DENSITY = {
    "diesel": Decimal("0.845"),
    "gasoline": Decimal("0.745"),
    "lpg": Decimal("0.540"),
    "fuel_oil": Decimal("0.950"),
    "jet_kerosene": Decimal("0.800"),
}

# Sanity check bounds by fuel type (per transaction)
# If quantity exceeds these, flag as suspicious
SANITY_BOUNDS = {
    "diesel": (Decimal("0.1"), Decimal("1000000")),      # 0.1 L to 1M L
    "gasoline": (Decimal("0.1"), Decimal("1000000")),
    "natural_gas": (Decimal("0.1"), Decimal("10000000")),  # m³
    "lpg": (Decimal("0.1"), Decimal("500000")),
    "fuel_oil": (Decimal("0.1"), Decimal("500000")),
    "jet_kerosene": (Decimal("0.1"), Decimal("500000")),
}


class SAPParser(BaseParser):
    """
    Parser for SAP fuel and procurement CSV exports.

    Handles:
    - German/English header auto-detection and normalization
    - Date format auto-detection (DD.MM.YYYY, YYYY-MM-DD, MM/DD/YYYY)
    - Unit inference from column names or material descriptions
    - Plant code validation against Facility lookup table
    - Fuel type classification from material descriptions
    - Quantity sanity checking
    """

    def validate_file(self, file_obj) -> bool:
        """Quick validation: must be parseable as CSV with at least 2 rows."""
        try:
            file_obj.seek(0)
            df = pd.read_csv(file_obj, nrows=5, encoding=self.detect_encoding(file_obj))
            return len(df.columns) >= 3 and len(df) >= 1
        except Exception:
            return False

    def parse_rows(self, file_obj) -> Generator[ParseResult, None, None]:
        """
        Parse the SAP CSV file row by row.

        Yields ParseResult for each data row.
        Skips completely empty rows and summary/total rows.
        """
        file_obj.seek(0)
        encoding = self.detect_encoding(file_obj)

        try:
            df = pd.read_csv(file_obj, encoding=encoding, dtype=str, keep_default_na=False)
        except Exception as e:
            # If standard parsing fails, try with more lenient options
            file_obj.seek(0)
            try:
                df = pd.read_csv(file_obj, encoding=encoding, dtype=str, 
                               sep=None, engine="python", keep_default_na=False)
            except Exception:
                yield ParseResult("invalid", {}, [f"Failed to parse CSV: {str(e)}"])
                return

        # Normalize headers: lowercase, strip whitespace, map to canonical names
        normalized_headers = {}
        for col in df.columns:
            clean = col.strip().lower().replace(" ", "_").replace("-", "_")
            canonical = HEADER_MAPPING.get(clean, clean)
            normalized_headers[col] = canonical

        df.rename(columns=normalized_headers, inplace=True)

        # Pre-load facility lookup for this organization
        facilities = {
            f.sap_plant_code.upper(): f 
            for f in Facility.objects.filter(organization=self.organization, is_active=True)
            if f.sap_plant_code
        }

        for idx, row in df.iterrows():
            row_num = idx + 2  # 1-based, accounting for header
            raw_payload = row.to_dict()

            # Skip empty rows
            if all(str(v).strip() == "" for v in raw_payload.values()):
                yield ParseResult("skipped", raw_payload, ["Empty row"])
                continue

            # Skip summary/total rows (often have "Total" or "SUM" in document_number)
            doc_num = str(raw_payload.get("document_number", "")).strip().upper()
            if any(keyword in doc_num for keyword in ["TOTAL", "SUM", "Σ", "GESAMT"]):
                yield ParseResult("skipped", raw_payload, ["Summary/total row"])
                continue

            errors = []
            warnings = []
            normalized = {}

            # === PLANT CODE RESOLUTION ===
            plant_code = str(raw_payload.get("plant_code", "")).strip().upper()
            if not plant_code:
                errors.append("Missing plant code (Werk). Cannot attribute emissions to a facility.")
            else:
                facility = facilities.get(plant_code)
                if not facility:
                    errors.append(f"Plant code '{plant_code}' not found in facility lookup table. "
                                f"Add this plant to Facilities before ingesting.")
                else:
                    normalized["facility_id"] = str(facility.id)
                    normalized["facility_name"] = facility.name

            # === DATE PARSING ===
            date_str = str(raw_payload.get("document_date", "")).strip()
            if not date_str:
                # Fallback to posting_date
                date_str = str(raw_payload.get("posting_date", "")).strip()

            parsed_date = None
            if date_str:
                try:
                    # Try multiple formats common in SAP
                    for fmt in ["%d.%m.%Y", "%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%d/%m/%Y"]:
                        try:
                            parsed_date = datetime.strptime(date_str, fmt).date()
                            break
                        except ValueError:
                            continue
                    if not parsed_date:
                        parsed_date = date_parser.parse(date_str).date()
                except Exception:
                    errors.append(f"Cannot parse date '{date_str}'. Expected DD.MM.YYYY or YYYY-MM-DD.")

            if parsed_date:
                normalized["period_start"] = parsed_date
                normalized["period_end"] = parsed_date
                # Sanity check: date should be within last 10 years
                from datetime import date as date_module
                years_diff = (date_module.today() - parsed_date).days / 365.25
                if years_diff > 10 or years_diff < -1:
                    warnings.append(f"Date {parsed_date} is unusual ({years_diff:.1f} years from today). Verify correct.")

            # === QUANTITY & UNIT ===
            qty_str = str(raw_payload.get("quantity", "")).strip()
            unit_str = str(raw_payload.get("unit", "")).strip().lower()

            # If unit is missing, try to infer from material description
            material = str(raw_payload.get("material_code", "")).strip().lower()
            if not unit_str and material:
                if any(k in material for k in ["l", "liter", "ltr"]):
                    unit_str = "l"
                elif any(k in material for k in ["kg", "kilo"]):
                    unit_str = "kg"
                elif any(k in material for k in ["m3", "m³", "cbm"]):
                    unit_str = "m3"

            # Normalize unit string
            canonical_unit = UNIT_MAPPING.get(unit_str, unit_str)

            quantity = None
            if qty_str:
                try:
                    # Handle European number formats (1.234,56 -> 1234.56)
                    clean_qty = qty_str.replace(",", ".") if qty_str.count(",") == 1 and qty_str.count(".") == 0 else qty_str.replace(",", "")
                    quantity = Decimal(clean_qty)
                    if quantity < 0:
                        errors.append(f"Negative quantity ({quantity}) not allowed for fuel consumption.")
                except (InvalidOperation, ValueError):
                    errors.append(f"Cannot parse quantity '{qty_str}' as a number.")

            if quantity is not None and canonical_unit:
                normalized["activity_amount"] = str(quantity)
                normalized["activity_unit"] = canonical_unit

            # === FUEL TYPE CLASSIFICATION ===
            fuel_type = None
            material_upper = material.upper()
            for ft, keywords in FUEL_KEYWORDS.items():
                if any(kw.upper() in material_upper for kw in keywords):
                    fuel_type = ft
                    break

            if fuel_type:
                normalized["fuel_type"] = fuel_type
                normalized["activity_type"] = "stationary_fuel"
                normalized["scope"] = "1"
            else:
                warnings.append(f"Could not classify material '{material}' as a known fuel type. "
                              "Emission factor selection will require manual intervention.")
                normalized["fuel_type"] = "unknown"
                normalized["activity_type"] = "stationary_fuel"
                normalized["scope"] = "1"

            # === UNIT CONVERSION TO KG ===
            # For carbon calculation, we need mass (kg) of fuel. If the unit is volume,
            # we convert using fuel density. If already kg, no conversion needed.
            if quantity and fuel_type and fuel_type in FUEL_DENSITY:
                if canonical_unit == "liter":
                    density = FUEL_DENSITY[fuel_type]
                    mass_kg = quantity * density
                    normalized["converted_amount_kg"] = str(mass_kg)
                    normalized["conversion_note"] = f"{quantity} L × {density} kg/L = {mass_kg} kg"
                elif canonical_unit == "gal":
                    liters = quantity * Decimal("3.78541")
                    density = FUEL_DENSITY[fuel_type]
                    mass_kg = liters * density
                    normalized["converted_amount_kg"] = str(mass_kg)
                    normalized["conversion_note"] = f"{quantity} gal × 3.78541 L/gal × {density} kg/L = {mass_kg} kg"
                elif canonical_unit == "m3":
                    liters = quantity * Decimal("1000")
                    density = FUEL_DENSITY.get(fuel_type, Decimal("0.7"))
                    mass_kg = liters * density
                    normalized["converted_amount_kg"] = str(mass_kg)
                    normalized["conversion_note"] = f"{quantity} m³ × 1000 L/m³ × {density} kg/L = {mass_kg} kg"
                elif canonical_unit == "kg":
                    normalized["converted_amount_kg"] = str(quantity)
                    normalized["conversion_note"] = "Already in kg, no conversion needed."

            # === SANITY CHECKS ===
            if fuel_type and quantity and fuel_type in SANITY_BOUNDS:
                low, high = SANITY_BOUNDS[fuel_type]
                if quantity < low:
                    warnings.append(f"Quantity {quantity} is very small for {fuel_type}. Verify unit is correct.")
                if quantity > high:
                    warnings.append(f"Quantity {quantity} exceeds typical bounds for {fuel_type}. "
                                  "Possible unit error (e.g., kg instead of liters).")

            # === SOURCE IDENTIFIER ===
            doc_num = str(raw_payload.get("document_number", "")).strip()
            if doc_num:
                normalized["source_identifier"] = doc_num

            # Determine final status
            if errors:
                status = "invalid"
            elif warnings:
                status = "suspicious"
            else:
                status = "valid"

            yield ParseResult(status, raw_payload, errors + warnings, normalized)
