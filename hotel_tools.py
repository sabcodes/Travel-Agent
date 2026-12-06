"""Deterministic Booking.com search quotes, HAR inspection, and saved-result exports.

Uses the website's read-only FullSearch operation, not the partner Demand API.
No browser, credentials, captured cookies, or third-party packages are required.
"""
import argparse
from html import unescape
import copy
import csv
import io
import json
import math
import re
import socket
import shutil
import ssl
import sys
import time
import textwrap
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


ENDPOINT = "https://www.booking.com/dml/graphql"
# Public persisted operation identifier observed in the October 22, 2026 HAR.
SEARCH_HASH = "695b137a206f0390666b6a0956a13b30bdd571b2945e7666ef214101ba3b17ee"
PROPERTY_TYPES = {"hotel": 204, "resort": 206, "apartment": 201, "villa": 213,
                  "vacation-home": 220, "bed-and-breakfast": 208, "guesthouse": 216,
                  "hostel": 203, "condo-hotel": 219, "homestay": 222}
MEAL_PLANS = {"breakfast": 1, "all-inclusive": 4, "all-meals": 3}
MEAL_TEXT = {"breakfast": "breakfast included", "all-inclusive": "all-inclusive",
             "all-meals": "all meals included"}
DESTINATION_TYPES = ("CITY", "REGION", "DISTRICT", "LANDMARK", "COUNTRY")
DESTINATIONS = [
    {"name": "Maui, Hawaii", "destination_id": 3183, "destination_type": "REGION",
     "aliases": ["Maui", "Maui, HI", "Maui, Hawaii, United States"],
     "source_url": "https://www.booking.com/region/us/maui-hawaii.html"},
    {"name": "Cancun, Mexico", "destination_id": -1655011, "destination_type": "CITY", "aliases": ["Cancun", "Cancún", "Cancún, Mexico"]},
    {"name": "Cabo San Lucas, Mexico", "destination_id": -1698603, "destination_type": "CITY", "aliases": ["Cabo San Lucas"]},
    {"name": "San Juan, Puerto Rico", "destination_id": 20154335, "destination_type": "CITY", "aliases": ["San Juan", "San Juan, PR"]},
]
LIMITATIONS = [
    "Ranked by the displayed party/stay amount; this is not a confirmed final payable total.",
    "Reported excluded charges and offered room counts are separate; rate terms may be incomplete.",
    "Results cover only the fetched Booking.com pages and are not exhaustive market inventory.",
    "The website operation is undocumented and can change or deny access.",
]


