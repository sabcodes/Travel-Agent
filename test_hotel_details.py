"""Offline regressions for cookie-free Booking.com property-detail requests."""
import copy
import io
import json
import unittest
from unittest.mock import patch

import hotel_tools as hotels
from test_hotel_tools import page, property_result, query, rate


def response(data, status=200):
    body = io.BytesIO(json.dumps(data).encode())
    body.status = status
    body.geturl = lambda: hotels.ENDPOINT
    return body


def detail_data(operation, property_id=1):
    if operation == "PropertyFaq":
        return {"data": {"landingContent": {"propertyFaq": {"questions": [
            {"question": "What are the check-in and check-out times at Example hotel?",
             "answer": "Check-in at Example hotel is from 16:00, and check-out is until 11:00."}
        ]}}}}
    if operation == "Facilities":
        return {"data": {"hotelPageByPageName": {"propertyDetails": {
            "id": property_id, "facilities": [
                {"instances": [{"title": "Private parking", "attributes": {
                    "isOffsite": False, "paymentInfo": {"chargeMode": "PAID"},
                    "closureScheduleDuringStay": []}}]},
                {"instances": [{"title": "Swimming pool", "attributes": {
                    "paymentInfo": {"chargeMode": "FREE"},
                    "closureScheduleDuringStay": [{"start": "2027-01-15", "end": "2027-01-19"}]}}]}
            ]}}}}
    return {"data": {"propertySurroundings": {
        "publicTransport": {"train": [
            {"name": "Example station", "distanceLocalized": "650 ft",
             "realDistance": {"commuteDistance": {"byFootLocalized": "800 ft"},
                              "commuteTime": {"byFootLocalized": "2 min"}}},
            {"name": "Distant station", "distanceLocalized": "1 mi",
             "commute": {"best": {"commuteType": "ByCar",
                                  "commuteDetails": {"distanceLocalized": "2 mi", "timeLocalized": "5 min"}}}}
        ]},
        "landmarks": {"nearby": [{"name": "Example museum", "distanceLocalized": "1 mi",
            "commute": {"best": {"commuteType": "ByFoot",
                                 "commuteDetails": {"distanceLocalized": "1.2 mi", "timeLocalized": "20 min"}}}}]},
        "dining": {"restaurants": [{"name": "Example cafe", "distanceLocalized": "250 ft"}]},
        "airports": []
    }}}


