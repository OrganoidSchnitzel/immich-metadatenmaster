"""Problems found in a review of the whole app, each reproduced here before it was fixed."""

from datetime import date, datetime, timedelta, timezone

import pytest

from immich_metadatenmaster import geotag
from immich_metadatenmaster.clocks import is_phone
from immich_metadatenmaster.corrections import CheckOptions, Corrections
from immich_metadatenmaster.dates import parse_date_spec, timestamps
from immich_metadatenmaster.geotag import GeoOptions
from immich_metadatenmaster.immich import ImmichError
from immich_metadatenmaster.jobs import JobManager
from immich_metadatenmaster.overview import LibraryScan
from immich_metadatenmaster.web.app import safe_next

from conftest import gpx

UTC = timezone.utc
CANON = "Canon EOS 77D"
CLOCKS = ["10:05", "10:35", "11:05", "11:35", "14:10"]


def moments(fake, day: str, offset: timedelta, *, clocks=CLOCKS, located=False, tz="Europe/Berlin"):
    """The same moments with a phone (right time, GPS) and a Canon whose clock is behind by `offset`."""
    canon = []
    for i, clock in enumerate(clocks):
        real = datetime.fromisoformat(f"{day}T{clock}:00")
        lat = 47.0 + i * 0.01
        c = fake.add_photo(f"IMG_{day}_{i}.CR2", (real - offset).isoformat(), model=CANON,
                           lat=lat if located else None, lon=11.0 if located else None)
        p = fake.add_photo(f"PXL_{day}_{i}.jpg", real.isoformat(), tz=tz, make="Google", model="Pixel 8",
                           lat=lat, lon=11.0)
        fake.scenes[c] = fake.scenes[p] = f"{day} {i}"
        canon.append(c)
    return canon


def span(first: str, last: str, **kw) -> GeoOptions:
    return GeoOptions(camera_tz="Europe/Berlin", use_tracks=False, start=datetime.fromisoformat(first + "T00:00+00:00"),
                      end=datetime.fromisoformat(last + "T00:00+00:00"), **kw)


@pytest.fixture
def checker(guesser, geo):
    return Corrections(guesser.settings, guesser.immich, guesser.store, geo)


# --- camera clocks ---------------------------------------------------------------------------


def test_a_camera_left_on_winter_time_has_two_offsets(fake, geo):
    """Right in January, an hour behind in July: one search over both must not mix them up."""
    winter = moments(fake, "2024-01-20", timedelta(0))
    summer = moments(fake, "2024-07-01", timedelta(hours=1), clocks=CLOCKS[:4])
    geo.find(span("2024-01-01", "2024-08-01"))
    s = geo.suggestions()
    assert all(not s[a].get("corrected") for a in winter)
    assert all(s[a]["offset_s"] == pytest.approx(3600, abs=60) for a in summer)


def test_corrected_photos_are_not_corrected_twice(fake, geo):
    canon = moments(fake, "2024-07-01", timedelta(hours=2))
    geo.find(span("2024-07-01", "2024-07-02"))
    geo.apply(canon[:1], fix_cameras=[CANON])
    first = fake.assets[canon[0]]
    assert first.exif_date.startswith("2024-07-01T10:05")
    first.latitude = first.longitude = None  # its location is removed in Immich, and searched again
    geo.find(span("2024-07-01", "2024-07-02"))
    assert "corrected" not in geo.suggestions()[canon[0]]


def test_check_leaves_corrected_photos_alone(fake, geo, checker):
    canon = moments(fake, "2024-07-01", timedelta(hours=2), located=True)
    opts = CheckOptions(camera_tz="Europe/Berlin", use_tracks=False, start=datetime(2024, 7, 1, tzinfo=UTC),
                        end=datetime(2024, 7, 2, tzinfo=UTC))
    clock = next(f for f in checker.scan(opts)["findings"] if f["kind"] == "clock")
    checker.apply(clock["id"], canon[:1])  # only one of the five
    clock = next(f for f in checker.scan(opts)["findings"] if f["kind"] == "clock")
    assert {i["asset_id"] for i in clock["items"]} == set(canon[1:])


