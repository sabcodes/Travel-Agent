"""Offline contracts for the owned Airbnb client; all provider responses are synthetic."""
import base64
import copy
import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import airbnb_tools as airbnb


def query(**changes):
    return {"location": "Nashville, TN", "check_in": "2027-02-19", "check_out": "2027-02-22",
            "adults": 6, **changes}


def card(listing_id="123", price="$933", **changes):
    result = {
        "demandStayListing": {"id": base64.b64encode(("DemandStayListing:" + listing_id).encode()).decode(),
                             "location": {"coordinate": {"latitude": 36.16, "longitude": -86.78}}},
        "nameLocalized": {"localizedStringWithTranslationPreference": "Example Nashville home"},
        "title": "Home in Nashville", "avgRatingLocalized": "4.95 (1,234)",
        "structuredContent": {"primaryLine": [{"body": "3 bedrooms"}, {"body": "4 queen beds"}, {"body": "2.5 baths"}]},
        "structuredDisplayPrice": {"primaryLine": {"discountedPrice": price, "originalPrice": "$1,008",
                                                  "qualifier": "for 3 nights"},
            "explanationData": {"priceDetails": [{"items": [
                {"__typename": "DefaultExplanationLineItem", "description": "3 nights x $336.00", "priceString": "$1,008.00"},
                {"__typename": "DiscountedExplanationLineItem", "description": "Early booking discount", "priceString": "-$75.30"},
                {"__typename": "HighlightExplanationLineItem", "description": "Price after discount",
                 "priceString": "$932.70", "accessibilityLabel": "$932.70 total before taxes"}
            ]}]}},
        "contextualPictures": [{"picture": "https://a0.muscache.com/im/pictures/example.jpg"}],
        "paymentMessages": [{"text": "Free cancellation"}]
    }
    result.update(changes)
    return result


def results(cards=None, cursors=None):
    return {"searchResults": [card()] if cards is None else cards, "paginationInfo": {"pageCursors": cursors or []}}


def response(body, url, status=200):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    stream = io.BytesIO(body)
    stream.status = status
    stream.geturl = lambda: url
    return stream


