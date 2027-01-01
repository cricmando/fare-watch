#!/usr/bin/env python3
"""
Scans one or more full months for a fixed-length round trip across multiple
departure airports (JFK, EWR, PHL) using SerpApi's Google Flights Calendar API,
looks up airline details for the Top N cheapest windows, saves calendar_latest.csv
and fares.csv, and emails alerts when thresholds are crossed.

Standard library only - no pip install needed.
"""

import argparse
import calendar
import csv
import json
import os
import smtplib
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path

# ------------------------------------------------------------------ config

DEFAULT_MONTH = os.environ.get("TRAVEL_MONTH", "2027-02,2027-03")
DEFAULT_DAYS = int(os.environ.get("TRIP_DAYS", "15"))
DEFAULT_AIRPORTS = os.environ.get("DEPARTURE_AIRPORTS", "JFK,EWR,PHL")
ARRIVAL_ID = os.environ.get("ARRIVAL_ID", "DEL").strip().upper()

TRAVEL_CLASS = os.environ.get("TRAVEL_CLASS", "3")  # 1 econ, 2 prem, 3 biz, 4 first
STOPS = os.environ.get("STOPS", "2")                # 0 any, 1 nonstop, 2 <=1 stop
CURRENCY = os.environ.get("CURRENCY", "USD")

TARGET = float(os.environ.get("TARGET_PRICE", "1500"))
CEILING = float(os.environ.get("CEILING_PRICE", "4000"))
DROP_ALERT = float(os.environ.get("DROP_ALERT", "250"))

# Tue/Thu/Sat schedule = 12-14 runs/mo x (3 calendar + 5 detail) = 96-112 searches/mo
DETAIL_TOP_N = int(os.environ.get("DETAIL_TOP_N", "5"))

HISTORY = Path(os.environ.get("HISTORY_FILE", "fares.csv"))
CALENDAR_OUT = Path(os.environ.get("CALENDAR_FILE", "calendar_latest.csv"))
TIMEOUT = 45

HISTORY_FIELDS = [
    "checked_on", "travel_month", "airport", "outbound_date", "return_date",
    "trip_days", "price", "airline", "flight_numbers", "duration_min", "verdict",
]
CALENDAR_FIELDS = [
    "checked_on", "airport", "outbound_date", "return_date",
    "price", "low_price", "airline",
]


# ----------------------------------------------------------------- helpers

def parse_month_range(month_spec: str) -> tuple[date, date]:
    """Accept 'YYYY-MM' or 'YYYY-MM,YYYY-MM' and return (start_date, end_date)."""
    parts = [p.strip() for p in month_spec.split(",") if p.strip()]
    if not parts:
        die("TRAVEL_MONTH is empty. Use YYYY-MM (e.g., 2027-02).")

    starts, ends = [], []
    for part in parts:
        try:
            year_s, month_s = part.split("-")
            year, month = int(year_s), int(month_s)
            last_day = calendar.monthrange(year, month)[1]
            starts.append(date(year, month, 1))
            ends.append(date(year, month, last_day))
        except Exception as e:  # noqa: BLE001
            die(f"Invalid month '{part}'. Use YYYY-MM (e.g., 2027-02). ({e})")

    today = date.today()
    start = max(min(starts), today)
    end = max(ends)
    if end < start:
        die(f"Month range '{month_spec}' is in the past.")
    if (end - start).days > 199:
        die("SerpApi calendar supports at most 200 days per query. Use 1-6 months.")
    return start, end


def serpapi_get(params: dict, fatal: bool = True) -> dict | None:
    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        die("SERPAPI_KEY is not set. Add it as a repository secret.")

    full_params = {**params, "api_key": key}
    url = "https://serpapi.com/search?" + urllib.parse.urlencode(full_params)
    req = urllib.request.Request(url, headers={"User-Agent": "fare-watch/2.2"})

    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace").strip()
        msg = f"SerpApi returned HTTP {e.code}: {detail[:500]}"
        if fatal:
            die(msg)
        print(f"Warning: {msg}", file=sys.stderr)
        return None
    except Exception as e:  # noqa: BLE001
        msg = f"Could not reach SerpApi: {e}"
        if fatal:
            die(msg)
        print(f"Warning: {msg}", file=sys.stderr)
        return None

    if data.get("error"):
        msg = f"SerpApi error: {data['error']}"
        if fatal:
            die(msg)
        print(f"Warning: {msg}", file=sys.stderr)
        return None
    return data


def fetch_calendar(airport: str, start: date, end: date, trip_days: int) -> list[dict]:
    """Fetch full-month prices for one departure airport in 1 API call."""
    data = serpapi_get({
        "engine": "google_flights_calendar",
        "departure_id": airport,
        "arrival_id": ARRIVAL_ID,
        "type": "1",
        "date_range_start": start.isoformat(),
        "date_range_end": end.isoformat(),
        "round_trip_days": str(trip_days),
        "travel_class": TRAVEL_CLASS,
        "stops": STOPS,
        "currency": CURRENCY,
        "hl": "en",
    }, fatal=True)

    rows = []
    for item in (data or {}).get("prices") or []:
        price = item.get("price")
        if not isinstance(price, (int, float)):
            continue
        rows.append({
            "airport": airport,
            "outbound_date": item.get("outbound_date", ""),
            "return_date": item.get("return_date", ""),
            "price": float(price),
            "low_price": bool(item.get("low_price", False)),
            "airline": "",
        })
    return rows


