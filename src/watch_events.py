#!/usr/bin/env python3
"""Poll a ticket.monster seller page hourly, store events in SQLite, Pushover on new listings."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv

DEFAULT_SELLER_URL = "https://shop.ticket.monster/seller/rock-lobster-p61w"
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "db/events.db"
USER_AGENT = "eventwatcher/0.1 (+https://github.com/; polite shop poll; hourly)"


def _attr_as_str(value: object) -> str:
    """Normalize BeautifulSoup tag attribute values (str or multi-valued list) to a string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Iterable) and not isinstance(value, (bytes, dict)):
        for item in value:
            return item.strip() if isinstance(item, str) else str(item).strip()
        return ""
    return str(value).strip()


@dataclass(frozen=True)
class ScrapedEvent:
    slug: str
    title: str
    month: str
    day: str
    venue: str
    availability: str
    price_from: str
    url: str


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            slug TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            month TEXT,
            day TEXT,
            venue TEXT,
            availability TEXT,
            price_from TEXT,
            url TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def parse_events(html: str, base_url: str) -> list[ScrapedEvent]:
    soup = BeautifulSoup(html, "html.parser")
    base = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
    out: list[ScrapedEvent] = []
    for a in soup.select("a.other-event-box-link"):
        href = _attr_as_str(a.get("href"))
        if not href.startswith("/event/"):
            continue
        slug = href.removeprefix("/event/").split("?")[0].strip()
        if not slug:
            continue
        title = _attr_as_str(a.get("title"))
        if not title:
            t = a.select_one(".right .text.medium")
            title = t.get_text(strip=True) if t else slug

        month_el = a.select_one(".dateindicator .month")
        day_el = a.select_one(".dateindicator .date")
        month = month_el.get_text(strip=True) if month_el else ""
        day = day_el.get_text(strip=True) if day_el else ""

        venue_el = a.select_one(".right .text.muted")
        venue = venue_el.get_text(strip=True) if venue_el else ""

        desc = a.select_one(".availability-indicator .descriptor")
        availability = ""
        if desc:
            availability = " ".join(desc.stripped_strings)

        from_el = a.select_one(".other-event-box > .from")
        price_from = from_el.get_text(strip=True) if from_el else ""

        url = urljoin(base, href)
        out.append(
            ScrapedEvent(
                slug=slug,
                title=title,
                month=month,
                day=day,
                venue=venue,
                availability=availability,
                price_from=price_from,
                url=url,
            )
        )
    return out


def fetch_page(url: str, timeout: float = 30.0) -> str:
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en"}
    with httpx.Client(
        timeout=timeout, follow_redirects=True, headers=headers
    ) as client:
        r = client.get(url)
        r.raise_for_status()
        return r.text


def send_pushover(
    *,
    token: str,
    user: str,
    title: str,
    message: str,
    url: str | None = None,
    timeout: float = 30.0,
) -> None:
    data = {"token": token, "user": user, "title": title, "message": message}
    if url:
        data["url"] = url
        data["url_title"] = "Event page"
    with httpx.Client(timeout=timeout) as client:
        r = client.post("https://api.pushover.net/1/messages.json", data=data)
        r.raise_for_status()
        body = r.json()
        if body.get("status") != 1:
            raise RuntimeError(f"Pushover error: {body}")


def sync_events(
    conn: sqlite3.Connection,
    events: list[ScrapedEvent],
    *,
    pushover_token: str | None,
    pushover_user: str | None,
) -> tuple[int, int]:
    """Upsert events; return (updated_count, new_count). Notify Pushover for each new row."""
    now = datetime.now(timezone.utc).isoformat()
    (prev_count,) = conn.execute("SELECT COUNT(*) FROM events").fetchone()
    had_any_before = prev_count > 0

    new_count = 0
    updated = 0
    for ev in events:
        row = conn.execute("SELECT 1 FROM events WHERE slug = ?", (ev.slug,)).fetchone()
        if row:
            conn.execute(
                """
                UPDATE events SET
                    title = ?, month = ?, day = ?, venue = ?,
                    availability = ?, price_from = ?, url = ?, last_seen_at = ?
                WHERE slug = ?
                """,
                (
                    ev.title,
                    ev.month,
                    ev.day,
                    ev.venue,
                    ev.availability,
                    ev.price_from,
                    ev.url,
                    now,
                    ev.slug,
                ),
            )
            updated += 1
        else:
            conn.execute(
                """
                INSERT INTO events (
                    slug, title, month, day, venue, availability, price_from,
                    url, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev.slug,
                    ev.title,
                    ev.month,
                    ev.day,
                    ev.venue,
                    ev.availability,
                    ev.price_from,
                    ev.url,
                    now,
                    now,
                ),
            )
            new_count += 1
            if had_any_before and pushover_token and pushover_user:
                when = f"{ev.month} {ev.day}".strip() or "date TBA"
                bits = [when, ev.venue, ev.availability, ev.price_from]
                msg = "\n".join(b for b in bits if b)
                send_pushover(
                    token=pushover_token,
                    user=pushover_user,
                    title=f"New show: {ev.title}",
                    message=msg or ev.url,
                    url=ev.url,
                )
    conn.commit()
    return updated, new_count


def run_once(
    seller_url: str,
    db_path: Path,
    pushover_token: str | None,
    pushover_user: str | None,
) -> None:
    html = fetch_page(seller_url)
    events = parse_events(html, seller_url)
    if not events:
        print("No events parsed; page structure may have changed.", file=sys.stderr)

    conn = sqlite3.connect(db_path)
    try:
        ensure_schema(conn)
        updated, new_count = sync_events(
            conn,
            events,
            pushover_token=pushover_token,
            pushover_user=pushover_user,
        )
        print(
            f"{datetime.now(timezone.utc).isoformat()} "
            f"events={len(events)} updated={updated} new={new_count}"
        )
    finally:
        conn.close()


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--url",
        default=os.environ.get("SELLER_URL", DEFAULT_SELLER_URL),
        help="Seller page URL to poll",
    )
    p.add_argument(
        "--db",
        type=Path,
        default=Path(os.environ.get("EVENTWATCHER_DB", str(DEFAULT_DB_PATH))),
        help="SQLite database path",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Fetch once and exit (no hourly loop)",
    )
    p.add_argument(
        "--interval-seconds",
        type=int,
        default=int(os.environ.get("POLL_INTERVAL_SECONDS", "3600")),
        help="Seconds between polls when not using --once (default 3600)",
    )
    args = p.parse_args()

    token = os.environ.get("PUSHOVER_TOKEN") or os.environ.get("PUSHOVER_API_TOKEN")
    user = os.environ.get("PUSHOVER_USER_KEY") or os.environ.get("PUSHOVER_USER")

    if not token or not user:
        print(
            "Pushover disabled: set PUSHOVER_TOKEN (app token) and "
            "PUSHOVER_USER_KEY (user key). New listings will still be stored.",
            file=sys.stderr,
        )

    while True:
        try:
            run_once(
                args.url,
                args.db,
                token,
                user,
            )
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
        if args.once:
            break
        time.sleep(max(60, args.interval_seconds))


if __name__ == "__main__":
    main()
