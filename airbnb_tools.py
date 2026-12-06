"""Read-only Airbnb search, saved-result filtering and public listing details.

Uses public website operations; no pyairbnb, captured cookies or login credentials.
"""
import argparse
import base64
import copy
import csv
import io
import json
import math
import re
import shutil
import sys
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from hotel_tools import terminal_grid, terminal_wrap

ROOT_URL = "https://www.airbnb.com"
# Public persisted operation identifier observed in the supplied December 4 HAR.
SEARCH_HASH = "10b55a14846ae78a892040fce7c307ff0c2a22e080fc75c00bd017cb5a77a365"
LIMITATIONS = [
    "Displayed quotes are not confirmed final payable prices; taxes and fee completeness may be unknown.",
    "Results cover fetched recommended-search pages, not exhaustive inventory or guaranteed availability.",
    "Search occupancy is requested; exact capacity is unknown unless the public listing reports it.",
    "Local filters only operate on retained candidates and cannot broaden the original live search.",
    "The undocumented website operation can change or deny access.",
]


class SourceError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def now():
    return datetime.now(timezone.utc).isoformat()


def money(value):
    if not isinstance(value, str):
        return None
    text = value.strip().replace("\u00a0", " ")
    if not re.fullmatch(r"-?\s*(?:US\$|\$|USD\s*)?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?", text):
        return None
    try:
        return Decimal(re.sub(r"[^\d.-]", "", text))
    except InvalidOperation:
        return None


def rounded(value):
    return float(value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)) if value is not None else None