def test_check_covers_the_whole_days_of_a_track(fake, geo, checker):
    """The page promises "the days of my GPX tracks": the afternoon after the hike counts too."""
    hike = [(47.0 + i * 0.01, 11.0, f"2024-07-01T{8 + i // 6:02d}:{i % 6 * 10:02d}:00Z") for i in range(13)]
    geo.add_track("hike.gpx", gpx(hike, name="Hike"))
    canon = moments(fake, "2024-07-01", timedelta(minutes=30), located=True)
    clock = next(f for f in checker.scan(CheckOptions(camera_tz="Europe/Berlin"))["findings"] if f["kind"] == "clock")
    assert {i["asset_id"] for i in clock["items"]} == set(canon)


def test_too_many_photos_for_the_clock_check_do_not_stop_the_search(fake, geo, monkeypatch):
    monkeypatch.setattr(geotag, "MAX_ASSETS", 12)
    old = [fake.add_photo(f"DSC_{y}.JPG", f"{y}-06-01T12:00:00", album="old") for y in range(2015, 2020)]
    for i in range(30):  # other photos of those years, not in the album
        fake.add_photo(f"X_{i}.jpg", f"2017-0{1 + i % 9}-10T12:00:00", make="Google", model="Pixel 8")
    run = geo.find(GeoOptions(camera_tz="Europe/Berlin", use_tracks=False, album_id="old"))
    assert run["candidates"] == len(old)


def test_samsung_cameras_are_not_phones():
    assert is_phone("samsung", "SM-G991B") and is_phone("SAMSUNG", "GT-I9300") and is_phone("samsung", "Galaxy S21")
    assert not is_phone("SAMSUNG", "NX300") and not is_phone("SAMSUNG TECHWIN", "WB500")


def test_a_photo_dated_by_hand_has_no_time_of_day(fake, geo, guesser):
    """Written as noon, which must not be taken for the time on a track."""
    hike = [(47.0 + i * 0.01, 11.0, f"2024-07-01T{8 + i // 6:02d}:{i % 6 * 10:02d}:00Z") for i in range(25)]
    geo.add_track("hike.gpx", gpx(hike, name="Hike"))
    scan = fake.add_photo("scan.jpg", "2024-09-01T10:00:00", make=None, model=None)
    guesser.apply_known_date([scan], parse_date_spec("2024-07-01"))
    geo.find(GeoOptions(camera_tz="Europe/Berlin"))
    assert geo.suggestions()[scan]["status"] == "no_match"


# --- photos that cannot be changed --------------------------------------------------------------


def test_a_partners_photos_are_never_changed(fake, geo, guesser, checker):
    """Immich's searches include photos shared by a partner, but only the owner may change them."""
    theirs = fake.add_photo("DSC_1.JPG", "2024-07-01T10:06:00", album="trip")
    fake.assets[theirs].owner = "partner"
    fake.partners.add("partner")
    mine = moments(fake, "2024-07-01", timedelta(0))
    geo.find(span("2024-07-01", "2024-07-02"))
    assert theirs not in geo.suggestions() and set(mine) <= set(geo.suggestions())
    assert LibraryScan(guesser.immich, guesser.store).scan()["total"] == 10
    assert theirs not in {a.id for a in guesser.immich.album_assets("trip")}


def test_one_deleted_photo_does_not_stop_the_others(fake, geo, guesser):
    canon = moments(fake, "2024-07-01", timedelta(0))
    geo.find(span("2024-07-01", "2024-07-02"))
    del fake.assets[canon[1]]
    result = geo.apply(canon)
    assert (result["written"], result["refused"]) == (4, 1)
    assert guesser.store.change_batches()[0]["count"] == 4

    r = guesser.apply_known_date([canon[0], canon[1], canon[2]], parse_date_spec("1987"), keep_order=False)
    assert (r["written"], r["refused"]) == (2, 1)
    with pytest.raises(ImmichError):  # nothing could be written: that is an error
        guesser.apply_known_date([canon[1]], parse_date_spec("1987"))


