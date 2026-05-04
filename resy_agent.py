#!/usr/bin/env python3
"""
Resy booking agent — polls for availability and books the next open slot.

Preferred auth (bypasses bot detection):
  RESY_AUTH_TOKEN   token copied from browser DevTools (see below)

  How to get your token:
    1. Log in at resy.com in Chrome
    2. DevTools → Network tab → filter by "api.resy.com"
    3. Click any request → Request Headers → copy "x-resy-auth-token"
    4. export RESY_AUTH_TOKEN='<paste here>'

Fallback auth (may be blocked by Resy):
  RESY_EMAIL      your Resy account email
  RESY_PASSWORD   your Resy account password

Optional env vars (defaults target Bungalow NY, 3 guests, 2026-05-08):
  RESY_VENUE_URL_SLUG   default: bungalow-ny
  RESY_VENUE_LOCATION   default: new-york-ny
  RESY_DATE             default: 2026-05-08
  RESY_PARTY_SIZE       default: 3
  RESY_POLL_INTERVAL    seconds between polls, default: 30
"""

import os
import sys
import time
import logging
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

RESY_API_KEY = "VbWk7s3L4KiK5fzlO7JD3Q5EYolJI7n5"
BASE_URL = "https://api.resy.com"

# Shared session so cookies persist across every request (required by Resy's
# bot detection — a cold POST to /3/auth/password returns 419 without them).
SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://resy.com",
        "Referer": "https://resy.com/",
    }
)