class SourceError(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def money(value):
    """Accept finite, nonnegative provider numbers without parsing localized copy."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number >= 0 else None
    except InvalidOperation:
        return None


def rounded(value):
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if value is not None else None


def amount(container, currency):
    container = container or {}
    return money(container.get("amountUnformatted")) if container.get("currency") == currency else None


def split_values(value):
    return [v.strip() for v in value.split(",") if v.strip()]


def location_key(value):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c)).split())


def bind_destination(query):
    """Known aliases pin geography; an explicit caller-supplied ID takes precedence."""
    if query.get("destination_id") is None:
        for destination in DESTINATIONS:
            if location_key(query["location"]) in {location_key(n) for n in [destination["name"], *destination["aliases"]]}:
                query.update({k: destination[k] for k in ("destination_id", "destination_type")})
                query["destination_binding"] = "verified_alias"
                break
    return query


def validate_query(query):
    if not isinstance(query.get("location"), str) or not query["location"].strip() or len(query["location"]) > 200:
        raise ValueError("location must be a name of at most 200 characters")
    for field in ("check_in", "check_out"):
        if not isinstance(query.get(field), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", query[field]):
            raise ValueError(f"{field} must use YYYY-MM-DD")
    nights = (date.fromisoformat(query["check_out"]) - date.fromisoformat(query["check_in"])).days
    if not 1 <= nights <= 90:
        raise ValueError("stay must be between 1 and 90 nights")
    for field in ("adults", "rooms"):
        if type(query.get(field)) is not int or not 1 <= query[field] <= 30:
            raise ValueError(f"{field} must be a whole number between 1 and 30")
    ages = query.get("children_ages", [])
    if not isinstance(ages, list) or len(ages) > 10 or any(type(a) is not int or not 0 <= a <= 17 for a in ages):
        raise ValueError("children ages must be whole numbers from 0 to 17 (at most 10 children)")
    if not isinstance(query.get("currency"), str) or not re.fullmatch(r"[A-Z]{3}", query["currency"]):
        raise ValueError("currency must be a three-letter uppercase code")
    if query.get("destination_id") is not None and (type(query["destination_id"]) is not int or query["destination_id"] == 0):
        raise ValueError("destination ID must be a nonzero integer")
    if query.get("destination_type", "CITY") not in DESTINATION_TYPES:
        raise ValueError("unsupported destination type")
    query["nights"] = nights
    return query


def validate_filters(filters):
    types = filters.get("property_types")
    if types is not None and (not types or any(t not in PROPERTY_TYPES for t in types)):
        raise ValueError("choose property types from: " + ", ".join(PROPERTY_TYPES) + ", or all")
    stars = filters.get("stars")
    if stars is not None and (not stars or any(type(n) is not int or not 1 <= n <= 5 for n in stars)):
        raise ValueError("stars must be comma-separated whole numbers from 1 to 5")
    if filters.get("meal_plan") not in (None, *MEAL_PLANS):
        raise ValueError("unsupported meal plan")
    for key in ("max_total_price", "max_nightly_price", "min_review_score"):
        value = filters.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
            raise ValueError(f"{key} must be a finite nonnegative number")
    if (filters.get("min_review_score") or 0) > 10:
        raise ValueError("minimum review score must be between 0 and 10")
    return filters


def selected_filters(filters):
    parts = [f"ht_id={PROPERTY_TYPES[t]}" for t in filters.get("property_types") or []]
    parts += [f"class={n}" for n in filters.get("stars") or []]
    if filters.get("meal_plan"):
        parts.append(f"mealplan={MEAL_PLANS[filters['meal_plan']]}")
    return ";".join(parts)


def search_payload(query, filters, offset, page_size):
    location = {"searchString": query["location"]}
    if query.get("destination_id") is not None:
        location.update(destId=query["destination_id"], destType=query.get("destination_type", "CITY"))
    return {"operationName": "FullSearch", "extensions": {"persistedQuery": {"version": 1, "sha256Hash": SEARCH_HASH}},
            "variables": {"includeBundle": False, "carouselLowCodeExp": False, "input": {
                "dates": {"checkin": query["check_in"], "checkout": query["check_out"]},
                "location": location, "nbAdults": query["adults"], "nbRooms": query["rooms"],
                "nbChildren": len(query["children_ages"]), "childrenAges": query["children_ages"],
                "filters": {"selectedFilters": selected_filters(filters)},
                "pagination": {"offset": offset, "rowsPerPage": page_size},
                "sorters": {"selectedSorter": "price"}, "useSearchParamsFromSession": False}}}


def fetch_page(payload, currency, timeout):
    """One ordinary HTTP request. Denials are returned without retry or escalation."""
    request = Request(ENDPOINT + "?" + urlencode({"lang": "en-us", "selected_currency": currency}),
                      data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json", "User-Agent": "TravelAgentDealTracker/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            status = response.status
            # Bound memory use if the provider changes from JSON to an unexpected document.
            body = response.read(10_000_001)
            if status in (202, 401, 403):
                raise SourceError("blocked", "Booking.com requires verification or denied access.")
            if status != 200 or len(body) > 10_000_000:
                raise SourceError("unavailable", "Unexpected HTTP response or oversized search page.")
            try:
                data = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                lower = body.lower()
                challenge = any(t in lower for t in (b"challenge", b"robot", b"javascript is disabled"))
                raise SourceError("blocked" if challenge else "schema_changed", "Booking.com did not return search JSON.") from None
    except HTTPError as error:
        state = "blocked" if error.code in (401, 403) else "rate_limited" if error.code == 429 else "unavailable"
        retry_after = error.headers.get("Retry-After") if error.code == 429 else None
        message = f"Booking.com returned HTTP {error.code}."
        error.close()
        raise SourceError(state, message, retry_after) from None
    except (URLError, TimeoutError, OSError):
        raise SourceError("unavailable", "Booking.com request failed or timed out.") from None
    return decode_search(data)


def decode_search(data):
    if not isinstance(data, dict):
        raise SourceError("schema_changed", "Search response is not an object.")
    if data.get("errors"):
        changed = "PersistedQuery" in json.dumps(data["errors"])
        raise SourceError("schema_changed" if changed else "unavailable", "Booking.com returned a GraphQL search error.")
    try:
        search = data["data"]["searchQueries"]["search"]
        if not isinstance(search["results"], list) or not isinstance(search["searchMeta"], dict):
            raise TypeError
        return search
    except (KeyError, TypeError):
        raise SourceError("schema_changed", "Search response is missing results or search metadata.") from None


def verify_scope(search, query):
    meta = search["searchMeta"]
    dates = meta.get("dates") or {}
    ages = meta.get("childrenAges")
    if not isinstance(dates, dict) or not isinstance(ages, list) or any(type(a) is not int for a in ages):
        raise SourceError("scope_mismatch", "Provider date/child metadata is missing or malformed.")
    expected = {"nbAdults": query["adults"], "nbRooms": query["rooms"],
                "nbChildren": len(query["children_ages"])}
    if (any(meta.get(k) != v for k, v in expected.items()) or
            dates.get("checkin") != query["check_in"] or dates.get("checkout") != query["check_out"] or
            dates.get("lengthOfStayInDays") != query["nights"] or
            sorted(ages) != sorted(query["children_ages"])):
        raise SourceError("scope_mismatch", "Provider dates or guest/room settings differ from the requested search.")
    if query.get("destination_id") is not None and (meta.get("destId") != query["destination_id"] or meta.get("destType") != query.get("destination_type", "CITY")):
        raise SourceError("scope_mismatch", "Provider destination differs from the requested destination ID/type.")
    if type(meta.get("destId")) is not int or not isinstance(meta.get("destType"), str):
        raise SourceError("scope_mismatch", "Provider did not resolve a destination.")
    if meta["destType"] not in DESTINATION_TYPES:
        raise SourceError("scope_mismatch", "Location resolved to a property or unsupported area; choose a verified destination ID/type.")
    return {"destination_id": meta["destId"], "destination_type": meta["destType"]}


def property_url(basic, query):
    location = basic.get("location") or {}
    country, page = location.get("countryCode", ""), basic.get("pageName", "")
    if not re.fullmatch(r"[a-z]{2}", country) or not re.fullmatch(r"[a-zA-Z0-9_-]+", page):
        return "https://www.booking.com/searchresults.html?" + urlencode({"ss": query["location"],
            "checkin": query["check_in"], "checkout": query["check_out"], "group_adults": query["adults"],
            "no_rooms": query["rooms"], "group_children": len(query["children_ages"]), "age": query["children_ages"],
            "selected_currency": query["currency"]}, doseq=True)
    return f"https://www.booking.com/hotel/{country}/{page}.html?" + urlencode({
        "checkin": query["check_in"], "checkout": query["check_out"], "group_adults": query["adults"],
        "no_rooms": query["rooms"], "group_children": len(query["children_ages"]), "age": query["children_ages"],
        "selected_currency": query["currency"]}, doseq=True)


def room_details(units):
    """Counts apply to each room type; bed alternatives are never added together."""
    def count(value, minimum=1):
        return value if type(value) is int and value >= minimum else None

    details = []
    for unit in units:
        air_conditioning = unit.get("hasAirCondition")
        details.append({
            "name": unit.get("name"),
            "rooms": count(unit.get("nbUnits")),
            "beds_per_room": count(unit.get("nbAllBeds")),
            "bed_configurations": [
                {"beds_per_room": count(config.get("nbAllBeds")),
                 "beds": [{"type_id": bed.get("type"), "count": count(bed.get("count"))}
                          for bed in config.get("beds") or []]}
                for config in unit.get("bedConfigurations") or []
            ],
            "bedrooms": count(unit.get("nbBedrooms"), minimum=0),
            "bathrooms": count(unit.get("nbBathrooms"), minimum=0),
            "kitchens": count(unit.get("nbKitchens"), minimum=0),
            "living_rooms": count(unit.get("nbLivingrooms"), minimum=0),
            "air_conditioning": air_conditioning if type(air_conditioning) is bool else None,
        })
    return details


def property_location(basic, result):
    address = basic.get("location") or {}
    description = result.get("location") or {}

    def coordinate(key, maximum):
        value = address.get(key)
        return value if type(value) in (int, float) and -maximum <= value <= maximum else None

    return {
        "address": address.get("address"),
        "latitude": coordinate("latitude", 90),
        "longitude": coordinate("longitude", 180),
        "display_location": description.get("displayLocation"),
        "distance_description": description.get("mainDistance"),
        "public_transport_description": description.get("publicTransportDistanceDescription"),
        "beach_distance_description": description.get("beachDistance"),
        "beach_walking_time": description.get("beachWalkingTime"),
    }


def property_photo(basic):
    main = (basic.get("photos") or {}).get("main") or {}
    for field in ("highResJpegUrl", "highResUrl", "lowResJpegUrl", "lowResUrl"):
        path = (main.get(field) or {}).get("relativeUrl")
        if isinstance(path, str) and path.startswith("/xdata/images/hotel/"):
            return "https://cf.bstatic.com" + path
    return None


def advertised_discounts(price_info, currency):
    discounts = [
        {"name": (discount.get("name") or {}).get("translation"),
         "description": (discount.get("description") or {}).get("translation"),
         "amount": rounded(amount(discount.get("amount"), currency))}
        for discount in price_info.get("discounts") or []
    ]
    badges = [(badge.get("name") or {}).get("translation") for badge in price_info.get("badges") or []]
    before = (price_info.get("priceBeforeDiscount") or {}).get("amountPerStay")
    return {"discounts": discounts, "discount_badges": [name for name in badges if name],
            "price_before_discount": rounded(amount(before, currency))}


# Public read-only operations observed in the December 1, 2026 property HARs.
FACILITIES_HASH = "fb3f029af7d7379389bc53b43e57dcd646cc8991034856739b223697cb93487a"
SURROUNDINGS_HASH = "52d291073fd48a4235dab094a1e8e4705803778242942bb29a50dd71ee0da9b0"
FAQ_QUERY = """query PropertyFaq($input: LandingQueriesInput!) {
  landingContent(input: $input) {
    propertyFaq { title questions { question answer } }
  }
}"""


def property_http_error(status):
    if status in (202, 401, 403):
        state = "blocked"
    elif status == 429:
        state = "rate_limited"
    else:
        state = "unavailable"
    return SourceError(state, f"HTTP {status}")


def property_detail_key(rate):
    parsed = urlsplit(rate.get("booking_url", ""))
    if (parsed.scheme != "https" or parsed.netloc != "www.booking.com"
            or not re.fullmatch(r"/hotel/[a-z]{2}/[A-Za-z0-9_-]+\.html", parsed.path)):
        return None
    # Facilities and closure information can depend on the stay/party.
    return (rate["property_id"], parsed.path, rate["check_in"], rate["check_out"],
            rate["adults"], tuple(rate["children_ages"]), rate["requested_rooms"], rate["currency"])


def property_detail_payload(group, rate):
    path = urlsplit(rate["booking_url"]).path
    if group == "times":
        return {"operationName": "PropertyFaq", "query": FAQ_QUERY,
                "variables": {"input": {"originalUri": path}}}
    country, page = path.split("/")[2:4]
    scope = {"searchConfigDate": {"checkin": rate["check_in"], "checkout": rate["check_out"]},
             "nbRooms": rate["requested_rooms"], "nbAdults": rate["adults"],
             "nbChildren": len(rate["children_ages"]), "childrenAges": rate["children_ages"]}
    if group == "amenities":
        return {"operationName": "Facilities",
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": FACILITIES_HASH}},
                "variables": {"isPropertyFacilitiesBlockOn": True,
                    "shouldGetRelevantForYourTrip": True, "shouldGetRestaurantAttributesDesktop": False,
                    "relevantForYourTripInput": [{"criterion": "relevantForYourTrip", "criterionParams": {"limit": 10}}],
                    "facilitiesExcludeGroups": [37, 38, 39, 40, 41],
                    "input": {"pageNameDetails": {"countryCode": country, "pagename": page[:-5]},
                              "searchConfig": scope, "selectedFilters": ""}}}
    if type(rate.get("property_ufi")) is not int:
        raise SourceError("not_reported", "Property geography unavailable")
    hotel_id = int(rate["property_id"])
    variables = {"input": {"hotelId": hotel_id, "hotelUfi": rate["property_ufi"]},
                 "includeSupermarkets": False, "includeSkiSurroundings": False, "includeEndorsements": False,
                 "bestCommuteInput": {"evaluationCriteria": ["ShortestDistance"]},
                 "endorsementGroupsInput": {"hotelId": hotel_id, "limit": 3}}
    for name, limit, distance in (
            ("airportsInput", 3, 100), ("beachInput", 5, 10), ("diningInput", 3, 50),
            ("landmarkInput", 10, 20), ("nearbyLandmarkInput", 10, 20), ("skiInput", 3, 50),
            ("transportInput", 2, 20), ("naturalBeautyInput", 1, 15), ("supermarketsInput", 3, 100)):
        variables[name] = {"limit": limit, "maxDistanceKm": distance}
    return {"operationName": "PropertySurroundingsBlockDesktop", "variables": variables,
            "extensions": {"persistedQuery": {"version": 1, "sha256Hash": SURROUNDINGS_HASH}}}


def fetch_property_data(payload, currency, timeout):
    """One bounded request, without browser headers, captured authentication or retries."""
    request = Request(ENDPOINT + "?" + urlencode({"lang": "en-us", "selected_currency": currency}),
                      data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json", "User-Agent": "TravelAgentDealTracker/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise property_http_error(response.status)
            resolved = urlsplit(response.geturl())
            if resolved.scheme != "https" or resolved.netloc != "www.booking.com" or resolved.path != "/dml/graphql":
                raise SourceError("unavailable", "Unexpected detail redirect")
            body = response.read(10_000_001)
            if len(body) > 10_000_000:
                raise SourceError("unavailable", "Detail response exceeded 10 MB")
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            lower = body.lower()
            challenge = any(marker in lower for marker in (b"awswaf", b"challenge.js", b"captcha", b"enable javascript"))
            raise SourceError("blocked" if challenge else "schema_changed", "Detail request did not return JSON") from None
        if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
            raise SourceError("schema_changed", "Detail operation returned errors or missing data")
        return data["data"]
    except HTTPError as error:
        failure = property_http_error(error.code)
        error.close()
        raise failure from None
    except OSError as error:
        cause = error.reason if isinstance(error, URLError) else error
        reason = ("request timed out" if isinstance(cause, TimeoutError) else
                  "DNS lookup failed" if isinstance(cause, socket.gaierror) else
                  "TLS error" if isinstance(cause, ssl.SSLError) else "network error")
        raise SourceError("unavailable", reason) from None


def area_places(items, category, kind=None):
    places = []
    if not isinstance(items, list):
        raise SourceError("schema_changed", "Unexpected Area info records")
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise SourceError("schema_changed", "Unexpected Area info place")
        distance = (item.get("realDistance") or {}).get("commuteDistance") or {}
        duration = (item.get("realDistance") or {}).get("commuteTime") or {}
        best = (item.get("commute") or {}).get("best") or {}
        route = best.get("commuteDetails") or {}
        place = {"category": category, "type": kind, "name": item["name"],
                 "distance_description": item.get("distanceLocalized"),
                 "walking_distance": distance.get("byFootLocalized"), "walking_time": duration.get("byFootLocalized"),
                 "driving_distance": distance.get("byCarLocalized"), "driving_time": duration.get("byCarLocalized")}
        # General distance and a driving route must never be presented as walking distance.
        mode = {"ByFoot": "walking", "ByCar": "driving"}.get(best.get("commuteType"))
        if mode:
            place[mode + "_distance"] = place[mode + "_distance"] or route.get("distanceLocalized")
            place[mode + "_time"] = place[mode + "_time"] or route.get("timeLocalized")
        places.append(place)
    return places


def parse_property_details(group, data, rate):
    if group == "times":
        questions = data["landingContent"]["propertyFaq"]["questions"]
        if not isinstance(questions, list):
            raise SourceError("schema_changed", "Unexpected property FAQ")
        fields = {"check_in_time": None, "check_out_time": None, "property_time_policy": None}
        time_pattern = r"((?:[01]?\d|2[0-3]):[0-5]\d(?:\s*[AP]M)?)\b"
        for question in questions:
            if not re.search(r"check-in.*check-out", question["question"], re.I):
                continue
            answer = unescape(re.sub(r"<[^>]*>", " ", question["answer"]))
            fields["property_time_policy"] = " ".join(answer.split())
            for label, field, prefix in (("check-in", "check_in_time", "from"),
                                         ("check-out", "check_out_time", "until|by")):
                match = re.search(r"\b" + label + r"\b.*?\b(?:" + prefix + r")\s+" + time_pattern, answer, re.I)
                if match:
                    fields[field] = match.group(1)
            if fields["check_in_time"] or fields["check_out_time"]:
                break
        return fields, bool(fields["check_in_time"] or fields["check_out_time"])
    if group == "amenities":
        details = data["hotelPageByPageName"]["propertyDetails"]
        if str(details["id"]) != rate["property_id"]:
            raise SourceError("scope_mismatch", "Details identify another property")
        facilities = details["facilities"]
        if not isinstance(facilities, list):
            raise SourceError("schema_changed", "Unexpected property facilities")
        names, records = [], []
        for facility in facilities:
            for instance in facility.get("instances") or []:
                title = instance["title"]
                if not isinstance(title, str):
                    raise SourceError("schema_changed", "Unexpected facility name")
                attributes = instance.get("attributes") or {}
                payment = attributes.get("paymentInfo") or {}
                closures = attributes.get("closureScheduleDuringStay") or []
                notes = []
                if payment.get("chargeMode") == "PAID":
                    notes.append("extra charge")
                if attributes.get("isOffsite"):
                    notes.append("off site")
                if closures:
                    notes.append("closure reported for these dates")
                names.append(title + (" (" + "; ".join(notes) + ")" if notes else ""))
                records.append({"name": title, "payment_info": payment, "offsite": attributes.get("isOffsite"),
                                "closures_during_stay": closures})
        return {"property_amenities": list(dict.fromkeys(names)), "property_facilities": records}, bool(records)
    surroundings = data["propertySurroundings"]
    transport, nearby = [], []
    for kind, items in (surroundings.get("publicTransport") or {}).items():
        if kind != "__typename":
            transport.extend(area_places(items, "public_transport", kind))
    for kind, items in (surroundings.get("landmarks") or {}).items():
        if kind != "__typename":
            nearby.extend(area_places(items, "attractions", kind))
    for kind, items in (surroundings.get("dining") or {}).items():
        if kind != "__typename":
            nearby.extend(area_places(items, "dining", kind))
    for kind, items in (surroundings.get("naturalBeauty") or {}).items():
        if kind != "__typename":
            nearby.extend(area_places(items, "nature", kind))
    nearby.extend(area_places(surroundings.get("airports") or [], "airports"))
    nearby.extend(area_places(surroundings.get("beaches") or [], "beaches"))
    return {"public_transport": transport, "nearby_places": nearby}, bool(transport or nearby)


def enrich_property_details(snapshot, limit, timeout, progress=None):
    """Check at most N property/stay scopes, with up to three read-only data requests each."""
    cache, requests, stopped = {}, 0, False
    for rate in snapshot["rates"]:
        key = property_detail_key(rate)
        if key is None or key in cache:
            continue
        if len(cache) >= limit:
            break
        source = urlsplit(rate["booking_url"])._replace(query="", fragment="").geturl()
        details = {"property_details_source": source, "property_details_checked_at": utc_now(),
                   "property_times_source": source, "property_detail_statuses": {
                       group: {"status": "not_requested", "error": None} for group in ("times", "amenities", "area")}}
        for group in details["property_detail_statuses"]:
            if progress:
                progress({"stage": "property_details", "property": rate["name"], "index": len(cache) + 1,
                          "limit": limit, "group": group})
            state = details["property_detail_statuses"][group]
            try:
                payload = property_detail_payload(group, rate)
                requests += 1
                data = fetch_property_data(payload, rate["currency"], timeout)
                fields, reported = parse_property_details(group, data, rate)
                details.update(fields)
                state["status"] = "reported" if reported else "not_reported"
            except SourceError as error:
                state.update(status=error.status, error=str(error))
            except (KeyError, TypeError, ValueError, AttributeError):
                state.update(status="schema_changed", error="Unexpected property detail schema")
            if state["status"] in ("blocked", "rate_limited"):
                stopped = True
                break
        details["property_times_status"] = details["property_detail_statuses"]["times"]["status"]
        details["property_details_error"] = details["property_detail_statuses"]["times"]["error"]
        cache[key] = details
        if stopped:
            break
    # Apply to retained offers too, so local filtering/JSON replay never loses successful details.
    for rate in [*snapshot.get("raw_rates", []), *snapshot["rates"]]:
        details = cache.get(property_detail_key(rate))
        if details is None:
            continue
        existing = rate.get("property_amenities", [])
        rate.update(copy.deepcopy(details))
        if "property_amenities" in details:
            rate["property_amenities"] = list(dict.fromkeys([*existing, *details["property_amenities"]]))
    snapshot["property_details_requests"] = requests
    snapshot.setdefault("timings", {})["http_requests"] = snapshot.get("timings", {}).get("http_requests", 0) + requests


def property_detail_message(rate, group="times"):
    state = (rate.get("property_detail_statuses") or {}).get(group, {
        "status": rate.get("property_times_status", "not_requested"), "error": rate.get("property_details_error")})
    message = {"not_requested": "Details not checked", "blocked": "Detail request blocked",
               "rate_limited": "Detail request rate limited", "unavailable": "Details unavailable",
               "schema_changed": "Detail response changed", "scope_mismatch": "Details identify another property"
               }.get(state["status"], "Detail not reported")
    return message + (f" ({state['error']})" if state.get("error") else "")


def place_description(place):
    parts = [place["name"]]
    if place.get("distance_description"):
        parts.append("distance " + place["distance_description"])
    for mode in ("walking", "driving"):
        route = " / ".join(filter(None, (place.get(mode + "_distance"), place.get(mode + "_time"))))
        if route:
            parts.append(mode + " " + route)
    return " · ".join(parts)


def parse_rate(result, query, checked_at, source):
    """Keep the complete party offer together, including repeated room blocks."""
    basic = result.get("basicPropertyData") or {}
    identity = {"property_id": str(basic.get("id", "")), "name": (result.get("displayName") or {}).get("text", "")}
    if not identity["property_id"] or not identity["name"]:
        return None, {**identity, "reason": "missing_property_identity"}
    if (result.get("soldOutInfo") or {}).get("isSoldOut"):
        return None, {**identity, "reason": "sold_out"}
    recommendation = result.get("recommendedDate") or {}
    if ((result.get("persuasion") or {}).get("autoextended") or result.get("nonMatchingFlexibleFilterOptions") or
            any(recommendation.get(k) and recommendation[k] != query[q] for k, q in (("checkin", "check_in"), ("checkout", "check_out")))):
        return None, {**identity, "reason": "suggested_alternative_outside_search"}
    price_info = result.get("priceDisplayInfoIrene") or {}
    price = amount((price_info.get("displayPrice") or {}).get("amountPerStay"), query["currency"])
    if price is None or price <= 0:
        return None, {**identity, "reason": "missing_price_or_currency_mismatch"}
    configs = result.get("matchingUnitConfigurations") or {}
    units = configs.get("unitConfigurations") or []
    offered_rooms = (configs.get("commonConfiguration") or {}).get("nbUnits")
    if type(offered_rooms) is not int or offered_rooms <= 0:
        offered_rooms = None
    blocks = []
    for block in result.get("blocks") or []:
        block_id = block.get("blockId") or {}
        blocks.append({"room_id": str(block_id.get("roomId", "")), "policy_group_id": str(block_id.get("policyGroupId", "")),
                       "meal_plan_id": block_id.get("mealPlanId"), "bundle_id": block_id.get("bundleId"),
                       "package_id": block_id.get("packageId"), "occupancy": block_id.get("occupancy"),
                       "price": rounded(money((block.get("finalPrice") or {}).get("amount"))),
                       "currency": (block.get("finalPrice") or {}).get("currency"),
                       "meal_plan": (block.get("mealPlanIncluded") or {}).get("text"),
                       "free_cancellation_until": block.get("freeCancellationUntil")})
    charges = []
    excluded = price_info.get("excludedCharges") or {}
    known_excluded = Decimal(0)
    charges_known = isinstance(excluded.get("excludeChargesList"), list)
    for charge in excluded.get("excludeChargesList") or []:
        charge_amount = amount(charge.get("amountPerStay"), query["currency"])
        inclusion = charge.get("chargeInclusion")
        charges.append({"type_id": charge.get("chargeType"), "mode": charge.get("chargeMode"),
                        "inclusion": inclusion, "amount_per_stay": rounded(charge_amount),
                        "currency": (charge.get("amountPerStay") or {}).get("currency")})
        if inclusion == "EXCLUDED" and charge_amount is not None:
            known_excluded += charge_amount
        elif inclusion != "INCLUDED":
            charges_known = False
    aggregate = amount((excluded.get("excludeChargesAggregated") or {}).get("amountPerStay"), query["currency"])
    discrepancy = aggregate is not None and charges_known and abs(aggregate - known_excluded) > Decimal("0.02")
    fees_status = "unknown" if not charges_known else "inconsistent_aggregate" if discrepancy else "reported_exclusions" if known_excluded else "no_reported_exclusions"
    if price_info.get("taxExceptions"):
        fees_status = "tax_exceptions"
    review = basic.get("reviewScore") or {}
    room_names = [u.get("name") for u in units if u.get("name")]
    return {**identity, "provider": "Booking.com", "property_type_id": basic.get("accommodationTypeId"),
            "property_type": next((k for k, v in PROPERTY_TYPES.items() if v == basic.get("accommodationTypeId")), "other"),
            "property_ufi": basic.get("ufi") if type(basic.get("ufi")) is int else None,
            "city": (basic.get("location") or {}).get("city"), "country_code": (basic.get("location") or {}).get("countryCode"),
            "search_location": query["location"], "stars": (basic.get("starRating") or {}).get("value"),
            "review_score": review.get("score") if review.get("showScore") else None, "review_count": review.get("reviewCount"),
            "check_in": query["check_in"], "check_out": query["check_out"], "nights": query["nights"],
            "adults": query["adults"], "children_ages": query["children_ages"], "requested_rooms": query["rooms"],
            "offered_rooms": offered_rooms, "room_match": "unknown" if offered_rooms is None else "exact" if offered_rooms == query["rooms"] else "different",
            "room_details": room_details(units), "check_in_time": None, "check_out_time": None,
            "property_location": property_location(basic, result),
            "photo_url": property_photo(basic),
            "property_amenities": list(dict.fromkeys(badge["translatedName"] for badge in
                result.get("propertyUspBadges") or [] if badge.get("translatedName"))),
            **advertised_discounts(price_info, query["currency"]),
            "property_times_status": "not_requested", "property_times_source": None,
            "room_names": room_names, "rate_blocks": blocks, "currency": query["currency"],
            "displayed_total": rounded(price), "displayed_nightly_average": rounded(price / query["nights"]),
            "reported_charges": charges, "reported_charges_aggregate": rounded(aggregate),
            "known_excluded_charges_total": rounded(known_excluded) if charges_known else None,
            "displayed_plus_known_excluded": rounded(price + known_excluded) if charges_known else None,
            "fees_status": fees_status, "tax_exception_count": len(price_info.get("taxExceptions") or []),
            "taxes_and_fees_complete": False, "final_payable_total": None,
            "free_cancellation_advertised": (result.get("policies") or {}).get("showFreeCancellation"),
            "no_prepayment_advertised": (result.get("policies") or {}).get("showNoPrepayment"),
            "refund_terms": None, "meal_plan": (result.get("mealPlanIncluded") or {}).get("text"),
            "booking_url": property_url(basic, query), "availability_status": "quoted_in_capture" if source == "booking_com_har" else "search_quote",
            "price_source": source, "quote_checked_at": checked_at}, None


def rate_key(rate):
    # Repeated identical blocks represent multiple offered rooms, not duplicates.
    ids = sorted((b["room_id"], b["policy_group_id"], str(b["meal_plan_id"]), str(b["bundle_id"]), str(b["package_id"]), str(b["occupancy"])) for b in rate["rate_blocks"])
    return json.dumps([rate["property_id"], rate["check_in"], rate["check_out"], rate["currency"], rate["adults"], rate["children_ages"], rate["offered_rooms"], ids], sort_keys=True)


def sort_key(rate):
    return (rate["displayed_total"], rate["property_id"], rate_key(rate))


def filter_rates(rates, filters):
    result = []
    for rate in rates:
        if filters.get("property_types") is not None and rate["property_type"] not in filters["property_types"]:
            continue
        if filters.get("stars") is not None and rate.get("stars") not in filters["stars"]:
            continue
        if filters.get("exact_rooms") and rate.get("room_match") != "exact":
            continue
        if filters.get("free_cancellation") and rate.get("free_cancellation_advertised") is not True:
            continue
        if filters.get("meal_plan"):
            meals = [(b.get("meal_plan") or "").casefold() for b in rate["rate_blocks"]]
            allowed = {MEAL_TEXT[filters["meal_plan"]]}
            if filters["meal_plan"] == "breakfast":
                allowed.update((MEAL_TEXT["all-inclusive"], MEAL_TEXT["all-meals"]))
            if not meals or not all(m in allowed for m in meals):
                continue
        if filters.get("max_total_price") is not None and rate["displayed_total"] > filters["max_total_price"]:
            continue
        if filters.get("max_nightly_price") is not None and Decimal(str(rate["displayed_total"])) > Decimal(str(filters["max_nightly_price"])) * rate["nights"]:
            continue
        if filters.get("min_review_score") is not None and (rate.get("review_score") is None or rate["review_score"] < filters["min_review_score"]):
            continue
        result.append(rate)
    result.sort(key=sort_key)
    if filters.get("unique_properties"):
        unique = {}
        for rate in result:
            unique.setdefault(rate["property_id"], rate)
        result = list(unique.values())
    return result


def new_snapshot(query, filters, source):
    return {"schema_version": 1, "kind": "booking_hotel_search", "source": source, "checked_at": utc_now(),
            "query": copy.deepcopy(query), "live_filters": copy.deepcopy(filters), "applied_filters": copy.deepcopy(filters),
            "price_basis": "displayed_party_stay_total", "raw_rates": [], "rates": [], "excluded_properties": [],
            "pages": [], "source_errors": [], "coverage": {"status": "unavailable", "pages_fetched": 0, "rows_fetched": 0,
            "reported_total": None, "all_reported_rows_fetched": False}, "limitations": list(LIMITATIONS)}


def summarize(snapshot, max_results=None):
    rates = filter_rates(snapshot["raw_rates"], snapshot["applied_filters"])
    snapshot["matching_rate_count"] = len(rates)
    snapshot["rates"] = rates if max_results is None else rates[:max_results]
    snapshot["max_results"] = max_results
    snapshot["cheapest_displayed"] = rates[0] if rates else None
    coverage = snapshot["coverage"]
    if snapshot["source_errors"]:
        snapshot["status"] = "partial" if snapshot["raw_rates"] else snapshot["source_errors"][-1]["status"]
    elif not coverage["all_reported_rows_fetched"] or snapshot["excluded_properties"]:
        snapshot["status"] = "partial"
    elif rates:
        snapshot["status"] = "ok"
    else:
        snapshot["status"] = "filtered_out" if snapshot["raw_rates"] else "no_matching_rates"
    return snapshot


def add_page(snapshot, search, query, offset, checked_at, source):
    resolved = verify_scope(search, query)
    previous = snapshot.get("resolved_destination")
    if previous is not None and previous != resolved:
        raise SourceError("scope_mismatch", "Provider destination changed between pages.")
    pagination = search.get("pagination") or {}
    total = pagination.get("nbResultsTotal")
    if type(total) is not int or total < 0:
        raise SourceError("schema_changed", "Provider result count is missing or invalid.")
    snapshot["resolved_destination"] = resolved
    merged = {rate_key(r): r for r in snapshot["raw_rates"]}
    for result in search["results"]:
        try:
            rate, excluded = parse_rate(result, query, checked_at, source)
        except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation):
            rate, excluded = None, {"reason": "malformed_property"}
        if rate:
            key = rate_key(rate)
            if key not in merged or sort_key(rate) < sort_key(merged[key]):
                merged[key] = rate
        if excluded:
            snapshot["excluded_properties"].append({**excluded, "offset": offset})
    snapshot["raw_rates"] = sorted(merged.values(), key=sort_key)
    count = len(search["results"])
    snapshot["pages"].append({"offset": offset, "row_count": count, "reported_total": total, "checked_at": checked_at})
    coverage = snapshot["coverage"]
    coverage.update(pages_fetched=len(snapshot["pages"]), rows_fetched=coverage["rows_fetched"] + count,
                    reported_total=total, all_reported_rows_fetched=offset == 0 and count >= total if len(snapshot["pages"]) == 1 else offset + count >= total)
    coverage["status"] = "all_reported_rows_fetched" if coverage["all_reported_rows_fetched"] else "partial"
    return count, total


def search_hotels(query, filters, *, max_pages=3, page_size=20, timeout=20, max_results=None, progress=None):
    started = time.monotonic()
    validate_query(query)
    bind_destination(query)
    validate_filters(filters)
    snapshot = new_snapshot(query, filters, "booking_com_http")
    offset = 0
    fetch_seconds, normalization_seconds, requests = 0.0, 0.0, 0
    try:
        for page in range(max_pages):
            if progress:
                progress({"event": "page", "page": page + 1, "max_pages": max_pages, "offset": offset,
                          "elapsed_seconds": round(time.monotonic() - started, 2)})
            request_started = time.monotonic()
            requests += 1
            try:
                response = fetch_page(search_payload(query, filters, offset, page_size), query["currency"], timeout)
            finally:
                fetch_seconds += time.monotonic() - request_started
            normalize_started = time.monotonic()
            count, total = add_page(snapshot, response, query, offset, utc_now(), snapshot["source"])
            normalization_seconds += time.monotonic() - normalize_started
            if offset + count >= total:
                break
            if count == 0:
                raise SourceError("unavailable", "Provider returned an empty page before its reported end.")
            offset += count
    except SourceError as error:
        snapshot["source_errors"].append({"status": error.status, "message": str(error), "offset": offset, "retry_after": error.retry_after})
    except KeyboardInterrupt:
        snapshot["source_errors"].append({"status": "cancelled", "message": "Search cancelled; completed pages retained.", "offset": offset})
    ranking_started = time.monotonic()
    summarize(snapshot, max_results)
    snapshot["timings"] = {"total_seconds": round(time.monotonic() - started, 6),
                           "fetch_decode_seconds": round(fetch_seconds, 6), "normalization_seconds": round(normalization_seconds, 6),
                           "ranking_seconds": round(time.monotonic() - ranking_started, 6), "http_requests": requests}
    snapshot["elapsed_seconds"] = snapshot["timings"]["total_seconds"]
    return snapshot


def comparison_plan(locations, base_query, start_date, end_date, nights, step=1, max_searches=100):
    """Both check-in and checkout must fall within the inclusive calendar bounds."""
    if type(nights) is not int or not 1 <= nights <= 90 or type(step) is not int or step < 1:
        raise ValueError("nights must be 1–90 and date-step-days must be positive")
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if (end - start).days < nights:
        raise ValueError("date window must contain the entire stay")
    if (end - start).days > 366:
        raise ValueError("comparison window must be at most 366 days")
    locations = list(dict.fromkeys(location.strip() for location in locations))
    pairs = []
    while start + timedelta(days=nights) <= end:
        pairs.append((start.isoformat(), (start + timedelta(days=nights)).isoformat()))
        start += timedelta(days=step)
    if not 1 <= max_searches <= 1000 or len(pairs) * len(locations) > max_searches:
        raise ValueError("comparison exceeds max-searches; narrow the window/locations or explicitly raise the bound (at most 1000)")
    queries = [bind_destination(validate_query({**base_query, "location": location, "check_in": check_in, "check_out": check_out}))
               for location in locations for check_in, check_out in pairs]
    return {"locations": locations, "start_date": start_date, "end_date": end_date, "nights": nights,
            "date_step_days": step, "date_coverage": "every_eligible_check_in" if step == 1 else "sampled_check_ins",
            "date_pairs": pairs, "planned_searches": len(queries), "queries": queries}


def summarize_comparison(snapshot, max_results=None):
    snapshot["raw_rates"] = [rate for search in snapshot["searches"] for rate in search["raw_rates"]]
    rates = filter_rates(snapshot["raw_rates"], snapshot["applied_filters"])
    snapshot["matching_rate_count"] = len(rates)
    snapshot["rates"] = rates if max_results is None else rates[:max_results]
    snapshot["max_results"] = max_results
    snapshot["cheapest_displayed"] = rates[0] if rates else None
    snapshot["matrix"] = []
    snapshot["source_errors"] = []
    by_location = {}
    for search in snapshot["searches"]:
        search["applied_filters"] = copy.deepcopy(snapshot["applied_filters"])
        summarize(search)
        q = search["query"]
        snapshot["matrix"].append({"location": q["location"], "check_in": q["check_in"], "check_out": q["check_out"],
                                   "status": search["status"], "coverage": search["coverage"],
                                   "cheapest_displayed": search["cheapest_displayed"]})
        snapshot["source_errors"].extend({"location": q["location"], "check_in": q["check_in"], **error} for error in search["source_errors"])
        if search["rates"]:
            current = by_location.get(q["location"])
            if current is None or sort_key(search["rates"][0]) < sort_key(current):
                by_location[q["location"]] = search["rates"][0]
    snapshot["cheapest_by_location"] = by_location
    complete = sum(s["coverage"]["all_reported_rows_fetched"] and not s["source_errors"] and not s["excluded_properties"] for s in snapshot["searches"])
    planned, completed = snapshot["plan"]["planned_searches"], len(snapshot["searches"])
    full = complete == planned and not snapshot.get("cancelled")
    snapshot["coverage"] = {"status": "complete_provider_searches" if full else "partial", "planned_searches": planned,
                            "completed_searches": completed, "complete_provider_searches": complete,
                            "date_coverage": snapshot["plan"]["date_coverage"]}
    snapshot["status"] = "cancelled" if snapshot.get("cancelled") else "partial" if not full else "ok" if rates else "filtered_out" if snapshot["raw_rates"] else "no_matching_rates"
    return snapshot


def compare_hotels(plan, filters, *, max_pages=3, page_size=20, timeout=20, max_results=None, progress=None):
    started = time.monotonic()
    snapshot = {"schema_version": 1, "kind": "booking_hotel_comparison", "source": "booking_com_http", "checked_at": utc_now(),
                "plan": plan, "live_filters": copy.deepcopy(filters), "applied_filters": copy.deepcopy(filters),
                "searches": [], "price_basis": "displayed_party_stay_total", "limitations": list(LIMITATIONS)}
    pinned = {}
    try:
        for index, original in enumerate(plan["queries"]):
            query = copy.deepcopy(original)
            if query["location"] in pinned and query.get("destination_id") is None:
                query.update(pinned[query["location"]])
            def report(event):
                if progress:
                    progress({**event, "search": index + 1, "total_searches": plan["planned_searches"],
                              "location": query["location"], "check_in": query["check_in"]})
            search = search_hotels(query, filters, max_pages=max_pages, page_size=page_size, timeout=timeout, progress=report)
            snapshot["searches"].append(search)
            if search.get("resolved_destination"):
                pinned[query["location"]] = search["resolved_destination"]
            if any(e["status"] == "cancelled" for e in search["source_errors"]):
                snapshot["cancelled"] = True
                break
            if any(e["status"] in ("blocked", "rate_limited", "schema_changed") for e in search["source_errors"]):
                snapshot["stopped_after_source_failure"] = True
                break
    except KeyboardInterrupt:
        snapshot["cancelled"] = True
    summarize_comparison(snapshot, max_results)
    snapshot["timings"] = {"total_seconds": round(time.monotonic() - started, 6),
                           "fetch_decode_seconds": round(sum(s.get("timings", {}).get("fetch_decode_seconds", 0) for s in snapshot["searches"]), 6),
                           "http_requests": sum(s.get("timings", {}).get("http_requests", 0) for s in snapshot["searches"])}
    snapshot["elapsed_seconds"] = snapshot["timings"]["total_seconds"]
    return snapshot


def har_searches(path):
    """Yield only read-only FullSearch records; never export headers or opaque state."""
    entries = json.loads(Path(path).read_text(encoding="utf-8"))["log"]["entries"]
    for index, entry in enumerate(entries):
        request = entry.get("request", {})
        url = urlsplit(request.get("url", ""))
        if url.hostname != "www.booking.com" or url.path != "/dml/graphql":
            continue
        try:
            payload = json.loads(request.get("postData", {}).get("text", "{}"))
            if payload.get("operationName") != "FullSearch":
                continue
            inp = payload["variables"]["input"]
            yield index, entry, inp
        except (KeyError, TypeError, ValueError):
            continue


def inspect_har(path):
    searches = []
    for index, entry, inp in har_searches(path):
        try:
            search = decode_search(json.loads(entry["response"]["content"]["text"]))
            count = len(search["results"])
        except (KeyError, ValueError, SourceError):
            count = None
        searches.append({"entry": index, "captured_at": entry.get("startedDateTime"),
                         "location": (inp.get("location") or {}).get("searchString"), "dates": inp.get("dates"),
                         "adults": inp.get("nbAdults"), "rooms": inp.get("nbRooms"), "children": inp.get("nbChildren"),
                         "filters": (inp.get("filters") or {}).get("selectedFilters", ""),
                         "pagination": inp.get("pagination"), "http_status": entry["response"]["status"], "result_count": count})
    return {"searches": searches, "property_types": PROPERTY_TYPES, "meal_plans": MEAL_PLANS}


def import_har(path, entry_index):
    for index, entry, inp in har_searches(path):
        if index != entry_index:
            continue
        if entry["response"].get("status") != 200:
            raise ValueError("HAR entry is not a successful HTTP 200 search response")
        search = decode_search(json.loads(entry["response"]["content"]["text"]))
        currencies = {((r.get("priceDisplayInfoIrene") or {}).get("displayPrice") or {}).get("amountPerStay", {}).get("currency") for r in search["results"]}
        currencies.discard(None)
        if len(currencies) != 1:
            raise ValueError("HAR entry must contain quotes in one identifiable currency")
        location = inp["location"]
        query = validate_query({"location": location["searchString"], "destination_id": location.get("destId"),
                                "destination_type": location.get("destType", "CITY"), "check_in": inp["dates"]["checkin"],
                                "check_out": inp["dates"]["checkout"], "adults": inp["nbAdults"], "rooms": inp["nbRooms"],
                                "children_ages": inp.get("childrenAges", []), "currency": next(iter(currencies))})
        # Retain source filters as evidence; selecting another entry is an explicit action.
        filters = {"property_types": None}
        snapshot = new_snapshot(query, filters, "booking_com_har")
        snapshot["captured_filters"] = (inp.get("filters") or {}).get("selectedFilters", "")
        snapshot["har_entry"] = index
        add_page(snapshot, search, query, inp["pagination"]["offset"], entry["startedDateTime"], snapshot["source"])
        snapshot["limitations"].insert(0, "Historical HAR quotes; importing or filtering does not recheck availability.")
        return summarize(snapshot)
    raise ValueError("entry is not a Booking.com FullSearch record; use inspect-har to choose an entry")


DETAIL_METADATA = ("property_detail_statuses", "property_details_source", "property_details_checked_at")
PROPERTY_DETAIL_FIELDS = ("property_location", "photo_url", "property_amenities", "property_facilities",
                          "public_transport", "nearby_places", *DETAIL_METADATA,
                          "price_before_discount", "discounts", "discount_badges")
TIME_FIELDS = ("check_in_time", "check_out_time", "property_time_policy", "property_times_status", "property_times_source", "property_details_error")
LOCATION_COLUMNS = {
    "location": ("address", "latitude", "longitude", "display_location", "distance_description"),
    "transport": ("public_transport_description", "beach_distance_description", "beach_walking_time"),
}
ROOM_COLUMNS = {
    "beds": ("beds_per_room", "bed_configurations"),
    "layout": ("bedrooms", "bathrooms", "kitchens", "living_rooms"),
    "amenities": ("air_conditioning",),
}
DETAIL_COLUMNS = {
    "times": (*TIME_FIELDS, *DETAIL_METADATA),
    "beds": ("room_details",),
    "location": ("property_location",),
    "transport": ("property_location", "public_transport", *DETAIL_METADATA),
    "nearby": ("nearby_places", *DETAIL_METADATA),
    "layout": ("room_details",),
    "amenities": ("property_amenities", "property_facilities", "room_details", *DETAIL_METADATA),
    "photos": ("photo_url",),
    "discounts": ("price_before_discount", "discounts", "discount_badges"),
}
ALL_DETAIL_COLUMNS = frozenset(DETAIL_COLUMNS)
ALL_DETAIL_FIELDS = frozenset(field for fields in DETAIL_COLUMNS.values() for field in fields)


def select_columns(include, omit):
    """Resolve the optional column groups before running a search or loading a file."""
    include = include.strip().lower()
    if include == "all":
        selected = ALL_DETAIL_COLUMNS
    else:
        selected = set() if include == "none" else set(split_values(include))
    excluded = set(split_values(omit.lower()))
    invalid = (selected | excluded) - ALL_DETAIL_COLUMNS
    if invalid:
        raise ValueError(f"unknown detail columns: {', '.join(sorted(invalid))}. Choose from {', '.join(DETAIL_COLUMNS)}")
    return selected - excluded


def detail_fields(columns):
    return {field for group in columns for field in DETAIL_COLUMNS[group]}


def select_rate_details(rate, columns, fields):
    selected = {key: value for key, value in rate.items() if key not in ALL_DETAIL_FIELDS or key in fields}
    states = selected.get("property_detail_statuses")
    if states:
        groups = ({"times"} if "times" in columns else set()) | ({"amenities"} if "amenities" in columns else set())
        if columns & {"transport", "nearby"}:
            groups.add("area")
        selected["property_detail_statuses"] = {k: v for k, v in states.items() if k in groups}
    location = selected.get("property_location")
    if location:
        location_keys = {key for group in columns & LOCATION_COLUMNS.keys() for key in LOCATION_COLUMNS[group]}
        selected["property_location"] = {key: value for key, value in location.items() if key in location_keys}
    rooms = selected.get("room_details")
    if rooms:
        room_keys = {"name", "rooms"}
        for group in columns & ROOM_COLUMNS.keys():
            room_keys.update(ROOM_COLUMNS[group])
        selected["room_details"] = [
            {key: value for key, value in room.items() if key in room_keys} for room in rooms
        ]
    return selected


def select_output_details(output, columns):
    if columns == ALL_DETAIL_COLUMNS:
        return output
    fields = detail_fields(columns)

    def visit(value):
        if isinstance(value, list):
            return [visit(item) for item in value]
        if isinstance(value, dict):
            if "property_id" in value and "displayed_total" in value:
                return select_rate_details(value, columns, fields)
            return {key: visit(item) for key, item in value.items()}
        return value

    return visit(output)


def csv_export(snapshot, columns=ALL_DETAIL_COLUMNS):
    if snapshot["kind"] == "booking_hotel_comparison":
        stream = io.StringIO(newline="")
        rows, fields = [], ["record_type", "status", "source_errors"]
        selected = {(rate_key(r), r.get("search_location")) for r in snapshot["rates"]}
        for original in snapshot["searches"]:
            search = copy.deepcopy(original)
            search["rates"] = [r for r in search["rates"] if (rate_key(r), r.get("search_location")) in selected]
            reader = csv.DictReader(io.StringIO(csv_export(search, columns)))
            fields = reader.fieldnames
            rows.extend(reader)
        writer = csv.DictWriter(stream, fieldnames=[*fields, "planned_searches", "completed_searches", "date_coverage"])
        writer.writeheader()
        writer.writerow({"record_type": "comparison_coverage", "status": snapshot["status"],
                         "source_errors": json.dumps(snapshot["source_errors"]),
                         **{k: snapshot["coverage"][k] for k in ("planned_searches", "completed_searches", "date_coverage")}})
        writer.writerows(rows)
        return stream.getvalue()
    stream = io.StringIO(newline="")
    fields = ["record_type", "status", "coverage_status", "reported_total", "rows_fetched", "location", "destination_id", "destination_type",
              "price_basis", "source", "checked_at", "property_id", "name", "property_type",
              "city", "check_in", "check_out", "nights", "adults", "children_ages", "requested_rooms", "offered_rooms", "room_match",
              "room_details", *TIME_FIELDS,
              *PROPERTY_DETAIL_FIELDS,
              "room_names", "rate_blocks", "stars", "review_score", "currency", "displayed_total", "displayed_nightly_average",
              "known_excluded_charges_total", "displayed_plus_known_excluded", "reported_charges_aggregate", "reported_charges",
              "fees_status", "tax_exception_count", "taxes_and_fees_complete", "final_payable_total", "free_cancellation_advertised", "no_prepayment_advertised", "refund_terms",
              "meal_plan", "availability_status", "price_source", "quote_checked_at", "booking_url", "source_errors"]
    selected_fields = detail_fields(columns)
    fields = [field for field in fields if field not in ALL_DETAIL_FIELDS or field in selected_fields]
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    def safe_row(row):
        result = {}
        for key, value in row.items():
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
                value = "'" + value
            result[key] = value
        return result
    common = {"status": snapshot["status"], "coverage_status": snapshot["coverage"]["status"],
              "reported_total": snapshot["coverage"]["reported_total"], "rows_fetched": snapshot["coverage"]["rows_fetched"],
              **{k: snapshot["query"][k] for k in ("location", "check_in", "check_out", "nights", "adults", "children_ages", "currency")},
              **snapshot.get("resolved_destination", {}), "requested_rooms": snapshot["query"]["rooms"],
              "price_basis": snapshot["price_basis"], "source": snapshot["source"], "checked_at": snapshot["checked_at"]}
    writer.writerow(safe_row({**common, "record_type": "coverage", "source_errors": snapshot["source_errors"]}))
    for rate in snapshot["rates"]:
        if columns != ALL_DETAIL_COLUMNS:
            rate = select_rate_details(rate, columns, selected_fields)
        writer.writerow(safe_row({**common, **rate, "record_type": "rate"}))
    return stream.getvalue()


def compact_rate(rate):
    if rate is None:
        return None
    fields = ("property_id", "name", "search_location", "city", "stars", "review_score", "check_in", "check_out", "nights",
              "currency", "displayed_total", "displayed_nightly_average", "requested_rooms", "offered_rooms", "room_match",
              "room_details", *TIME_FIELDS,
              *PROPERTY_DETAIL_FIELDS,
              "room_names", "known_excluded_charges_total", "displayed_plus_known_excluded", "fees_status", "taxes_and_fees_complete",
              "final_payable_total", "meal_plan", "free_cancellation_advertised", "refund_terms", "availability_status", "price_source", "quote_checked_at", "booking_url")
    result = {key: rate.get(key) for key in fields}
    result["cancellation_deadlines"] = sorted({b["free_cancellation_until"] for b in rate.get("rate_blocks", []) if b.get("free_cancellation_until")})
    result["rate_block_count"] = len(rate.get("rate_blocks", []))
    result["block_meal_plans"] = sorted({b["meal_plan"] for b in rate.get("rate_blocks", []) if b.get("meal_plan")})
    return result


def compact_summary(snapshot):
    """Answer-sized view; full quotes remain in a separately saved replayable snapshot."""
    searches = snapshot.get("searches", []) if snapshot["kind"] == "booking_hotel_comparison" else [snapshot]
    show = min(snapshot.get("max_results") or 5, 20)
    rates = snapshot["rates"][:show]
    summary = {"kind": "booking_hotel_summary", "snapshot_kind": snapshot["kind"], "status": snapshot["status"],
               "checked_at": snapshot["checked_at"], "price_basis": snapshot["price_basis"],
               "applied_filters": snapshot["applied_filters"], "coverage": snapshot["coverage"],
               "counts": {"raw_offers": len(snapshot["raw_rates"]), "matching": snapshot["matching_rate_count"],
                          "matching_unit": "properties" if snapshot["applied_filters"].get("unique_properties") else "rate_offers",
                          "selected": len(snapshot["rates"]), "shown": len(rates), "omitted": len(snapshot["rates"]) - len(rates)},
               "rates": [compact_rate(rate) for rate in rates], "source_errors": snapshot["source_errors"],
               "quote_timings": snapshot.get("timings"), "limitations": snapshot["limitations"], "replayable": False}
    if snapshot["kind"] == "booking_hotel_search":
        summary["query"] = snapshot["query"]
        summary["resolved_destination"] = snapshot.get("resolved_destination")
    else:
        summary["plan"] = {key: value for key, value in snapshot["plan"].items() if key not in ("queries", "date_pairs")}
        summary["party"] = {key: snapshot["plan"]["queries"][0][key] for key in ("adults", "rooms", "children_ages", "currency")}
        summary["cheapest_by_location"] = {location: compact_rate(rate) for location, rate in snapshot["cheapest_by_location"].items()}
        summary["searches"] = [{"location": s["query"]["location"], "check_in": s["query"]["check_in"], "check_out": s["query"]["check_out"],
                                "status": s["status"], "resolved_destination": s.get("resolved_destination"), "coverage": s["coverage"],
                                "excluded_count": len(s["excluded_properties"]), "source_error_count": len(s["source_errors"]),
                                "cheapest_displayed_total": s["cheapest_displayed"]["displayed_total"] if s["cheapest_displayed"] else None}
                               for s in searches]
    summary["excluded_reasons"] = dict(Counter(p["reason"] for s in searches for p in s["excluded_properties"]))
    return summary


def compact_plan(plan):
    return {**{key: value for key, value in plan.items() if key not in ("queries", "date_pairs")},
            "first_stay": plan["date_pairs"][0], "last_stay": plan["date_pairs"][-1],
            "destinations": [{key: q.get(key) for key in ("location", "destination_id", "destination_type")}
                             for q in plan["queries"][::len(plan["date_pairs"])]],
            "party": {key: plan["queries"][0][key] for key in ("adults", "rooms", "children_ages", "currency")}}


def terminal_width(text):
    return sum(0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
               for char in text)


def terminal_wrap(value, width):
    text = " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())
    lines = []
    for line in textwrap.wrap(text, width=max(1, width)) or [""]:
        part, size = "", 0
        for char in line:
            length = terminal_width(char)
            if size + length > width and part:
                lines.append(part)
                part, size = "", 0
            part += char
            size += length
        lines.append(part)
    return lines


def terminal_grid(headers, rows, widths, numeric=()):
    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    lines = [border]
    for index, row in enumerate([headers, *rows]):
        cells = [terminal_wrap(value, width) for value, width in zip(row, widths)]
        for n in range(max(map(len, cells))):
            padded = []
            for column, (cell, width) in enumerate(zip(cells, widths)):
                value = cell[n] if n < len(cell) else ""
                padding = " " * max(0, width - terminal_width(value))
                padded.append(padding + value if index and column in numeric else value + padding)
            lines.append("| " + " | ".join(padded) + " |")
        lines.append(border)
    return lines


def hotel_overview(rates, width, comparison=False):
    headers = ["#", "Property", "Stay total", "Avg/night", "Rooms", "Known extras"]
    rows = []
    for index, rate in enumerate(rates, 1):
        property_name = rate["name"]
        if comparison:
            property_name += (f" | {rate.get('search_location', rate.get('city', ''))}"
                              f" | {rate['check_in']} to {rate['check_out']}")
        extras = rate.get("known_excluded_charges_total")
        rooms = f"{rate['offered_rooms'] if rate['offered_rooms'] is not None else '?'}/{rate['requested_rooms']}"
        if rate.get("room_match") == "different":
            rooms += " !"
        rows.append([str(index), property_name, f"{rate['currency']} {rate['displayed_total']:,.2f}",
                     f"{rate['displayed_nightly_average']:,.2f}", rooms,
                     "unknown" if extras is None else f"{extras:,.2f}"])
    widths = [max(terminal_width(row[i]) for row in [headers, *rows]) for i in range(len(headers))]
    available = width - sum(w for i, w in enumerate(widths) if i != 1) - 3 * len(headers) - 1
    if available < 16:
        # A narrow terminal gets two columns so prices/room counts remain readable.
        narrow = [[row[0] + ". " + row[1],
                   f"{row[2]} | {row[3]}/night | Rooms {row[4]} | Known extras {row[5]}"] for row in rows]
        left = max(12, (width - 7) // 2)
        return terminal_grid(["Property", "Quote"], narrow, [left, max(12, width - 7 - left)])
    widths[1] = min(widths[1], available)
    return terminal_grid(headers, rows, widths, numeric=(0, 2, 3, 4, 5))



def table_rate_details(rate, columns):
    location = rate.get("property_location") or {}
    address = [location.get(key) for key in ("address", "display_location", "distance_description")]
    latitude, longitude = location.get("latitude"), location.get("longitude")
    if latitude is not None and longitude is not None:
        address.append(f"{latitude}, {longitude}")
    transport = [location.get(key) for key in
                 ("public_transport_description", "beach_distance_description", "beach_walking_time")]

    transport.extend(place_description(p) for p in rate.get("public_transport") or [])
    nearby = [place_description(p) for p in rate.get("nearby_places") or []]
    beds, layouts = [], []
    amenities = list(rate.get("property_amenities") or [])
    for room in rate.get("room_details") or []:
        name = room.get("name") or "Room"
        beds.append(f"{name}: {room.get('beds_per_room') or 'unknown'}")
        layout = [f"{room[key]} {label}" for key, label in
                  (("bedrooms", "bedrooms"), ("bathrooms", "bathrooms"),
                   ("kitchens", "kitchens"), ("living_rooms", "living rooms"))
                  if room.get(key) is not None]
        if room.get("air_conditioning") is not None:
            air_conditioning = "A/C" if room["air_conditioning"] else "no A/C"
            amenities.append(f"{name}: {air_conditioning}")
        if layout:
            layouts.append(f"{name}: {', '.join(layout)}")

    discounts = list(rate.get("discount_badges") or [])
    for discount in rate.get("discounts") or []:
        name, amount = discount.get("name") or "Discount", discount.get("amount")
        discounts.append(name if amount is None else f"{name} ({amount:.2f} {rate['currency']})")
    before = rate.get("price_before_discount")
    if before is not None and before > rate["displayed_total"]:
        discounts.append(f"Before discount: {before:.2f} {rate['currency']}")


    values = [
        ("times", "Check-in time", rate.get("check_in_time") or property_detail_message(rate)),
        ("times", "Checkout time", rate.get("check_out_time") or property_detail_message(rate)),
        ("beds", "Beds per room", ", ".join(beds)),
        ("location", "Address and distance", ", ".join(map(str, filter(None, address)))),
        ("transport", "Transport and walking", ", ".join(map(str, filter(None, transport))) or property_detail_message(rate, "area")),
        ("nearby", "Area info", ", ".join(nearby) or property_detail_message(rate, "area")),
        ("layout", "Room layout", ", ".join(layouts)),
        ("amenities", "Amenities", ", ".join(amenities) or property_detail_message(rate, "amenities")),
        ("photos", "Photo", rate.get("photo_url")),
        ("discounts", "Advertised discounts", ", ".join(dict.fromkeys(discounts))),
    ]
    return [(label, value or "unknown") for group, label, value in values if group in columns]



def render(snapshot, fmt, columns=ALL_DETAIL_COLUMNS):
    if fmt == "json":
        return json.dumps(select_output_details(snapshot, columns), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if fmt == "csv":
        return csv_export(snapshot, columns)
    if fmt == "summary":
        summary = select_output_details(compact_summary(snapshot), columns)
        return json.dumps(summary, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    coverage = snapshot["coverage"]
    description = (f"{coverage['completed_searches']}/{coverage['planned_searches']} searches | {coverage['date_coverage']}"
                   if snapshot["kind"] == "booking_hotel_comparison" else f"{coverage['rows_fetched']} rows fetched / {coverage['reported_total']} reported")
    width = max(40, min(160, shutil.get_terminal_size(fallback=(120, 24)).columns))
    lines = [f"HOTEL RESULTS | {snapshot['status']}", description,
             f"Showing {len(snapshot['rates'])} of {snapshot['matching_rate_count']} matching quotes."]
    query = snapshot.get("query")
    if query:
        children = len(query.get("children_ages", []))
        lines.insert(1, f"{query['location']} | {query['check_in']} to {query['check_out']} | "
                     f"{query['nights']} nights | {query['adults']} adults"
                     + (f" + {children} children" if children else "")
                     + f" | {query['rooms']} requested rooms")
    lines.extend(["", *hotel_overview(snapshot["rates"], width, snapshot["kind"] == "booking_hotel_comparison"), ""])
    lines.extend(terminal_wrap("Prices are displayed totals for the full party and stay. Avg/night and known extras use the row's currency. "
                               "Known extras may not include every fee; confirm the final payable amount.", width))
    if any(rate.get("room_match") == "different" for rate in snapshot["rates"]):
        lines.extend(terminal_wrap("! Offered rooms differ from the requested count. Rooms are shown as offered/requested.", width))
    if not snapshot["rates"]:
        lines.append("No matching hotel quotes.")
    if columns and snapshot["rates"]:
        lines.extend(["", "HOTEL DETAILS (times are local; unreported details are unknown)"])
        for index, rate in enumerate(snapshot["rates"], 1):
            lines.extend(["", *terminal_wrap(f"{index}. {rate['name']}", width)])
            for label, value in table_rate_details(rate, columns):
                prefix = f"  {label}: "
                wrapped = terminal_wrap(value, width - len(prefix))
                lines.append(prefix + wrapped[0])
                lines.extend(" " * len(prefix) + line for line in wrapped[1:])
    # Wrap scope/coverage and status text too; table rows already fit the selected width.
    lines = [part for line in lines for part in (terminal_wrap(line, width) if line and not line.startswith(("+", "|", " ")) else [line])]
    if columns & {"times", "transport", "nearby", "amenities"}:
        for rate in snapshot["rates"]:
            states = rate.get("property_detail_statuses") or {"times": {
                "status": rate.get("property_times_status"), "error": rate.get("property_details_error")}}
            stopped = next((state for state in states.values() if state["status"] in {"blocked", "rate_limited"}), None)
            if stopped:
                reason = stopped.get("error") or stopped["status"].replace("_", " ")
                lines.append(f"Property detail lookup stopped ({reason}). Price quotes are still available.")
                source = rate.get("property_details_source") or rate.get("property_times_source")
                if source:
                    lines.append(f"Open the property page in your browser: {source}")
                break
    lines.extend(f"{e['status']}: {e['message']}" for e in snapshot["source_errors"])
    return "\n".join(lines) + "\n"


def add_filters(parser):
    parser.add_argument("--property-types", help="Comma-separated: " + ",".join(PROPERTY_TYPES) + "; defaults to hotel,resort for search; all clears this filter")
    parser.add_argument("--meal-plan", choices=["any", *MEAL_PLANS])
    parser.add_argument("--stars", help="Comma-separated ratings, e.g. 4,5; all clears this filter")
    parser.add_argument("--min-review-score", type=float)
    parser.add_argument("--max-total-price", type=float, help="Ceiling on the displayed party/stay total, excluding some charges")
    parser.add_argument("--max-nightly-price", type=float, help="Ceiling on displayed total divided by stay nights")
    parser.add_argument("--exact-rooms", action=argparse.BooleanOptionalAction, default=None, help="Require offered room count to equal requested count")
    parser.add_argument("--free-cancellation", action=argparse.BooleanOptionalAction, default=None, help="Require the provider's free-cancellation badge")
    parser.add_argument("--unique-properties", action=argparse.BooleanOptionalAction, default=None, help="Keep each property's cheapest matching offer before the result limit")


def filters_from_args(args, previous=None):
    filters = copy.deepcopy(previous) if previous is not None else {"property_types": ["hotel", "resort"]}
    for key in ("meal_plan", "min_review_score", "max_total_price", "max_nightly_price", "exact_rooms", "free_cancellation", "unique_properties"):
        value = getattr(args, key)
        if value is not None:
            filters[key] = None if value == "any" else value
    if args.property_types is not None:
        filters["property_types"] = None if args.property_types == "all" else split_values(args.property_types)
    if args.stars is not None:
        filters["stars"] = None if args.stars == "all" else [int(n) for n in split_values(args.stars)]
    return validate_filters(filters)


def main(argv=None):
    command_started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="Retrieve fresh Booking.com search quotes without a browser")
    search.add_argument("--location", required=True, help="City or location name; not an airport code")
    search.add_argument("--destination-id", type=int, help="Optional explicit Booking.com destination ID")
    search.add_argument("--destination-type", choices=DESTINATION_TYPES, default="CITY")
    search.add_argument("--check-in", required=True)
    search.add_argument("--check-out", required=True)
    compare = commands.add_parser("compare", help="Compare locations and bounded date windows deterministically")
    compare.add_argument("--location", action="append", required=True, help="Repeat for multiple locations; use destinations to inspect verified aliases")
    compare.add_argument("--start-date", required=True, help="Earliest check-in, YYYY-MM-DD")
    compare.add_argument("--end-date", required=True, help="Latest checkout, YYYY-MM-DD, inclusive")
    compare.add_argument("--nights", type=int, required=True)
    compare.add_argument("--date-step-days", type=int, default=1)
    compare.add_argument("--max-searches", type=int, default=100)
    compare.add_argument("--dry-run", action="store_true", help="Export exact query plan as JSON without network access")
    commands.add_parser("destinations", help="List verified Booking.com names, aliases and ID/type bindings")
    for command in (search, compare):
        command.add_argument("--adults", type=int, default=2)
        command.add_argument("--rooms", type=int, default=1)
        command.add_argument("--children-ages", default="", help="Comma-separated ages; children are separate from adults")
        command.add_argument("--currency", default="USD")
        command.add_argument("--max-pages", type=int, default=3, help="At most 20 pages per query; unfetched inventory remains partial")
        command.add_argument("--page-size", type=int, default=20)
        command.add_argument("--timeout", type=float, default=20, help="HTTP socket timeout in seconds, at most 60")
        command.add_argument("--property-details", type=int, default=0, metavar="N", help="Check up to N property/stay scopes (0–20), at most 3 data requests each, for times, amenities and Area info")
        command.add_argument("--progress-json", action="store_true", help="Write page/search progress to stderr")
    saved = commands.add_parser("filter", help="Filter/export retained quotes without network access")
    saved.add_argument("--input", required=True, help="A JSON snapshot produced by this CLI")
    saved.add_argument("--clear-filters", action="store_true", help="Clear local filters before applying the supplied ones; retained inventory stays fixed")
    saved.add_argument("--all-results", action="store_true", help="Clear the saved result limit while retaining other filters")
    inspect = commands.add_parser("inspect-har", help="List captured search scopes, filters and entry indexes")
    inspect.add_argument("--input", required=True)
    imported = commands.add_parser("import-har", help="Import one explicit historical FullSearch response")
    imported.add_argument("--input", required=True)
    imported.add_argument("--entry", required=True, type=int)
    for command in (search, compare, saved):
        add_filters(command)
        command.add_argument("--max-results", type=int, help="Limit exported rates; JSON retains every fetched raw candidate")
    for command in (search, compare, saved, imported):
        command.add_argument("--format", choices=["json", "summary", "csv", "table"], default="json")
        command.add_argument("--columns", default="all", metavar="LIST",
                             help=f"Show optional detail groups: {', '.join(DETAIL_COLUMNS)}. Use all (default) or none.")
        command.add_argument("--omit-columns", default="", metavar="LIST",
                             help="Hide these comma-separated detail groups from the selected output")
        command.add_argument("--output", help="Save the selected format here instead of stdout")
        command.add_argument("--snapshot", help="Save full replayable JSON separately; combine with --format summary for compact stdout")
    args = parser.parse_args(argv)
    try:
        if args.command == "destinations":
            print(json.dumps(DESTINATIONS, ensure_ascii=False, indent=2))
            return 0
        if args.command == "inspect-har":
            print(json.dumps(inspect_har(args.input), indent=2))
            return 0
        columns = select_columns(args.columns, args.omit_columns)
        if getattr(args, "max_results", None) is not None and args.max_results < 1:
            raise ValueError("max-results must be positive; omit it to keep all matching quotes")
        if getattr(args, "all_results", False) and args.max_results is not None:
            raise ValueError("choose all-results or max-results, not both")
        if getattr(args, "output", None):
            Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        if args.snapshot:
            Path(args.snapshot).parent.mkdir(parents=True, exist_ok=True)
            if args.output and Path(args.snapshot).resolve() == Path(args.output).resolve():
                raise ValueError("snapshot and output must be different paths")
        if args.command in ("search", "compare"):
            if not 0 <= args.property_details <= 20:
                raise ValueError("property-details must be 0–20")
            if not 1 <= args.max_pages <= 20 or not 1 <= args.page_size <= 50:
                raise ValueError("max-pages must be 1–20 and page-size 1–50")
            if not math.isfinite(args.timeout) or not 0 < args.timeout <= 60:
                raise ValueError("timeout must be finite and between 0 and 60 seconds")
            if args.command == "search" and args.destination_type != "CITY" and args.destination_id is None:
                raise ValueError("destination-type requires an explicit destination-id")
            base = {"adults": args.adults, "rooms": args.rooms, "children_ages": [int(n) for n in split_values(args.children_ages)], "currency": args.currency}
            filters = filters_from_args(args)
            progress = (lambda event: print(json.dumps(event), file=sys.stderr, flush=True)) if args.progress_json else None
            options = {"max_pages": args.max_pages, "page_size": args.page_size, "timeout": args.timeout, "max_results": args.max_results, "progress": progress}
            if args.command == "search":
                query = {**base, "location": args.location.strip(), "destination_id": args.destination_id, "destination_type": args.destination_type,
                         "check_in": args.check_in, "check_out": args.check_out}
                snapshot = search_hotels(query, filters, **options)
            else:
                plan = comparison_plan(args.location, base, args.start_date, args.end_date, args.nights, args.date_step_days, args.max_searches)
                if args.dry_run:
                    full_plan = {**plan, "live_filters": filters, "max_pages_per_search": args.max_pages}
                    if args.snapshot:
                        Path(args.snapshot).write_text(json.dumps(full_plan, indent=2) + "\n", encoding="utf-8")
                    output = json.dumps(compact_plan(full_plan) if args.format == "summary" else full_plan, indent=2) + "\n"
                    if args.output:
                        Path(args.output).write_text(output, encoding="utf-8")
                    else:
                        print(output, end="")
                    return 0
                snapshot = compare_hotels(plan, filters, **options)
        elif args.command == "import-har":
            snapshot = import_har(args.input, args.entry)
        else:
            snapshot = json.loads(Path(args.input).read_text(encoding="utf-8"))
            if snapshot.get("schema_version") != 1 or snapshot.get("kind") not in ("booking_hotel_search", "booking_hotel_comparison"):
                raise ValueError("input must be a hotel_tools JSON search snapshot")
            snapshot["applied_filters"] = filters_from_args(args, {"property_types": None} if args.clear_filters else snapshot["applied_filters"])
            limit = args.max_results if args.max_results is not None else None if args.clear_filters or args.all_results else snapshot.get("max_results")
            (summarize_comparison if snapshot["kind"] == "booking_hotel_comparison" else summarize)(snapshot, limit)
        if args.command in ("search", "compare") and args.property_details:
            enrich_property_details(snapshot, args.property_details, args.timeout, progress=progress)
        if args.snapshot:
            Path(args.snapshot).write_text(render(snapshot, "json"), encoding="utf-8")
        if args.format == "summary":
            view = select_output_details(compact_summary(snapshot), columns)
            view["snapshot_path"] = str(Path(args.snapshot).resolve()) if args.snapshot else None
            view["execution"] = {"command": args.command, "elapsed_seconds": round(time.monotonic() - command_started, 6),
                                 "http_requests": snapshot.get("timings", {}).get("http_requests", 0) if args.command in ("search", "compare") else 0}
            output = json.dumps(view, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        else:
            output = render(snapshot, args.format, columns)
        if args.output:
            Path(args.output).write_text(output, encoding="utf-8")
        else:
            print(output, end="")
        if snapshot.get("cancelled") or any(e["status"] == "cancelled" for e in snapshot["source_errors"]):
            return 130
        return 1 if snapshot["source_errors"] else 0
    except (ValueError, OSError, KeyError, TypeError, SourceError) as error:
        parser.error(str(error) if isinstance(error, (ValueError, SourceError)) else "Input/output file is unreadable or has an invalid schema")


if __name__ == "__main__":
    raise SystemExit(main())
