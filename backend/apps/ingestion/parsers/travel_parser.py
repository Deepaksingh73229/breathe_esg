"""
Corporate Travel Data Parser.

Real-World Context:
Platforms like Concur, Navan, or Expensify export travel data as JSON or CSV.
The Concur API v4 schema uses segment types:
- AIRFR: Air flight
- HOTEL: Hotel stay
- CARRT: Car rental
- TAXIF: Taxi/ride-share
- RAILF: Rail/train

Key Complexities:
1. Distances are OFTEN MISSING for flights - only origin/destination airports given
2. Emission factors vary by distance band (short/medium/long-haul) and class
3. Radiative Forcing Index (RFI) should be applied to flights (1.9x multiplier per DEFRA)
4. Ground transport may have start/end locations but not distance
5. Hotel stays need nights count for Scope 3 Category 6

Our Strategy:
1. Parse Concur-like JSON structure
2. Calculate flight distances using Haversine formula + 8% uplift for indirect routing
3. Classify distance bands per DEFRA standards
4. Apply appropriate DEFRA emission factors
5. Flag business class long-haul (policy concern, not data quality)
"""
import json
import math
from decimal import Decimal
from datetime import datetime, date
from typing import Generator, Dict, Any, List, Tuple
from dateutil import parser as date_parser

from .base import BaseParser, ParseResult


# Airport coordinates (lat, lng) for major airports
# In production, this would be a full database. For prototype, common business airports.
AIRPORT_COORDS = {
    "LHR": (51.4700, -0.4543),   # London Heathrow
    "JFK": (40.6413, -73.7781),  # New York JFK
    "LAX": (33.9416, -118.4085), # Los Angeles
    "CDG": (49.0097, 2.5479),    # Paris Charles de Gaulle
    "FRA": (50.0379, 8.5622),    # Frankfurt
    "DXB": (25.2532, 55.3657),   # Dubai
    "SIN": (1.3644, 103.9915),   # Singapore
    "HKG": (22.3080, 113.9185),  # Hong Kong
    "SYD": (-33.9399, 151.1753), # Sydney
    "NRT": (35.7647, 140.3864),  # Tokyo Narita
    "ORD": (41.9742, -87.9073),  # Chicago O'Hare
    "DFW": (32.8998, -97.0403),  # Dallas/Fort Worth
    "ATL": (33.6407, -84.4277),  # Atlanta
    "AMS": (52.3105, 4.7683),    # Amsterdam
    "MAD": (40.4983, -3.5676),   # Madrid
    "FCO": (41.8004, 12.2502),   # Rome Fiumicino
    "MUC": (48.3538, 11.7861),   # Munich
    "ZRH": (47.4647, 8.5492),    # Zurich
    "YYZ": (43.6777, -79.6248),  # Toronto
    "GRU": (-23.4356, -46.4731), # Sao Paulo
    "BOM": (19.0896, 72.8656),   # Mumbai
    "DEL": (28.5562, 77.1000),   # Delhi
}

# Segment type mapping from Concur/Navan to our internal types
SEGMENT_TYPE_MAP = {
    "AIRFR": "business_travel_flight",
    "AIR": "business_travel_flight",
    "FLIGHT": "business_travel_flight",
    "HOTEL": "business_travel_hotel",
    "CARRT": "business_travel_car",
    "CAR": "business_travel_car",
    "TAXIF": "business_travel_taxi",
    "TAXI": "business_travel_taxi",
    "RAILF": "business_travel_rail",
    "RAIL": "business_travel_rail",
    "TRAIN": "business_travel_rail",
    "BUS": "business_travel_car",  # Ground transport
}

