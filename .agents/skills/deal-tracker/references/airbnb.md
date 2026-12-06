# Airbnb rental workflow

Use our owned `airbnb_tools.py` client for rental searches, independently of flights. Do not route these requests through `pyairbnb`. Translate the location, exact check-in/out dates, adults and requested layout into CLI arguments. The current client supports adults and USD; do not silently convert children into adults or pretend another currency is supported.

```bash
.venv/bin/python -B airbnb_tools.py search --location 'Nashville, TN' \
  --check-in 2027-02-19 --check-out 2027-02-22 --adults 6 \
  --entire-place --min-beds 3 --min-bedrooms 1 --max-bedrooms 3 \
  --max-results 10 --max-pages 3 --details 2 \
  --snapshot tmp/airbnb/nashville.json --format summary

.venv/bin/python -B airbnb_tools.py filter --input tmp/airbnb/nashville.json \
  --max-total-price 1200 --format csv --output tmp/airbnb/nashville.csv
```

One listing is one unit; bedrooms are not separate hotel room bookings. Use `--entire-place` when requested. Minimum beds/bedrooms/bathrooms and maximum bedrooms are explicit; unknown counts cannot satisfy required layout filters. Search occupancy is requested, not independently confirmed capacity for every listing.

Rank by displayed stay total among fetched pages. Preserve discounts, detailed versus rounded-card precision, quote timestamps, price labels, source errors, pagination limits and actual listing identity. A nightly-only multiplication is an estimate. Taxes, complete fees and final payable totals remain unverified; cancellation badges do not establish complete refund terms.

Optional details check only selected listings, with up to twenty requests. Public capacity/photos/descriptions may be available while amenities or House rules remain missing. Retain partial status, missing fields and any capacity mismatch. Denials/rate limits stop further requests; no captured cookies, login tokens, account/host-profile, checkout or payment requests are used. The public frontend client identifier is obtained fresh and stays in memory.

`--max-pages` defaults to three and accepts up to fifteen pages; `--max-results` accepts 1–100. A page bound does not guarantee complete inventory or globally cheapest prices. Full JSON snapshots retain normalized candidates for replay; compact summaries are not replayable. `filter --clear-filters` only restores retained candidates and cannot broaden the original live search. Keep snapshots under ignored `tmp/airbnb/` and raw HARs outside commits.
