"use strict";

const $ = id => document.getElementById(id);
const form = $("hotel-form");
const control = name => form.elements.namedItem(name);
const defaultColumns = ["times", "beds", "location"];
let results;

function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function externalLink(href, label, host) {
  try {
    const url = new URL(href);
    if (url.protocol === "https:" && url.hostname === host) {
      const link = node("a", label, "fare-link");
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      return link;
    }
  } catch {
    // A provider can omit its link.
  }
  return label;
}

const money = (amount, currency) => new Intl.NumberFormat("en-US", {style: "currency", currency}).format(amount);
const price = (rate, key) => rate[key] == null ? null : money(rate[key], rate.currency);
const roomRows = (rate, describe) => (rate.room_details || []).map(room => {
  const detail = describe(room);
  return detail ? `${room.rooms ? room.rooms + " × " : ""}${room.name || "Room"} · ${detail}` : null;
}).filter(Boolean);

function missingPropertyDetail(rate, group = "times") {
  const state = rate.property_detail_statuses?.[group] || {
    status: rate.property_times_status, error: rate.property_details_error,
  };
  const message = {
    not_requested: "Details not checked",
    blocked: "Detail request blocked",
    rate_limited: "Detail request rate limited",
    unavailable: "Details unavailable",
    schema_changed: "Detail response changed",
    scope_mismatch: "Details identify another property",
  }[state.status] || "Detail not reported";
  return state.error ? `${message} (${state.error})` : message;
}

function placeDescription(place) {
  const parts = [place.name];
  if (place.distance_description) parts.push(`Distance ${place.distance_description}`);
  for (const mode of ["walking", "driving"]) {
    const route = [place[mode + "_distance"], place[mode + "_time"]].filter(Boolean).join(" / ");
    if (route) parts.push(`${mode}: ${route}`);
  }
  return parts.join(" · ");
}

const optionalColumns = {
  times: ["Check-in / checkout", rate => rate.check_in_time || rate.check_out_time ? [
    rate.check_in_time ? `Check-in ${rate.check_in_time}` : "Check-in not reported",
    rate.check_out_time ? `Checkout ${rate.check_out_time}` : "Checkout not reported",
  ] : missingPropertyDetail(rate)],
  beds: ["Beds per room", rate => roomRows(rate, room => {
    const choices = [...new Set((room.bed_configurations || []).map(option => option.beds_per_room).filter(Boolean))];
    return choices.length > 1 ? choices.join(" or ") + " beds" : room.beds_per_room ? `${room.beds_per_room}` : "unknown";
  })],
  location: ["Address and distance", rate => {
    const place = rate.property_location || {};
    const coords = place.latitude != null && place.longitude != null ? `${place.latitude}, ${place.longitude}` : null;
    return [place.address, place.display_location, place.distance_description, coords].filter(Boolean);
  }],
  transport: ["Transport and walking", rate => {
    const place = rate.property_location || {};
    const details = [
      place.public_transport_description, place.beach_distance_description, place.beach_walking_time,
      ...(rate.public_transport || []).map(placeDescription),
    ].filter(Boolean);
    return details.length ? details : missingPropertyDetail(rate, "area");
  }],
  nearby: ["Area info", rate => {
    const details = (rate.nearby_places || []).map(place => {
      const category = {attractions: "Attraction", dining: "Dining", airports: "Airport", nature: "Nature", beaches: "Beach"}[place.category];
      return `${category ? category + ": " : ""}${placeDescription(place)}`;
    });
    return details.length ? details : missingPropertyDetail(rate, "area");
  }],
  layout: ["Room layout", rate => roomRows(rate, room =>
    [["bedrooms", "bedrooms"], ["bathrooms", "bathrooms"], ["kitchens", "kitchens"], ["living_rooms", "living rooms"]]
      .filter(([key]) => room[key] != null).map(([key, label]) => `${room[key]} ${label}`).join(" · ")
  )],
  amenities: ["Amenities", rate => {
    const details = [
      ...(rate.property_amenities || []),
      ...roomRows(rate, room => room.air_conditioning == null ? null : room.air_conditioning ? "A/C" : "No A/C"),
    ];
    return details.length ? details : missingPropertyDetail(rate, "amenities");
  }],
  photos: ["Photo", rate => rate.photo_url && externalLink(rate.photo_url, "View photo ↗", "cf.bstatic.com")],
  discounts: ["Advertised discounts", rate => [
    ...(rate.discount_badges || []),
    ...(rate.discounts || []).map(deal => [deal.name, deal.amount == null ? null : money(deal.amount, rate.currency)].filter(Boolean).join(" · ")),
    rate.price_before_discount > rate.displayed_total ? `Before discounts ${price(rate, "price_before_discount")}` : null,
  ].filter(Boolean)],
};

