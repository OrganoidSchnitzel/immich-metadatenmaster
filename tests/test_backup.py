"""Daily backups of the tool's database, and restoring them."""

import gzip
import os
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from immich_metadatenmaster import backup as mod
from immich_metadatenmaster.backup import (Backup, BackupError, Backups, DailyBackups, all_databases, folder_for,
                                           to_delete)
from immich_metadatenmaster.config import Settings
from immich_metadatenmaster.service import DB_FILE, RECOVERED_KEY, open_store
from immich_metadatenmaster.store import Store
from immich_metadatenmaster.web.app import create_app

from test_web import wait

UTC = timezone.utc


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / DB_FILE)
    s.add_changes("location", "map", "first", None, [("a", "a.jpg", {"latitude": None}, {"latitude": 1.0})])
    s.set_value("komoot", {"token": "secret-token"})
    return s


@pytest.fixture
def backups(store, tmp_path):
    return Backups(store.path, tmp_path / "backups")


def labels(store):
    return [b["label"] for b in store.change_batches()]


def age(path: Path, **ago) -> None:
    when = (datetime.now(UTC) - timedelta(**ago)).timestamp()
    os.utime(path, (when, when))


def test_backup_and_restore(store, backups, tmp_path):
    first = backups.create()
    assert stat.S_IMODE(first.path.stat().st_mode) == 0o600 and [b.path for b in backups.list()] == [first.path]
    assert [p.name for p in backups.folder.iterdir()] == [first.path.name]  # nothing temporary is left
    # Logins are not in the copy, not even as deleted data.
    assert b"secret-token" not in gzip.decompress(first.path.read_bytes())

    store.add_changes("date", "manual", "second", None, [("b", "b.jpg", {}, {"date": "x"})])
    store.set_value("komoot", {"token": "newer"})
    result = backups.restore(first.path.name, store)
    assert labels(store) == ["first"] and store.get_value("komoot") == {"token": "newer"}
    store.add_changes("date", "manual", "third", None, [("c", "c.jpg", {}, {"date": "x"})])  # still usable
    # The state before is a backup as well.
    assert result["before"].endswith("-before-restore.sqlite.gz")
    backups.restore(result["before"], store)
    assert labels(store) == ["second", "first"]


def test_what_is_due(store, backups):
    assert backups.due()
    first = backups.create()
    now = datetime.now(UTC)
    assert not backups.due(now)
    age(store.path, days=2)  # nothing changed since: no new copy, however long ago
    assert not backups.due(now + timedelta(days=30))
    store.set_value("x", 1)
    assert not backups.due(first.created + timedelta(hours=23))
    assert backups.due(first.created + timedelta(days=1, minutes=1))


def test_old_backups_are_thinned_out(tmp_path):
    now = datetime(2026, 12, 23, 12, tzinfo=UTC)
    every_day = [Backup(tmp_path / str(i), now - timedelta(days=i), "") for i in range(600)]
    kept = [(now - b.created).days for b in every_day if b not in to_delete(every_day, now)]
    assert kept[:8] == list(range(8)) and 18 <= len(kept) <= 24 and 300 < max(kept) < 366
    # Several on one day (made by hand) are all kept for a week.
    today = [Backup(tmp_path / f"t{i}", now - timedelta(minutes=i), "") for i in range(20)]
    assert to_delete(today, now) == []


def test_a_damaged_database_is_not_backed_up(store, backups):
    good = backups.create()
    for i in range(200):
        store.set_value(f"k{i}", "x" * 2000)
    store.close()
    data = bytearray(store.path.read_bytes())
    data[8192:120_000] = b"\x07" * (120_000 - 8192)
    store.path.write_bytes(data)
    with pytest.raises(BackupError, match="damaged|cannot be read"):
        backups.create()
    assert [b.path for b in backups.list()] == [good.path]


