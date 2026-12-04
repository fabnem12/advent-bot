"""SQLite storage and pure scheduling logic (no Discord here, so it is unit-testable)."""

import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

DAYS = range(1, 25)
REMIND_DAYS_AHEAD = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS receivers (
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    send_time TEXT NOT NULL,  -- 'HH:MM' UTC
    channel_id INTEGER        -- NULL = deliver by DM, else post in this channel with a ping
);
CREATE TABLE IF NOT EXISTS content (
    user_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    text TEXT,
    url TEXT,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS images (  -- several images per day, sent in insertion order
    user_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    path TEXT NOT NULL,
    PRIMARY KEY (user_id, day, path)
);
CREATE TABLE IF NOT EXISTS deliveries (
    user_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    opened_at TEXT,
    PRIMARY KEY (user_id, day)
);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # Migrate databases created before channel delivery existed.
    if "channel_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(receivers)")}:
        conn.execute("ALTER TABLE receivers ADD COLUMN channel_id INTEGER")
    # Migrate the old single content.image_path column into the images table.
    if "image_path" in {r["name"] for r in conn.execute("PRAGMA table_info(content)")}:
        conn.execute(
            "INSERT OR IGNORE INTO images SELECT user_id, day, image_path FROM content "
            "WHERE image_path IS NOT NULL"
        )
        conn.execute("ALTER TABLE content DROP COLUMN image_path")
    return conn


def parse_time(value: str) -> str:
    """Normalise '7:30' -> '07:30'. Raises ValueError on garbage."""
    return datetime.strptime(value.strip(), "%H:%M").strftime("%H:%M")


def parse_user_id(value: str) -> int | None:
    """Accept a raw ID or a mention ('<@123>' / '<@!123>')."""
    m = re.fullmatch(r"<@!?(\d+)>|(\d+)", value.strip())
    return int(m[1] or m[2]) if m else None


def parse_channel_id(value: str) -> int | None:
    """Accept a raw ID, a channel mention ('<#123>') or a channel link (Copy Link)."""
    m = re.fullmatch(
        r"<#(\d+)>|(\d+)|https://(?:\w+\.)?discord(?:app)?\.com/channels/\d+/(\d+)/?",
        value.strip(),
    )
    return int(next(g for g in m.groups() if g)) if m else None


def day_from_thread_name(name: str) -> int | None:
    """First standalone number 1-24 in a thread name: 'Jour 3', '24 - Noël', 'day-07'."""
    for n in re.findall(r"(?<!\d)(\d{1,2})(?!\d)", name):
        if int(n) in DAYS:
            return int(n)
    return None


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".avif", ".bmp"}


def is_image(content_type: str | None, filename: str) -> bool:
    """Image content type, or an image extension (Discord may omit or generalise the type)."""
    if content_type and content_type.startswith("image/"):
        return True
    return Path(filename.split("?")[0]).suffix.lower() in IMAGE_EXTENSIONS


def advent_day(now: datetime) -> int | None:
    return now.day if now.month == 12 and now.day in DAYS else None


# --- receivers ---------------------------------------------------------------


def add_receiver(
    conn: sqlite3.Connection,
    user_id: int,
    name: str,
    send_time: str,
    channel_id: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO receivers (user_id, name, send_time, channel_id) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, "
        "send_time = excluded.send_time, channel_id = excluded.channel_id",
        (user_id, name, send_time, channel_id),
    )


def remove_receiver(conn: sqlite3.Connection, user_id: int) -> bool:
    return conn.execute("DELETE FROM receivers WHERE user_id = ?", (user_id,)).rowcount > 0