def fetch_flight_details(airport: str, outbound_date: str, return_date: str) -> dict:
    """Follow-up call to get carrier and flight numbers for a specific date pair."""
    data = serpapi_get({
        "engine": "google_flights",
        "departure_id": airport,
        "arrival_id": ARRIVAL_ID,
        "outbound_date": outbound_date,
        "return_date": return_date,
        "type": "1",
        "travel_class": TRAVEL_CLASS,
        "stops": STOPS,
        "currency": CURRENCY,
        "hl": "en",
    }, fatal=False)

    if not data:
        return {"airline": "", "flight_numbers": "", "duration_min": ""}

    options = (data.get("best_flights") or []) + (data.get("other_flights") or [])
    priced = [o for o in options if isinstance(o.get("price"), (int, float))]
    if not priced:
        return {"airline": "", "flight_numbers": "", "duration_min": ""}

    best = min(priced, key=lambda o: o["price"])
    legs = best.get("flights") or []
    airlines = dict.fromkeys(
        (l.get("airline") or "?").replace(",", "").strip() for l in legs
    )
    flight_nums = " ".join(
        (l.get("flight_number") or "?").replace(",", "").strip() for l in legs
    )
    return {
        "airline": " / ".join(airlines),
        "flight_numbers": flight_nums,
        "duration_min": best.get("total_duration", ""),
    }


# ------------------------------------------------------------------ storage

def read_history(month_spec: str) -> list[dict]:
    if not HISTORY.exists():
        return []
    rows = []
    with HISTORY.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("travel_month") != month_spec:
                continue
            try:
                row["price"] = float(row["price"])
                rows.append(row)
            except (TypeError, ValueError, KeyError):
                continue
    return rows


def append_history(row: dict) -> None:
    needs_header = (not HISTORY.exists()) or (HISTORY.stat().st_size == 0)
    with HISTORY.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        if needs_header:
            w.writeheader()
        w.writerow(row)


def write_calendar_snapshot(checked_on: str, entries: list[dict]) -> None:
    with CALENDAR_OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CALENDAR_FIELDS)
        w.writeheader()
        for e in sorted(entries, key=lambda x: (x["outbound_date"], x["airport"])):
            w.writerow({
                "checked_on": checked_on,
                "airport": e["airport"],
                "outbound_date": e["outbound_date"],
                "return_date": e["return_date"],
                "price": e["price"],
                "low_price": e["low_price"],
                "airline": e.get("airline", ""),
            })


# -------------------------------------------------------------------- email

def send(subject: str, body: str) -> None:
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ.get("SMTP_USER")
    pw = os.environ.get("SMTP_PASSWORD")
    to = os.environ.get("EMAIL_TO") or user

    if not (user and pw and to):
        print("Email not configured; printing instead.\n")
        print(subject, "\n", body, sep="")
        return

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg.set_content(body)

    try:
        if port == 587:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.ehlo()
                s.starttls()
                s.login(user, pw)
                s.send_message(msg)
        else:
            with smtplib.SMTP_SSL(host, port, timeout=30) as s:
                s.login(user, pw)
                s.send_message(msg)
        print(f"Alert sent to {to}")
    except Exception as e:  # noqa: BLE001
        print(f"Could not send mail: {e}", file=sys.stderr)
        print(subject, "\n", body, sep="")


def die(msg: str) -> None:
    print(msg, file=sys.stderr)
    send("Fare watch failed", msg)
    sys.exit(1)


# ------------------------------------------------------------------ display

def format_month_table(entries: list[dict], airports: list[str]) -> str:
    """Build a side-by-side daily price grid across airports with airline names."""
    by_date: dict[str, dict[str, float]] = {}
    air_map: dict[str, dict[str, str]] = {}
    ret_map: dict[str, str] = {}

    for e in entries:
        d = e["outbound_date"]
        by_date.setdefault(d, {})[e["airport"]] = e["price"]
        if e.get("airline"):
            air_map.setdefault(d, {})[e["airport"]] = e["airline"]
        ret_map[d] = e["return_date"]

    header = (
        f"{'Outbound':<12} {'Return':<12} "
        + " ".join(f"{a:>9}" for a in airports)
        + "  Airline"
    )
    lines = [header, "-" * (len(header) + 14)]
    for d in sorted(by_date):
        prices = " ".join(
            f"${by_date[d][a]:>8,.0f}" if a in by_date[d] else f"{'--':>9}"
            for a in airports
        )
        best_airport = min(by_date[d], key=lambda a: by_date[d][a])
        airline = air_map.get(d, {}).get(best_airport, "") or next(
            iter(air_map.get(d, {}).values()), "--"
        )
        lines.append(f"{d:<12} {ret_map[d]:<12} {prices}  {airline}")
    return "\n".join(lines)