# Travel class normalization
CLASS_MAP = {
    "economy": "economy",
    "eco": "economy",
    "y": "economy",
    "premium_economy": "premium_economy",
    "premium eco": "premium_economy",
    "w": "premium_economy",
    "business": "business",
    "biz": "business",
    "c": "business",
    "j": "business",
    "first": "first",
    "f": "first",
    "p": "first",
    "average": "average",
    "unknown": "average",
    "": "average",
}


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Calculate great-circle distance between two points on Earth using Haversine formula.

    Args:
        lat1, lon1: Coordinates of point 1 in decimal degrees
        lat2, lon2: Coordinates of point 2 in decimal degrees

    Returns:
        Distance in kilometers

    Why Haversine?
    - Fast and accurate enough for emission factor banding
    - DEFRA guidance explicitly allows great-circle distance methods
    - We apply an 8% uplift factor for indirect routing (real flights don't fly straight)
    """
    R = 6371.0  # Earth radius in kilometers

    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    a = (math.sin(delta_lat / 2) ** 2 + 
         math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return R * c


def classify_flight_distance(km: float) -> str:
    """
    Classify flight into DEFRA distance bands.

    DEFRA 2025 bands:
    - Domestic: < 500 km (within UK, but we generalize)
    - Short-haul: < 500 km (international)
    - Medium-haul: 500 - 3700 km
    - Long-haul: > 3700 km

    Note: The exact thresholds vary slightly by factor set. We use DEFRA's
    standard thresholds which align with GHG Protocol guidance.
    """
    if km < 500:
        return "short"
    elif km <= 3700:
        return "medium"
    else:
        return "long"


class TravelParser(BaseParser):
    """
    Parser for corporate travel data exports (Concur/Navan-like JSON).

    Handles flight distance calculation, ground transport classification,
    and hotel stay extraction for Scope 3 Category 6.
    """

    def validate_file(self, file_obj) -> bool:
        """Validate that file is parseable JSON with expected structure."""
        try:
            file_obj.seek(0)
            data = json.load(file_obj)
            # Must have an "expenses" or "trips" or "segments" array
            return isinstance(data, dict) and any(
                k in data for k in ["expenses", "trips", "segments", "travel", "bookings"]
            )
        except Exception:
            return False

    def parse_rows(self, file_obj) -> Generator[ParseResult, None, None]:
        file_obj.seek(0)
        try:
            data = json.load(file_obj)
        except json.JSONDecodeError as e:
            yield ParseResult("invalid", {}, [f"Invalid JSON: {str(e)}"])
            return

        # Extract the array of travel segments/expenses
        segments = []
        for key in ["expenses", "trips", "segments", "travel", "bookings"]:
            if key in data and isinstance(data[key], list):
                segments = data[key]
                break

        if not segments:
            yield ParseResult("invalid", data, ["No travel segments found in JSON. Expected keys: expenses, trips, segments, travel, bookings"])
            return

        for idx, segment in enumerate(segments):
            row_num = idx + 1
            raw_payload = segment

            errors = []
            warnings = []
            normalized = {}

            # === SEGMENT TYPE CLASSIFICATION ===
            seg_type = ""
            for key in ["segmentTypeId", "type", "category", "expenseType", "segment_type"]:
                if key in segment:
                    seg_type = str(segment[key]).upper()
                    break

            activity_type = SEGMENT_TYPE_MAP.get(seg_type)
            if not activity_type:
                warnings.append(f"Unknown segment type '{seg_type}'. Skipping or defaulting to ground transport.")
                activity_type = "business_travel_car"

            normalized["activity_type"] = activity_type
            normalized["scope"] = "3"
            normalized["scope_3_category"] = "3.6"  # Business Travel

            # === FLIGHT PROCESSING ===
            if activity_type == "business_travel_flight":
                self._process_flight(segment, normalized, errors, warnings)

            # === HOTEL PROCESSING ===
            elif activity_type == "business_travel_hotel":
                self._process_hotel(segment, normalized, errors, warnings)

            # === GROUND TRANSPORT PROCESSING ===
            elif activity_type in ["business_travel_car", "business_travel_taxi", "business_travel_rail"]:
                self._process_ground(segment, normalized, errors, warnings, activity_type)

            # === COMMON FIELDS ===
            # Extract dates
            for date_key in ["startDate", "date", "departureDate", "checkInDate", "fromDate"]:
                if date_key in segment:
                    try:
                        parsed = date_parser.parse(str(segment[date_key])).date()
                        normalized["period_start"] = parsed.isoformat()
                        normalized["period_end"] = parsed.isoformat()
                        break
                    except Exception:
                        pass

            # Extract expense ID / transaction ID
            for id_key in ["id", "expenseId", "transactionId", "bookingId", "reportId"]:
                if id_key in segment:
                    normalized["source_identifier"] = str(segment[id_key])
                    break

            # Determine status
            if errors:
                status = "invalid"
            elif warnings:
                status = "suspicious"
            else:
                status = "valid"

            yield ParseResult(status, raw_payload, errors + warnings, normalized)

    def _process_flight(self, segment: Dict, normalized: Dict, errors: List, warnings: List):
        """Extract flight-specific data and calculate distance."""
        # Find airport codes
        origin = ""
        destination = ""

        # Try various nested structures (Concur API is deeply nested)
        trip = segment.get("trip", {})
        air_trip = trip.get("airTrip", trip.get("flight", {}))

        for key in ["from", "origin", "departureAirport", "originAirport", "departure_airport"]:
            if key in air_trip:
                origin = str(air_trip[key]).upper().strip()
                break
        for key in ["to", "destination", "arrivalAirport", "destinationAirport", "arrival_airport"]:
            if key in air_trip:
                destination = str(air_trip[key]).upper().strip()
                break

        # Fallback: look in segment root
        if not origin:
            for key in ["from", "origin", "departureAirport", "originAirport"]:
                if key in segment:
                    origin = str(segment[key]).upper().strip()
                    break
        if not destination:
            for key in ["to", "destination", "arrivalAirport", "destinationAirport"]:
                if key in segment:
                    destination = str(segment[key]).upper().strip()
                    break

        if not origin or not destination:
            errors.append("Missing origin or destination airport. Cannot calculate flight distance.")
            return

        if origin == destination:
            errors.append("Origin and destination airports are identical. Invalid flight segment.")
            return

        normalized["origin_airport"] = origin
        normalized["destination_airport"] = destination

        # Calculate distance
        origin_coords = AIRPORT_COORDS.get(origin)
        dest_coords = AIRPORT_COORDS.get(destination)

        if not origin_coords or not dest_coords:
            warnings.append(f"Airport coordinates not in database for {origin} or {destination}. "
                          "Distance calculation requires airport lookup table expansion.")
            # Cannot proceed with distance-based calculation
            errors.append(f"Cannot calculate distance: airport coordinates missing for {origin} or {destination}.")
            return

        great_circle_km = haversine_distance(origin_coords[0], origin_coords[1], 
                                             dest_coords[0], dest_coords[1])

        # Apply 8% uplift for indirect routing (DEFRA / GHG Protocol recommendation)
        # Real flights don't follow great-circle paths due to airways, wind, holding patterns
        uplifted_km = great_circle_km * 1.08

        normalized["great_circle_km"] = round(great_circle_km, 2)
        normalized["uplifted_km"] = round(uplifted_km, 2)
        normalized["distance_calculation"] = (
            f"Haversine({origin}→{destination}) = {great_circle_km:.1f} km × 1.08 uplift = {uplifted_km:.1f} km"
        )

        # Classify distance band
        distance_band = classify_flight_distance(uplifted_km)
        normalized["distance_band"] = distance_band

        # Travel class
        travel_class = "average"
        for key in ["class", "cabinClass", "travelClass", "cabin"]:
            if key in air_trip or key in segment:
                raw_class = str(air_trip.get(key, segment.get(key, ""))).lower().strip()
                travel_class = CLASS_MAP.get(raw_class, "average")
                break

        normalized["travel_class"] = travel_class
        normalized["activity_amount"] = str(round(uplifted_km, 2))
        normalized["activity_unit"] = "km"  # DEFRA factors are per km (with RFI included)

        # Policy flag: business class long-haul is expensive and high-emission
        if travel_class in ["business", "first"] and distance_band == "long":
            warnings.append("Business/First class long-haul flight. High emission and cost. "
                          "Verify against corporate travel policy.")

    def _process_hotel(self, segment: Dict, normalized: Dict, errors: List, warnings: List):
        """Extract hotel stay data."""
        trip = segment.get("trip", {})
        hotel_trip = trip.get("hotelTrip", trip.get("hotel", {}))

        nights = 0
        for key in ["nights", "numberOfNights", "stayNights", "duration"]:
            if key in hotel_trip or key in segment:
                try:
                    nights = int(hotel_trip.get(key, segment.get(key, 0)))
                    break
                except (ValueError, TypeError):
                    pass

        if nights <= 0:
            # Try to calculate from check-in/check-out dates
            check_in = None
            check_out = None
            for key in ["checkInDate", "checkIn", "startDate", "fromDate"]:
                if key in hotel_trip or key in segment:
                    try:
                        check_in = date_parser.parse(str(hotel_trip.get(key, segment.get(key)))).date()
                        break
                    except Exception:
                        pass
            for key in ["checkOutDate", "checkOut", "endDate", "toDate"]:
                if key in hotel_trip or key in segment:
                    try:
                        check_out = date_parser.parse(str(hotel_trip.get(key, segment.get(key)))).date()
                        break
                    except Exception:
                        pass

            if check_in and check_out and check_out > check_in:
                nights = (check_out - check_in).days
                normalized["check_in"] = check_in.isoformat()
                normalized["check_out"] = check_out.isoformat()

        if nights <= 0:
            errors.append("Cannot determine hotel nights. Need nights count or check-in/check-out dates.")
            return

        if nights > 30:
            warnings.append(f"Hotel stay is {nights} nights. This may be extended business travel or temporary relocation. "
                          "Verify if this should be categorized as business travel or employee commuting.")

        normalized["activity_amount"] = str(nights)
        normalized["activity_unit"] = "night"

        # Location for factor selection
        location = ""
        for key in ["location", "city", "destination", "hotelCity", "address"]:
            if key in hotel_trip or key in segment:
                location = str(hotel_trip.get(key, segment.get(key, "")))
                if location:
                    break
        if location:
            normalized["location"] = location

    def _process_ground(self, segment: Dict, normalized: Dict, errors: List, warnings: List, activity_type: str):
        """Extract ground transport data."""
        trip = segment.get("trip", {})

        # Try to get distance
        distance_km = 0
        for key in ["distance", "distanceKm", "miles", "tripDistance"]:
            if key in trip or key in segment:
                try:
                    val = float(trip.get(key, segment.get(key, 0)))
                    if "mile" in key.lower():
                        distance_km = val * 1.60934
                    else:
                        distance_km = val
                    break
                except (ValueError, TypeError):
                    pass

        if distance_km > 0:
            normalized["activity_amount"] = str(round(distance_km, 2))
            normalized["activity_unit"] = "km"
        else:
            # No distance given - we'll need to estimate or flag
            warnings.append("No distance provided for ground transport segment. "
                          "Emission calculation will require manual distance entry or estimation.")
            normalized["activity_amount"] = "0"
            normalized["activity_unit"] = "km"

        # For rail, we might have a route that gives us stations
        if activity_type == "business_travel_rail":
            for key in ["from", "origin", "departureStation"]:
                if key in trip or key in segment:
                    normalized["origin_station"] = str(trip.get(key, segment.get(key, "")))
                    break
            for key in ["to", "destination", "arrivalStation"]:
                if key in trip or key in segment:
                    normalized["destination_station"] = str(trip.get(key, segment.get(key, "")))
                    break