class HotelDetailTests(unittest.TestCase):
    def snapshot(self):
        result = property_result()
        result["basicPropertyData"]["ufi"] = -1698603
        with patch.object(hotels, "fetch_page", return_value=page([result])):
            return hotels.search_hotels(query(), {})

    def opener(self, request, timeout):
        payload = json.loads(request.data)
        return response(detail_data(payload["operationName"]))

    def test_real_enrichment_uses_public_queries_and_preserves_prices_and_exports(self):
        snapshot = self.snapshot()
        original_blocks = copy.deepcopy(snapshot["rates"][0]["rate_blocks"])
        with patch.object(hotels, "urlopen", side_effect=self.opener) as fetch:
            hotels.enrich_property_details(snapshot, 1, 5)
        enriched = snapshot["rates"][0]
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(snapshot["property_details_requests"], 3)
        self.assertEqual(snapshot["timings"]["http_requests"], 4)
        self.assertEqual(enriched["check_in_time"], "16:00")
        self.assertEqual(enriched["check_out_time"], "11:00")
        self.assertEqual(enriched["public_transport"][0]["walking_distance"], "800 ft")
        self.assertIsNone(enriched["public_transport"][1]["walking_distance"])
        self.assertEqual(enriched["public_transport"][1]["driving_distance"], "2 mi")
        self.assertEqual(enriched["nearby_places"][0]["walking_time"], "20 min")
        self.assertIn("Private parking (extra charge)", enriched["property_amenities"])
        self.assertIn("Swimming pool (closure reported for these dates)", enriched["property_amenities"])
        self.assertEqual(enriched["property_facilities"][0]["payment_info"]["chargeMode"], "PAID")
        self.assertEqual(enriched["displayed_total"], 800)
        self.assertEqual(enriched["rate_blocks"], original_blocks)
        self.assertEqual(snapshot["raw_rates"][0]["check_in_time"], "16:00")
        for call in fetch.call_args_list:
            request = call.args[0]
            self.assertTrue(request.full_url.startswith(hotels.ENDPOINT + "?"))
            headers = {key.lower() for key, value in request.header_items()}
            self.assertFalse(headers & {"cookie", "authorization", "x-csrf-token"})
            payload = json.loads(request.data)
            self.assertNotIn("mutation", payload.get("query", "").lower())
            if payload["operationName"] == "Facilities":
                scope = payload["variables"]["input"]["searchConfig"]
                self.assertEqual(scope["searchConfigDate"]["checkin"], enriched["check_in"])
                self.assertEqual(scope["nbAdults"], 4)
                self.assertEqual(scope["nbRooms"], 1)
        for fmt in ("json", "summary", "csv", "table"):
            rendered = hotels.render(snapshot, fmt)
            self.assertIn("Example museum", rendered)
            self.assertIn("800 ft", rendered)
        selected = hotels.select_columns("transport", "")
        shown = json.loads(hotels.render(snapshot, "json", selected))["rates"][0]
        self.assertIn("public_transport", shown)
        self.assertNotIn("nearby_places", shown)
        self.assertNotIn("property_facilities", shown)
        self.assertEqual(set(shown["property_detail_statuses"]), {"area"})
        self.assertIn("nearby_places", json.loads(hotels.render(snapshot, "json"))["raw_rates"][0])

    def test_property_limit_cache_and_offline_filter_retain_enriched_offers(self):
        snapshot = self.snapshot()
        first = snapshot["rates"][0]
        duplicate = copy.deepcopy(first)
        other = copy.deepcopy(first)
        other["property_id"] = "2"
        other["booking_url"] = other["booking_url"].replace("example-hotel", "other-hotel")
        snapshot["raw_rates"].extend([duplicate, other])
        snapshot["rates"] = [first, duplicate, other]
        with patch.object(hotels, "urlopen", side_effect=self.opener) as fetch:
            hotels.enrich_property_details(snapshot, 1, 5)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(duplicate["check_in_time"], "16:00")
        self.assertEqual(other["property_times_status"], "not_requested")
        hotels.summarize(snapshot)
        self.assertEqual(snapshot["rates"][0]["nearby_places"][0]["name"], "Example museum")

    def test_group_failure_keeps_successful_times_and_does_not_poison_area(self):
        def opener(request, timeout):
            op = json.loads(request.data)["operationName"]
            if op == "Facilities":
                raise hotels.URLError("offline")
            return response(detail_data(op))
        snapshot = self.snapshot()
        with patch.object(hotels, "urlopen", side_effect=opener) as fetch:
            hotels.enrich_property_details(snapshot, 1, 5)
        enriched = snapshot["rates"][0]
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(enriched["property_times_status"], "reported")
        self.assertEqual(enriched["property_detail_statuses"]["amenities"]["status"], "unavailable")
        self.assertEqual(enriched["property_detail_statuses"]["area"]["status"], "reported")
        self.assertIn("network error", hotels.property_detail_message(enriched, "amenities"))
        self.assertEqual(enriched["displayed_total"], 800)

    def test_denial_stops_all_further_detail_requests_and_keeps_prior_times(self):
        snapshot = self.snapshot()
        second = copy.deepcopy(snapshot["rates"][0])
        second["property_id"] = "2"
        second["booking_url"] = second["booking_url"].replace("example-hotel", "other-hotel")
        snapshot["rates"].append(second)
        def opener(request, timeout):
            op = json.loads(request.data)["operationName"]
            return response(detail_data(op)) if op == "PropertyFaq" else response({}, 202)
        with patch.object(hotels, "urlopen", side_effect=opener) as fetch:
            hotels.enrich_property_details(snapshot, 5, 5)
        self.assertEqual(fetch.call_count, 2)
        first = snapshot["rates"][0]
        self.assertEqual(first["check_in_time"], "16:00")
        self.assertEqual(first["property_detail_statuses"]["amenities"]["status"], "blocked")
        self.assertEqual(first["property_detail_statuses"]["area"]["status"], "not_requested")
        self.assertEqual(second["property_times_status"], "not_requested")
        self.assertIn("Property detail lookup stopped (HTTP 202)", hotels.render(snapshot, "table"))

    def test_schema_error_and_wrong_property_are_not_missing_inventory(self):
        snapshot = self.snapshot()
        def opener(request, timeout):
            op = json.loads(request.data)["operationName"]
            if op == "PropertyFaq":
                return response({"errors": [{"message": "PersistedQueryNotFound"}]})
            if op == "Facilities":
                return response(detail_data(op, property_id=999))
            return response({"data": {"propertySurroundings": {"landmarks": {"nearby": "bad schema"}}}})
        with patch.object(hotels, "urlopen", side_effect=opener):
            hotels.enrich_property_details(snapshot, 1, 5)
        enriched = snapshot["rates"][0]
        self.assertEqual(enriched["property_times_status"], "schema_changed")
        self.assertEqual(enriched["property_detail_statuses"]["amenities"]["status"], "scope_mismatch")
        self.assertEqual(enriched["property_detail_statuses"]["area"]["status"], "schema_changed")
        self.assertEqual(enriched["displayed_total"], 800)

    def test_missing_times_and_missing_geography_stay_unknown(self):
        snapshot = self.snapshot()
        snapshot["rates"][0].pop("property_ufi", None)
        def opener(request, timeout):
            op = json.loads(request.data)["operationName"]
            if op == "PropertyFaq":
                return response({"data": {"landingContent": {"propertyFaq": {"questions": [
                    {"question": "What are the check-in and check-out times?",
                     "answer": "Contact reception; a 99:99 time is not valid."}
                ]}}}})
            return response(detail_data(op))
        with patch.object(hotels, "urlopen", side_effect=opener) as fetch:
            hotels.enrich_property_details(snapshot, 1, 5)
        self.assertEqual(fetch.call_count, 2)
        self.assertIsNone(snapshot["rates"][0]["check_in_time"])
        self.assertEqual(snapshot["rates"][0]["property_times_status"], "not_reported")
        self.assertEqual(snapshot["rates"][0]["property_detail_statuses"]["area"]["status"], "not_reported")

    def test_rate_scope_prevents_copying_stay_specific_facilities_between_dates(self):
        snapshot = self.snapshot()
        other = copy.deepcopy(snapshot["rates"][0])
        other["check_in"] = "2027-01-16"
        other["check_out"] = "2027-01-20"
        snapshot["raw_rates"].append(other)
        snapshot["rates"].append(other)
        with patch.object(hotels, "urlopen", side_effect=self.opener) as fetch:
            hotels.enrich_property_details(snapshot, 1, 5)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(other["property_times_status"], "not_requested")

    def test_external_booking_links_are_not_requested(self):
        snapshot = self.snapshot()
        snapshot["rates"][0]["booking_url"] = "https://example.com/hotel/mx/example-hotel.html"
        with patch.object(hotels, "urlopen") as fetch:
            hotels.enrich_property_details(snapshot, 1, 5)
        fetch.assert_not_called()
        self.assertEqual(snapshot["property_details_requests"], 0)


if __name__ == "__main__":
    unittest.main()
