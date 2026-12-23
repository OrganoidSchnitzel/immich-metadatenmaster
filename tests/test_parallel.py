"""Writing several photos at once: faster, but everything written must still be logged and undoable."""

import threading
import time

import pytest

from immich_metadatenmaster.dates import parse_date_spec
from immich_metadatenmaster.immich import ImmichError
from immich_metadatenmaster.jobs import JobCancelled
from immich_metadatenmaster.parallel import WRITERS, read_all, write_all


def test_reads_keep_the_order():
    assert read_all(range(50), lambda i: (time.sleep(0.001 * (i % 5)), i * 2)[1]) == [i * 2 for i in range(50)]


def test_a_few_at_once_with_progress():
    now, most, lock, steps = 0, 0, threading.Lock(), []

    def write(_):
        nonlocal now, most
        with lock:
            now += 1
            most = max(most, now)
        time.sleep(0.005)
        with lock:
            now -= 1

    write_all(range(40), write, lambda done, total: steps.append((done, total)))
    assert most == WRITERS and steps == [(i, 40) for i in range(41)]
    write_all([], write, lambda done, total: None)


def test_after_an_error_nothing_new_is_started_and_the_rest_is_waited_for():
    started, finished = [], []

    def write(i):
        started.append(i)
        time.sleep(0.02 if i else 0)
        if i == 0:
            raise RuntimeError("no")
        finished.append(i)

    with pytest.raises(RuntimeError, match="no"):
        write_all(range(100), write, lambda done, total: None)
    assert len(started) <= WRITERS and sorted([0, *finished]) == sorted(started)


def test_accepted_errors_do_not_stop():
    refused, done = [], []

    def write(i):
        if i % 3 == 0:
            raise ValueError(i)
        done.append(i)

    write_all(range(30), write, lambda d, t: None, failed=lambda i, exc: refused.append(i))
    assert sorted(refused) == list(range(0, 30, 3)) and len(done) == 20


def test_cancelled_before_the_start_writes_nothing():
    def cancelled(done, total):
        raise JobCancelled()

    with pytest.raises(JobCancelled):
        write_all(range(5), lambda i: pytest.fail("written"), cancelled)


@pytest.fixture
def photos(fake):
    return [fake.add_photo(f"IMG_{i:03d}.CR2", f"2024-07-01T10:{i % 60:02d}:00") for i in range(40)]


def in_immich(fake, photos):
    """Photos with a changed date, and those with a location."""
    return ({a for i, a in enumerate(photos) if not fake.assets[a].local_datetime.startswith("2024-07-01T10")},
            {a for a in photos if fake.assets[a].latitude is not None})


def logged(store, kind):
    return {c["asset_id"] for b in store.change_batches() if b["kind"] == kind
            for c in store.change_batch(b["id"])["changes"]}


@pytest.mark.parametrize("path", ["locations", "dates"])
def test_a_crash_half_way_is_logged_completely_and_can_be_undone(fake, guesser, geo, photos, path):
    """Immich fails while several photos are being written, some of them between location and date."""
    fake.fail_dates_for.add(photos[17])
    if path == "dates":
        with pytest.raises(ImmichError):
            guesser.apply_known_date(photos, parse_date_spec("1987"))
    else:
        geo.store.save_suggestions("geo_suggestion", {a: {
            "status": "ok", "source": "gpx", "lat": 47.0, "lon": 11.0, "file_name": "x", "camera": "C",
            "offset_s": 3600, "instant": "2024-07-01T09:00:00+00:00", "corrected": "x"} for a in photos})
        with pytest.raises(ImmichError):
            geo.apply(photos, fix_time=True)
    dated, located = in_immich(fake, photos)
    assert 0 < len(dated) < len(photos)
    assert logged(guesser.store, "date") == dated and logged(guesser.store, "location") == located
    if path == "locations":
        assert photos[17] in located and set(geo.suggestions()) == set(photos) - located

    fake.fail_dates_for.clear()
    geo.history.clear_poll_s = 0
    for b in guesser.store.change_batches():
        geo.history.undo(b["id"])
    assert in_immich(fake, photos) == (set(), set())


def test_order_and_duplicates(fake, guesser, photos):
    result = guesser.apply_known_date([*photos, photos[0]], parse_date_spec("1987-06-14"))
    assert result["written"] == len(photos)
    # One minute apart in the given order, however the answers came in; the history lists them in that order.
    assert [fake.assets[a].exif_date[11:16] for a in photos] == [f"12:{i:02d}" for i in range(40)]
    batch = guesser.store.change_batch(guesser.store.change_batches()[0]["id"])
    assert [c["asset_id"] for c in batch["changes"]] == photos
