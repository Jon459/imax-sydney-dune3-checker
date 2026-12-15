#!/usr/bin/env python3
"""
Hourly Event Cinemas IMAX Sydney (cinemaId=96) monitor for Dune: Part Three.
Detects newly released timeslots and two adjacent Full Recliner seats in
K13-K19, L13-L19, or M13-M19, then sends silent ntfy.sh push notifications.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright

# --- Configuration ---
CINEMA_ID = "96"
MOVIE_PAGE_URL = f"https://www.eventcinemas.com.au/movie/dune-part-three#cinemas={CINEMA_ID}"
GET_SESSIONS_URL = f"https://www.eventcinemas.com.au/Cinemas/GetSessions?cinemaIds={CINEMA_ID}"
STATE_FILE = Path("state.json")
DEBUG_FILE = Path("debug_snapshot.json")
SYDNEY_TZ = ZoneInfo("Australia/Sydney")
CUTOFF_DATE = date(2027, 1, 31)

TARGET_ROWS = {"K", "L", "M"}
TARGET_SEAT_MIN = 13
TARGET_SEAT_MAX = 19

# Vista standard seat statuses: 0 = Empty/Available; 1 = Sold; 3 = Broken; 4 = Reserved; 5 = House
VISTA_AVAILABLE_STATUSES = {0, "0", "empty", "available", "open"}
# Vista SeatStyle values typically reserved for wheelchair/companion seats
EXCLUDED_SEAT_STYLES = {2, 3, "wheelchair", "companion", "accessible", "disabled"}

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-AU,en;q=0.9",
    "Referer": "https://www.eventcinemas.com.au/",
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
    old_norm = json.dumps(old_state, sort_keys=True)
    new_norm = json.dumps(new_state, sort_keys=True)
    if old_norm == new_norm:
        return False
    STATE_FILE.write_text(json.dumps(new_state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return True


def extract_sessions_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Parse Event Cinemas GetSessions JSON payload into normalized session dicts."""
    sessions: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return sessions

    data = payload.get("Data") if isinstance(payload.get("Data"), dict) else payload
    movies = data.get("Movies") or data.get("movies") or []

    for movie in movies:
        if not isinstance(movie, dict):
            continue
        title = str(movie.get("Name") or movie.get("Title") or movie.get("name") or "")
        if not is_target_movie(title):
            continue

        raw_sessions = movie.get("Sessions") or movie.get("sessions") or []
        for s in raw_sessions:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("Id") or s.get("SessionId") or s.get("id") or "").strip()
            start_raw = str(
                s.get("StartTime")
                or s.get("Showtime")
                or s.get("StartDateTime")
                or s.get("startTime")
                or ""
            ).strip()
            if not start_raw:
                continue

            dt_iso_date, time_label = parse_session_datetime(start_raw)
            seats_avail = s.get("SeatsAvailable")
            sold_out = bool(s.get("IsSoldOut") or s.get("SoldOut") or (seats_avail == 0))
            booking_url = build_booking_url(s, sid)

            if not sid:
                sid = f"{dt_iso_date}_{time_label}_{title}"

            sessions.append(
                {
                    "id": sid,
                    "title": title,
                    "date": dt_iso_date,
                    "time": time_label,
                    "start_raw": start_raw,
                    "seats_available": seats_avail,
                    "sold_out": sold_out,
                    "booking_url": booking_url,
                }
            )
    return sessions


def parse_session_datetime(raw: str) -> tuple[str, str]:
    """Convert ISO or Event Cinemas timestamp strings into (YYYY-MM-DD, HH:MM AM/PM)."""
    cleaned = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
        return dt.strftime("%Y-%m-%d"), dt.strftime("%I:%M %p").lstrip("0")
    except ValueError:
        pass
    m_date = re.search(r"(\d{4}-\d{2}-\d{2})", raw)
    m_time = re.search(r"(\d{1,2}:\d{2}(?:\s*[APap][Mm])?)", raw)
    return (
        m_date.group(1) if m_date else "Unknown-Date",
        m_time.group(1).upper() if m_time else raw,
    )


def build_booking_url(session_obj: dict[str, Any], sid: str) -> str:
    for key in ("BookingUrl", "TicketingUrl", "Url", "OrderUrl"):
        val = session_obj.get(key)
        if isinstance(val, str) and val.strip():
            if val.startswith("http"):
                return val.strip()
            return f"https://www.eventcinemas.com.au{val.strip()}"
    if sid:
        return f"https://www.eventcinemas.com.au/Ticketing/Order#sessionId={sid}&cinemaId={CINEMA_ID}"
    return MOVIE_PAGE_URL


