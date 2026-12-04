import sqlite3
from datetime import UTC, date, datetime

import pytest

from advent_bot import store

ALICE, BOB = 1, 2


@pytest.fixture
def conn():
    c = store.connect(":memory:")
    store.add_receiver(c, ALICE, "Alice", "15:00")
    store.add_receiver(c, BOB, "Bob", "08:30")
    return c


def at(month: int, day: int, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, month, day, h, m, tzinfo=UTC)


def test_parse_time():
    assert store.parse_time("7:05") == "07:05"
    assert store.parse_time(" 23:59 ") == "23:59"
    for bad in ("24:00", "7h30", "", "12:60"):
        with pytest.raises(ValueError):
            store.parse_time(bad)


def test_parse_user_id():
    assert store.parse_user_id("123456789012345678") == 123456789012345678
    assert store.parse_user_id(" <@42> ") == 42
    assert store.parse_user_id("<@!42>") == 42
    for bad in ("", "@bob", "<@&42>", "<#42>", "12a"):
        assert store.parse_user_id(bad) is None


def test_parse_channel_id():
    assert store.parse_channel_id("<#42>") == 42
    assert store.parse_channel_id("42") == 42
    assert store.parse_channel_id("https://discord.com/channels/1/42") == 42
    assert store.parse_channel_id("https://ptb.discord.com/channels/1/42/") == 42
    for bad in ("", "#general", "<@42>", "https://example.com/channels/1/42"):
        assert store.parse_channel_id(bad) is None


def receiver(conn: sqlite3.Connection, uid: int) -> dict:
    row = store.get_receiver(conn, uid)
    assert row is not None
    return dict(row)


def test_channel_delivery_setting(conn):
    assert receiver(conn, ALICE)["channel_id"] is None
    assert store.set_channel(conn, ALICE, 99)
    assert receiver(conn, ALICE)["channel_id"] == 99
    store.set_channel(conn, ALICE, None)
    assert receiver(conn, ALICE)["channel_id"] is None
    assert not store.set_channel(conn, 12345, 99)  # unknown receiver


