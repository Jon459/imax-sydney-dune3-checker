#!/usr/bin/env python3
"""
Hourly Event Cinemas IMAX Sydney (cinemaId=96) monitor for Dune: Part Three.
Scans upcoming dates, checks Vista seat maps for K/L/M 13-19 Full Recliners,
and sends silent ntfy.sh notifications showing only newly identified sessions
(plus optional matching Full Recliner pair alerts).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright

# --- Configuration ---
CINEMA_ID = "96"
DAYS_AHEAD = 60
RELEASE_DATE = date(2026, 12, 16)
CUTOFF_DATE = date(2027, 1, 31)
GET_SESSIONS_BASE = "https://www.eventcinemas.com.au/Cinemas/GetSessions"
STATE_FILE = Path("state.json")
DEBUG_FILE = Path("debug_snapshot.json")
SYDNEY_TZ = ZoneInfo("Australia/Sydney")

# Notification behaviour toggles
SEND_HEARTBEAT_WHEN_NO_NEW = True   # Set False to skip alerts when nothing new is found
INCLUDE_SEAT_MATCHES = True         # Set False to hide K/L/M 13-19 seat-pair alerts

# Keep each chunk comfortably below ntfy's 4,096-byte inline message limit
MAX_NTFY_BYTES = 3600

TARGET_ROWS = {"K", "L", "M"}
TARGET_SEAT_MIN = 13
TARGET_SEAT_MAX = 19

# Vista standard seat statuses: 0 = Empty/Available; 1 = Sold; 3 = Broken; 4 = Reserved; 5 = House
VISTA_AVAILABLE_STATUSES = {0, "0", "empty", "available", "open"}
EXCLUDED_SEAT_STYLES = {2, 3, "wheelchair", "companion", "accessible", "disabled"}

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-AU,en;q=0.9",
    "Referer": "https://www.eventcinemas.com.au/cinema/imax-sydney",
    "X-Requested-With": "XMLHttpRequest",
}

BLOCK_MARKERS = (
    "just a moment",
    "access denied",
    "attention required",
    "verify you are human",
    "cf-browser-verification",
    "incapsula",
    "perimeterx",
    "captcha",
)


def is_target_movie(title: str) -> bool:
    """Match Dune: Part Three screenings; exclude Double Feature / Part Two reruns."""
    t = re.sub(r"\s+", " ", (title or "").lower()).strip()
    if not t or "dune" not in t:
        return False
    if any(excl in t for excl in ("double feature", "part two", "part 2", "marathon")):
        return False
    return any(inc in t for inc in ("part three", "part 3", "messiah"))


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "known_sessions": data.get("known_sessions", {}),
                    "known_matches": data.get("known_matches", {}),
                }
        except json.JSONDecodeError:
            pass
    return {"known_sessions": {}, "known_matches": {}}


def save_state_if_changed(old_state: dict[str, Any], new_state: dict[str, Any]) -> bool:
    if json.dumps(old_state, sort_keys=True) == json.dumps(new_state, sort_keys=True):
        return False
    STATE_FILE.write_text(json.dumps(new_state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return True


def parse_session_datetime(raw: str, fallback_date: str = "") -> tuple[str, str, str]:
    """Convert timestamp string into (YYYY-MM-DD, compact_12h_label, 24h_sort_key)."""
    cleaned = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
        label = dt.strftime("%I:%M%p").lstrip("0").lower()
        return dt.strftime("%Y-%m-%d"), label, dt.strftime("%H:%M")
    except ValueError:
        pass

    m_date = re.search(r"(\d{4}-\d{2}-\d{2})", raw)
    d_str = m_date.group(1) if m_date else (fallback_date or "Unknown-Date")

    m_time = re.search(r"(\d{1,2}):(\d{2})(?:\s*([APap][Mm]))?", raw)
    if m_time:
        hh = int(m_time.group(1))
        mm = int(m_time.group(2))
        ampm = (m_time.group(3) or "").lower()
        if ampm == "pm" and hh < 12:
            hh24 = hh + 12
        elif ampm == "am" and hh == 12:
            hh24 = 0
        else:
            hh24 = hh
        suffix = ampm if ampm else ("pm" if hh24 >= 12 else "am")
        hh12 = hh24 % 12 or 12
        return d_str, f"{hh12}:{mm:02d}{suffix}", f"{hh24:02d}:{mm:02d}"

    return d_str, raw, raw


def format_short_date(iso_date: str) -> str:
    """Convert '2026-12-16' -> 'Wed 16 Dec' for compact display."""
    try:
        dt = date.fromisoformat(iso_date)
        return dt.strftime("%a %d %b").replace(" 0", " ")
    except ValueError:
        return iso_date


def build_booking_url(session_obj: dict[str, Any], sid: str, date_str: str) -> str:
    for key in ("BookingUrl", "TicketingUrl", "Url", "OrderUrl", "BookingLink"):
        val = session_obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip() if val.startswith("http") else f"https://www.eventcinemas.com.au{val.strip()}"
    if sid:
        return f"https://www.eventcinemas.com.au/Ticketing/Order#sessionId={sid}&cinemaId={CINEMA_ID}"
    return f"https://www.eventcinemas.com.au/movie/dune-part-three#date={date_str}&cinemas={CINEMA_ID}"


def normalize_session(s: dict[str, Any], title: str, fallback_date: str) -> dict[str, Any] | None:
    sid = str(s.get("Id") or s.get("SessionId") or s.get("id") or "").strip()
    start_raw = str(
        s.get("StartTime")
        or s.get("Showtime")
        or s.get("StartDateTime")
        or s.get("SessionTime")
        or s.get("startTime")
        or s.get("Time")
        or ""
    ).strip()
    if not start_raw:
        return None

    dt_iso_date, time_label, sort_time = parse_session_datetime(start_raw, fallback_date=fallback_date)

    seats_avail = None
    for key in (
        "SeatsAvailable",
        "AvailableSeats",
        "SeatsLeft",
        "RemainingSeats",
        "NumberOfSeatsAvailable",
        "seatsAvailable",
    ):
        if s.get(key) is not None:
            seats_avail = s.get(key)
            break

    sold_out = bool(s.get("IsSoldOut") or s.get("SoldOut") or (seats_avail == 0))
    if not sid:
        sid = f"{dt_iso_date}_{sort_time}_{title}"

    return {
        "id": sid,
        "title": title,
        "date": dt_iso_date,
        "time": time_label,
        "sort_time": sort_time,
        "start_raw": start_raw,
        "seats_available": seats_avail,
        "sold_out": sold_out,
        "booking_url": build_booking_url(s, sid, dt_iso_date),
    }


def extract_sessions_from_payload(
    payload: Any, fallback_date: str = ""
) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse Event Cinemas GetSessions JSON across nested or flat layouts."""
    sessions: list[dict[str, Any]] = []
    seen_titles: list[str] = []
    if not isinstance(payload, dict):
        return sessions, seen_titles

    data = payload.get("Data") if isinstance(payload.get("Data"), dict) else payload
    movies = data.get("Movies") or data.get("movies") or []
    flat_sessions = data.get("Sessions") or data.get("sessions") or []
    cinemas = data.get("Cinemas") or data.get("cinemas") or []

    target_movie_ids: dict[str, str] = {}

    def process_movie_obj(movie: dict[str, Any]) -> None:
        title = str(
            movie.get("Name") or movie.get("Title") or movie.get("MovieName") or movie.get("name") or ""
        ).strip()
        if title:
            seen_titles.append(title)
        if not is_target_movie(title):
            return

        for id_key in ("Id", "MovieId", "FilmId", "Code", "id"):
            val = movie.get(id_key)
            if val is not None and str(val).strip():
                target_movie_ids[str(val).strip()] = title

        for s in movie.get("Sessions") or movie.get("sessions") or []:
            if isinstance(s, dict):
                norm = normalize_session(s, title, fallback_date)
                if norm:
                    sessions.append(norm)

        for nested_key in ("CinemaModels", "Cinemas", "cinemas", "CinemaSessions"):
            for cm in movie.get(nested_key) or []:
                if not isinstance(cm, dict):
                    continue
                for s in cm.get("Sessions") or cm.get("sessions") or []:
                    if isinstance(s, dict):
                        norm = normalize_session(s, title, fallback_date)
                        if norm:
                            sessions.append(norm)

    for movie in movies:
        if isinstance(movie, dict):
            process_movie_obj(movie)

    for cinema in cinemas:
        if isinstance(cinema, dict):
            for movie in cinema.get("Movies") or cinema.get("movies") or []:
                if isinstance(movie, dict):
                    process_movie_obj(movie)

    for s in flat_sessions:
        if not isinstance(s, dict):
            continue
        mid = str(s.get("MovieId") or s.get("FilmId") or s.get("movieId") or "").strip()
        title = target_movie_ids.get(mid) or str(s.get("MovieName") or s.get("Title") or "")
        if mid in target_movie_ids or is_target_movie(title):
            norm = normalize_session(s, title or "Dune: Part Three", fallback_date)
            if norm:
                sessions.append(norm)

    return sessions, seen_titles