def validate_query(query):
    if not isinstance(query.get("location"), str) or not 1 <= len(query["location"].strip()) <= 200:
        raise ValueError("Enter a location name of at most 200 characters")
    for key in ("check_in", "check_out"):
        if not isinstance(query.get(key), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", query[key]):
            raise ValueError(key + " must use YYYY-MM-DD")
    nights = (date.fromisoformat(query["check_out"]) - date.fromisoformat(query["check_in"])).days
    if not 1 <= nights <= 90:
        raise ValueError("Stay must be 1–90 nights")
    if type(query.get("adults")) is not int or not 1 <= query["adults"] <= 30:
        raise ValueError("Adults must be a whole number from 1 to 30")
    if query.get("currency", "USD") != "USD":
        raise ValueError("The Airbnb client currently supports USD pricing")
    query.update(currency="USD", nights=nights)
    return query


def validate_filters(filters):
    for key in ("min_bedrooms", "max_bedrooms", "min_beds"):
        value = filters.get(key)
        if value is not None and (type(value) is not int or not 0 <= value <= 30):
            raise ValueError(key + " must be a whole number from 0 to 30")
    if (filters.get("min_bedrooms") is not None and filters.get("max_bedrooms") is not None
            and filters["min_bedrooms"] > filters["max_bedrooms"]):
        raise ValueError("Minimum bedrooms exceeds maximum bedrooms")
    for key in ("max_total_price", "max_nightly_price", "min_bathrooms"):
        value = filters.get(key)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError(key + " must be finite and nonnegative")
    if type(filters.get("entire_place", False)) is not bool:
        raise ValueError("entire_place must be true or false")
    return filters


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def request_bytes(url, timeout, payload=None, client_key=None):
    headers = {"User-Agent": "TravelAgentDealTracker/1.0", "Accept-Language": "en"}
    if payload is not None:
        headers.update({"Content-Type": "application/json", "Accept": "application/json",
                        "X-Airbnb-Api-Key": client_key})
    request = Request(url, data=json.dumps(payload).encode() if payload is not None else None, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise SourceError("unavailable", f"Airbnb returned HTTP {response.status}")
            resolved = urlsplit(response.geturl())
            if resolved.scheme != "https" or resolved.netloc != "www.airbnb.com" or resolved.path != urlsplit(url).path:
                raise SourceError("unavailable", "Airbnb redirected away from the requested resource")
            body = response.read(8_000_001)
            if len(body) > 8_000_000:
                raise SourceError("unavailable", "Airbnb response exceeded 8 MB")
            return body
    except HTTPError as error:
        status = "blocked" if error.code in (401, 403) else "rate_limited" if error.code == 429 else "unavailable"
        message = f"Airbnb returned HTTP {error.code}"
        error.close()
        raise SourceError(status, message) from None
    except OSError as error:
        cause = error.reason if isinstance(error, URLError) else error
        raise SourceError("unavailable", "Airbnb request timed out" if isinstance(cause, TimeoutError)
                          else "Airbnb network request failed") from None


class AirbnbClient:
    def __init__(self, timeout=20):
        self.timeout = timeout
        self.client_key = None
        self.requests = 0

    def search_page(self, query, filters, cursor=None):
        if self.client_key is None:
            self.requests += 1
            home = request_bytes(ROOT_URL + "/", self.timeout).decode("utf-8", errors="replace")
            match = re.search(r'"api_config"\s*:\s*\{\s*"key"\s*:\s*"([^"]+)"', home)
            if not match:
                raise SourceError("schema_changed", "Public Airbnb client configuration not found")
            self.client_key = match.group(1)
        params = {"adults": str(query["adults"]), "guests": str(query["adults"]),
                  "query": query["location"], "checkin": query["check_in"], "checkout": query["check_out"],
                  "itemsPerGrid": "18", "refinementPaths": "/homes", "cdnCacheSafe": "false",
                  "version": "1.8.3", "screenSize": "large", "tabId": "home_tab", "datePickerType": "calendar",
                  "priceFilterNumNights": str(query["nights"])}
        for key, name in (("min_bedrooms", "minBedrooms"), ("min_beds", "minBeds"), ("min_bathrooms", "minBathrooms")):
            if filters.get(key) is not None:
                params[name] = str(filters[key])
        if filters.get("entire_place"):
            params["roomTypes"] = "Entire home/apt"
        raw = [{"filterName": key, "filterValues": [value]} for key, value in params.items()]
        search = {"metadataOnly": False, "requestedPageType": "STAYS_SEARCH", "treatmentFlags": [], "rawParams": raw}
        if cursor:
            search["cursor"] = cursor
        payload = {"operationName": "StaysSearch",
                   "variables": {"staysSearchRequest": search, "staysMapSearchRequestV2": {**search, "metadataOnly": True}},
                   "extensions": {"persistedQuery": {"version": 1, "sha256Hash": SEARCH_HASH}}}
        url = ROOT_URL + "/api/v3/StaysSearch/" + SEARCH_HASH + "?" + urlencode(
            {"operationName": "StaysSearch", "locale": "en", "currency": query["currency"]})
        self.requests += 1
        body = request_bytes(url, self.timeout, payload, self.client_key)
        try:
            data = json.loads(body)
            if data.get("errors"):
                raise SourceError("schema_changed", "Airbnb search operation returned errors")
            results = data["data"]["presentation"]["staysSearch"]["results"]
            if not isinstance(results["searchResults"], list) or not isinstance(results["paginationInfo"], dict):
                raise TypeError
            return results
        except (ValueError, KeyError, TypeError, AttributeError):
            raise SourceError("schema_changed", "Airbnb did not return the expected search data") from None


def listing_layout(content):
    lines = (content or {}).get("primaryLine") or (content or {}).get("mapPrimaryLine") or []
    descriptions = [line["body"] for line in lines if isinstance(line, dict) and isinstance(line.get("body"), str)]
    layout = {"bedrooms": None, "beds": None, "bathrooms": None, "bed_description": None}
    for text in descriptions:
        bedroom = re.search(r"\b(\d+)\s+bedrooms?\b", text, re.I)
        bathroom = re.search(r"\b(\d+(?:\.\d+)?)\s+(?:baths?|bathrooms?)\b", text, re.I)
        if bedroom:
            layout["bedrooms"] = int(bedroom[1])
        if bathroom:
            layout["bathrooms"] = float(bathroom[1])
        if text.casefold() == "studio":
            layout["bedrooms"] = 0
        beds = re.findall(r"\b(\d+)\s+(?:(queen|king|double|single|twin|sofa|bunk|full)(?:-size)?\s+)?beds?\b", text, re.I)
        if beds:
            totals = [int(count) for count, kind in beds if not kind]
            layout["beds"] = totals[0] if totals else sum(int(count) for count, _ in beds)
            layout["bed_description"] = text
    return layout


def card_price(price, nights):
    primary = price.get("primaryLine") or {}
    components = primary.get("orderedComponents") or []
    parts = [primary, *components]
    actual = next((money(part.get("discountedPrice")) for part in parts if money(part.get("discountedPrice")) is not None), None)
    if actual is None:
        actual = next((money(part.get("price")) for part in parts if money(part.get("price")) is not None), None)
    original = next((money(part.get("originalPrice")) for part in parts if money(part.get("originalPrice")) is not None), None)
    qualifier = " ".join(str(part.get("qualifier") or "") for part in parts)
    accessibility = primary.get("accessibilityLabel") or ""
    basis_text = qualifier + " " + accessibility
    span = re.search(r"\bfor\s+(\d+)\s+nights?\b", basis_text, re.I)
    if span and int(span[1]) != nights:
        raise ValueError("price_dates_mismatch")
    nightly_basis = not span and (qualifier.strip().casefold() == "night" or
                                  bool(re.search(r"\b(?:per night|a night|nightly)\b", basis_text, re.I)))
    if actual is None or actual <= 0 or not (span or nightly_basis):
        raise ValueError("missing_price_or_basis")
    breakdown, exact = [], None
    for group in (price.get("explanationData") or {}).get("priceDetails") or []:
        for item in group.get("items") or []:
            description = item.get("description") or ""
            amount = money(item.get("priceString"))
            breakdown.append({"description": description, "amount": rounded(amount),
                              "price_text": item.get("priceString"),
                              "accessibility_label": item.get("accessibilityLabel"),
                              "type": item.get("__typename")})
            if amount is not None and amount > 0:
                if re.fullmatch(r"(?:price after discount|total(?: before taxes)?|total price)(?:\s*\(USD\))?", description, re.I):
                    exact = amount
                elif not exact and re.match(rf"^{nights}\s+nights?\s*[x×]", description, re.I) and abs(amount - actual) <= Decimal("1"):
                    exact = amount
    if exact is not None and span:
        if abs(exact - actual) > Decimal("1"):
            raise ValueError("inconsistent_price_breakdown")
        actual = exact
    total = actual * nights if nightly_basis else actual
    return {"total_price": rounded(total), "displayed_total": rounded(total),
            "nightly_rate": rounded(total / nights), "total_price_is_estimate": nightly_basis,
            "original_displayed_price": rounded(original), "price_breakdown": breakdown,
            "price_basis": "nightly_estimate" if nightly_basis else "displayed_stay_total",
            "price_precision": "detailed" if exact is not None else "card",
            "taxes_and_fees_complete": False, "final_payable_total": None,
            "price_label": accessibility or qualifier}


def parse_card(card, query, checked_at):
    raw_id = (card.get("demandStayListing") or {}).get("id") or card.get("propertyId") or ""
    if str(raw_id).isdigit():
        listing_id = str(raw_id)
    else:
        try:
            decoded = base64.b64decode(raw_id, validate=True).decode()
        except (ValueError, UnicodeDecodeError):
            raise ValueError("missing_listing_identity") from None
        match = re.fullmatch(r"(?:DemandStayListing|Listing):(\d+)", decoded)
        if not match:
            raise ValueError("missing_listing_identity")
        listing_id = match[1]
    listing = card.get("demandStayListing") or {}
    name = ((card.get("nameLocalized") or {}).get("localizedStringWithTranslationPreference")
            or ((listing.get("description") or {}).get("name") or {}).get("localizedStringWithTranslationPreference")
            or card.get("subtitle") or card.get("title"))
    if not isinstance(name, str) or not name.strip():
        raise ValueError("missing_listing_identity")
    price = card_price(card.get("structuredDisplayPrice") or {}, query["nights"])
    rating = re.match(r"([\d.]+)\s*\(([\d,]+)\)", card.get("avgRatingLocalized") or "")
    coords = (listing.get("location") or {}).get("coordinate") or {}
    coordinates = None
    if (type(coords.get("latitude")) in (int, float) and type(coords.get("longitude")) in (int, float)
            and -90 <= coords["latitude"] <= 90 and -180 <= coords["longitude"] <= 180):
        coordinates = {"latitude": coords["latitude"], "longitude": coords["longitude"]}
    return {"provider": "Airbnb", "listing_id": listing_id, "name": name,
            "room_type": card.get("title"), **listing_layout(card.get("structuredContent")), **price,
            "currency": query["currency"], "check_in": query["check_in"], "check_out": query["check_out"],
            "nights": query["nights"], "adults": query["adults"], "guest_capacity": None,
            "occupancy_status": "search_requested", "rating": float(rating[1]) if rating else None,
            "review_count": int(rating[2].replace(",", "")) if rating else None,
            "approximate_coordinates": coordinates,
            "photos": [p["picture"] for p in card.get("contextualPictures") or [] if isinstance(p.get("picture"), str) and p["picture"].startswith("https://")],
            "badges": [b["text"] for b in card.get("badges") or [] if isinstance(b.get("text"), str)],
            "payment_messages": [m["text"] for m in card.get("paymentMessages") or [] if isinstance(m.get("text"), str)],
            "quote_checked_at": checked_at, "availability_status": "search_quote",
            "url": ROOT_URL + "/rooms/" + listing_id + "?" + urlencode(
                {"check_in": query["check_in"], "check_out": query["check_out"], "adults": query["adults"], "currency": query["currency"]})}


def summarize(snapshot, max_results=None):
    filters = snapshot["filters"]
    selected = []
    for stay in snapshot["candidates"]:
        if any(filters.get(key) is not None and (stay.get(field) is None or stay[field] < filters[key])
               for key, field in (("min_bedrooms", "bedrooms"), ("min_beds", "beds"), ("min_bathrooms", "bathrooms"))):
            continue
        if filters.get("max_bedrooms") is not None and (stay["bedrooms"] is None or stay["bedrooms"] > filters["max_bedrooms"]):
            continue
        if filters.get("entire_place") and re.match(r"^(?:private |shared |hotel )?room\b", stay.get("room_type") or "", re.I):
            continue
        total = Decimal(str(stay["total_price"]))
        cap = filters.get("max_total_price")
        nightly = filters.get("max_nightly_price")
        if cap is not None and total > Decimal(str(cap)):
            continue
        if nightly is not None and total > Decimal(str(nightly)) * stay["nights"]:
            continue
        selected.append(stay)
    selected.sort(key=lambda x: (x["total_price"], x["listing_id"]))
    snapshot["matching_count"] = len(selected)
    snapshot["stays"] = selected if max_results is None else selected[:max_results]
    snapshot["max_results"] = max_results
    errors = snapshot["source_errors"]
    snapshot["status"] = ("partial" if snapshot["candidates"] else errors[-1]["status"]) if errors else (
        "partial" if snapshot["coverage"]["more_pages_available"] else "ok" if selected else "filtered_out" if snapshot["candidates"] else "no_matching_stays")
    return snapshot


def search_stays(query, filters=None, *, max_pages=3, max_results=10, timeout=20, details=0, progress=None):
    query = validate_query(copy.deepcopy(query))
    filters = validate_filters(copy.deepcopy(filters or {}))
    if type(max_pages) is not int or not 1 <= max_pages <= 15:
        raise ValueError("max-pages must be 1–15")
    if type(max_results) is not int or not 1 <= max_results <= 100:
        raise ValueError("max-results must be 1–100")
    if type(details) is not int or not 0 <= details <= 20:
        raise ValueError("details must be 0–20")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise ValueError("timeout must be finite and between 0 and 60 seconds")
    snapshot = {"schema_version": 1, "kind": "airbnb_search", "source": "airbnb_public_http",
                "checked_at": now(), "query": query, "filters": filters, "live_filters": copy.deepcopy(filters), "candidates": [], "stays": [],
                "source_errors": [], "excluded_cards": [], "limitations": list(LIMITATIONS),
                "coverage": {"pages_fetched": 0, "rows_fetched": 0, "more_pages_available": False, "exhaustive": False}}
    client, cursor, seen_cursors, unique = AirbnbClient(timeout), None, set(), {}
    started = time.monotonic()
    try:
        for page in range(max_pages):
            if progress:
                progress({"stage": "search", "page": page + 1, "max_pages": max_pages})
            result = client.search_page(query, filters, cursor)
            cards = result["searchResults"]
            for card in cards:
                try:
                    stay = parse_card(card, query, now())
                except (ValueError, TypeError, KeyError, AttributeError) as error:
                    reason = str(error) if isinstance(error, ValueError) else "malformed_card"
                    snapshot["excluded_cards"].append({"reason": reason})
                    continue
                current = unique.get(stay["listing_id"])
                if current is None or stay["total_price"] < current["total_price"]:
                    unique[stay["listing_id"]] = stay
            snapshot["candidates"] = sorted(unique.values(), key=lambda x: (x["total_price"], x["listing_id"]))
            coverage = snapshot["coverage"]
            coverage["pages_fetched"] += 1
            coverage["rows_fetched"] += len(cards)
            cursors = result["paginationInfo"].get("pageCursors") or []
            if not isinstance(cursors, list) or any(not isinstance(c, str) for c in cursors):
                raise SourceError("schema_changed", "Airbnb pagination changed")
            next_cursor = cursors[page + 1] if page + 1 < len(cursors) else None
            coverage["more_pages_available"] = bool(next_cursor)
            if not next_cursor or not cards:
                break
            if next_cursor in seen_cursors:
                raise SourceError("schema_changed", "Airbnb repeated a pagination cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
    except SourceError as error:
        snapshot["source_errors"].append({"status": error.status, "message": str(error)})
    except KeyboardInterrupt:
        snapshot["source_errors"].append({"status": "cancelled", "message": "Search cancelled; completed results retained"})
    if snapshot["coverage"]["rows_fetched"] and not snapshot["candidates"] and not snapshot["source_errors"]:
        snapshot["source_errors"].append({"status": "schema_changed", "message": "No usable prices or identities parsed from returned cards"})
    summarize(snapshot, max_results)
    for stay in snapshot["stays"][:details]:
        if progress:
            progress({"stage": "details", "listing_id": stay["listing_id"]})
        client.requests += 1
        stay["details"] = listing_details(stay["listing_id"], query, timeout)
        if stay["details"]["status"] in ("blocked", "rate_limited"):
            break
    snapshot["timings"] = {"elapsed_seconds": round(time.monotonic() - started, 6), "http_requests": client.requests}
    return snapshot


class PublicListingPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            attrs = dict(attrs)
            if attrs.get("type") in ("application/json", "application/ld+json"):
                self.current = {"id": attrs.get("id"), "type": attrs["type"], "parts": []}

    def handle_data(self, data):
        if self.current is not None:
            self.current["parts"].append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            try:
                self.scripts.append({**self.current, "data": json.loads("".join(self.current["parts"]))})
            except ValueError:
                pass
            self.current = None


def listing_details(listing_id, query, timeout=20):
    if not str(listing_id).isdigit():
        return {"status": "schema_changed", "error": "Invalid listing ID"}
    source = ROOT_URL + "/rooms/" + str(listing_id) + "?" + urlencode(
        {"check_in": query["check_in"], "check_out": query["check_out"], "adults": query["adults"], "currency": query.get("currency", "USD")})
    result = {"status": "not_reported", "source": source, "checked_at": now(), "guest_capacity": None,
              "amenities": [], "house_rules": [], "photos": [], "description": None, "review_scores": {}}
    try:
        body = request_bytes(source, timeout).decode("utf-8", errors="replace")
        page = PublicListingPage()
        page.feed(body)
        listing_nodes = []
        for script in page.scripts:
            if script["type"] == "application/ld+json":
                for node in walk(script["data"]):
                    if node.get("@type") != "VacationRental":
                        continue
                    location = node.get("containsPlace") or {}
                    capacity = (location.get("occupancy") or {}).get("value")
                    if type(capacity) is int and capacity > 0:
                        result["guest_capacity"] = capacity
                    if isinstance(node.get("description"), str):
                        result["description"] = unescape(re.sub(r"<[^>]*>", " ", node["description"]))
                    images = node.get("image") or []
                    if isinstance(images, str):
                        images = [images]
                    result["photos"] = [x for x in images if isinstance(x, str) and x.startswith("https://")][:20]
                    rating = node.get("aggregateRating")
                    if isinstance(rating, dict):
                        result["review_scores"] = {k: rating.get(k) for k in ("ratingValue", "reviewCount")}
            elif script["id"] in ("data-injector-instances", "data-deferred-state-0"):
                for node in walk(script["data"]):
                    if isinstance(node.get("stayProductDetailPage"), dict):
                        listing_nodes.append(node["stayProductDetailPage"])
        for root in listing_nodes:
            for node in walk(root):
                typename = node.get("__typename", "")
                if typename == "AmenitiesSection":
                    for group in (node.get("previewAmenitiesGroups") or []) + (node.get("seeAllAmenitiesGroups") or []):
                        for item in group.get("amenities") or []:
                            if item.get("available") is True and isinstance(item.get("title"), str):
                                result["amenities"].append(item["title"])
                if "HouseRules" in typename:
                    for rule in node.get("houseRules") or node.get("rules") or []:
                        text = rule.get("title") or rule.get("text")
                        if isinstance(text, str):
                            result["house_rules"].append(text)
        result["amenities"] = list(dict.fromkeys(result["amenities"]))
        result["house_rules"] = list(dict.fromkeys(result["house_rules"]))
        has_data = any(result[key] for key in ("guest_capacity", "photos", "description", "amenities", "house_rules"))
        result["status"] = "partial" if has_data else "not_reported"
        result["missing_fields"] = [key for key in ("guest_capacity", "amenities", "house_rules") if not result[key]]
        result["complete_policies"] = False
        if result["guest_capacity"] and result["guest_capacity"] < query["adults"]:
            result.update(status="capacity_mismatch", error="Reported capacity is below the requested party size")
    except SourceError as error:
        result.update(status=error.status, error=str(error))
    except (ValueError, KeyError, TypeError, AttributeError):
        result.update(status="schema_changed", error="Public listing details changed")
    return result


def render(snapshot, fmt):
    if fmt == "json":
        return json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
    if fmt == "summary":
        fields = ("listing_id", "name", "room_type", "bedrooms", "beds", "bathrooms", "bed_description", "rating",
                  "review_count", "total_price", "nightly_rate", "price_label", "price_precision", "price_basis",
                  "taxes_and_fees_complete", "total_price_is_estimate", "payment_messages", "url", "details")
        return json.dumps({k: v for k, v in snapshot.items() if k not in ("candidates", "stays")} |
                          {"stays": [{k: stay.get(k) for k in fields} for stay in snapshot["stays"]]}, ensure_ascii=False, indent=2) + "\n"
    if fmt == "csv":
        stream = io.StringIO(newline="")
        fields = ["record_type", "status", "coverage", "source_errors", "listing_id", "name", "check_in", "check_out",
                  "adults", "currency", "bedrooms", "beds", "bathrooms", "bed_description", "total_price", "nightly_rate",
                  "price_basis", "price_precision", "taxes_and_fees_complete", "price_breakdown", "quote_checked_at", "url", "details"]
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerow({"record_type": "coverage", "status": snapshot["status"],
                         "coverage": json.dumps(snapshot["coverage"]), "source_errors": json.dumps(snapshot["source_errors"])})
        for stay in snapshot["stays"]:
            row = {**stay, "record_type": "stay"}
            for key, value in row.items():
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
                    value = "'" + value
                row[key] = value
            writer.writerow(row)
        return stream.getvalue()
    width = max(60, min(160, shutil.get_terminal_size(fallback=(120, 24)).columns))
    headers = ["#", "Airbnb listing", "Stay USD", "Beds", "Bedrooms", "Baths"]
    rows = [[str(i), s["name"], f"{s['total_price']:,.2f}", str(s["beds"] if s["beds"] is not None else "?"),
             str(s["bedrooms"] if s["bedrooms"] is not None else "?"), str(s["bathrooms"] if s["bathrooms"] is not None else "?")]
            for i, s in enumerate(snapshot["stays"], 1)]
    lines = [f"AIRBNB | {snapshot['status']}", f"{snapshot['query']['location']} | {snapshot['query']['check_in']} to "
             f"{snapshot['query']['check_out']} | {snapshot['query']['adults']} adults",
             f"{len(rows)} shown / {snapshot['matching_count']} matching; {snapshot['coverage']['rows_fetched']} cards checked.",
             *terminal_grid(headers, rows, [3, max(16, width - 53), 10, 4, 8, 5], numeric=(0, 2, 3, 4, 5))]
    lines.extend(terminal_wrap("Displayed party/stay amounts. Taxes and fee completeness are unverified. ? means not reported. "
                               "Search occupancy is requested; confirm the sleeping setup and final price.", width))
    for error in snapshot["source_errors"]:
        lines.extend(terminal_wrap(error["status"] + ": " + error["message"], width))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search")
    search.add_argument("--location", required=True)
    search.add_argument("--check-in", required=True)
    search.add_argument("--check-out", required=True)
    search.add_argument("--adults", type=int, default=2)
    search.add_argument("--max-pages", type=int, default=3)
    search.add_argument("--timeout", type=float, default=20)
    search.add_argument("--details", type=int, default=0)
    search.add_argument("--progress-json", action="store_true")
    saved = commands.add_parser("filter")
    saved.add_argument("--input", required=True)
    saved.add_argument("--clear-filters", action="store_true")
    for command in (search, saved):
        command.add_argument("--max-results", type=int, default=None)
        command.add_argument("--min-beds", type=int)
        command.add_argument("--min-bedrooms", type=int)
        command.add_argument("--max-bedrooms", type=int)
        command.add_argument("--min-bathrooms", type=float)
        command.add_argument("--entire-place", action=argparse.BooleanOptionalAction, default=None)
        command.add_argument("--max-total-price", type=float)
        command.add_argument("--max-nightly-price", type=float)
        command.add_argument("--format", choices=("json", "summary", "csv", "table"), default="table")
        command.add_argument("--output")
        command.add_argument("--snapshot")
    args = parser.parse_args(argv)
    try:
        keys = ("min_beds", "min_bedrooms", "max_bedrooms", "min_bathrooms", "entire_place", "max_total_price", "max_nightly_price")
        filters = {key: getattr(args, key) for key in keys if getattr(args, key) is not None}
        if args.max_results is not None and not 1 <= args.max_results <= 100:
            raise ValueError("max-results must be 1–100")
        if args.output and args.snapshot and Path(args.output).resolve() == Path(args.snapshot).resolve():
            raise ValueError("output and snapshot must be different paths")
        for path in (args.output, args.snapshot):
            if path:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
        if args.command == "search":
            query = {key: getattr(args, key) for key in ("location", "check_in", "check_out", "adults")}
            progress = (lambda event: print(json.dumps(event), file=sys.stderr, flush=True)) if args.progress_json else None
            snapshot = search_stays(query, filters, max_pages=args.max_pages, max_results=args.max_results or 10,
                                    timeout=args.timeout, details=args.details, progress=progress)
        else:
            snapshot = json.loads(Path(args.input).read_text())
            if snapshot.get("kind") != "airbnb_search" or snapshot.get("schema_version") != 1:
                raise ValueError("input must be a full Airbnb search snapshot")
            snapshot["filters"] = validate_filters({**({} if args.clear_filters else snapshot["filters"]), **filters})
            limit = args.max_results if args.max_results is not None else snapshot.get("max_results")
            summarize(snapshot, limit)
        if args.snapshot:
            Path(args.snapshot).write_text(render(snapshot, "json"), encoding="utf-8")
        output = render(snapshot, args.format)
        if args.output:
            Path(args.output).write_text(output, encoding="utf-8")
        else:
            print(output, end="")
        return 1 if snapshot["source_errors"] else 0
    except (ValueError, OSError, TypeError, KeyError) as error:
        parser.error(str(error) if isinstance(error, ValueError) else "Input/output error or invalid saved schema")


if __name__ == "__main__":
    raise SystemExit(main())