# --------------------------------------------------------------------- main

def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-airport monthly fare watcher")
    parser.add_argument("--month", default=DEFAULT_MONTH, help="YYYY-MM or YYYY-MM,YYYY-MM")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="Round-trip length in days")
    parser.add_argument("--airports", default=DEFAULT_AIRPORTS, help="Comma-separated origins")
    args = parser.parse_args()

    airports = [a.strip().upper() for a in args.airports.split(",") if a.strip()]
    start, end = parse_month_range(args.month)

    all_entries: list[dict] = []
    for airport in airports:
        all_entries.extend(fetch_calendar(airport, start, end, args.days))

    if not all_entries:
        die(f"No fares returned for {','.join(airports)} -> {ARRIVAL_ID} ({args.month}).")

    # Look up carrier & flight numbers for the Top N cheapest windows
    ranked = sorted(all_entries, key=lambda x: x["price"])
    detail_cache: dict[tuple[str, str, str], dict] = {}
    for entry in ranked[: max(1, DETAIL_TOP_N)]:
        key = (entry["airport"], entry["outbound_date"], entry["return_date"])
        if key not in detail_cache:
            detail_cache[key] = fetch_flight_details(*key)
        entry["airline"] = detail_cache[key].get("airline", "")

    checked_on = date.today().isoformat()
    write_calendar_snapshot(checked_on, all_entries)

    grid = format_month_table(all_entries, airports)
    print(f"\nFull-month {args.days}-day Business fares ({args.month}) to {ARRIVAL_ID}:\n")
    print(grid)
    print()

    best = ranked[0]
    best_key = (best["airport"], best["outbound_date"], best["return_date"])
    details = detail_cache.get(best_key) or {"airline": "", "flight_numbers": "", "duration_min": ""}

    price = best["price"]
    if price <= TARGET:
        verdict = "BOOK"
    elif price <= CEILING:
        verdict = "HOLD"
    else:
        verdict = "WALK AWAY"

    history = read_history(args.month)
    prev_low = min((r["price"] for r in history), default=None)
    last = history[-1]["price"] if history else None

    append_history({
        "checked_on": checked_on,
        "travel_month": args.month,
        "airport": best["airport"],
        "outbound_date": best["outbound_date"],
        "return_date": best["return_date"],
        "trip_days": args.days,
        "price": price,
        "airline": details["airline"],
        "flight_numbers": details["flight_numbers"],
        "duration_min": details["duration_min"],
        "verdict": verdict,
    })

    print(
        f"Best {args.days}-day fare: {best['airport']}-{ARRIVAL_ID} "
        f"{best['outbound_date']} -> {best['return_date']}: ${price:,.0f} "
        f"({details['airline'] or 'carrier n/a'}) [{verdict}]"
    )

    reasons = []
    if price <= TARGET:
        reasons.append(f"at or below your ${TARGET:,.0f} target")
    if prev_low is not None and price < prev_low:
        reasons.append(f"new low under previous ${prev_low:,.0f}")
    if last is not None and (last - price) >= DROP_ALERT:
        reasons.append(f"down ${last - price:,.0f} since last check")

    if not reasons:
        print("No alert: nothing crossed a threshold.")
        return

    top5 = ranked[:5]
    top5_lines = [
        f"  {i}. {e['airport']}-{ARRIVAL_ID}  {e['outbound_date']} -> {e['return_date']}  "
        f"${e['price']:,.0f}  ({e['airline'] or 'carrier n/a'})"
        for i, e in enumerate(top5, 1)
    ]

    search_url = "https://www.google.com/travel/flights?q=" + urllib.parse.quote(
        f"Flights to {ARRIVAL_ID} from {best['airport']} "
        f"on {best['outbound_date']} through {best['return_date']} business class"
    )

    body = "\n".join([
        f"Best {args.days}-day Business fare ({args.month}): {best['airport']}-{ARRIVAL_ID}",
        f"Dates: {best['outbound_date']} to {best['return_date']}",
        f"Price: ${price:,.0f}  |  Verdict: {verdict}",
        f"Carrier: {details['airline'] or 'Check link'} ({details['flight_numbers'] or 'n/a'})",
        f"Why you're getting this: {'; '.join(reasons)}.",
        "",
        f"Top {len(top5)} cheapest {args.days}-day windows across {', '.join(airports)}:",
        *top5_lines,
        "",
        f"Open best search: {search_url}",
        "",
        f"Checked {datetime.now().strftime('%Y-%m-%d %H:%M')} UTC. "
        f"Full monthly grid saved in {CALENDAR_OUT.name}.",
    ])

    send(f"{best['airport']}-{ARRIVAL_ID} {args.month} {verdict}: ${price:,.0f}", body)


if __name__ == "__main__":
    main()