const baseColumns = [
  ["Property", rate => [
    externalLink(rate.booking_url, rate.name, "www.booking.com"),
    [rate.city, rate.stars ? `${rate.stars} stars` : null, rate.review_score != null ? `${rate.review_score}/10` : null].filter(Boolean).join(" · "),
  ].filter(Boolean)],
  ["Stay total", rate => {
    const excluded = rate.known_excluded_charges_total;
    return [price(rate, "displayed_total"),
      excluded > 0 ? `+ ${price(rate, "known_excluded_charges_total")} reported fees`
        : rate.fees_status === "no_reported_exclusions" ? "No reported exclusions" : "Check taxes and fees"];
  }],
  ["Rooms offered", rate => [rate.offered_rooms ?? "Unknown",
    rate.room_match === "different" ? `Requested ${rate.requested_rooms}` : (rate.room_names || []).join(", ")].filter(value => value !== "")],
];

function setError(message = "") {
  $("hotel-error").textContent = message;
  $("hotel-error").hidden = !message;
}

async function request(endpoint, query) {
  const options = query === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content},
    body: JSON.stringify(query),
  };
  const response = await fetch("/api/hotels/" + endpoint, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "The hotel request failed.");
  return data;
}

function fillForm(settings) {
  for (const [name, value] of Object.entries(settings)) {
    const input = control(name);
    if (!input || value == null) continue;
    if (input.type === "checkbox") input.checked = value;
    else input.value = Array.isArray(value) ? value.join(name === "property_types" ? "," : ", ") : value;
  }
  $("hotel-advanced").open = settings.lookup_times || settings.exact_rooms
    || settings.property_types.length === 1 || settings.max_total_price != null || settings.min_review_score != null;
}

function query() {
  return {
    location: control("location").value,
    check_in: control("check_in").value,
    check_out: control("check_out").value,
    adults: control("adults").valueAsNumber,
    children: control("children").valueAsNumber,
    rooms: control("rooms").valueAsNumber,
    property_types: control("property_types").value,
    max_total_price: control("max_total_price").value ? control("max_total_price").valueAsNumber : null,
    min_review_score: control("min_review_score").value ? control("min_review_score").valueAsNumber : null,
    exact_rooms: control("exact_rooms").checked,
    lookup_times: control("lookup_times").checked,
  };
}

function selectedColumns() {
  return [...$("hotel-columns").querySelectorAll("input:checked")].map(input => input.value);
}

function addCell(row, tag, value) {
  const cell = node(tag);
  if (tag === "th") cell.scope = "row";
  const lines = Array.isArray(value) && value.length ? value : [Array.isArray(value) ? "Unknown" : value ?? "Unknown"];
  for (const [index, line] of lines.entries()) {
    const wrapper = node("span", undefined, index ? "subtext" : "hotel-cell-line");
    wrapper.append(line);
    cell.append(wrapper);
  }
  row.append(cell);
}

function renderTable() {
  if (!results?.rates.length) return;
  const selected = selectedColumns();
  const columns = [...baseColumns, ...selected.map(key => optionalColumns[key])];
  const header = node("thead");
  const headings = node("tr");
  for (const [label] of columns) {
    const th = node("th", label);
    th.scope = "col";
    headings.append(th);
  }
  header.append(headings);
  const body = node("tbody");
  for (const rate of results.rates) {
    const row = node("tr");
    columns.forEach(([, value], index) => addCell(row, index ? "td" : "th", value(rate)));
    body.append(row);
  }
  $("hotel-rates").replaceChildren(header, body);
  $("hotel-csv").href = "/api/hotels/export.csv?columns=" + encodeURIComponent(selected.join(",") || "none");
}

