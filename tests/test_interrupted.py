"""The tool is stopped or killed in the middle of a job: everything written must be in the History."""

import json
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from immich_metadatenmaster import store as store_mod
from immich_metadatenmaster.dates import parse_date_spec
from immich_metadatenmaster.geotag import GeoTagger
from immich_metadatenmaster.history import CHUNK
from immich_metadatenmaster.immich import ImmichError
from immich_metadatenmaster.jobs import JobManager
from immich_metadatenmaster.service import AgeGuesser
from immich_metadatenmaster.store import Store, StoreBusy
from immich_metadatenmaster.web import app as web
from immich_metadatenmaster.web.app import create_app

HEADERS = {"X-Metadatenmaster": "1"}


@pytest.fixture
def photos(fake):
    return [fake.add_photo(f"IMG_{i:03d}.CR2", "2024-07-01T10:00:00") for i in range(CHUNK * 2)]


def dated(fake, photos):
    return {a for a in photos if not fake.assets[a].local_datetime.startswith("2024-07-01T10")}


def located(fake, photos):
    return {a for a in photos if fake.assets[a].latitude is not None}


def logged(store, kind):
    return {c["asset_id"] for b in store.change_batches() if b["kind"] == kind
            for c in store.change_batch(b["id"])["changes"]}


def killed_at(monkeypatch, guesser, method, number, job):
    """Run `job` and "pull the plug" at the given write: nothing reaches Immich or the database after it.
    Returns the tool as it is after a restart, with the database as it was at that moment."""
    path = guesser.settings.data_dir / "killed.sqlite"
    real, lock, calls = getattr(guesser.immich, method), threading.Lock(), []

    def write(*args):
        with lock:
            calls.append(args)
            if len(calls) == number:
                copy = sqlite3.connect(path)
                with guesser.store._lock:
                    guesser.store._db.backup(copy)
                copy.close()
            if len(calls) >= number:
                raise RuntimeError("killed")
            real(*args)

    with monkeypatch.context() as m:
        m.setattr(guesser.immich, method, write)
        m.setattr(guesser.immich, "tag_assets", lambda *a: None)
        with pytest.raises(RuntimeError, match="killed"):
            job()
    monkeypatch.setattr(store_mod, "RUN", "after the restart")
    again = AgeGuesser(guesser.settings, guesser.immich, Store(path), estimator_factory=guesser._estimator_factory)
    again.history.clear_poll_s = again.history.clear_timeout_s = 0
    return again


@pytest.mark.parametrize("number", [1, 20, CHUNK + 1, CHUNK + 20])
def test_killed_while_writing_dates(fake, guesser, photos, monkeypatch, number):
    again = killed_at(monkeypatch, guesser, "set_date", number,
                      lambda: guesser.apply_known_date(photos, parse_date_spec("1987")))
    written = dated(fake, photos)
    assert len(written) == number - 1
    assert written <= logged(again.store, "date")  # also before anything is checked: nothing is missing

    assert again.history.recover() == {"batches": 1, "changes": number - 1}
    assert logged(again.store, "date") == written
    assert {a for a in photos if fake.assets[a].tags} == written
    assert again.store.interrupted_batches() == {} and again.history.recover() == {"batches": 0, "changes": 0}
    batches = again.store.change_batches()
    assert [b["label"] for b in batches] == (["Known date 1987 (interrupted)"] if written else [])
    for b in batches:
        assert again.history.undo(b["id"])["restored"] == len(written)
    assert dated(fake, photos) == set()


def test_killed_between_location_and_time(fake, guesser, geo, photos, monkeypatch):
    geo.store.save_suggestions("geo_suggestion", {a: {
        "status": "ok", "source": "gpx", "lat": 47.0, "lon": 11.0, "file_name": "x", "camera": "C", "offset_s": 3600,
        "corrected": "2024-07-01T11:00:00.000+02:00", "corrected_tz": "Europe/Berlin"} for a in photos})
    again = killed_at(monkeypatch, guesser, "set_date", 30, lambda: geo.apply(photos, fix_time=True))
    assert len(dated(fake, photos)) == 29 < len(located(fake, photos))
    again.history.recover()
    assert logged(again.store, "date") == dated(fake, photos)
    assert logged(again.store, "location") == located(fake, photos)
    # Times corrected by the interrupted job are known as such, so they are not corrected a second time.
    assert set(GeoTagger(again.settings, again.immich, again.store).store.clock_corrected()) >= dated(fake, photos)
    for b in again.store.change_batches():
        again.history.undo(b["id"])
    assert dated(fake, photos) == located(fake, photos) == set()


def test_undo_without_the_check_leaves_unwritten_photos_alone(fake, guesser, photos, monkeypatch):
    again = killed_at(monkeypatch, guesser, "set_date", 20,
                      lambda: guesser.apply_known_date(photos, parse_date_spec("1987")))
    result = again.history.undo(again.store.change_batches()[0]["id"])
    assert (result["restored"], result["changed"]) == (19, CHUNK - 19) and dated(fake, photos) == set()