def fetch_sessions_http(start_date: date, debug: dict[str, Any]) -> list[dict[str, Any]]:
    dedup: dict[str, dict[str, Any]] = {}
    http_trace: list[dict[str, Any]] = []
    all_titles: set[str] = set()
    saved_sample = False

    req_session = requests.Session()
    req_session.headers.update(HTTP_HEADERS)

    for offset in range(DAYS_AHEAD):
        d_str = (start_date + timedelta(days=offset)).isoformat()
        url = f"{GET_SESSIONS_BASE}?cinemaIds={CINEMA_ID}&date={d_str}"
        try:
            resp = req_session.get(url, timeout=20)
            entry: dict[str, Any] = {"date": d_str, "status": resp.status_code}
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                    found, titles = extract_sessions_from_payload(payload, fallback_date=d_str)
                    all_titles.update(titles)
                    for s in found:
                        dedup[s["id"]] = s
                    entry["matched_sessions"] = len(found)

                    if not saved_sample and (d_str == RELEASE_DATE.isoformat() or offset == 1):
                        saved_sample = True
                        if isinstance(payload, dict):
                            data_obj = payload.get("Data")
                            debug["sample_date"] = d_str
                            debug["sample_data_keys"] = (
                                list(data_obj.keys()) if isinstance(data_obj, dict) else type(data_obj).__name__
                            )
                            debug["sample_raw_preview"] = json.dumps(payload)[:2500]
                except ValueError:
                    entry["non_json_preview"] = resp.text[:200]
            else:
                entry["body_preview"] = resp.text[:200]
                http_trace.append(entry)
                if resp.status_code in (403, 429):
                    break
                continue
            http_trace.append(entry)
        except Exception as exc:
            http_trace.append({"date": d_str, "error": str(exc)})
            break
        time.sleep(0.2)

    debug["http_dates_checked"] = http_trace
    debug["http_all_movie_titles_seen"] = sorted(all_titles)[:40]
    return list(dedup.values())