function renderResults(data) {
  results = data;
  const {query, rates, coverage, source_errors: errors} = data;
  $("hotel-results").hidden = false;
  $("hotel-downloads").hidden = !rates.length;
  $("hotel-comparison").hidden = !rates.length;
  const children = query.children_ages.length;
  const guests = `${query.adults} ${query.adults === 1 ? "adult" : "adults"}`
    + (children ? ` + ${children} ${children === 1 ? "child" : "children"}` : "");
  const ageNote = query.assumed_child_age == null ? "" : ` · Estimate uses age ${query.assumed_child_age} per child`;
  $("hotel-result-meta").textContent = `${query.location} · ${query.check_in} to ${query.check_out} · ${guests} · ${query.rooms} ${query.rooms === 1 ? "room" : "rooms"} · ${query.nights} ${query.nights === 1 ? "night" : "nights"}${ageNote}`;
  $("hotel-coverage").textContent = errors.length
    ? errors.map(error => error.message).join(" ")
    : rates.length
      ? `Showing ${rates.length} of ${data.matching_rate_count} matching properties from ${coverage.rows_fetched} results checked.${coverage.all_reported_rows_fetched ? "" : " Booking.com returned more results than were checked."}`
      : "No quotes met the search criteria.";
  $("hotel-coverage").hidden = false;
  const detailStates = rate => rate.property_detail_statuses || {
    times: {status: rate.property_times_status, error: rate.property_details_error},
  };
  const stopped = rates.find(rate => Object.values(detailStates(rate))
    .some(state => ["blocked", "rate_limited"].includes(state.status)));
  const detailsNotice = $("hotel-details-notice");
  detailsNotice.hidden = !stopped;
  if (stopped) {
    const [group] = Object.entries(detailStates(stopped))
      .find(([, state]) => ["blocked", "rate_limited"].includes(state.status));
    detailsNotice.replaceChildren(
      `Property detail lookup stopped. ${missingPropertyDetail(stopped, group)}. Earlier details and price quotes are retained. `,
      externalLink(stopped.property_details_source || stopped.property_times_source || stopped.booking_url,
        "Open the property page ↗", "www.booking.com")
    );
  }
  const best = $("hotel-best");
  best.hidden = !rates.length;
  if (rates.length) {
    const rate = rates[0];
    const info = node("div", undefined, "best-info");
    info.append(node("strong", rate.name), node("p", "Lowest displayed stay total found"));
    best.replaceChildren(node("span", price(rate, "displayed_total"), "best-price"), info);
  }
  renderTable();
}

async function showState(state) {
  const running = state.status === "running";
  $("hotel-fields").disabled = running;
  $("hotel-progress").hidden = !running;
  $("hotel-progress-message").textContent = state.message || "";
  if (running) {
    $("hotel-results").hidden = true;
    window.setTimeout(async () => {
      try {
        await showState(await request("state"));
      } catch (error) {
        setError(error.message);
        $("hotel-fields").disabled = false;
        $("hotel-progress").hidden = true;
      }
    }, 800);
  } else if (state.status === "done") {
    await request("result").then(renderResults);
  } else if (state.status === "error") {
    setError(state.message);
  }
}

function setupColumns() {
  let selected = defaultColumns;
  try {
    const stored = JSON.parse(localStorage.getItem("hotel-result-columns"));
    if (Array.isArray(stored)) selected = stored;
  } catch {
    // The results can still be configured when browser storage is unavailable.
  }
  for (const [key, [title]] of Object.entries(optionalColumns)) {
    const label = node("label");
    const input = node("input");
    input.type = "checkbox";
    input.value = key;
    input.checked = selected.includes(key);
    label.append(input, title);
    $("hotel-columns").append(label);
  }
  $("hotel-columns").addEventListener("change", () => {
    try {
      localStorage.setItem("hotel-result-columns", JSON.stringify(selectedColumns()));
    } catch {
      // Keeping the selection in this page is enough to update the results.
    }
    renderTable();
  });
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  setError();
  try {
    const values = query();
    $("hotel-fields").disabled = true;
    await showState(await request("search", values));
  } catch (error) {
    setError(error.message);
    $("hotel-fields").disabled = false;
  }
});

setupColumns();
request("state").then(state => {
  if (state.settings) fillForm(state.settings);
  return showState(state);
}).catch(error => {
  setError(error.message);
  $("hotel-fields").disabled = false;
});
