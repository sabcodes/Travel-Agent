import json
import unittest
from unittest.mock import patch

from accommodation_scanner import _resolve_destinations, search_accommodations
from stay_scanner import AIRBNB_AREAS
from stay_scanner import package_flights_with_stays, scan_airbnb_stays


class StayScannerTests(unittest.TestCase):
    def test_four_added_destinations_have_hotel_and_airbnb_coverage(self):
        with open("config.json", "r", encoding="utf-8") as config_file:
            config = json.load(config_file)

        self.assertEqual(
            _resolve_destinations(
                config,
                ["belize", "mexico_city", "saint_lucia", "roatan_bay_islands"],
            ),
            [
                ("BZE", "Belize City, Belize"),
                ("MEX", "Mexico City, Mexico"),
                ("UVF", "St. Lucia (Hewanorra)"),
                ("RTB", "Roatán & Bay Islands, Honduras"),
            ],
        )
        self.assertTrue({"BZE", "MEX", "UVF", "RTB"}.issubset(AIRBNB_AREAS))

    def test_google_hotels_result_is_labeled_as_a_search_link_not_inventory(self):
        results = search_accommodations(
            destinations=["belize"],
            date_pairs=[("2026-11-08", "2026-11-15")],
            max_nightly_price=500,
            adults=4,
        )
        google_hotels = next(item for item in results if item["provider"] == "Google Hotels")

        self.assertEqual(google_hotels.get("inventory_status"), "search_link_only")
        self.assertIn("no hotel prices", google_hotels["rate_status"].lower())

    @patch("stay_scanner.airbnb_tools.search_stays")
    def test_owned_client_receives_dates_guests_budget_and_result_limit(self, search):
        search.return_value = {"stays": [{"listing_id": "123", "total_price": 700}], "source_errors": []}
        stays = scan_airbnb_stays("CUN", "2027-01-18", "2027-01-25", max_nightly_usd=175, adults=4)
        self.assertEqual(stays, search.return_value["stays"])
        query, filters = search.call_args.args
        self.assertEqual(query, {"location": "Cancun, Mexico", "check_in": "2027-01-18",
                                 "check_out": "2027-01-25", "adults": 4})
        self.assertEqual(filters["max_nightly_price"], 175)
        self.assertEqual(search.call_args.kwargs["max_results"], 3)
        self.assertEqual(search.call_args.kwargs["details"], 0)

    @patch("stay_scanner.airbnb_tools.search_stays")
    def test_details_are_fetched_only_when_requested(self, search):
        search.return_value = {"stays": [{"listing_id": "123", "details": {"amenities": ["Wifi"]}}], "source_errors": []}
        stays = scan_airbnb_stays("Nashville, TN", "2027-02-19", "2027-02-22", include_details=True)
        self.assertEqual(search.call_args.args[0]["location"], "Nashville, TN")
        self.assertEqual(search.call_args.kwargs["details"], 3)
        self.assertEqual(stays[0]["details"]["amenities"], ["Wifi"])

    @patch("stay_scanner.airbnb_tools.search_stays")
    def test_partial_results_and_provider_errors_are_preserved(self, search):
        search.return_value = {"stays": [{"listing_id": "123"}],
                               "source_errors": [{"status": "rate_limited", "message": "Airbnb returned HTTP 429"}]}
        errors = []
        stays = scan_airbnb_stays("CUN", "2027-01-18", "2027-01-25", source_errors=errors)
        self.assertEqual(stays, [{"listing_id": "123"}])
        self.assertEqual(errors[0]["component"], "airbnb_stays")
        self.assertEqual(errors[0]["status"], "rate_limited")

    @patch("stay_scanner.scan_airbnb_stays", return_value=[])
    def test_packages_flight_dates_and_caches_duplicate_route_dates(self, scanner):
        flights = [
            {"origin": "SFO", "destination": "CUN", "departure_date": "2026-11-13", "return_date": "2026-11-20"},
            {"origin": "SJC", "destination": "CUN", "departure_date": "2026-11-13", "return_date": "2026-11-20"},
        ]
        packages = package_flights_with_stays(flights)
        self.assertEqual(len(packages), 2)
        self.assertEqual(scanner.call_count, 1)
        self.assertEqual(scanner.call_args.kwargs["check_in_str"], "2026-11-13")

    @patch("stay_scanner.airbnb_tools.search_stays", return_value={"stays": [], "source_errors": [{"status": "unavailable", "message": "provider changed"}]})
    def test_packages_preserve_airbnb_provider_errors(self, search_all):
        source_errors = []
        flights = [{
            "origin": "SFO",
            "destination": "CUN",
            "departure_date": "2026-11-13",
            "return_date": "2026-11-20",
        }]

        packages = package_flights_with_stays(flights, source_errors=source_errors)

        self.assertEqual(packages[0]["stays"], [])
        self.assertEqual(source_errors[0]["component"], "airbnb_stays")
        self.assertEqual(source_errors[0]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
