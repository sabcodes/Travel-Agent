"""Task-scoped headless Hotel Finder regression; --live enables a bounded provider search."""
import argparse
import csv
import io
import json
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from flight_ui import App, Handler, ThreadingHTTPServer
from test_hotel_details import detail_data, response
from test_hotel_tools import page as quote_page, property_result


class QuietHandler(Handler):
    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("chromium", "chrome"), default="chrome")
    parser.add_argument("--live", action="store_true", help="Search Vegas for seven adults/three rooms and check at most five hotels")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hotel-ui-test-") as folder, ExitStack() as stack:
        app = App(Path(folder) / "data")
        stack.callback(app.close)
        server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        server.app = app
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        if not args.live:
            result = property_result()
            result["basicPropertyData"]["ufi"] = -1698603
            stack.enter_context(patch("hotel_tools.fetch_page", return_value=quote_page([result])))
            stack.enter_context(patch("hotel_tools.urlopen", side_effect=lambda request, timeout:
                                      response(detail_data(json.loads(request.data)["operationName"]))))
        with sync_playwright() as playwright, ExitStack() as browser_stack:
            browser = playwright.chromium.launch(headless=True, **({"channel": "chrome"} if args.browser == "chrome" else {}))
            browser_stack.callback(browser.close)
            context = browser.new_context()
            tab = context.new_page()
            errors, searches = [], []
            tab.on("pageerror", lambda error: errors.append(str(error)))
            tab.on("request", lambda request: searches.append(request.url)
                   if request.method == "POST" and request.url.endswith("/api/hotels/search") else None)
            base = f"http://127.0.0.1:{server.server_port}"
            location = "Las Vegas, Nevada" if args.live else "Cabo San Lucas"
            dates = ("2027-02-19", "2027-02-22") if args.live else ("2027-01-15", "2027-01-19")
            tab.goto(base + "/hotels")
            for key, value in {"location": location, "check_in": dates[0], "check_out": dates[1],
                               "adults": "7" if args.live else "4", "rooms": "3" if args.live else "1"}.items():
                tab.locator(f'[name="{key}"]').fill(value)
            tab.locator("#hotel-advanced > summary").click()
            tab.locator('[name="lookup_times"]').check()
            tab.locator("#hotel-submit").click()
            expect(tab.locator("#hotel-comparison")).to_be_visible(timeout=120000)
            tab.locator(".hotel-column-picker > summary").click()
            for column in ("times", "transport", "nearby", "amenities"):
                tab.locator(f'#hotel-columns input[value="{column}"]').check()
            payload = tab.request.get(base + "/api/hotels/result").json()
            rate = payload["rates"][0]
            assert all(state["status"] == "reported" for state in rate["property_detail_statuses"].values())
            assert rate["public_transport"] and rate["nearby_places"] and rate["property_facilities"]
            table = tab.locator("#hotel-rates")
            expect(table).to_contain_text("Check-in " + rate["check_in_time"])
            expect(table).to_contain_text("Checkout " + rate["check_out_time"])
            expect(table).to_contain_text(rate["public_transport"][0]["name"])
            expect(table).to_contain_text(rate["nearby_places"][0]["name"])
            expect(table).to_contain_text("Area info")
            csv_response = tab.request.get(base + tab.locator("#hotel-csv").get_attribute("href"))
            rows = list(csv.DictReader(io.StringIO(csv_response.text().lstrip("\ufeff"))))
            exported = next(row for row in rows if row["record_type"] == "rate")
            assert json.loads(exported["nearby_places"]) == rate["nearby_places"]
            assert json.loads(exported["public_transport"]) == rate["public_transport"]
            full = tab.request.get(base + "/api/hotels/export.json").json()
            assert full["raw_rates"][0]["check_in_time"] == rate["check_in_time"]
            assert full["raw_rates"][0]["nearby_places"] == rate["nearby_places"]
            tab.locator('#hotel-columns input[value="nearby"]').uncheck()
            expect(table.locator("thead")).not_to_contain_text("Area info")
            tab.reload()
            expect(tab.locator('[name="location"]')).to_have_value(location)
            expect(tab.locator('[name="lookup_times"]')).to_be_checked()
            expect(table).to_be_visible()
            tab.locator(".hotel-column-picker > summary").click()
            expect(tab.locator('#hotel-columns input[value="nearby"]')).not_to_be_checked()
            tab.locator('#hotel-columns input[value="nearby"]').check()
            tab.locator('a[href="/"]').first.click()
            tab.locator('a[href="/hotels"]').first.click()
            expect(table).to_contain_text(rate["nearby_places"][0]["name"])
            assert len(searches) == 1, "Column changes, refresh and switching finders must not rerun the search"
            if not args.live:
                current = app.hotels.snapshot["rates"][0]
                current["property_amenities"] = []
                current["property_facilities"] = []
                current["property_detail_statuses"]["amenities"] = {"status": "unavailable", "error": "network error"}
                tab.reload()
                expect(table).to_contain_text("Details unavailable (network error)")
                expect(table).to_contain_text("Check-in 16:00")
                expect(table).to_contain_text("Example museum")
                current["property_detail_statuses"]["amenities"] = {"status": "blocked", "error": "HTTP 202"}
                tab.reload()
                expect(tab.locator("#hotel-details-notice")).to_contain_text("HTTP 202")
                expect(table).to_contain_text("Check-in 16:00")
            assert not errors, errors
            print(json.dumps({"mode": "live" if args.live else "offline", "property": rate["name"],
                              "check_in_time": rate["check_in_time"], "check_out_time": rate["check_out_time"],
                              "nearby_places": len(rate["nearby_places"]), "transit_stops": len(rate["public_transport"]),
                              "checks": ["search and detail rendering", "column toggles", "selected CSV", "full JSON",
                                         "refresh", "finder switching", "no redundant searches", "no JavaScript errors"]
                                        + ([] if args.live else ["partial failures retain times and Area info", "denial notice retains earlier data"])},
                             indent=2))


if __name__ == "__main__":
    main()