def _api_headers(auth_token: str | None = None) -> dict:
    h = {
        "Authorization": f'ResyAPI api_key="{RESY_API_KEY}"',
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if auth_token:
        h["X-Resy-Auth-Token"] = auth_token
        h["X-Resy-Universal-Auth"] = auth_token
    return h


def warm_up_session() -> None:
    """Hit resy.com so the session acquires cookies before we try to log in."""
    log.info("Warming up session cookies …")
    try:
        SESSION.get("https://resy.com", timeout=15)
    except requests.RequestException as exc:
        log.warning("Session warm-up request failed (non-fatal): %s", exc)


def login(email: str, password: str) -> tuple[str, str | None]:
    """Authenticate and return (auth_token, payment_method_id)."""
    log.info("Logging in as %s …", email)
    resp = SESSION.post(
        f"{BASE_URL}/3/auth/password",
        data={"email": email, "password": password},
        headers=_api_headers(),
        timeout=15,
    )
    if resp.status_code in (419, 422):
        log.error("Login failed (HTTP %s) — check RESY_EMAIL and RESY_PASSWORD.", resp.status_code)
        log.error("Response: %s", resp.text[:400])
        sys.exit(1)
    resp.raise_for_status()
    data = resp.json()
    token = data.get("token") or data.get("auth_token")
    if not token:
        raise RuntimeError(f"No token in auth response: {data}")
    payment_method_id = (
        data.get("payment_method_id")
        or (data.get("payment_method") or {}).get("id")
    )
    log.info("Logged in successfully. payment_method_id=%s", payment_method_id)
    return token, str(payment_method_id) if payment_method_id else None


def get_venue_id(url_slug: str, location: str, auth_token: str) -> int:
    log.info("Fetching venue ID for '%s' …", url_slug)
    resp = SESSION.get(
        f"{BASE_URL}/3/venue",
        params={"url_slug": url_slug, "location": location},
        headers=_api_headers(auth_token),
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    venue_id = data["id"]["resy"]
    log.info("Resolved venue_id=%s  (%s)", venue_id, data.get("name", url_slug))
    return venue_id


def find_slots(venue_id: int, day: str, party_size: int, auth_token: str) -> list:
    """Return available slot objects from /4/find."""
    resp = SESSION.get(
        f"{BASE_URL}/4/find",
        params={
            "lat": 0,
            "long": 0,
            "day": day,
            "party_size": party_size,
            "venue_id": venue_id,
        },
        headers=_api_headers(auth_token),
        timeout=15,
    )
    if resp.status_code == 404:
        return []
    if resp.status_code == 429:
        raise RateLimitError("Rate limited by Resy API")
    resp.raise_for_status()
    data = resp.json()
    venues = data.get("results", {}).get("venues", [])
    if not venues:
        return []
    return venues[0].get("slots", [])


def get_book_token(config_id: str, day: str, party_size: int, auth_token: str) -> str:
    """Fetch the short-lived book_token for a slot config."""
    resp = SESSION.get(
        f"{BASE_URL}/3/details",
        params={
            "config_id": config_id,
            "day": day,
            "party_size": party_size,
        },
        headers=_api_headers(auth_token),
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["book_token"]["value"]


def book(book_token: str, payment_method_id: str, auth_token: str) -> dict:
    resp = SESSION.post(
        f"{BASE_URL}/3/book",
        data={
            "book_token": book_token,
            "payment_method_id": payment_method_id,
            "source_id": "resy.com-venue-details",
        },
        headers=_api_headers(auth_token),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


class RateLimitError(Exception):
    pass


def get_payment_method_id(auth_token: str) -> str | None:
    """Fetch the user's default payment method ID from their profile."""
    try:
        resp = SESSION.get(
            f"{BASE_URL}/2/user",
            headers=_api_headers(auth_token),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        pm = (
            data.get("payment_method_id")
            or (data.get("payment_method") or {}).get("id")
            or next(
                (p["id"] for p in data.get("payment_methods", []) if p.get("is_default")),
                None,
            )
            or next(iter([p["id"] for p in data.get("payment_methods", [])]), None)
        )
        return str(pm) if pm else None
    except Exception as exc:
        log.warning("Could not fetch payment method from profile: %s", exc)
        return None


def run():
    auth_token = os.environ.get("RESY_AUTH_TOKEN", "")
    payment_method_id: str | None = None

    venue_slug = os.environ.get("RESY_VENUE_URL_SLUG", "bungalow-ny")
    location = os.environ.get("RESY_VENUE_LOCATION", "new-york-ny")
    day = os.environ.get("RESY_DATE", "2026-05-08")
    party_size = int(os.environ.get("RESY_PARTY_SIZE", "3"))
    poll_interval = int(os.environ.get("RESY_POLL_INTERVAL", "30"))

    log.info(
        "Target: %s | %s | %d guests | polling every %ds",
        venue_slug, day, party_size, poll_interval,
    )

    if auth_token:
        log.info("Using RESY_AUTH_TOKEN from environment.")
        payment_method_id = get_payment_method_id(auth_token)
    else:
        email = os.environ.get("RESY_EMAIL", "shivanisingh.jbp@gmail.com")
        password = os.environ.get("RESY_PASSWORD", "")
        if not password:
            log.error("Set RESY_AUTH_TOKEN (preferred) or RESY_PASSWORD.")
            log.error("See the docstring at the top of resy_agent.py for instructions.")
            sys.exit(1)
        warm_up_session()
        auth_token, payment_method_id = login(email, password)

    venue_id = get_venue_id(venue_slug, location, auth_token)

    poll_count = 0
    backoff = poll_interval

    while True:
        poll_count += 1
        log.info("[Poll #%d] Checking availability …", poll_count)

        try:
            slots = find_slots(venue_id, day, party_size, auth_token)
            backoff = poll_interval  # reset on success

        except RateLimitError:
            backoff = min(backoff * 2, 300)
            log.warning("Rate limited — backing off to %ds", backoff)
            time.sleep(backoff)
            continue

        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status == 401:
                if os.environ.get("RESY_AUTH_TOKEN"):
                    log.error("RESY_AUTH_TOKEN has expired. Extract a fresh one from your browser and re-run.")
                    sys.exit(1)
                log.warning("Auth token expired — re-authenticating …")
                warm_up_session()
                auth_token, payment_method_id = login(
                    os.environ.get("RESY_EMAIL", "shivanisingh.jbp@gmail.com"),
                    os.environ.get("RESY_PASSWORD", ""),
                )
            else:
                log.warning("HTTP %s fetching slots — retrying in %ds", status, poll_interval)
            time.sleep(poll_interval)
            continue

        except requests.RequestException as exc:
            log.warning("Network error: %s — retrying in %ds", exc, poll_interval)
            time.sleep(poll_interval)
            continue

        if not slots:
            log.info("No slots available yet.")
            time.sleep(poll_interval)
            continue

        log.info("Found %d slot(s)! Attempting to book …", len(slots))

        booked = False
        for slot in slots:
            config = slot.get("config", {})
            config_id = config.get("token") or config.get("id")
            slot_time = slot.get("date", {}).get("start", "unknown")
            slot_type = config.get("type", "")
            log.info("  Slot: %s  type=%s  config_id=%s", slot_time, slot_type, config_id)

            try:
                book_token = get_book_token(config_id, day, party_size, auth_token)
            except requests.HTTPError as exc:
                log.warning("  Could not get book_token: %s", exc)
                continue

            if not payment_method_id:
                log.error(
                    "No payment method found on your Resy account. "
                    "Please add one at resy.com before running this agent."
                )
                sys.exit(1)

            try:
                result = book(book_token, payment_method_id, auth_token)
                log.info("=" * 60)
                log.info("BOOKING CONFIRMED!")
                log.info("  Venue    : %s", venue_slug)
                log.info("  Date     : %s", day)
                log.info("  Time     : %s", slot_time)
                log.info("  Guests   : %d", party_size)
                resy_token = result.get("resy_token") or result.get("reservation_id") or result
                log.info("  Ref/Token: %s", resy_token)
                log.info("=" * 60)
                booked = True
                break
            except requests.HTTPError as exc:
                log.warning("  Booking failed for slot %s: %s", slot_time, exc)
                if exc.response is not None:
                    log.warning("  Response body: %s", exc.response.text[:400])
                continue

        if booked:
            return

        log.warning("All slots failed to book — will retry in %ds", poll_interval)
        time.sleep(poll_interval)


if __name__ == "__main__":
    run()
