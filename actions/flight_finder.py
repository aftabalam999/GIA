#flight_finder.py
import base64
import re
import time
from datetime import datetime, timedelta

from core import outcome

_MONTH_MAP: dict[str, int] = {

    "january": 1, "february": 2, "march": 3,     "april": 4,
    "may": 5,     "june": 6,     "july": 7,       "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

# English fast-path only — Gemini (below) normalizes date expressions in ANY
# language to YYYY-MM-DD, so no other language needs to be hardcoded here.
_RELATIVE_MAP_KEYS = {
    "today",
    "tomorrow",
}


def _parse_date(raw: str) -> str:

    raw   = raw.strip()
    lower = raw.lower()
    today = datetime.now()

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return raw
    for fmt in ("%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass

    relative = {
        "today": today,
        "tomorrow": today + timedelta(days=1),
    }
    for key, val in relative.items():
        if key == lower:
            return val.strftime("%Y-%m-%d")

    try:
        from core import gemini
        result = gemini.text(
            f"Today is {today.strftime('%Y-%m-%d')}. "
            f"Convert this date expression to YYYY-MM-DD: '{raw}'. "
            f"Return ONLY the date string, nothing else.",
            tier=gemini.FAST,
        )
        found = re.search(r"\d{4}-\d{2}-\d{2}", result or "")
        if found:
            return found.group()
    except Exception as e:
        print(f"[FlightFinder] ⚠️ Gemini date parse failed: {e}")

    for month_name, month_num in _MONTH_MAP.items():
        if month_name in lower:
            day_match = re.search(r"\d{1,2}", raw)
            if day_match:
                day  = int(day_match.group())
                year = today.year if month_num >= today.month else today.year + 1
                return f"{year}-{month_num:02d}-{day:02d}"

    return ""                           # not understood: the user is asked

_CABIN_CODE: dict[str, str] = {
    "economy":  "1",
    "premium":  "2",
    "business": "3",
    "first":    "4",
}


def _airport(place: str) -> str:
    """The IATA code of a city or airport ("" when it cannot be worked out)."""
    place = place.strip()
    if re.fullmatch(r"[A-Z]{3}", place):
        return place
    try:
        from core import gemini
        said = gemini.text(
            f"IATA code of the main passenger airport for: {place!r}. If it is already an IATA code, "
            f"repeat it. Reply with the three letters only, or NONE if there is no such place.",
            tier=gemini.FAST) or ""
    except Exception as e:
        print(f"[FlightFinder] airport lookup failed: {e}")
        return ""
    said = said.strip().strip(".").upper()
    return said if re.fullmatch(r"[A-Z]{3}", said) else ""


def _varint(n: int) -> bytes:
    out = b""
    while True:
        n, low = n >> 7, n & 127
        out += bytes([low | (128 if n else 0)])
        if not n:
            return out


def _field(number: int, value) -> bytes:
    """One protobuf field: a number, or text / a nested message."""
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _build_google_flights_url(origin: str, destination: str, date: str, return_date: str | None = None,
                              passengers: int = 1, cabin: str = "economy") -> str:
    """The results page for exactly this trip. Google reads it from `tfs`, a small
    protobuf; the old address carried a fixed one (15 March 2025, one route), and
    the words in `q` are ignored."""
    def leg(a: str, b: str, day: str) -> bytes:
        return _field(3, _field(2, day) + _field(13, _field(2, a)) + _field(14, _field(2, b)))

    trip = leg(origin, destination, date)
    if return_date:
        trip += leg(destination, origin, return_date)
    trip += b"".join(_field(8, 1) for _ in range(passengers))
    trip += _field(9, _CABIN_CODE[cabin]) + _field(19, 1 if return_date else 2)
    return ("https://www.google.com/travel/flights/search?tfs="
            + base64.urlsafe_b64encode(trip).decode().rstrip("="))


def flight_finder(parameters: dict, player=None, speak=None) -> str:
    params = parameters or {}
    origin      = str(params.get("origin") or "").strip()
    destination = str(params.get("destination") or "").strip()
    date_raw    = str(params.get("date") or "").strip()
    return_raw  = str(params.get("return_date") or "").strip()
    cabin       = str(params.get("cabin") or "economy").strip().lower()
    try:
        passengers = max(1, min(9, int(params.get("passengers") or 1)))
    except (TypeError, ValueError):
        passengers = 1
    if cabin not in _CABIN_CODE:
        cabin = "economy"

    if not origin or not destination:
        return outcome.ask("flight_finder", "from where to where?")
    if not date_raw:
        return outcome.ask("flight_finder", "on which date?")

    days = []
    for raw in filter(None, (date_raw, return_raw)):
        day = _parse_date(raw)
        if not day or day < datetime.now().strftime("%Y-%m-%d"):
            return outcome.ask("flight_finder", "which date exactly? It must be today or later",
                               heard=raw)
        days.append(day)
    if len(days) == 2 and days[1] < days[0]:
        return outcome.ask("flight_finder", "the return is before the departure - which dates?",
                           departure=days[0], back=days[1])

    codes = [_airport(origin), _airport(destination)]
    if not all(codes):
        return outcome.ask("flight_finder", "which airport or bigger city?",
                           not_known=origin if not codes[0] else destination)

    url = _build_google_flights_url(*codes, days[0], days[1] if len(days) == 2 else None, passengers, cabin)
    if player:
        player.write_log(f"[FlightFinder] {codes[0]} -> {codes[1]} on {' / '.join(days)}")

    # Shown in the user's own browser: Google answers an automated one with an
    # "unusual traffic" page. The options are then read from the screen.
    from actions.browser_control import browser_control
    opened = browser_control({"action": "go_to", "url": url})
    if outcome.is_problem(opened) and "status=failed" in opened:
        return opened
    time.sleep(4)                       # the fares arrive after the page itself
    return outcome.unverified(
        "flight_finder", "the flights page for this trip was opened; its flights have not been read yet - "
        "read airline, times, stops and price from the screenshot, and state only what it shows",
        route=f"{codes[0]} to {codes[1]}", dates=" / ".join(days), passengers=passengers, cabin=cabin)


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "flight_finder",
    "description": "Finds flights: opens Google Flights for the trip in the user's browser, then you "
                   "read the options from the screenshot that comes back. Never ask for an airport "
                   "code; a city is enough.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "origin": {
                "type": "STRING",
                "description": "Departure city or airport code"
            },
            "destination": {
                "type": "STRING",
                "description": "Arrival city or airport code"
            },
            "date": {
                "type": "STRING",
                "description": "Departure date (any format)"
            },
            "return_date": {
                "type": "STRING",
                "description": "Return date for round trips"
            },
            "passengers": {
                "type": "INTEGER",
                "description": "Number of passengers (default: 1)"
            },
            "cabin": {
                "type": "STRING",
                "description": "economy | premium | business | first"
            }
        },
        "required": [
            "origin",
            "destination",
            "date"
        ]
    },
    "handler": flight_finder,
}