def fetch_sessions_http(debug: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        resp = requests.get(GET_SESSIONS_URL, headers=HTTP_HEADERS, timeout=25)
        debug["http_get_sessions_status"] = resp.status_code
        if resp.status_code == 200:
            payload = resp.json()
            debug["http_get_sessions_keys"] = list(payload.keys()) if isinstance(payload, dict) else []
            return extract_sessions_from_payload(payload)
    except Exception as exc:
        debug["http_get_sessions_error"] = str(exc)
    return []


def fetch_sessions_playwright(page: Any, debug: dict[str, Any]) -> list[dict[str, Any]]:
    captured_payloads: list[dict[str, Any]] = []
    intercepted_urls: list[str] = []

    def on_response(resp: Any) -> None:
        url = resp.url
        if any(k in url.lower() for k in ("getsessions", "sessions", "movie")):
            ctype = resp.headers.get("content-type", "")
            if "json" in ctype.lower():
                intercepted_urls.append(f"{resp.status} {url}")
                try:
                    body = resp.json()
                    if isinstance(body, dict):
                        captured_payloads.append(body)
                except Exception:
                    pass

    page.on("response", on_response)
    try:
        resp = page.goto(MOVIE_PAGE_URL, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(3000)
        debug["movie_page_status"] = resp.status if resp else None
        debug["movie_page_title"] = page.title()
        debug["movie_page_intercepted_json"] = intercepted_urls[:20]
    except Exception as exc:
        debug["movie_page_error"] = str(exc)
    finally:
        page.remove_listener("response", on_response)

    all_sessions: list[dict[str, Any]] = []
    for payload in captured_payloads:
        all_sessions.extend(extract_sessions_from_payload(payload))

    # Deduplicate by session ID
    dedup: dict[str, dict[str, Any]] = {}
    for s in all_sessions:
        dedup[s["id"]] = s
    return list(dedup.values())


def is_full_recliner(area_desc: str, area_code: str, seat_obj: dict[str, Any]) -> bool:
    """Strictly verify Full Recliner classification and exclude wheelchair/companion seats."""
    style = seat_obj.get("SeatStyle")
    if isinstance(style, int) and style in EXCLUDED_SEAT_STYLES:
        return False

    combined_text = " ".join(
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

    if any(bad in combined_text for bad in ("wheelchair", "companion", "accessible", "disabled")):
        return False
    return "recliner" in combined_text


def parse_vista_seat_layout(payload: dict[str, Any]) -> tuple[list[str], bool]:
    """
    Parse Vista Connect SeatLayoutData structure.
    Returns (matching_pairs, found_layout_schema).
    """
    layout = payload.get("SeatLayoutData")
    if not isinstance(layout, dict):
        data = payload.get("Data")
        if isinstance(data, dict) and isinstance(data.get("SeatLayoutData"), dict):
            layout = data["SeatLayoutData"]
        elif "Areas" in payload:
            layout = payload
        else:
            return [], False

    areas = layout.get("Areas")
    if not isinstance(areas, list):
        return [], False

    # Build lookup of area category descriptions if provided at top level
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

    pairs: list[str] = []
    for (_, row_name), seats in sorted(eligible_by_row.items(), key=lambda kv: kv[0][1]):
        seats.sort(key=lambda x: x[0])
        for i in range(len(seats) - 1):
            num1, col1 = seats[i]
            num2, col2 = seats[i + 1]
            if num2 - num1 != 1:
                continue
            # Reject aisle gap when grid ColumnIndex is available
            if col1 is not None and col2 is not None and abs(col2 - col1) != 1:
                continue
            pairs.append(f"{row_name}{num1}+{row_name}{num2}")

    return sorted(set(pairs)), True


def inspect_session_seats(page: Any, session: dict[str, Any]) -> dict[str, Any]:
    """Visit session booking URL in Playwright, intercept seat-map JSON, and detect blocks."""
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
            blocked_reason = f"Anti-bot challenge detected ({page_title or 'challenge page'})"
    except Exception as exc:
        blocked_reason = f"Navigation error: {exc}"
    finally:
        page.remove_listener("response", on_response)

    for url, payload in captured_json:
        pairs, found_schema = parse_vista_seat_layout(payload)
        if found_schema:
            return {
                "status": "ok",
                "pairs": pairs,
                "source": url,
                "http_status": http_status,
            }

    return {
        "status": "blocked",
        "pairs": [],
        "reason": blocked_reason or "Seat-map JSON schema not intercepted (may require ticket selection step or anti-bot bypass)",
        "http_status": http_status,
        "page_title": page_title,
        "intercepted_urls": [u for u, _ in captured_json[:10]],
    }


def format_ntfy_message(
    now_syd: datetime,
    sessions: list[dict[str, Any]],
    new_session_ids: set[str],
    matches_by_sid: dict[str, list[str]],
    new_matches_by_sid: dict[str, list[str]],
    blocked_sessions: list[dict[str, Any]],
) -> tuple[str, str]:
    ts = now_syd.strftime("%H:%M %Z")

    if new_session_ids and new_matches_by_sid:
        title = f"NEW TIMESLOT + SEATS FOUND ({ts})"
    elif new_matches_by_sid:
        title = f"SEATS FOUND ({ts})"
    elif new_session_ids:
        title = f"NEW TIMESLOT ({ts})"
    elif blocked_sessions:
        title = f"SEAT MAP BLOCKED ({ts})"
    elif matches_by_sid:
        title = f"SEATS STILL OPEN ({ts})"
    else:
        title = f"No matches ({ts})"

    lines: list[str] = [f"IMAX Sydney — Dune: Part Three ({now_syd.strftime('%a %d %b %Y, %H:%M %Z')})"]

    if matches_by_sid:
        lines.append("")
        lines.append("MATCHING FULL RECLINER PAIRS (K/L/M 13-19):")
        for s in sorted(sessions, key=lambda x: (x["date"], x["time"])):
            pairs = matches_by_sid.get(s["id"])
            if not pairs:
                continue
            tag = " [NEW MATCH]" if s["id"] in new_matches_by_sid else ""
            lines.append(f"- {s['date']} {s['time']}: {', '.join(pairs)}{tag}")
            lines.append(f"  Book: {s['booking_url']}")

    if blocked_sessions:
        lines.append("")
        lines.append("SEAT MAP BLOCKED — MANUAL CHECK NEEDED:")
        for b in blocked_sessions[:8]:
            lines.append(f"- {b['date']} {b['time']} ({b['reason']})")
            lines.append(f"  Book: {b['booking_url']}")
        if len(blocked_sessions) > 8:
            lines.append(f"...and {len(blocked_sessions) - 8} more blocked sessions.")

    lines.append("")
    if not sessions:
        lines.append("ALL LISTED IMAX SYDNEY SESSIONS: None detected.")
    else:
        lines.append("ALL LISTED IMAX SYDNEY SESSIONS:")
        by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in sessions:
            by_date[s["date"]].append(s)
        for d in sorted(by_date.keys()):
            times = []
            for s in sorted(by_date[d], key=lambda x: x["time"]):
                marker = " [NEW]" if s["id"] in new_session_ids else ""
                sold = " (Sold Out)" if s.get("sold_out") else ""
                times.append(f"{s['time']}{marker}{sold}")
            lines.append(f"- {d}: {', '.join(times)}")

    body = "\n".join(lines)
    # Enforce ntfy 4096-byte payload limit safely
    if len(body.encode("utf-8")) > 3900:
        body = body[:3600] + "\n...\n(Truncated to fit ntfy limit; check GitHub Actions log.)"
    return title, body


def send_ntfy(topic: str, title: str, body: str, click_url: str) -> None:
    """Always send silent notifications using Priority: min (level 1)."""
    url = f"https://ntfy.sh/{topic.strip()}"
    headers = {
        "Title": title,
        "Priority": "min",
        "Tags": "clapper",
        "Click": click_url,
        "Content-Type": "text/plain; charset=utf-8",
    }
    resp = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=20)
    resp.raise_for_status()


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

    sessions = fetch_sessions_http(debug)

    matches_by_sid: dict[str, list[str]] = {}
    blocked_sessions: list[dict[str, Any]] = []
    seat_checks_debug: list[dict[str, Any]] = []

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
            sessions = fetch_sessions_playwright(page, debug)

        debug["sessions_found_count"] = len(sessions)

        for s in sorted(sessions, key=lambda x: (x["date"], x["time"])):
            if s.get("sold_out"):
                seat_checks_debug.append({"id": s["id"], "status": "skipped_sold_out"})
                continue
            res = inspect_session_seats(page, s)
            seat_checks_debug.append({"id": s["id"], **res})
            if res["status"] == "ok" and res["pairs"]:
                matches_by_sid[s["id"]] = res["pairs"]
            elif res["status"] == "blocked":
                blocked_sessions.append(
                    {
                        "id": s["id"],
                        "date": s["date"],
                        "time": s["time"],
                        "booking_url": s["booking_url"],
                        "reason": res.get("reason", "Blocked"),
                    }
                )

        browser.close()

    debug["seat_checks"] = seat_checks_debug
    DEBUG_FILE.write_text(json.dumps(debug, indent=2) + "\n", encoding="utf-8")

    known_sessions = old_state.get("known_sessions", {})
    known_matches = old_state.get("known_matches", {})

    current_sessions_map = {
        s["id"]: {
            "date": s["date"],
            "time": s["time"],
            "title": s["title"],
            "booking_url": s["booking_url"],
        }
        for s in sessions
    }

    new_session_ids = set(current_sessions_map.keys()) - set(known_sessions.keys())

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

    title, body = format_ntfy_message(
        now_syd=now_syd,
        sessions=sessions,
        new_session_ids=new_session_ids,
        matches_by_sid=matches_by_sid,
        new_matches_by_sid=new_matches_by_sid,
        blocked_sessions=blocked_sessions,
    )

    click_url = MOVIE_PAGE_URL
    if matches_by_sid:
        first_match_sid = next(iter(matches_by_sid))
        click_url = current_sessions_map.get(first_match_sid, {}).get("booking_url", MOVIE_PAGE_URL)

    send_ntfy(topic, title, body, click_url)
    print(f"Sent silent ntfy alert: {title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
