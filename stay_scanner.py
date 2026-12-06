"""Public, login-free Airbnb stay lookup chained to flight itineraries."""

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

import airbnb_tools


# Airport aliases preserve the existing destination names. Bounds remain available
# to callers; the owned Airbnb client resolves location names directly.
AIRBNB_AREAS: Dict[str, Dict[str, Any]] = {
    "CUN": {"name": "Cancun, Mexico", "ne": (21.31, -86.72), "sw": (21.05, -86.95), "zoom": 11},
    "MBJ": {"name": "Montego Bay, Jamaica", "ne": (18.55, -77.80), "sw": (18.42, -78.02), "zoom": 11},
    "KIN": {"name": "Kingston, Jamaica", "ne": (18.10, -76.65), "sw": (17.86, -76.95), "zoom": 11},
    "SJU": {"name": "San Juan, Puerto Rico", "ne": (18.53, -65.94), "sw": (18.34, -66.18), "zoom": 11},
    "BQN": {"name": "Aguadilla, Puerto Rico", "ne": (18.55, -67.05), "sw": (18.36, -67.28), "zoom": 11},
    "SJO": {"name": "San José, Costa Rica", "ne": (10.10, -84.00), "sw": (9.82, -84.24), "zoom": 11},
    "LIR": {"name": "Liberia, Costa Rica", "ne": (10.76, -85.32), "sw": (10.48, -85.63), "zoom": 11},
    "GIG": {"name": "Rio de Janeiro, Brazil", "ne": (-22.74, -43.12), "sw": (-23.02, -43.42), "zoom": 11},
    "LIM": {"name": "Lima, Peru", "ne": (-11.88, -76.90), "sw": (-12.22, -77.18), "zoom": 11},
    "GUA": {"name": "Monterrico, Guatemala", "ne": (14.02, -90.42), "sw": (13.80, -90.62), "zoom": 11},
    "OGG": {"name": "Maui, Hawaii", "ne": (20.98, -156.48), "sw": (20.58, -156.85), "zoom": 10},
    "BZE": {"name": "Belize City, Belize", "ne": (17.65, -88.05), "sw": (17.38, -88.35), "zoom": 10},
    "MEX": {"name": "Mexico City, Mexico", "ne": (19.60, -98.95), "sw": (19.18, -99.38), "zoom": 10},
    "UVF": {"name": "St. Lucia", "ne": (14.12, -60.85), "sw": (13.70, -61.12), "zoom": 9},
    "RTB": {"name": "Roatán & Bay Islands, Honduras", "ne": (16.48, -86.20), "sw": (16.20, -86.62), "zoom": 10},
}



def scan_airbnb_stays(
    destination: str,
    check_in_str: str,
    check_out_str: str,
    max_nightly_usd: float = 150,
    adults: int = 2,
    max_results: int = 3,
    include_details: bool = False,
    source_errors: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Use the owned, bounded Airbnb client and preserve completed partial results."""
    location = AIRBNB_AREAS.get(destination.upper(), {}).get("name", destination)
    snapshot = airbnb_tools.search_stays(
        {"location": location, "check_in": check_in_str, "check_out": check_out_str, "adults": adults},
        {"max_nightly_price": max_nightly_usd},
        max_results=max_results, max_pages=3, details=min(max_results, 20) if include_details else 0,
    )
    if source_errors is not None:
        source_errors.extend({"component": "airbnb_stays", "destination": destination,
                              "check_in": check_in_str, "check_out": check_out_str, **error}
                             for error in snapshot["source_errors"])
    return snapshot["stays"]


def _flight_dates(flight: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    dates = flight.get("dates", {})
    if isinstance(dates, dict):
        check_in = dates.get("check_in") or dates.get("departure_date")
        check_out = dates.get("check_out") or dates.get("return_date")
    else:
        check_in = check_out = None
    return check_in or flight.get("departure_date"), check_out or flight.get("return_date")


def package_flights_with_stays(
    flights: Iterable[Dict[str, Any]],
    config_path: str = "config.json",
    max_nightly_usd: Optional[float] = None,
    adults: Optional[int] = None,
    stay_location: Optional[str] = None,
    include_stay_details: bool = False,
    source_errors: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Attach cached Airbnb results to every flight with usable travel dates."""
    with open(config_path, "r", encoding="utf-8") as config_file:
        config = json.load(config_file)
    max_nightly = float(max_nightly_usd or config.get("max_stay_nightly_usd", 150))
    guest_count = int(adults or config.get("default_adults", 2))
    max_results = int(config.get("max_stay_results", 3))
    cached_stays: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    packages: List[Dict[str, Any]] = []

    for flight in flights:
        check_in, check_out = _flight_dates(flight)
        destination = flight.get("destination", "")
        stays: List[Dict[str, Any]] = []
        if destination and check_in and check_out:
            search_location = stay_location or config.get("stay_locations", {}).get(destination.upper(), destination)
            cache_key = (search_location.lower(), check_in, check_out)
            if cache_key not in cached_stays:
                cached_stays[cache_key] = scan_airbnb_stays(
                    destination=search_location,
                    check_in_str=check_in,
                    check_out_str=check_out,
                    max_nightly_usd=max_nightly,
                    adults=guest_count,
                    max_results=max_results,
                    include_details=include_stay_details,
                    source_errors=source_errors,
                )
            stays = cached_stays[cache_key]
        packages.append({"flight": dict(flight), "stays": stays})
    return packages