def fetch_sessions_playwright(page: Any, start_date: date, debug: dict[str, Any]) -> list[dict[str, Any]]:
    captured_payloads: list[tuple[str, dict[str, Any]]] = []
    intercepted_urls: list[str] = []

    def on_response(resp: Any) -> None:
        url = resp.url
        ctype = resp.headers.get("content-type", "").lower()
        if "json" in ctype and any(k in url.lower() for k in ("getsessions", "sessions", "movie", "cinema")):
            intercepted_urls.append(f"{resp.status} {url}")
            try:
                body = resp.json()
                if isinstance(body, dict):
                    captured_payloads.append((url, body))
            except Exception:
                pass

    page.on("response", on_response)
    target_date_str = max(start_date, RELEASE_DATE).isoformat()
    movie_url = f"https://www.eventcinemas.com.au/movie/dune-part-three#date={target_date_str}&cinemas={CINEMA_ID}"

    try:
        resp = page.goto(movie_url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(4000)
        debug["movie_page_url"] = movie_url
        debug["movie_page_status"] = resp.status if resp else None
        debug["movie_page_title"] = page.title()
        debug["movie_page_intercepted_json"] = intercepted_urls[:25]
    except Exception as exc:
        debug["movie_page_error"] = str(exc)
    finally:
        page.remove_listener("response", on_response)

    dedup: dict[str, dict[str, Any]] = {}
    pw_titles: set[str] = set()
    for idx, (_, payload) in enumerate(captured_payloads):
        if idx == 0 and "playwright_raw_preview" not in debug:
            debug["playwright_raw_preview"] = json.dumps(payload)[:2500]
        found, titles = extract_sessions_from_payload(payload, fallback_date=target_date_str)
        pw_titles.update(titles)
        for s in found:
            dedup[s["id"]] = s

    debug["playwright_movie_titles_seen"] = sorted(pw_titles)[:40]
    return list(dedup.values())


def is_full_recliner(area_desc: str, area_code: str, seat_obj: dict[str, Any]) -> bool:
    style = seat_obj.get("SeatStyle")
    if isinstance(style, int) and style in EXCLUDED_SEAT_STYLES:
        return False
    combined = " ".join(
        str(x or "")
        for x in (
            area_desc,
            area_code,
            style,
            seat_obj.get("SeatType"),
            seat_obj.get("Description"),
            seat_obj.get("Label"),
        )
    ).lower()
    if any(bad in combined for bad in ("wheelchair", "companion", "accessible", "disabled")):
        return False
    return "recliner" in combined


def parse_vista_seat_layout(payload: dict[str, Any]) -> tuple[list[str], list[str], bool]:
    layout = payload.get("SeatLayoutData")
    if not isinstance(layout, dict):
        data = payload.get("Data")
        if isinstance(data, dict) and isinstance(data.get("SeatLayoutData"), dict):
            layout = data["SeatLayoutData"]
        elif "Areas" in payload:
            layout = payload
        else:
            return [], [], False

    areas = layout.get("Areas")
    if not isinstance(areas, list):
        return [], [], False

    area_cat_map: dict[str, str] = {}
    for cat in payload.get("AreaCategories") or layout.get("AreaCategories") or []:
        if isinstance(cat, dict):
            code = str(cat.get("AreaCategoryCode") or cat.get("Code") or "")
            desc = str(cat.get("Description") or cat.get("Name") or "")
            if code:
                area_cat_map[code] = desc

    eligible_by_row: dict[tuple[Any, str], list[tuple[int, int | None]]] = defaultdict(list)

    for area in areas:
        if not isinstance(area, dict):
            continue
        area_num = area.get("Number", 0)
        area_code = str(area.get("AreaCategoryCode") or "")
        area_desc = str(area.get("Description") or area_cat_map.get(area_code, ""))

        for row in area.get("Rows") or []:
            if not isinstance(row, dict):
                continue
            row_name = str(row.get("PhysicalName") or row.get("Name") or "").strip().upper()
            if row_name not in TARGET_ROWS:
                continue

            for seat in row.get("Seats") or []:
                if not isinstance(seat, dict):
                    continue
                seat_id_raw = str(seat.get("Id") or seat.get("SeatNumber") or "").strip()
                m_num = re.fullmatch(r"[A-Za-z]?(\d+)", seat_id_raw)
                if not m_num:
                    continue
                seat_num = int(m_num.group(1))
                if not (TARGET_SEAT_MIN <= seat_num <= TARGET_SEAT_MAX):
                    continue

                status = seat.get("Status")
                status_norm = status.lower() if isinstance(status, str) else status
                if status_norm not in VISTA_AVAILABLE_STATUSES:
                    continue

                if not is_full_recliner(area_desc, area_code, seat):
                    continue

                pos = seat.get("Position") if isinstance(seat.get("Position"), dict) else {}
                col_idx = pos.get("ColumnIndex")
                col_int = int(col_idx) if isinstance(col_idx, int) else None
                eligible_by_row[(area_num, row_name)].append((seat_num, col_int))

    open_seat_ids: list[str] = []
    pairs: list[str] = []

    for (_, row_name), seats in sorted(eligible_by_row.items(), key=lambda kv: kv[0][1]):
        seats.sort(key=lambda x: x[0])
        for num, _ in seats:
            open_seat_ids.append(f"{row_name}{num}")
        for i in range(len(seats) - 1):
            num1, col1 = seats[i]
            num2, col2 = seats[i + 1]
            if num2 - num1 != 1:
                continue
            if col1 is not None and col2 is not None and abs(col2 - col1) != 1:
                continue
            pairs.append(f"{row_name}{num1}+{row_name}{num2}")

    return sorted(set(open_seat_ids)), sorted(set(pairs)), True


def inspect_session_seats(page: Any, session: dict[str, Any]) -> dict[str, Any]:
    captured_json: list[tuple[str, dict[str, Any]]] = []
    http_status: int | None = None

    def on_response(resp: Any) -> None:
        url_l = resp.url.lower()
        ctype = resp.headers.get("content-type", "").lower()
        if "json" in ctype and any(
            tok in url_l for tok in ("seat", "plan", "layout", "order", "session", "ticket")
        ):
            try:
                body = resp.json()
                if isinstance(body, dict):
                    captured_json.append((resp.url, body))
            except Exception:
                pass

    page.on("response", on_response)
    blocked_reason: str | None = None
    page_title = ""

    try:
        resp = page.goto(session["booking_url"], wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(3500)
        http_status = resp.status if resp else None
        page_title = page.title() or ""
        body_text = (page.inner_text("body") or "")[:2000].lower()

        if http_status in (403, 429, 503):
            blocked_reason = f"HTTP {http_status}"
        elif any(marker in page_title.lower() or marker in body_text for marker in BLOCK_MARKERS):
            blocked_reason = f"Anti-bot challenge ({page_title or 'challenge page'})"
    except Exception as exc:
        blocked_reason = f"Navigation error: {exc}"
    finally:
        page.remove_listener("response", on_response)

    for url, payload in captured_json:
        open_seats, pairs, found_schema = parse_vista_seat_layout(payload)
        if found_schema:
            return {
                "status": "ok",
                "open_target_seats": open_seats,
                "pairs": pairs,
                "source": url,
                "http_status": http_status,
            }

    return {
        "status": "blocked",
        "open_target_seats": [],
        "pairs": [],
        "reason": blocked_reason or "Seat-map JSON not intercepted (may need ticket selection step)",
        "http_status": http_status,
        "page_title": page_title,
        "intercepted_urls": [u for u, _ in captured_json[:10]],
    }


def split_into_ntfy_chunks(lines: list[str], max_bytes: int = MAX_NTFY_BYTES) -> list[str]:
    """Split lines into UTF-8 byte-bounded chunks without dropping or truncating content."""
    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0

    for line in lines:
        line_bytes = len((line + "\n").encode("utf-8"))
        if line_bytes > max_bytes:
            if current:
                chunks.append("\n".join(current))
                current, current_bytes = [], 0
            encoded = line.encode("utf-8")
            for start in range(0, len(encoded), max_bytes):
                chunks.append(encoded[start : start + max_bytes].decode("utf-8", errors="ignore"))
            continue

        if current and current_bytes + line_bytes > max_bytes:
            chunks.append("\n".join(current))
            current = [line]
            current_bytes = line_bytes
        else:
            current.append(line)
            current_bytes += line_bytes

    if current:
        chunks.append("\n".join(current))
    return chunks or ["(Empty report)"]


def format_ntfy_chunks(
    now_syd: datetime,
    sessions: list[dict[str, Any]],
    new_session_ids: set[str],
    seat_results: dict[str, dict[str, Any]],
    new_matches_by_sid: dict[str, list[str]],
) -> tuple[str, list[str]]:
    ts = now_syd.strftime("%H:%M %Z")
    new_sessions = sorted(
        [s for s in sessions if s["id"] in new_session_ids],
        key=lambda x: (x["date"], x["sort_time"]),
    )
    matches_by_sid = (
        {sid: r["pairs"] for sid, r in seat_results.items() if r.get("pairs")}
        if INCLUDE_SEAT_MATCHES
        else {}
    )
    active_new_matches = new_matches_by_sid if INCLUDE_SEAT_MATCHES else {}

    if new_sessions and active_new_matches:
        title = f"NEW SESSIONS ({len(new_sessions)}) + SEATS ({ts})"
    elif new_sessions:
        title = f"NEW SESSIONS ({len(new_sessions)}) ({ts})"
    elif active_new_matches:
        title = f"SEATS FOUND ({ts})"
    elif matches_by_sid:
        title = f"SEATS STILL OPEN ({ts})"
    else:
        title = f"No new sessions ({ts})"

    lines: list[str] = [
        f"IMAX Sydney — Dune: Part Three ({now_syd.strftime('%a %d %b, %H:%M %Z')})"
    ]

    if new_sessions:
        lines.append("")
        lines.append(f"NEW SESSIONS IDENTIFIED ({len(new_sessions)}):")
        by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in new_sessions:
            by_date[s["date"]].append(s)

        for d in sorted(by_date.keys()):
            lines.append(f"{format_short_date(d)}:")
            for s in by_date[d]:
                sa = s.get("seats_available")
                cnt = "SOLD OUT" if s.get("sold_out") else (f"{sa} left" if sa is not None else "? left")
                r = seat_results.get(s["id"], {})
                open_ids = r.get("open_target_seats") or []
                seat_tag = f" | Open K/L/M 13-19: {', '.join(open_ids)}" if open_ids else ""
                lines.append(f"  - {s['time']} ({cnt}){seat_tag}")
                lines.append(f"    {s['booking_url']}")
    else:
        lines.append("")
        if sessions:
            lines.append(f"No new sessions identified. (Tracking {len(sessions)} existing sessions.)")
        else:
            lines.append("No new sessions identified. (0 sessions currently detected.)")

    if matches_by_sid:
        lines.append("")
        lines.append("MATCHING FULL RECLINER PAIRS (K/L/M 13-19):")
        for s in sorted(sessions, key=lambda x: (x["date"], x["sort_time"])):
            pairs = matches_by_sid.get(s["id"])
            if not pairs:
                continue
            tag = " *NEW*" if s["id"] in active_new_matches else ""
            lines.append(f"- {format_short_date(s['date'])} {s['time']}: {', '.join(pairs)}{tag}")
            lines.append(f"  {s['booking_url']}")

    return title, split_into_ntfy_chunks(lines)


def send_ntfy_chunks(topic: str, base_title: str, chunks: list[str], click_url: str) -> None:
    """Always send silent notifications using Priority: min (level 1)."""
    url = f"https://ntfy.sh/{topic.strip()}"
    total = len(chunks)
    for idx, body in enumerate(chunks, start=1):
        title = f"{base_title} [{idx}/{total}]" if total > 1 else base_title
        headers = {
            "Title": title,
            "Priority": "default",
            "Tags": "clapper",
            "Click": click_url,
            "Content-Type": "text/plain; charset=utf-8",
        }
        resp = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=20)
        resp.raise_for_status()
        if idx < total:
            time.sleep(1.0)


def main() -> int:
    now_syd = datetime.now(SYDNEY_TZ)
    if now_syd.date() > CUTOFF_DATE:
        print(f"Past cutoff date ({CUTOFF_DATE}); exiting cleanly.")
        return 0

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("ERROR: NTFY_TOPIC environment variable is not set.", file=sys.stderr)
        return 1

    old_state = load_state()
    debug: dict[str, Any] = {
        "run_sydney_time": now_syd.isoformat(),
        "cinema_id": CINEMA_ID,
    }

    sessions = fetch_sessions_http(now_syd.date(), debug)
    seat_results: dict[str, dict[str, Any]] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=HTTP_HEADERS["User-Agent"],
            locale="en-AU",
            timezone_id="Australia/Sydney",
            viewport={"width": 1366, "height": 900},
        )
        page = context.new_page()

        if not sessions:
            sessions = fetch_sessions_playwright(page, now_syd.date(), debug)

        debug["sessions_found_count"] = len(sessions)

        for s in sorted(sessions, key=lambda x: (x["date"], x["sort_time"])):
            if s.get("sold_out"):
                seat_results[s["id"]] = {"status": "skipped_sold_out", "open_target_seats": [], "pairs": []}
                continue
            seat_results[s["id"]] = inspect_session_seats(page, s)

        browser.close()

    debug["seat_checks"] = seat_results
    DEBUG_FILE.write_text(json.dumps(debug, indent=2) + "\n", encoding="utf-8")

    known_sessions = old_state.get("known_sessions", {})
    known_matches = old_state.get("known_matches", {})

    current_sessions_map = {
        s["id"]: {
            "date": s["date"],
            "time": s["time"],
            "title": s["title"],
            "seats_available": s.get("seats_available"),
            "booking_url": s["booking_url"],
        }
        for s in sessions
    }

    new_session_ids = set(current_sessions_map.keys()) - set(known_sessions.keys())

    matches_by_sid = {sid: r["pairs"] for sid, r in seat_results.items() if r.get("pairs")}
    new_matches_by_sid: dict[str, list[str]] = {}
    for sid, pairs in matches_by_sid.items():
        prev_pairs = set(known_matches.get(sid, []))
        diff_pairs = [pair for pair in pairs if pair not in prev_pairs]
        if diff_pairs:
            new_matches_by_sid[sid] = diff_pairs

    new_state = {
        "known_sessions": {**known_sessions, **current_sessions_map},
        "known_matches": matches_by_sid,
    }
    state_changed = save_state_if_changed(old_state, new_state)
    print(f"Sessions: {len(sessions)} | New: {len(new_session_ids)} | State changed: {state_changed}")

    has_actionable_seat_match = INCLUDE_SEAT_MATCHES and bool(new_matches_by_sid)
    if not SEND_HEARTBEAT_WHEN_NO_NEW and not new_session_ids and not has_actionable_seat_match:
        print("No new sessions or matches; skipping notification per SEND_HEARTBEAT_WHEN_NO_NEW=False.")
        return 0

    title, chunks = format_ntfy_chunks(
        now_syd=now_syd,
        sessions=sessions,
        new_session_ids=new_session_ids,
        seat_results=seat_results,
        new_matches_by_sid=new_matches_by_sid,
    )

    default_url = f"https://www.eventcinemas.com.au/movie/dune-part-three#date={max(now_syd.date(), RELEASE_DATE).isoformat()}&cinemas={CINEMA_ID}"
    click_url = default_url
    if new_session_ids:
        first_new = sorted(
            [s for s in sessions if s["id"] in new_session_ids],
            key=lambda x: (x["date"], x["sort_time"]),
        )[0]
        click_url = first_new.get("booking_url", default_url)
    elif INCLUDE_SEAT_MATCHES and matches_by_sid:
        first_match_sid = next(iter(matches_by_sid))
        click_url = current_sessions_map.get(first_match_sid, {}).get("booking_url", default_url)

    send_ntfy_chunks(topic, title, chunks, click_url)
    print(f"Sent {len(chunks)} silent ntfy chunk(s): {title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