def test_migrates_old_database(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE receivers (user_id INTEGER PRIMARY KEY, name TEXT, send_time TEXT)")
    old.execute("INSERT INTO receivers VALUES (1, 'Alice', '15:00')")
    old.commit()
    old.close()
    c = store.connect(path)
    assert receiver(c, 1) == {
        "user_id": 1,
        "name": "Alice",
        "send_time": "15:00",
        "channel_id": None,
    }


def test_due_respects_time_and_december_window(conn):
    assert store.due(conn, at(11, 30, "23:59")) == []
    assert store.due(conn, at(12, 25, "23:59")) == []
    assert store.due(conn, at(12, 3, "08:29")) == []
    assert store.due(conn, at(12, 3, "08:30")) == [(BOB, 3)]
    assert sorted(store.due(conn, at(12, 3, "15:00"))) == [(ALICE, 3), (BOB, 3)]


def test_due_skips_already_sent_and_follows_time_changes(conn):
    store.mark_sent(conn, BOB, 3, at(12, 3, "08:30"))
    assert store.due(conn, at(12, 3, "10:00")) == []
    # Alice moves earlier than now: today's door becomes due immediately.
    store.set_send_time(conn, ALICE, "09:00")
    assert store.due(conn, at(12, 3, "10:00")) == [(ALICE, 3)]
    # Next day Bob is due again.
    assert (BOB, 4) in store.due(conn, at(12, 4, "10:00"))


def test_mark_opened_only_first_time(conn):
    store.mark_sent(conn, ALICE, 1, at(12, 1, "15:00"))
    assert store.mark_opened(conn, ALICE, 1, at(12, 1, "15:05"))
    assert not store.mark_opened(conn, ALICE, 1, at(12, 1, "16:00"))
    assert not store.mark_opened(conn, ALICE, 2, at(12, 2, "16:00"))  # never sent


def test_set_content_merges_fields(conn):
    store.set_content(conn, ALICE, 5, text="Coucou")
    store.set_content(conn, ALICE, 5, url="https://example.com")
    row = store.get_content(conn, ALICE, 5)
    assert row is not None
    assert (row["text"], row["url"]) == ("Coucou", "https://example.com")


def test_images_append_and_survive_text_updates(conn):
    assert store.add_image(conn, ALICE, 5, "a.png")
    assert store.add_image(conn, ALICE, 5, "b.png")
    assert not store.add_image(conn, ALICE, 5, "a.png")  # re-import: no duplicate
    assert store.get_content(conn, ALICE, 5) is not None  # images alone define the day
    store.set_content(conn, ALICE, 5, text="Joyeux Noël")  # text only: images kept
    assert store.images(conn, ALICE, 5) == ["a.png", "b.png"]
    assert store.images(conn, BOB, 5) == []
    assert store.clear_images(conn, ALICE, 5) == ["a.png", "b.png"]
    row = store.get_content(conn, ALICE, 5)
    assert row is not None and row["text"] == "Joyeux Noël"
    store.add_image(conn, ALICE, 5, "c.png")
    assert store.clear_content(conn, ALICE, 5) == ["c.png"]
    assert store.get_content(conn, ALICE, 5) is None
    assert store.images(conn, ALICE, 5) == []


def test_migrates_single_image_column(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE content (user_id INTEGER, day INTEGER, text TEXT, url TEXT, "
        "image_path TEXT, PRIMARY KEY (user_id, day))"
    )
    old.execute("INSERT INTO content VALUES (1, 3, 'hi', NULL, 'data/x.png')")
    old.execute("INSERT INTO content VALUES (1, 4, 'no image', NULL, NULL)")
    old.commit()
    old.close()
    c = store.connect(path)
    assert store.images(c, 1, 3) == ["data/x.png"]
    assert store.images(c, 1, 4) == []
    row = store.get_content(c, 1, 3)
    assert row is not None and row["text"] == "hi"
    store.connect(path)  # migrating twice is a no-op


def test_is_image():
    assert store.is_image("image/jpeg", "a.jpg")
    assert store.is_image("image/heic", "IMG_1.HEIC")
    assert store.is_image(None, "photo.JPG")  # content type missing: use the extension
    assert store.is_image(None, "https://x.com/a.webp?ex=1")
    assert not store.is_image("video/mp4", "clip.mp4")
    assert not store.is_image(None, "notes.pdf")
    assert store.is_image("application/octet-stream", "a.png")  # generic type: trust extension


def test_day_from_thread_name():
    cases = {
        "Jour 3": 3,
        "1er décembre": 1,
        "24 - Noël": 24,
        "day-07": 7,
        "Décembre 2026, jour 12": 12,
        "jour 25": None,
        "Jours non définis": None,
        "": None,
    }
    for name, day in cases.items():
        assert store.day_from_thread_name(name) == day, name


def test_missing_window(conn):
    assert store.missing(conn, date(2026, 11, 23)) == []  # Dec 1 is 8 days away
    assert store.missing(conn, date(2026, 11, 24)) == [("Alice", 1, 7), ("Bob", 1, 7)]
    store.set_content(conn, ALICE, 1, text="x")
    store.set_content(conn, BOB, 1, text="x")
    assert store.missing(conn, date(2026, 11, 24)) == []
    # Mid-month: a week of upcoming empty days, today included.
    days = [d for name, d, _ in store.missing(conn, date(2026, 12, 20)) if name == "Bob"]
    assert days == [20, 21, 22, 23, 24]


def test_status_grid(conn):
    store.set_content(conn, ALICE, 1, text="x")
    store.mark_sent(conn, ALICE, 1, at(12, 1, "15:00"))
    store.mark_opened(conn, ALICE, 1, at(12, 1, "15:01"))
    store.mark_sent(conn, ALICE, 2, at(12, 2, "15:00"))
    alice = store.status_grid(conn).split("\n\n")[0].splitlines()
    assert alice[0] == "Alice (15:00 UTC)"
    assert alice[3] == "contenu  X" + "." * 23
    assert alice[4] == "statut   os" + "." * 22