def test_the_web_app_checks_by_itself_and_again_if_immich_is_down(fake, guesser, photos, monkeypatch):
    again = killed_at(monkeypatch, guesser, "set_date", 20,
                      lambda: guesser.apply_known_date(photos, parse_date_spec("1987")))
    real = again.immich.asset

    def down(aid):
        raise ImmichError("Immich is starting")

    monkeypatch.setattr(again.immich, "asset", down)
    monkeypatch.setattr(web, "RECOVER_AGAIN_S", 0.2)

    def until(condition):
        for _ in range(100):
            history = client.get("/api/history").json()
            if condition(history):
                return history
            time.sleep(0.02)
        raise AssertionError(history)

    with TestClient(create_app(again), headers=HEADERS) as client:
        assert until(lambda h: not client.get("/api/jobs").json())[0]["count"] == CHUNK  # still unknown
        monkeypatch.setattr(again.immich, "asset", real)
        assert until(lambda h: h[0]["label"] == "Known date 1987 (interrupted)")[0]["count"] == 19


def test_a_normal_stop_waits_for_the_photos_on_their_way(fake, guesser, photos, monkeypatch):
    real, begun = guesser.immich.set_date, threading.Event()

    def slow(*args):
        begun.set()
        time.sleep(0.05)
        real(*args)

    monkeypatch.setattr(guesser.immich, "set_date", slow)
    with TestClient(create_app(guesser), headers=HEADERS) as client:
        client.post("/api/known-date", json={"asset_ids": photos, "date": "1987"})
        assert begun.wait(5)
    written = dated(fake, photos)
    assert 0 < len(written) < len(photos) and logged(guesser.store, "date") == written
    # Complete: nothing is left to be checked after the start.
    assert guesser.store._db.execute("SELECT count(*) FROM open_batch").fetchone()[0] == 0
    assert guesser.store._db.execute("SELECT count(*) FROM planned_change").fetchone()[0] == 0


def test_stopping_does_not_wait_for_ever(monkeypatch):
    monkeypatch.setattr("immich_metadatenmaster.jobs.STOP_TIMEOUT_S", 0.1)
    jobs, end = JobManager(), threading.Event()
    jobs.submit("undo", lambda progress: end.wait(5), cancellable=False)
    start = time.monotonic()
    jobs.shutdown()
    assert time.monotonic() - start < 2
    end.set()


def test_a_backup_made_in_the_middle_of_a_job(fake, guesser, photos, tmp_path):
    """Restored without a restart: the job in it is not going on, so it has to be checked, too."""
    store = guesser.store
    store.plan_changes({}, [(("date", "manual", "x", None), photos[0], "a.jpg", {}, {"date": "1987-01-01"})])
    copy = sqlite3.connect(":memory:")
    store._db.backup(copy)
    assert store.interrupted_batches() == {}  # still running
    store.replace_with(copy)
    assert list(store.interrupted_batches().values()) == [[photos[0]]]
    assert guesser.history.recover() == {"batches": 1, "changes": 0} and store.change_batches() == []


def test_changes_are_noted_before_they_are_written(fake, guesser, photos, monkeypatch):
    real, missing = guesser.immich.set_date, []

    def check(ids, *args):
        with guesser.store._lock:
            rows = guesser.store._db.execute("SELECT asset_id, old FROM change").fetchall()
        known = {aid for aid, old in rows if json.loads(old).get("taken_at")}
        missing.extend(set(ids) - known)
        real(ids, *args)

    monkeypatch.setattr(guesser.immich, "set_date", check)
    guesser.apply_known_date(photos, parse_date_spec("1987"))
    guesser.apply_known_date(photos, parse_date_spec("1988"), keep_order=False)
    assert missing == []


def test_a_job_of_the_command_line_is_not_taken_for_interrupted(guesser, photos):
    """It runs in a process of its own, next to the web app."""
    code = """if 1:
        import sys, time
        from pathlib import Path
        from immich_metadatenmaster.store import Store
        store = Store(Path(sys.argv[1]))
        with store.writing():
            store.plan_changes({}, [(("date", "manual", "x", None), sys.argv[2], "a.jpg", {}, {"date": "1987-01-01"})])
            print("writing", flush=True)
            time.sleep(60)"""
    other = subprocess.Popen([sys.executable, "-c", code, str(guesser.store.path), photos[0]], stdout=subprocess.PIPE)
    try:
        assert other.stdout.readline() == b"writing\n"
        with pytest.raises(StoreBusy):
            guesser.history.recover()
        assert guesser.store.change_batches()[0]["count"] == 1
        with guesser.store.writing():  # writing at the same time is fine
            pass
    finally:
        other.kill()
        other.wait()
    assert guesser.history.recover() == {"batches": 1, "changes": 0}  # killed: now it is


@pytest.mark.parametrize("keep_order", [True, False])
@pytest.mark.parametrize("still_down", [True, False])
def test_an_answer_that_got_lost(fake, guesser, geo, photos, monkeypatch, keep_order, still_down):
    """Immich made the change, but the tool only saw a timeout."""
    real, asset, calls, lost = guesser.immich.set_date, guesser.immich.asset, [], threading.Event()

    def timeout(*args):
        calls.append(args)
        real(*args)
        if len(calls) == (10 if keep_order else 1):
            lost.set()
            raise ImmichError("timed out")

    def read(aid):
        if still_down and lost.is_set():
            raise ImmichError("timed out")
        return asset(aid)

    with monkeypatch.context() as m:
        m.setattr(guesser.immich, "set_date", timeout)
        m.setattr(guesser.immich, "asset", read)
        with pytest.raises(ImmichError, match="timed out"):
            guesser.apply_known_date(photos, parse_date_spec("1987"), keep_order=keep_order)
    written = dated(fake, photos)
    assert written and logged(guesser.store, "date") == written
    guesser.history.undo(guesser.store.change_batches()[0]["id"])
    assert dated(fake, photos) == set()