def test_a_refused_photo_does_not_switch_off_time_zones(fake, guesser):
    aid = fake.add_photo("a.jpg", "2024-07-01T10:00:00")
    with pytest.raises(ImmichError):
        guesser.immich.set_date(["gone"], "2024-07-01T10:00:00.000+02:00", "Europe/Berlin")
    guesser.immich.set_date([aid], "2024-07-01T10:00:00.000+02:00", "Europe/Berlin")
    assert fake.assets[aid].time_zone == "Europe/Berlin"


# --- undo ------------------------------------------------------------------------------------


def test_undo_with_one_unknown_previous_date(fake, guesser):
    known, unknown = (fake.add_photo(f"{n}.jpg", "2024-07-01T10:00:00") for n in "ab")
    guesser.apply_known_date([known, unknown], parse_date_spec("1987"))
    batch = guesser.store.change_batches()[0]
    with guesser.store._db:
        guesser.store._db.execute("UPDATE change SET old = '{}' WHERE asset_id = ?", (unknown,))
    full = guesser.store.change_batch(batch["id"])
    assert guesser.history.undoable(full)
    assert guesser.history.undo(batch["id"])["restored"] == 1
    assert fake.assets[known].local_datetime.startswith("2024-07-01")


def test_undo_goes_on_after_an_error_and_can_be_repeated(fake, guesser):
    ids = [fake.add_photo(f"{n}.jpg", "2024-07-01T10:00:00") for n in "abc"]
    guesser.apply_known_date(ids, parse_date_spec("1987"))
    batch = guesser.store.change_batches()[0]["id"]
    fake.fail_dates_for.add(ids[1])
    counts = guesser.history.undo(batch)
    assert (counts["restored"], counts["failed"]) == (2, 1)
    assert guesser.store.change_batch(batch)["undone_at"] is None
    fake.fail_dates_for.clear()
    assert guesser.history.undo(batch)["restored"] == 1
    assert guesser.store.change_batch(batch)["undone_at"]


def test_undo_updates_the_library_overview(fake, guesser):
    from fastapi.testclient import TestClient

    from immich_metadatenmaster.web.app import create_app
    from test_web import wait

    aid = fake.add_photo("a.CR2", "2024-07-01T10:00:00")
    with TestClient(create_app(guesser), headers={"X-Metadatenmaster": "1"}) as c:
        wait(c, c.post("/api/library/scan").json())
        guesser.immich.set_location([aid], 47.0, 11.0)
        guesser.store.add_changes("location", "map", "x", None, [
            (aid, "a.CR2", {"latitude": None, "longitude": None}, {"latitude": 47.0, "longitude": 11.0})])
        assert c.get("/api/library").json()["no_location"] == 0
        batch = guesser.store.change_batches()[0]["id"]
        wait(c, c.post(f"/api/history/{batch}/undo").json())
        assert c.get("/api/library").json()["no_location"] == 1


# --- the rest --------------------------------------------------------------------------------


def test_a_large_batch_stays_on_its_day():
    stamps = timestamps(date(1987, 12, 31), 2000, "Europe/Berlin")
    assert {s[:10] for s in stamps} == {"1987-12-31"} and stamps == sorted(stamps) and len(set(stamps)) == 2000


def test_pixel_names_are_utc(fake, guesser):
    aid = fake.add_photo("PXL_20240701_082005123.jpg", "2026-09-01T10:00:00", exif_date=False)
    guesser.suggest_name_dates([guesser.immich.asset(aid)])
    guesser.apply_name_dates([aid])
    assert fake.assets[aid].exif_date == "2024-07-01T10:20:05.000+02:00"  # in Berlin


def test_a_job_that_cannot_load_the_model_fails_instead_of_hanging():
    def no_torch(progress):
        raise SystemExit("Cannot load MiVOLO")

    jobs = JobManager()
    job = jobs.submit("estimate", no_torch)
    jobs._pool.shutdown(wait=True)
    assert (job.status, job.error) == ("failed", "Cannot load MiVOLO")