def get_receiver(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM receivers WHERE user_id = ?", (user_id,)).fetchone()


def receivers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM receivers ORDER BY name").fetchall()


def set_send_time(conn: sqlite3.Connection, user_id: int, send_time: str) -> bool:
    cur = conn.execute("UPDATE receivers SET send_time = ? WHERE user_id = ?", (send_time, user_id))
    return cur.rowcount > 0


def set_channel(conn: sqlite3.Connection, user_id: int, channel_id: int | None) -> bool:
    cur = conn.execute(
        "UPDATE receivers SET channel_id = ? WHERE user_id = ?", (channel_id, user_id)
    )
    return cur.rowcount > 0


# --- content -----------------------------------------------------------------


def set_content(
    conn: sqlite3.Connection,
    user_id: int,
    day: int,
    text: str | None = None,
    url: str | None = None,
) -> None:
    """Upsert; fields left as None keep their previous value. Images are never touched."""
    conn.execute(
        "INSERT INTO content (user_id, day, text, url) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id, day) DO UPDATE SET "
        "text = COALESCE(excluded.text, text), url = COALESCE(excluded.url, url)",
        (user_id, day, text, url),
    )


def add_image(conn: sqlite3.Connection, user_id: int, day: int, path: str) -> bool:
    """Append an image to a day (True if new). The day then counts as defined."""
    set_content(conn, user_id, day)
    cur = conn.execute("INSERT OR IGNORE INTO images VALUES (?, ?, ?)", (user_id, day, path))
    return cur.rowcount > 0


def images(conn: sqlite3.Connection, user_id: int, day: int) -> list[str]:
    rows = conn.execute(
        "SELECT path FROM images WHERE user_id = ? AND day = ? ORDER BY rowid", (user_id, day)
    )
    return [r["path"] for r in rows]


def clear_images(conn: sqlite3.Connection, user_id: int, day: int) -> list[str]:
    """Remove a day's images; returns their paths so the caller can delete the files."""
    paths = images(conn, user_id, day)
    conn.execute("DELETE FROM images WHERE user_id = ? AND day = ?", (user_id, day))
    return paths


def get_content(conn: sqlite3.Connection, user_id: int, day: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM content WHERE user_id = ? AND day = ?", (user_id, day)
    ).fetchone()


def clear_content(conn: sqlite3.Connection, user_id: int, day: int) -> list[str]:
    """Empty a day entirely; returns the image paths so the caller can delete the files."""
    conn.execute("DELETE FROM content WHERE user_id = ? AND day = ?", (user_id, day))
    return clear_images(conn, user_id, day)


# --- deliveries --------------------------------------------------------------


def due(conn: sqlite3.Connection, now: datetime) -> list[tuple[int, int]]:
    """(user_id, day) pairs whose door must be sent now."""
    day = advent_day(now)
    if day is None:
        return []
    rows = conn.execute(
        "SELECT r.user_id FROM receivers r "
        "LEFT JOIN deliveries d ON d.user_id = r.user_id AND d.day = ? "
        "WHERE d.user_id IS NULL AND r.send_time <= ?",
        (day, now.strftime("%H:%M")),
    ).fetchall()
    return [(r["user_id"], day) for r in rows]


def mark_sent(conn: sqlite3.Connection, user_id: int, day: int, now: datetime) -> None:
    conn.execute(
        "INSERT INTO deliveries (user_id, day, sent_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, day) DO UPDATE SET sent_at = excluded.sent_at",
        (user_id, day, now.isoformat()),
    )


def get_delivery(conn: sqlite3.Connection, user_id: int, day: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM deliveries WHERE user_id = ? AND day = ?", (user_id, day)
    ).fetchone()


def mark_opened(conn: sqlite3.Connection, user_id: int, day: int, now: datetime) -> bool:
    """True only the first time the door is opened."""
    cur = conn.execute(
        "UPDATE deliveries SET opened_at = ? WHERE user_id = ? AND day = ? AND opened_at IS NULL",
        (now.isoformat(), user_id, day),
    )
    return cur.rowcount > 0


# --- admin overviews ---------------------------------------------------------


def missing(conn: sqlite3.Connection, today: date) -> list[tuple[str, int, int]]:
    """(receiver name, day, days left) for empty days within the next week."""
    out: list[tuple[str, int, int]] = []
    for r in receivers(conn):
        for day in DAYS:
            left = (date(today.year, 12, day) - today).days
            if 0 <= left <= REMIND_DAYS_AHEAD and get_content(conn, r["user_id"], day) is None:
                out.append((r["name"], day, left))
    return out


def status_grid(conn: sqlite3.Connection) -> str:
    """Text grid: content row (X = defined) and delivery row (s = sent, o = opened)."""
    blocks = []
    for r in receivers(conn):
        uid = r["user_id"]
        content = "".join("X" if get_content(conn, uid, d) else "." for d in DAYS)
        state = ""
        for d in DAYS:
            dlv = get_delivery(conn, uid, d)
            state += "." if dlv is None else ("o" if dlv["opened_at"] else "s")
        blocks.append(
            f"{r['name']} ({r['send_time']} UTC)\n"
            f"jour     {''.join(str(d // 10) for d in DAYS)}\n"
            f"         {''.join(str(d % 10) for d in DAYS)}\n"
            f"contenu  {content}\n"
            f"statut   {state}"
        )
    return "\n\n".join(blocks)