class AirbnbClientTests(unittest.TestCase):
    def parsed(self, value=None):
        q = airbnb.validate_query(query())
        return airbnb.parse_card(value or card(), q, "2026-12-04T12:00:00Z")

    def test_uses_discounted_exact_total_and_parses_typed_beds_and_half_baths(self):
        stay = self.parsed()
        self.assertEqual(stay["total_price"], 932.70)
        self.assertEqual(stay["nightly_rate"], 310.90)
        self.assertFalse(stay["total_price_is_estimate"])
        self.assertFalse(stay["taxes_and_fees_complete"])
        self.assertIsNone(stay["final_payable_total"])
        self.assertEqual((stay["bedrooms"], stay["beds"], stay["bathrooms"]), (3, 4, 2.5))
        self.assertEqual(stay["review_count"], 1234)
        self.assertEqual(stay["listing_id"], "123")
        self.assertIn("adults=6", stay["url"])
        self.assertIn("check_out=2027-02-22", stay["url"])

    def test_ordered_price_components_and_null_layout_are_supported(self):
        value = card(structuredContent={"primaryLine": None, "mapPrimaryLine": None},
                     structuredDisplayPrice={"primaryLine": {"orderedComponents": [
                         {"originalPrice": "$1,008"}, {"discountedPrice": "$933"}, {"qualifier": "for 3 nights"}]}})
        stay = self.parsed(value)
        self.assertEqual(stay["total_price"], 933)
        self.assertIsNone(stay["beds"])
        self.assertIsNone(stay["bedrooms"])
        self.assertIsNone(stay["bathrooms"])

    def test_unknown_prices_dates_currency_and_unknown_capacity_are_not_invented(self):
        self.assertIsNone(self.parsed()["guest_capacity"])
        for price in (
            {"primaryLine": {"price": "$100"}},
            {"primaryLine": {"price": "$100", "qualifier": "for 4 nights"}},
            {"primaryLine": {"price": "€100", "qualifier": "for 3 nights"}},
        ):
            with self.subTest(price=price), self.assertRaises(ValueError):
                airbnb.card_price(price, 3)
        parsed = airbnb.card_price({"primaryLine": {"price": "$100", "qualifier": "night"}}, 3)
        self.assertEqual(parsed["total_price"], 300)
        self.assertTrue(parsed["total_price_is_estimate"])

    def test_public_request_uses_fresh_client_key_business_fields_and_returned_cursor(self):
        seen = []
        def opener(request, timeout):
            seen.append(request)
            if request.data is None:
                return response(b'{"api_config":{"key":"fresh-public-client"}}', request.full_url)
            data = {"data": {"presentation": {"staysSearch": {"results": results()}}}}
            return response(data, request.full_url)
        with patch("airbnb_tools.urlopen", side_effect=opener):
            client = airbnb.AirbnbClient()
            client.search_page(airbnb.validate_query(query()), {"min_beds": 3, "entire_place": True}, "fresh-next-cursor")
        self.assertEqual(client.requests, 2)
        headers = {key.lower(): value for key, value in seen[1].header_items()}
        self.assertEqual(headers["x-airbnb-api-key"], "fresh-public-client")
        self.assertFalse(set(headers) & {"cookie", "authorization", "x-csrf-token", "x-client-request-id"})
        payload = json.loads(seen[1].data)
        raw = {item["filterName"]: item["filterValues"] for item in payload["variables"]["staysSearchRequest"]["rawParams"]}
        self.assertEqual(raw["adults"], ["6"])
        self.assertEqual(raw["minBeds"], ["3"])
        self.assertEqual(raw["roomTypes"], ["Entire home/apt"])
        self.assertNotIn("federatedSearchSessionId", raw)
        self.assertEqual(payload["variables"]["staysSearchRequest"]["cursor"], "fresh-next-cursor")

    @patch("airbnb_tools.AirbnbClient")
    def test_pagination_deduplication_scope_and_local_filters(self, client_class):
        client = client_class.return_value
        client.requests = 3
        expensive = card("123")
        cheaper = card("123", structuredDisplayPrice={"primaryLine": {"price": "$600", "qualifier": "for 3 nights"}})
        unknown = card("456", structuredContent={"primaryLine": None})
        client.search_page.side_effect = [results([expensive], ["first", "second"]),
                                         results([cheaper, unknown], ["first", "second"])]
        snapshot = airbnb.search_stays(query(), {"min_beds": 3, "max_bedrooms": 3, "max_nightly_price": 250}, max_pages=2)
        self.assertEqual(len(snapshot["candidates"]), 2)
        self.assertEqual([s["listing_id"] for s in snapshot["stays"]], ["123"])
        self.assertEqual(snapshot["stays"][0]["total_price"], 600)
        self.assertEqual(client.search_page.call_args_list[1].args[2], "second")
        self.assertFalse(snapshot["coverage"]["exhaustive"])

    @patch("airbnb_tools.AirbnbClient")
    def test_denial_preserves_prior_results_without_retry(self, client_class):
        client = client_class.return_value
        client.requests = 3
        client.search_page.side_effect = [results(cursors=["first", "second"]),
                                         airbnb.SourceError("blocked", "Airbnb returned HTTP 403")]
        snapshot = airbnb.search_stays(query(), max_pages=3)
        self.assertEqual(client.search_page.call_count, 2)
        self.assertEqual(len(snapshot["stays"]), 1)
        self.assertEqual(snapshot["status"], "partial")
        self.assertEqual(snapshot["source_errors"][0]["status"], "blocked")

    def test_http_429_and_malformed_responses_have_explicit_failure_states(self):
        with patch("airbnb_tools.urlopen", side_effect=HTTPError("https://www.airbnb.com/", 429, "limit", {}, None)):
            with self.assertRaises(airbnb.SourceError) as error:
                airbnb.request_bytes("https://www.airbnb.com/", 5)
        self.assertEqual(error.exception.status, "rate_limited")
        with patch("airbnb_tools.AirbnbClient") as client_class:
            client_class.return_value.requests = 2
            client_class.return_value.search_page.return_value = results([{}])
            snapshot = airbnb.search_stays(query())
        self.assertEqual(snapshot["status"], "schema_changed")
        self.assertEqual(snapshot["stays"], [])

    @patch("airbnb_tools.AirbnbClient")
    def test_invalid_arguments_do_not_start_requests(self, client):
        for q, kwargs in ((query(adults=True), {}), (query(check_out="2027-02-19"), {}),
                          (query(), {"timeout": float("nan")}), (query(), {"details": 21})):
            with self.subTest(query=q), self.assertRaises(ValueError):
                airbnb.search_stays(q, **kwargs)
        client.assert_not_called()

    @patch("airbnb_tools.AirbnbClient")
    def test_csv_json_and_offline_replay_preserve_prices_fees_and_filters(self, client_class):
        client_class.return_value.requests = 2
        client_class.return_value.search_page.return_value = results()
        snapshot = airbnb.search_stays(query())
        before = copy.deepcopy(snapshot)
        for fmt in ("json", "summary", "csv", "table"):
            self.assertIn("932.70" if fmt in ("table", "csv") else "932.7", airbnb.render(snapshot, fmt))
        self.assertEqual(snapshot, before)
        rows = list(csv.DictReader(io.StringIO(airbnb.render(snapshot, "csv"))))
        stay = rows[1]
        self.assertEqual(json.loads(stay["price_breakdown"])[-1]["amount"], 932.70)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "full.json"
            source.write_text(airbnb.render(snapshot, "json"))
            client_class.reset_mock()
            with redirect_stdout(io.StringIO()) as output:
                code = airbnb.main(["filter", "--input", str(source), "--max-total-price", "900", "--format", "json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["stays"], [])
            client_class.assert_not_called()

    def test_new_and_old_listing_bootstraps_and_jsonld_preserve_partial_details(self):
        node = {"data": {"presentation": {"stayProductDetailPage": {"sections": [
            {"__typename": "AmenitiesSection", "previewAmenitiesGroups": [
                {"amenities": [{"title": "Wifi", "available": True}, {"title": "Pool", "available": False}]}]},
            {"__typename": "HouseRulesSection", "houseRules": [{"title": "Check-in after 4 PM"}]}
        ]}}}}
        for script_id in ("data-injector-instances", "data-deferred-state-0"):
            html = ('<script type="application/ld+json">' + json.dumps({"@type": "VacationRental",
                    "containsPlace": {"occupancy": {"value": 8}}, "image": ["https://example.com/photo.jpg"]}) +
                    '</script><script type="application/json" id="' + script_id + '">' + json.dumps(node) + "</script>")
            with self.subTest(script_id=script_id), patch("airbnb_tools.request_bytes", return_value=html.encode()):
                details = airbnb.listing_details("123", airbnb.validate_query(query()))
                self.assertEqual(details["guest_capacity"], 8)
                self.assertEqual(details["amenities"], ["Wifi"])
                self.assertEqual(details["house_rules"], ["Check-in after 4 PM"])
                self.assertFalse(details["complete_policies"])
                self.assertEqual(details["status"], "partial")

    def test_details_do_not_invent_fields_or_hide_capacity_mismatch(self):
        html = '<script type="application/ld+json">{"@type":"VacationRental","containsPlace":{"occupancy":{"value":4}}}</script>'
        with patch("airbnb_tools.request_bytes", return_value=html.encode()):
            details = airbnb.listing_details("123", airbnb.validate_query(query()))
        self.assertEqual(details["status"], "capacity_mismatch")
        self.assertIn("amenities", details["missing_fields"])
        self.assertEqual(details["amenities"], [])


if __name__ == "__main__":
    unittest.main()