def test_login_never_leads_to_another_site():
    for bad in ("/\t/evil.example", "/\n/evil.example", "/ok\r\n", "//evil.example"):
        assert safe_next(bad) == "/"
    assert safe_next("/locations?from=2019-07-01T00:00") == "/locations?from=2019-07-01T00:00"


def test_after_an_undo_the_clock_reads_as_before(fake, geo, checker, guesser):
    """Immich notes "UTC" for a restored photo that had no time zone; it still has none."""
    moments(fake, "2024-07-01", timedelta(hours=1), located=True)
    opts = CheckOptions(camera_tz="Europe/Berlin", use_tracks=False, start=datetime(2024, 7, 1, tzinfo=UTC),
                        end=datetime(2024, 7, 2, tzinfo=UTC))
    clock = next(f for f in checker.scan(opts)["findings"] if f["kind"] == "clock")
    assert "behind" in clock["title"]
    checker.apply(clock["id"], [i["asset_id"] for i in clock["items"]])
    guesser.history.undo(guesser.store.change_batches()[0]["id"])
    again = next(f for f in checker.scan(opts)["findings"] if f["kind"] == "clock")
    assert (again["title"], again["offset_s"]) == (clock["title"], clock["offset_s"])


def test_nearby_photos_of_a_partly_corrected_camera(fake, geo):
    """10:35 (corrected, located) and 10:35 on the uncorrected clock (really 11:35) are not the same moment."""
    canon = moments(fake, "2024-07-01", timedelta(hours=1))
    geo.find(span("2024-07-01", "2024-07-02"))
    geo.apply(canon[:3], fix_cameras=[CANON])
    geo.find(span("2024-07-01", "2024-07-02"))
    late = geo.suggestions()[canon[3]]  # really 11:35, with the phone at 47.03
    assert late["offset_s"] == 3600 and late["lat"] == pytest.approx(47.03)


def test_an_uncorrected_version_of_a_corrected_photo(fake, geo):
    """The RAW was corrected and located; its HDR merge still has the camera's wrong time."""
    canon = moments(fake, "2024-07-01", timedelta(hours=1))
    raw = fake.add_photo("DSC_0001.CR2", "2024-07-01T09:05:30", model=CANON)
    geo.find(span("2024-07-01", "2024-07-02"))
    geo.apply([*canon, raw], fix_cameras=[CANON])
    hdr = fake.add_photo("DSC_0001-HDR.dng", "2024-07-01T09:05:30", model=CANON)
    geo.find(span("2024-07-01", "2024-07-02"))
    assert geo.suggestions()[hdr]["source"] == "sibling"


def test_a_wrong_earlier_correction_is_found(fake, checker, guesser):
    """The clock was right, but its photos were "corrected" by an hour (e.g. with another trip's offset)."""
    canon = moments(fake, "2024-01-20", timedelta(0), located=True)
    for aid in canon:
        before = guesser.history.snapshots([aid])
        stamp = (datetime.fromisoformat(fake.assets[aid].local_datetime[:19]) + timedelta(hours=1)).isoformat()
        guesser.immich.set_date([aid], stamp + ".000+01:00", "Europe/Berlin")
        guesser.history.log("date", "clock", "x", None, [(aid, *before[aid], {"date": stamp + ".000+01:00"})])
    found = checker.scan(CheckOptions(camera_tz="Europe/Berlin", use_tracks=False,
                                      start=datetime(2024, 1, 20, tzinfo=UTC),
                                      end=datetime(2024, 1, 21, tzinfo=UTC)))["findings"]
    clock = next(f for f in found if f["kind"] == "clock")
    assert clock["title"] == f"{CANON} (times corrected earlier): clock 1 h 00 min ahead" and clock["count"] == 5
    checker.apply(clock["id"], canon)
    assert fake.assets[canon[0]].exif_date.startswith("2024-01-20T10:05")
