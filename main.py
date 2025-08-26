"""
Travel Agent (YYC → HKG)

Features
- Finds cheapest Calgary → Hong Kong flights between Dec 20–30, 2025
- Prefers fewer stops and avoids US layovers when possible
- Finds cheapest long-stay hotels in Hong Kong for ~3 weeks
- Optional Mailjet email alerts

Usage
- Console only: python main.py
- Send email:    python main.py --send-email

Env vars
- SERPAPI_API_KEY (required)
- MAILJET_API_KEY, MAILJET_API_SECRET, ALERT_RECIPIENTS, ALERT_SENDER_EMAIL (for email)
- ALERT_SENDER_NAME (default "Travel Agent"), TRAVEL_ADULTS (default 1)
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import requests


# Ensure console uses UTF-8 where possible to avoid UnicodeEncodeError on Windows
try:
    # Python 3.7+: reconfigure stdout/stderr encoding to utf-8 with replace for errors
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    # best-effort; continue if unavailable
    pass


def _sanitize_text(val: Optional[Any]) -> str:
    """Return a UTF-8-safe string representation, replacing unencodable chars.

    Use this when printing to terminals that may not support all Unicode.
    """
    if val is None:
        return ""
    try:
        s = str(val)
    except Exception:
        s = repr(val)
    try:
        # Normalize to NFC to combine decomposed unicode sequences
        try:
            import unicodedata

            s = unicodedata.normalize("NFC", s)
        except Exception:
            pass
        return s.encode("utf-8", errors="replace").decode("utf-8")
    except Exception:
        return s


def _repair_mojibake(s: str) -> str:
    """Best-effort repair of mojibake where UTF-8 bytes were decoded as cp1252.

    Tries common re-encoding heuristics to restore readable Unicode.
    """
    if not s:
        return s
    try:
        # If string contains replacement sequences or strange combos, try re-encoding
        if any(ord(c) > 127 for c in s):
            # Try to treat string as if it was decoded with cp1252 from utf-8 bytes
            try:
                repaired = s.encode("cp1252", errors="replace").decode("utf-8", errors="replace")
                # If repair yields more ascii/printable chars, accept it
                if sum(1 for c in repaired if ord(c) > 127) >= sum(1 for c in s if ord(c) > 127):
                    return repaired
            except Exception:
                pass
    except Exception:
        pass
    return s


def _unique_preserve_order(seq: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for x in seq:
        if x is None:
            continue
        if x in seen:
            continue
        seen.add(x)
        out.append(x)
    return out

@dataclasses.dataclass
class FlightOption:
    price_total: Optional[float]
    currency: str
    airline_codes: List[str]
    num_stops: int
    layover_airports: List[str]
    booking_link: Optional[str]
    itinerary: List[Dict[str, Any]] = dataclasses.field(default_factory=list)

    def score(self) -> Tuple[int, float]:
        price = self.price_total if self.price_total is not None else float("inf")
        return (self.num_stops, price)


@dataclasses.dataclass
class HotelOption:
    name: str
    price_total: Optional[float]
    price_per_night: Optional[float]
    currency: str
    rating: Optional[float]
    reviews: Optional[int]
    booking_link: Optional[str]
    check_in: Optional[str] = None
    check_out: Optional[str] = None

    def score(self) -> Tuple[float, float]:
        total = self.price_total if self.price_total is not None else float("inf")
        per_night = self.price_per_night if self.price_per_night is not None else float("inf")
        return (total, per_night)


US_AIRPORT_CODES_COMMON = {
    "ATL", "BOS", "BWI", "CLT", "DCA", "DEN", "DFW", "DTW", "EWR", "FLL",
    "HNL", "IAD", "IAH", "JFK", "LAS", "LAX", "MCO", "MIA", "MSP", "ORD",
    "PDX", "PHL", "PHX", "SAN", "SEA", "SFO", "SJC", "SLC", "TPA",
}


def _parse_float(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        s = str(value).replace(",", "").strip()
        if s.startswith("$"):
            s = s[1:]
        return float(s)
    except Exception:
        return None


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except Exception:
        return default


def _money(amount: Optional[float], currency: str) -> str:
    if amount is None:
        return f"N/A {currency}"
    return f"{currency} {amount:,.0f}"


class SerpApiClient:
    BASE_URL = "https://serpapi.com/search.json"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def search(self, params: Dict[str, Any]) -> Dict[str, Any]:
        params = {"api_key": self.api_key, **params}
        r = requests.get(self.BASE_URL, params=params, timeout=30)
        r.raise_for_status()
        return r.json()


class Flights:
    def __init__(self, serp: SerpApiClient):
        self.serp = serp

    def find(self, origin: str, destination: str, start: dt.date, end: dt.date, avoid_us: bool = True) -> List[FlightOption]:
        options: List[FlightOption] = []
        d = start
        while d <= end:
            try:
                data = self.serp.search({
                    "engine": "google_flights",
                    "type": "2",
                    "hl": "en",
                    "gl": "ca",
                    "currency": "CAD",
                    "departure_id": origin,
                    "arrival_id": destination,
                    "outbound_date": d.isoformat(),
                })
                for r in data.get("best_flights") or data.get("other_flights") or []:
                    currency = data.get("search_metadata", {}).get("currency", "CAD")

                    # SerpAPI may return per-leg details under a `flights` key
                    legs = r.get("flights") or r.get("legs") or []
                    # Derive airlines list from legs (fallback to r-level fields)
                    airlines: List[str] = []
                    if isinstance(legs, list) and legs:
                        for leg in legs:
                            a = leg.get("airline") or leg.get("operating_airline") or leg.get("airline_name")
                            if a:
                                airlines.append(str(a))
                    if not airlines:
                        raw_airlines = r.get("airline") or r.get("airlines") or []
                        if isinstance(raw_airlines, (list, tuple)):
                            airlines = [str(x) for x in raw_airlines]
                        elif raw_airlines:
                            airlines = [str(raw_airlines)]

                    # Layovers: use arrival airport IDs of intermediate legs
                    layover_codes: List[str] = []
                    if isinstance(legs, list) and len(legs) > 1:
                        for leg in legs[:-1]:
                            arr = leg.get("arrival_airport") or {}
                            code = arr.get("id") or arr.get("iata") or arr.get("station_code") or arr.get("airport")
                            if code:
                                layover_codes.append(str(code))
                    else:
                        # fallback: try older fields
                        layovers = r.get("layovers") or []
                        if isinstance(layovers, list):
                            layover_codes = [lv.get("station_code") or lv.get("airport") or "" for lv in layovers if isinstance(lv, dict)]

                    # Price: prefer r-level price, else look for fare/total fields
                    price = _parse_float(r.get("price")) or _parse_float(r.get("total_price"))
                    if price is None and isinstance(r, dict):
                        # try nested fare/price fields on r
                        pobj = r.get("price") if isinstance(r.get("price"), dict) else None
                        if pobj:
                            price = _parse_float(pobj.get("extracted_lowest") or pobj.get("lowest"))

                    # If price still None, try to find a fare in legs (rare)
                    if price is None and isinstance(legs, list):
                        for leg in legs:
                            p = _parse_float(leg.get("price") or leg.get("fare") or (leg.get("total_price") if isinstance(leg.get("total_price"), (int, float, str)) else None))
                            if p:
                                price = p
                                break

                    # Debug: if key fields are missing, print a truncated raw response to stderr
                    if price is None or not airlines:
                        try:
                            snippet = json.dumps(r, ensure_ascii=False)[:1000]
                        except Exception:
                            snippet = str(r)[:1000]
                        print(f"[debug] flight raw for {d}: {snippet}", file=sys.stderr)

                    if avoid_us and any(code in US_AIRPORT_CODES_COMMON for code in layover_codes):
                        continue

                    num_stops = len([c for c in layover_codes if c]) if layover_codes else int(r.get("stops") or 0)
                    # Build itinerary entries from legs where available
                    itinerary: List[Dict[str, Any]] = []
                    if isinstance(legs, list) and legs:
                        for leg in legs:
                            dep = leg.get("departure_airport") or {}
                            arr = leg.get("arrival_airport") or {}
                            itinerary.append({
                                "dep_airport": dep.get("id") or dep.get("iata") or dep.get("station_code") or dep.get("airport"),
                                "dep_time": dep.get("time") or dep.get("date_time") or None,
                                "arr_airport": arr.get("id") or arr.get("iata") or arr.get("station_code") or arr.get("airport"),
                                "arr_time": arr.get("time") or arr.get("date_time") or None,
                                "airline": leg.get("airline") or leg.get("operating_airline") or leg.get("airline_name"),
                                "flight_number": leg.get("flight_number") or leg.get("number"),
                            })

                    options.append(FlightOption(
                        price_total=price,
                        currency=str(currency),
                        airline_codes=[str(a) for a in airlines],
                        num_stops=num_stops,
                        layover_airports=[c for c in layover_codes if c],
                        booking_link=r.get("link") or r.get("booking_link") or None,
                        itinerary=itinerary,
                    ))
            except Exception as e:
                print(f"[warn] Flights query failed for {d}: {e}", file=sys.stderr)
            d += dt.timedelta(days=1)
        # Sort and dedupe roughly by (stops, price)
        options.sort(key=lambda o: o.score())
        uniq: List[FlightOption] = []
        seen = set()
        for o in options:
            key = (o.num_stops, round(o.price_total or 0, 0), tuple(o.airline_codes))
            if key in seen:
                continue
            seen.add(key)
            uniq.append(o)
        return uniq


class Hotels:
    def __init__(self, serp: SerpApiClient):
        self.serp = serp

    def find(self, where: str, check_in: dt.date, nights: int, adults: int = 1) -> List[HotelOption]:
        check_out = check_in + dt.timedelta(days=nights)
        params = {
            "engine": "google_hotels",
            "q": where,
            "hl": "en",
            "gl": "ca",
            "currency": "CAD",
            "check_in_date": check_in.isoformat(),
            "check_out_date": check_out.isoformat(),
            "adults": adults,
            # "sort_by": "PRICE_LOW_TO_HIGH",
            "sort_by": 3,
        }
        try:
            data = self.serp.search(params)
        except Exception as e:
            # Include response body when available to help debug 400/4xx errors
            err_msg = str(e)
            resp_text = None
            try:
                resp = getattr(e, "response", None)
                if resp is not None:
                    resp_text = resp.text
            except Exception:
                resp_text = None
            if resp_text:
                err_msg = f"{err_msg} | response: {resp_text[:1000]}"
            print(f"[warn] Hotels query failed: {err_msg}", file=sys.stderr)
            return []
        items: List[HotelOption] = []
        for h in data.get("properties", []) or data.get("results", []):
            name = h.get("name") or h.get("title") or "Unknown"
            # Prefer extracted numeric fields from SerpAPI payload
            per = None
            total = None
            # total_rate.extracted_lowest and rate_per_night.extracted_lowest are present in logs
            tr = h.get("total_rate") or h.get("total") or h.get("price")
            if isinstance(tr, dict):
                total = _parse_float(tr.get("extracted_lowest") or tr.get("lowest") or tr.get("before_taxes_fees"))
            rr = h.get("rate_per_night") or h.get("rate")
            if isinstance(rr, dict):
                per = _parse_float(rr.get("extracted_lowest") or rr.get("lowest") or rr.get("before_taxes_fees"))
            # fallback to nested price keys
            if total is None:
                total = _parse_float(h.get("total_price")) or _parse_float(h.get("price", {}).get("lowest"))
            if per is None:
                per = _parse_float(h.get("rate_per_night")) or _parse_float(h.get("price", {}).get("extracted_lowest"))
            # Debug: if prices are missing, print truncated hotel raw entry to stderr
            if total is None and per is None:
                try:
                    snippet = json.dumps(h, ensure_ascii=False)[:1000]
                except Exception:
                    snippet = str(h)[:1000]
                print(f"[debug] hotel raw: {snippet}", file=sys.stderr)
            currency = data.get("search_metadata", {}).get("currency", "CAD")
            rating = _parse_float(h.get("rating"))
            reviews = int(_parse_float(h.get("reviews")) or 0)
            link = h.get("link") or h.get("hotel_link") or h.get("booking_link")
            # Capture check-in/check-out dates if the property provides them
            check_in_date = h.get("check_in_date") or h.get("check_in") or None
            check_out_date = h.get("check_out_date") or h.get("check_out") or None
            items.append(HotelOption(
                name=str(name),
                price_total=total,
                price_per_night=per,
                currency=str(currency),
                rating=float(rating) if rating else None,
                reviews=int(reviews) if reviews else None,
                booking_link=str(link) if link else None,
                check_in=check_in_date,
                check_out=check_out_date,
            ))
        return sorted(items, key=lambda x: x.score())


class Mailjet:
    BASE_URL = "https://api.mailjet.com/v3.1/send"

    def __init__(self, key: str, secret: str):
        self.key = key
        self.secret = secret

    def send(self, sender_email: str, sender_name: str, to: List[str], subject: str, html: str, text: str = "") -> None:
        payload = {
            "Messages": [{
                "From": {"Email": sender_email, "Name": sender_name},
                "To": [{"Email": r} for r in to],
                "Subject": subject,
                "TextPart": text,
                "HTMLPart": html,
            }]
        }
        r = requests.post(self.BASE_URL, auth=(self.key, self.secret), json=payload, timeout=30)
        r.raise_for_status()


def _print_report(flights: List[FlightOption], hotels: List[HotelOption]) -> None:
    print("\n=== Top Flight Options ===")
    for i, f in enumerate(flights[:5], 1):
        airlines = _unique_preserve_order([_sanitize_text(a) for a in f.airline_codes])
        layovers = _sanitize_text(','.join(f.layover_airports)) or '—'
        print(f"[{i}] { _money(f.price_total, f.currency) } | stops={f.num_stops} | layovers={layovers} | airlines={','.join(airlines) or '—'}")
        # Print itinerary per leg when available
        if f.itinerary:
            for leg in f.itinerary:
                dep = _sanitize_text(leg.get("dep_airport") or "?")
                dep_time = _sanitize_text(leg.get("dep_time") or "?")
                arr = _sanitize_text(leg.get("arr_airport") or "?")
                arr_time = _sanitize_text(leg.get("arr_time") or "?")
                airline = _sanitize_text(leg.get("airline") or "?")
                fn = _sanitize_text(leg.get("flight_number") or "")
                print(f"    {dep} {dep_time} -> {arr} {arr_time} | {airline} {fn}")
        if f.booking_link:
            print(f"    Book: {f.booking_link}")
    print("\n=== Top Long-Stay Hotels ===")
    for i, h in enumerate(hotels[:5], 1):
        name = _sanitize_text(h.name)
        # Try to repair mojibake like "ΓÇö" that occurs when utf-8 bytes were decoded
        # using a single-byte codec earlier in the pipeline.
        name = _repair_mojibake(name)
        rating = _sanitize_text(h.rating) if h.rating is not None else '—'
        dates = ""
        if h.check_in or h.check_out:
            dates = f" [{h.check_in or '?'} → {h.check_out or '?'}]"
        print(f"[{i}] {name}{dates} | total={ _money(h.price_total, h.currency) } | per-night={ _money(h.price_per_night, h.currency) } | rating={rating} ({h.reviews or 0})")
        if h.booking_link:
            print(f"    Book: {h.booking_link}")


def _build_email(flights: List[FlightOption], hotels: List[HotelOption]) -> Tuple[str, str]:
    def flights_rows() -> str:
        out = []
        for f in flights[:5]:
            link = f'<a href="{f.booking_link}">Book</a>' if f.booking_link else ""
            out.append(f"<tr><td>{_money(f.price_total, f.currency)}</td><td>{f.num_stops}</td><td>{', '.join(f.layover_airports) or '—'}</td><td>{', '.join(f.airline_codes) or '—'}</td><td>{link}</td></tr>")
        return "".join(out)

    def hotels_rows() -> str:
        out = []
        for h in hotels[:5]:
            link = f'<a href="{h.booking_link}">Book</a>' if h.booking_link else ""
            out.append(f"<tr><td>{h.name}</td><td>{_money(h.price_total, h.currency)}</td><td>{_money(h.price_per_night, h.currency)}</td><td>{h.rating or '—'}</td><td>{h.reviews or 0}</td><td>{link}</td></tr>")
        return "".join(out)

    html = f"""
    <html><body>
      <h2>YYC → HKG flight deals (Dec 20–30, 2025)</h2>
      <table border=1 cellspacing=0 cellpadding=6>
        <tr><th>Price</th><th>Stops</th><th>Layovers</th><th>Airlines</th><th>Link</th></tr>
        {flights_rows()}
      </table>
      <br/>
      <h2>Hong Kong long-stay hotels (~3 weeks)</h2>
      <table border=1 cellspacing=0 cellpadding=6>
        <tr><th>Name</th><th>Total</th><th>Per night</th><th>Rating</th><th>Reviews</th><th>Link</th></tr>
        {hotels_rows()}
      </table>
    </body></html>
    """
    text = ["YYC → HKG flight deals (Dec 20–30, 2025)", ""]
    for f in flights[:5]:
        text.append(f"- {_money(f.price_total, f.currency)} | stops={f.num_stops} | layovers={','.join(f.layover_airports) or '—'} | airlines={','.join(f.airline_codes) or '—'} | link={f.booking_link or ''}")
    text.extend(["", "Hong Kong long-stay hotels (~3 weeks)", ""])
    for h in hotels[:5]:
        text.append(f"- {h.name} | total={_money(h.price_total, h.currency)} | per-night={_money(h.price_per_night, h.currency)} | rating={h.rating or '—'} ({h.reviews or 0}) | link={h.booking_link or ''}")
    return html, "\n".join(text)


def run(send_email: bool) -> int:
    origin = "YYC"
    destination = "HKG"
    start = dt.date(2025, 12, 20)
    end = dt.date(2025, 12, 30)
    long_stay_nights = 21
    check_in = start + dt.timedelta(days=1)
    adults = _env_int("TRAVEL_ADULTS", 2)

    serp_key = os.getenv("SERPAPI_API_KEY", "").strip()
    if not serp_key:
        print("[error] SERPAPI_API_KEY is required.", file=sys.stderr)
        return 2

    serp = SerpApiClient(serp_key)
    flights = Flights(serp).find(origin, destination, start, end, avoid_us=True)
    hotels = Hotels(serp).find("Hong Kong", check_in, long_stay_nights, adults=adults)

    _print_report(flights, hotels)

    if send_email:
        key = os.getenv("MAILJET_API_KEY", "").strip()
        sec = os.getenv("MAILJET_API_SECRET", "").strip()
        to = [e.strip() for e in os.getenv("ALERT_RECIPIENTS", "").split(",") if e.strip()]
        sender = os.getenv("ALERT_SENDER_EMAIL", "").strip()
        name = os.getenv("ALERT_SENDER_NAME", "Travel Agent").strip()
        if not (key and sec and to and sender):
            print("[error] MAILJET_API_KEY/SECRET, ALERT_RECIPIENTS, ALERT_SENDER_EMAIL required for email.", file=sys.stderr)
            return 3
        html, text = _build_email(flights, hotels)
        try:
            Mailjet(key, sec).send(sender, name, to, f"YYC→HKG deals Dec 20–30, 2025 + {long_stay_nights}-night stay", html, text)
            print(f"Sent alert email to {len(to)} recipient(s).")
        except Exception as e:
            print(f"[error] Failed to send email: {e}", file=sys.stderr)
            return 4
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="YYC→HKG Travel Agent")
    p.add_argument("--send-email", action="store_true", help="Send results via Mailjet")
    args = p.parse_args()
    return run(args.send_email)


if __name__ == "__main__":
    sys.exit(main())