def test_a_database_that_cannot_be_opened_is_recovered(store, backups, tmp_path):
    backups.create()
    newest = backups.create()
    newest.path.write_bytes(b"not gzip")  # this one is broken too: the one before is taken
    store.close()
    store.path.write_bytes(b"rubbish" * 1000)
    again = open_store(tmp_path)
    assert labels(again) == ["first"] and again.get_value(RECOVERED_KEY)["backup"]
    [kept] = tmp_path.glob("*-damaged.sqlite")
    assert kept.read_bytes().startswith(b"rubbish")


def test_without_a_backup_nothing_is_replaced(tmp_path):
    (tmp_path / DB_FILE).write_bytes(b"rubbish" * 1000)
    with pytest.raises(sqlite3.DatabaseError):
        open_store(tmp_path)
    assert (tmp_path / DB_FILE).read_bytes().startswith(b"rubbish")


def test_daily_run_covers_every_person_and_survives_errors(store, tmp_path):
    Store(tmp_path / "users" / "anna" / DB_FILE).close()
    (tmp_path / "users" / "broken").mkdir()
    (tmp_path / "users" / "broken" / DB_FILE).write_bytes(b"rubbish" * 1000)
    other = tmp_path / "other disk"
    daily = DailyBackups(lambda: all_databases(tmp_path, str(other), DB_FILE))
    daily.run_due()
    assert len(list(other.glob("*.gz"))) == 1 and len(list((other / "users" / "anna").glob("*.gz"))) == 1
    assert list(daily.errors) == [tmp_path / "users" / "broken" / DB_FILE]
    daily.run_due()  # not again on the same day
    assert len(list(other.glob("*.gz"))) == 1


def test_a_folder_that_cannot_be_written(store, tmp_path):
    (tmp_path / "file").write_text("")
    with pytest.raises(BackupError, match="Cannot write the backup"):
        Backups(store.path, tmp_path / "file" / "sub").create()


def test_the_daily_run_starts_and_stops(store, tmp_path):
    daily = DailyBackups(lambda: all_databases(tmp_path, "", DB_FILE), first_s=0, every_s=60)
    daily.start()
    for _ in range(200):
        if list((tmp_path / "backups").glob("*.gz")):
            break
        daily._stop.wait(0.02)
    daily.stop()
    assert len(Backups(store.path, tmp_path / "backups").list()) == 1


def test_folders():
    assert folder_for(Path("/data")) == Path("/data/backups")
    assert folder_for(Path("/data/users/x")) == Path("/data/users/x/backups")
    assert folder_for(Path("/data"), "/b") == Path("/b")
    assert folder_for(Path("/data/users/x"), "/b") == Path("/b/users/x")


def test_backup_dir_only_comes_from_the_environment(tmp_path):
    assert Settings.load({"DATA_DIR": str(tmp_path), "BACKUP_DIR": "/b"}).backup_dir == "/b"
    Settings(data_dir=tmp_path, backup_dir="/b").save()
    assert Settings.load({"DATA_DIR": str(tmp_path)}).backup_dir == ""


def test_via_web(guesser, fake):
    guesser.store.mark_no_location({"a": "a.jpg"})
    with TestClient(create_app(guesser), headers={"X-Metadatenmaster": "1"}) as c:
        assert c.get("/api/backups").json()["backups"] == []
        name = c.post("/api/backups").json()["name"]
        data = c.get("/api/backups").json()
        assert [b["name"] for b in data["backups"]] == [name] and data["error"] is None
        file = c.get(f"/api/backups/{name}")
        assert file.content[:2] == b"\x1f\x8b" and name in file.headers["content-disposition"]
        assert c.get("/api/backups/..%2Fconfig.json").status_code == 404
        assert c.get("/api/backups/config.json").status_code == 404

        c.post("/api/geo/no-location/remove", json={"asset_ids": ["a"]})
        assert c.get("/api/geo/no-location").json() == []
        assert c.post("/api/backups/nope/restore").status_code == 404
        job = c.post(f"/api/backups/{name}/restore").json()
        assert not job["cancellable"] and wait(c, job)["status"] == "done"
        assert [x["id"] for x in c.get("/api/geo/no-location").json()] == ["a"]
        assert [b["kind"] for b in c.get("/api/backups").json()["backups"]] == [mod.BEFORE_RESTORE, ""]
