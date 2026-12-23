"""Locations for photos without one: from GPX tracks, from nearby photos that have a location, and from
other versions of the same photo (e.g. the HDR merge of a RAW file), or placed by the user on the map.
Nothing is written to Immich until the user accepts the suggestions."""

from __future__ import annotations

import bisect
import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tzfpy import get_tz

from . import clocks
from .config import Settings
from .gpx import GpxError, ParsedGpx, Track, TrackPoint, distance_m, parse_gpx, simplify, total_distance_m, with_times
from .history import History, Refusals, iana_name, zone_of
from .immich import Asset, ImmichClient, ImmichError
from .parallel import write_all
from .service import tag_assets
from .store import Store

log = logging.getLogger(__name__)

Progress = Callable[[int, int], None]
TABLE = "geo_suggestion"
RUN_KEY = "geo_run"
MAX_ASSETS = 20_000
# Immich treats the clock time of photos without a time zone as UTC, so their stored instant can be
# off by up to this much; searches are widened accordingly and the exact time is computed here.
_TZ_SLACK = timedelta(hours=14)
# Versions of the same shot (RAW, HDR merge, edits) carry the same camera time, give or take a bracket.
_SIBLING_WINDOW = timedelta(minutes=10)
# Faster than this between the photos before and after means a wrong clock or a flight: no interpolation.
MAX_SPEED_M_S = 70.0
# A photo that already has a location gets a track position only if it is at least this far away.
RELOCATE_MIN_M = 100.0
# This many photos at exactly the same point, taken further apart than this, were placed by hand:
# a GPS never gives the same position twice over hours.
SHARED_POINT_PHOTOS = 3
SHARED_POINT_SPAN = timedelta(hours=1)
_SCREENSHOT = re.compile(r"screenshot|screen ?shot|bildschirmfoto|bildschirmaufnahme|capture d.[ée]cran|"
                         r"schermafbeelding|captura de pantalla|scrnli|^svid_", re.I)
_GRAPHIC_EXT = (".png", ".gif", ".webp", ".bmp", ".svg")
_WORD_SUFFIX = re.compile(r"(?:[-_ ](?:hdr|pano|edit|edited|bearbeitet|enhanced(?:-nr|-sr)?|denoise|dxo|nr|lr|"
                          r"export|copy|kopie))+$", re.I)
_NUMBER_SUFFIX = re.compile(r"[-_ ]\d{1,2}$")
_COPY_SUFFIX = re.compile(r"\s*\(\d+\)$")  # "IMG_1234 (1).jpg", as browsers name a second download

SOURCES = {
    "sibling": ("Same-name file", "Location/Same-name file"),
    "gpx": ("GPX track", "Location/GPX"),
    "nearby": ("Nearby photo", "Location/Nearby photo"),
    "map": ("Placed on the map", "Location/Map"),
}


def _noop(done: int, total: int) -> None:
    pass


def place_zone(lat: float, lon: float) -> str | None:
    """The time zone at a position ("America/Denver"), from a map that comes with the tool."""
    try:
        name = get_tz(lon, lat)
        ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return name or None


def lacks_zone(name: str | None) -> bool:
    """No time zone of its own: none, or UTC, which Immich assumes for camera clocks and videos."""
    zone = zone_of(name)
    return zone is None or zone == timezone.utc or (isinstance(zone, ZoneInfo) and zone.key in {"UTC", "Etc/UTC"})


def local_stamp(instant: str, zone: str) -> str:
    """A capture instant as the wall clock time at the place, e.g. "2022-08-25T13:45:44.000-06:00"."""
    return datetime.fromisoformat(instant).astimezone(ZoneInfo(zone)).isoformat(timespec="milliseconds")


@dataclass
class GeoOptions:
    track_ids: list[str] | None = None  # None: all tracks
    use_tracks: bool = True
    # An explicit time range (UTC) to search in, in addition to the tracks' time spans.
    start: datetime | None = None
    end: datetime | None = None
    album_id: str | None = None
    # Time zone of camera clocks for photos that do not store one, and whether to trust a stored one.
    camera_tz: str = "UTC"
    use_photo_tz: bool = True
    # Added to the camera's time to get the real time (e.g. 3600 if the camera was an hour behind).
    offset_s: int = 0
    # The same per camera (by its name, e.g. "Canon EOS 80D"); cameras not listed use offset_s.
    camera_offsets: dict[str, int] = field(default_factory=dict)
    tolerance_min: float = 10
    max_gap_min: float = 15
    use_nearby: bool = True
    nearby_min: float = 10
    use_siblings: bool = True
    # Also list photos that already have a location (to correct a wrong one on the map).
    include_located: bool = False
    # Work out the clock offset of cameras not in camera_offsets from photos of the same moments.
    auto_clocks: bool = True

    def offset_for(self, camera: str) -> int:
        """The offset entered for this camera (or for all)."""
        return self.camera_offsets.get(camera, self.offset_s) if camera else self.offset_s

    def to_dict(self) -> dict[str, Any]:
        return {**{k: v for k, v in self.__dict__.items() if k not in {"start", "end"}},
                "start": self.start.isoformat() if self.start else None,
                "end": self.end.isoformat() if self.end else None}


@dataclass
class _Located:
    """Photos with a location, sorted by time (unix seconds)."""

    instants: list[float] = field(default_factory=list)
    assets: list[Asset] = field(default_factory=list)


def looks_like_screenshot(asset: Asset) -> bool:
    """Screenshots and graphics, which usually need no location."""
    name = asset.file_name.lower()
    return bool(_SCREENSHOT.search(name)) or (name.endswith(_GRAPHIC_EXT) and not asset.camera)


def sibling_key(file_name: str) -> str:
    """IMG_1234.CR2, IMG_1234-HDR.dng, IMG_1234_edited.jpg, IMG_1234-2.jpg and IMG_1234 (1).jpg all give
    "img_1234". A short number is only taken off if a longer one remains, so that "Holiday 1.jpg" and
    "Holiday 2.jpg" stay different photos."""
    stem = _COPY_SUFFIX.sub("", file_name.rsplit(".", 1)[0].strip())
    while True:
        shorter = _WORD_SUFFIX.sub("", stem)
        m = _NUMBER_SUFFIX.search(shorter)
        if m and re.search(r"\d{3,}", shorter[:m.start()]):
            shorter = shorter[:m.start()]
        if shorter == stem:
            return stem.lower()
        stem = shorter


def photo_instant(asset: Asset, camera_tz: ZoneInfo, use_photo_tz: bool) -> datetime | None:
    """When the camera's clock says the photo was taken, as an instant."""
    if use_photo_tz and asset.time_zone and asset.taken_at and zone_of(asset.time_zone):
        return asset.taken_at
    if asset.local_datetime:
        return asset.local_datetime.replace(tzinfo=camera_tz).astimezone(timezone.utc)
    return asset.taken_at


def _as_it_was(asset: Asset, old: dict[str, Any], zoneless: bool) -> Asset:
    """The photo with the capture time it had before a change (see history.snapshot)."""
    def parse(text: str | None) -> datetime | None:
        return datetime.fromisoformat(text) if text else None

    return replace(asset, taken_at=parse(old.get("taken_at")), local_datetime=parse(old.get("local")),
                   time_zone=None if zoneless else old.get("time_zone"))


def _confidence(match: dict[str, Any]) -> str:
    source, diff = match["source"], match["time_diff_s"]
    if source in {"sibling", "map"}:
        return "high"
    if source == "gpx":
        return "high" if diff <= 120 else "medium" if diff <= 600 else "low"
    # Nearby photos: the same camera shares the clock; another camera's clock may be off.
    if match.get("same_camera"):
        return "high" if diff <= 120 else "medium" if diff <= 600 else "low"
    return "medium" if diff <= 300 else "low"


def _merge(windows: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for start, end in sorted(windows):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


class TooManyPhotos(ValueError):
    pass


class GeoTagger:
    def __init__(self, settings: Settings, immich: ImmichClient, store: Store) -> None:
        self.settings = settings
        self.immich = immich
        self.store = store
        self.history = History(store, immich)

    # --- tracks -----------------------------------------------------------------------------

    def add_track(self, file_name: str, data: bytes) -> dict[str, Any]:
        parsed: ParsedGpx = parse_gpx(data, file_name)
        track_id = uuid.uuid4().hex[:12]
        points = [[p.lat, p.lon, p.ele, p.time.timestamp() if p.time else None] for p in parsed.points]
        # A recorded track only happened once; a planned route may be walked on several days.
        if parsed.has_times and (same := self.store.find_track(points)) is not None:
            raise GpxError(f"This track is already uploaded as “{same['name']}”.")
        self.store.save_track(track_id, parsed.name, file_name, points)
        return self.track_summary(track_id)

    def _points(self, row: dict[str, Any]) -> list[TrackPoint]:
        utc = timezone.utc
        return [TrackPoint(lat, lon, ele, datetime.fromtimestamp(t, utc) if t is not None else None)
                for lat, lon, ele, t in row["points"]]

    def _timed_points(self, row: dict[str, Any]) -> list[TrackPoint] | None:
        """The track's points with times, or None for a route without times that has no times set yet."""
        points = self._points(row)
        if all(p.time is not None for p in points):
            return points
        if row["start"] and row["end"]:
            return with_times(points, datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"]))
        return None

    def tracks(self) -> list[dict[str, Any]]:
        return [self._summary(row) for row in self.store.tracks()]

    def track_summary(self, track_id: str) -> dict[str, Any]:
        row = self.store.track(track_id)
        if row is None:
            raise KeyError(track_id)
        return self._summary(row)

    def _summary(self, row: dict[str, Any]) -> dict[str, Any]:
        points = self._points(row)
        timed = self._timed_points(row)
        has_times = all(p.time is not None for p in points)
        return {
            "id": row["id"], "name": row["name"], "file_name": row["file_name"], "created_at": row["created_at"],
            "points": len(points), "distance_km": round(total_distance_m(points) / 1000, 1),
            "has_times": has_times, "needs_times": timed is None,
            "start": timed[0].time.isoformat() if timed else None,  # type: ignore[union-attr]
            "end": timed[-1].time.isoformat() if timed else None,  # type: ignore[union-attr]
            "line": simplify(points),
        }

    def set_track_times(self, track_id: str, start: datetime, end: datetime) -> dict[str, Any]:
        """Times for a route without times (e.g. a planned Komoot tour): start and end of the walk."""
        if end <= start:
            raise ValueError("The end time must be after the start time.")
        self.store.set_track_times(track_id, start.astimezone(timezone.utc).isoformat(),
                                   end.astimezone(timezone.utc).isoformat())
        return self.track_summary(track_id)

    def rename_track(self, track_id: str, name: str) -> dict[str, Any]:
        if not name.strip():
            raise ValueError("The name must not be empty.")
        self.store.rename_track(track_id, name.strip()[:200])
        return self.track_summary(track_id)

    def delete_track(self, track_id: str) -> None:
        self.store.delete_track(track_id)

    def _load_tracks(self, ids: list[str] | None) -> list[tuple[str, str, Track]]:
        out = []
        for row in self.store.tracks(ids=ids):
            timed = self._timed_points(row)
            if timed:
                assumed = any(r[3] is None for r in row["points"])
                out.append((row["id"], row["name"], Track(timed, assumed_times=assumed)))
        return out

    # --- finding suggestions ----------------------------------------------------------------

    def find(self, opts: GeoOptions, progress: Progress = _noop) -> dict[str, Any]:
        """Search Immich for photos without a location in the tracks' time spans (and/or the given range)
        and store a suggestion for each. Replaces the previous suggestions."""
        cam_tz = ZoneInfo(opts.camera_tz)
        tol = timedelta(minutes=opts.tolerance_min)
        max_gap = timedelta(minutes=opts.max_gap_min)
        largest_offset = timedelta(seconds=max([abs(opts.offset_s), *map(abs, opts.camera_offsets.values())]))
        tracks = self._load_tracks(opts.track_ids) if opts.use_tracks else []

        scopes, whole_album = self._scopes(opts, tracks, tol)
        slack = _TZ_SLACK + largest_offset + tol + timedelta(minutes=opts.nearby_min)
        assets: dict[str, Asset] = {}
        fetch: list[tuple[datetime, datetime]] = []
        check_clocks, clock_note = opts.auto_clocks, ""
        if whole_album:
            assets = {a.id: a for a in self.immich.album_all_assets(opts.album_id)}  # type: ignore[arg-type]
            progress(1, 1)
        elif check_clocks:
            # A day more on both sides: photos of a clock that is that far off, and what shows that it is.
            try:
                wide = slack + timedelta(seconds=clocks.SPAN_S)
                assets, fetch = self._read(scopes, wide, opts.album_id, progress)
            except TooManyPhotos:
                check_clocks, clock_note = False, "Too many photos around this time to check the camera clocks."
        if not whole_album and not fetch:
            assets, fetch = self._read(scopes, slack, opts.album_id, progress)
        if len(assets) > MAX_ASSETS:
            raise ValueError(f"More than {MAX_ASSETS} photos in this album.")
        # Live Photo videos are hidden in Immich and follow their photo; locked photos stay private.
        assets = {aid: a for aid, a in assets.items() if a.shown}

        self.forget_utc(assets.values())
        # Only the owner of a photo can change it; a partner's photos still help as references.
        own = {aid for aid, a in assets.items() if self.immich.is_mine(a)}
        corrected, no_time = set(self.store.clock_corrected()), self.store.no_time_ids()
        checked = clocks.CameraClocks()
        if check_clocks:
            cameras = {a.camera for a in assets.values() if a.id in own and a.camera and not a.has_location
                       and not clocks.is_phone(a.camera_make, a.camera_model) and a.camera not in opts.camera_offsets}
            if cameras:
                try:
                    checked = self.check_camera_clocks(
                        scopes, cam_tz, opts.use_photo_tz, lambda a: a.camera in cameras,
                        around=[a for a in assets.values() if a.camera in cameras] if whole_album else None,
                        assets=None if opts.album_id else assets)[0]
                except TooManyPhotos:
                    clock_note = "Too many photos around this time to check the camera clocks."

        def offset_of(a: Asset, raw: datetime) -> int:
            """What to add to the photo's clock time: nothing if this tool corrected it before."""
            if a.id in corrected:
                return 0
            if a.camera and a.camera in opts.camera_offsets:
                return opts.camera_offsets[a.camera]
            found = checked.offset(a.camera, raw.timestamp())
            return opts.offset_s if found is None else found

        def in_scope(t: datetime) -> bool:
            return whole_album or any(a <= t <= b for a, b in scopes)

        skip = {item["id"] for item in self.store.no_location()}
        by_key: dict[str, list[Asset]] = {}
        with_location: list[tuple[float, Asset]] = []
        # Unlocated photos with their corrected time and their camera's own clock time.
        unlocated: list[tuple[Asset, datetime, datetime]] = []
        offsets: dict[str, int] = {}
        real: dict[str, datetime] = {}  # when each photo was taken, as far as known
        for a in assets.values():
            t = photo_instant(a, cam_tz, opts.use_photo_tz)
            if t is None:
                continue
            offsets[a.id] = offset_of(a, t)
            real[a.id] = t + timedelta(seconds=offsets[a.id])
            if a.has_location:
                by_key.setdefault(sibling_key(a.file_name), []).append(a)
                with_location.append((t.timestamp(), a))
            elif a.id not in skip and a.id in own:
                unlocated.append((a, t + timedelta(seconds=offsets[a.id]), t))
        with_location.sort(key=lambda x: x[0])
        # By their corrected times: some photos of a camera may be corrected already, others not.
        by_time = sorted(((ts + offsets[a.id], a) for ts, a in with_location), key=lambda x: x[0])
        located = _Located([ts for ts, _ in by_time], [a for _, a in by_time])
        by_camera: dict[str, _Located] = {}
        for ts, a in by_time:
            if a.camera:
                cam = by_camera.setdefault(a.camera, _Located())
                cam.instants.append(ts)
                cam.assets.append(a)

        hints = self._shift_hints(unlocated, tracks, tol, max_gap) if tracks else []
        candidates = sorted(((a, t, raw) for a, t, raw in unlocated if in_scope(t)), key=lambda x: x[1])
        window = timedelta(minutes=opts.nearby_min)

        results: dict[str, dict[str, Any]] = {}
        sources: Counter[str] = Counter()
        steps = len(fetch) + len(candidates)
        for i, (a, t, _) in enumerate(candidates):
            item = self._base(a, t, opts, cam_tz, offsets[a.id])
            timed = a.id not in no_time
            match = (self._sibling(a, by_key, real, corrected) if opts.use_siblings else None) \
                or (self._on_tracks(t, tracks, tol, max_gap) if timed else None) \
                or (self._nearby(a, t, located, by_camera, window) if opts.use_nearby and timed else None)
            if match:
                item.update(match, status="ok", confidence=_confidence(match))
                sources[match["source"]] += 1
            else:
                item.update(status="no_match", reason=self._reason(t, tracks, opts.use_nearby) if timed
                            else "Dated with this tool without a time of day.")
            results[a.id] = item
            progress(len(fetch) + i + 1, steps)

        located_listed = relocated = 0
        # Recorded tracks only: a planned route's times are a guess.
        recorded = [t for t in tracks if not t[2].assumed_times]
        if opts.include_located:
            placed = self._placed_by_hand(with_location)
            for ts, a in with_location:
                raw = datetime.fromtimestamp(ts, timezone.utc)
                t = raw + timedelta(seconds=offsets[a.id])
                if a.id in skip or a.id not in own or a.id in no_time or not in_scope(t):
                    continue
                # Only the tracks can say a location is wrong: other photos may share the same wrong one
                # (e.g. a whole day placed at one point on the map). Phones record their own position:
                # theirs is left alone, unless it was clearly set by hand.
                own_gps = clocks.is_phone(a.camera_make, a.camera_model) and a.id not in placed
                # A position set by hand is worse than even a planned route with times entered by the user.
                usable = tracks if a.id in placed else recorded
                match, keep = None, ""
                if own_gps:
                    keep = "probably the phone's own GPS, which is kept"
                elif not usable:
                    keep = "no recorded GPX track to compare with (planned routes only correct photos placed by hand)" \
                        if tracks else "no GPX track used"
                else:
                    match = self._on_tracks(t, usable, tol, max_gap)
                    if match is None:
                        keep = self._off_track(t, usable)
                    elif distance_m(TrackPoint(a.latitude, a.longitude),  # type: ignore[arg-type]
                                    TrackPoint(match["lat"], match["lon"])) < RELOCATE_MIN_M:
                        match, keep = None, "matches the track"
                # Without a track position, the time was not used, so it is not corrected either.
                item = self._base(a, t if match else raw, opts, cam_tz, offsets[a.id] if match else 0)
                item.update(current_lat=a.latitude, current_lon=a.longitude)
                if match:
                    item.update(match, status="ok", confidence=_confidence(match))
                    relocated += 1
                else:
                    item.update(status="located", keep_reason=keep)
                results[a.id] = item
                located_listed += 1

        self.store.save_suggestions(TABLE, results, replace_all=True)
        cameras = self._camera_stats(unlocated, candidates, results, offsets)
        self._located_stats(cameras, results)
        self._clock_stats(cameras, unlocated, candidates, opts, checked, corrected)
        run = {
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "options": opts.to_dict(),
            "track_ids": [tid for tid, _, _ in tracks],
            "searched": len(assets), "with_location": len(located.assets), "candidates": len(candidates),
            "suggested": sum(sources.values()), "sources": dict(sources), "hints": hints, "cameras": cameras,
            "clock_note": clock_note, "whole_album": whole_album,
            "located_listed": located_listed, "relocated": relocated,
            "no_location_needed": sum(1 for a in assets.values() if a.id in skip),
            "located": [[round(a.latitude, 6), round(a.longitude, 6)] for a in located.assets[:3000]
                        if a.latitude is not None and a.longitude is not None],
        }
        self.store.set_value(RUN_KEY, run)
        return {k: v for k, v in run.items() if k != "located"}

    def _base(self, a: Asset, t: datetime, opts: GeoOptions, cam_tz: ZoneInfo, offset: int) -> dict[str, Any]:
        item: dict[str, Any] = {
            "file_name": a.file_name, "type": a.type, "camera": a.camera,
            "local": a.local_datetime.isoformat() if a.local_datetime else None,
            "time_zone": a.time_zone, "instant": t.isoformat(),
        }
        if looks_like_screenshot(a):
            item["screenshot"] = True
        if offset:
            # The corrected capture time, in the photo's own zone if it has one, else the camera zone.
            own = a.time_zone if opts.use_photo_tz and zone_of(a.time_zone) else None
            zone = zone_of(own) or cam_tz
            item["corrected"] = t.astimezone(zone).isoformat(timespec="milliseconds")
            item["corrected_tz"] = iana_name(own) if own else opts.camera_tz
            item["offset_s"] = offset
        return item

    @staticmethod
    def _sibling(a: Asset, by_key: dict[str, list[Asset]], real: dict[str, datetime],
                 corrected: set[str]) -> dict[str, Any] | None:
        """Another version of the same shot that has a location: same name, same camera clock time.

        The camera clock time (not the instant) is compared: a RAW file without a time zone and its JPEG
        export with one show the same clock time, while Immich may store instants hours apart. Only if this
        tool corrected the time of one of the two, their real times are compared.
        """
        def apart(other: Asset) -> timedelta:
            if (a.id in corrected) != (other.id in corrected):
                return abs(real[a.id] - real[other.id])
            if a.local_datetime is None or other.local_datetime is None:
                return timedelta.max
            return abs(a.local_datetime - other.local_datetime)

        close = [o for o in by_key.get(sibling_key(a.file_name), []) if apart(o) <= _SIBLING_WINDOW]
        if not close:
            return None
        best = min(close, key=apart)
        return {"source": "sibling", "lat": best.latitude, "lon": best.longitude, "ele": None,
                "detail": best.file_name, "ref_id": best.id, "time_diff_s": 0.0, "method": "copied"}

    @staticmethod
    def _off_track(t: datetime, tracks: list[tuple[str, str, Track]]) -> str:
        """Why a photo's time finds no track position, with the distance in time to the nearest track (a hint
        at a wrong camera clock)."""
        if any(track.start <= t <= track.end for _, _, track in tracks):
            return "taken during a long pause in the recording"
        gap, before = min((track.start - t, True) if t < track.start else (t - track.end, False)
                          for _, _, track in tracks)
        return f"outside the tracks' time span (nearest track: {_format_span(gap)} {'later' if before else 'earlier'})"

    @staticmethod
    def _scopes(opts: GeoOptions, tracks: list[tuple[str, str, Track]], tol: timedelta
                ) -> tuple[list[tuple[datetime, datetime]], bool]:
        """The time spans to search: the tracks' and the range entered; or the whole album."""
        scopes: list[tuple[datetime, datetime]] = [(t.start - tol, t.end + tol) for _, _, t in tracks]
        if opts.start and opts.end:
            if opts.end <= opts.start:
                raise ValueError("The end of the time range is before its start.")
            scopes.append((opts.start, opts.end))
        whole_album = not scopes and bool(opts.album_id)
        if not scopes and not whole_album:
            raise ValueError("Select a GPX track with times, enter a time range, or choose an album.")
        return _merge(scopes), whole_album

    def check_clocks(self, opts: GeoOptions, progress: Progress = _noop) -> dict[str, Any]:
        """For each camera, work out its clock offset by comparing its photos with photos whose clock is right
        (phones), in the search's time span and a day around it. Writes nothing."""
        tracks = self._load_tracks(opts.track_ids) if opts.use_tracks else []
        scopes, whole_album = self._scopes(opts, tracks, timedelta(minutes=opts.tolerance_min))
        album = self.immich.album_all_assets(opts.album_id) if opts.album_id else []
        if whole_album and not any(a.taken_at for a in album):
            raise ValueError("No photos with a date in this album.")
        ids = {a.id for a in album}
        checked, info = self.check_camera_clocks(
            scopes, ZoneInfo(opts.camera_tz), opts.use_photo_tz,
            lambda a: not ids or a.id in ids, around=album if whole_album else None,
            progress=progress)
        for c in checked.rows:
            c["current_s"] = opts.offset_for(c["camera"])
        return {"cameras": checked.rows, **info}

    def check_camera_clocks(self, scopes: list[tuple[datetime, datetime]], cam_tz: ZoneInfo, use_photo_tz: bool,
                            wanted: Callable[[Asset], bool], *, around: list[Asset] | None = None,
                            assets: dict[str, Asset] | None = None, recheck: str = "", progress: Progress = _noop
                            ) -> tuple[clocks.CameraClocks, dict[str, Any]]:
        """The clock offsets of cameras in these time spans, from phone photos of the same moments in the spans
        and a day around them.

        `wanted` tells whose clocks to check. `around` are photos to check around instead of the spans;
        `assets` are the photos already read for the spans (else they are read here). Photos whose time this
        tool corrected count with what the camera's clock had said; with `recheck`, their present times are
        checked too, as a camera of their own (its name with this added). Raises TooManyPhotos.
        """
        span = timedelta(seconds=clocks.SPAN_S) + _TZ_SLACK
        if around is not None:
            scopes = [(a.taken_at, a.taken_at) for a in around if a.taken_at]
        windows = _merge([(a - span, b + span) for a, b in scopes])
        if assets is None:
            assets = {}
            for i, (a, b) in enumerate(windows):
                assets.update((x.id, x) for x in self.immich.assets_taken_between(a, b))  # all cameras
                if len(assets) > MAX_ASSETS:
                    raise TooManyPhotos(f"More than {MAX_ASSETS} photos in this time span. Use a shorter range.")
                progress(i + 1, len(windows) + 1)

        self.forget_utc(assets.values())
        # Times written with this tool say nothing about a camera's clock.
        corrected = self.store.clock_corrected()
        written = self.store.date_written_ids() - corrected.keys()
        zoneless = self.store.zoneless_ids()
        refs: list[clocks.Shot] = []
        cams: dict[str, list[clocks.Shot]] = {}
        devices: dict[str, dict[str, Any]] = {}
        for a in assets.values():
            if not a.shown or a.local_datetime is None or not a.camera or a.id in written:
                continue
            local = a.local_datetime.isoformat()
            phone = clocks.is_phone(a.camera_make, a.camera_model)
            d = devices.setdefault(a.camera, {"camera": a.camera, "phone": phone, "photos": 0})
            d["photos"] += 1
            if phone:  # its clock sets itself: the reference
                t = photo_instant(a, cam_tz, True)
                if t is not None:
                    refs.append(clocks.Shot(a.id, a.file_name, a.camera, t.timestamp(), local))
            # A partner's camera of the same model has a clock of its own.
            elif a.type == "IMAGE" and self.immich.is_mine(a) and wanted(a):
                # Read like the search does, so that the offset found is the one the search needs.
                times = {a.camera: a}
                if a.id in corrected:
                    before = _as_it_was(a, corrected[a.id], a.id in zoneless)
                    times = {a.camera: before, **({a.camera + recheck: a} if recheck else {})}
                for name, x in times.items():
                    if (t := photo_instant(x, cam_tz, use_photo_tz)) is not None:
                        cams.setdefault(name, []).append(clocks.Shot(
                            a.id, a.file_name, a.camera, t.timestamp(),
                            x.local_datetime.isoformat() if x.local_datetime else None))

        smart = {"available": True, "error": ""}

        def similar(shot: clocks.Shot) -> list[str]:
            if not smart["available"]:
                return []
            t = datetime.fromtimestamp(shot.ts, timezone.utc)
            try:
                return [x.id for x in self.immich.similar_assets(shot.id, taken_after=t - span,
                                                                 taken_before=t + span)]
            except ImmichError as exc:
                smart.update(available=False, error=str(exc))
                return []

        def utc_offset(ts: float) -> float:
            return datetime.fromtimestamp(ts, cam_tz).utcoffset().total_seconds()  # type: ignore[union-attr]

        todo = [(name, group) for name in sorted(cams, key=lambda n: -len(cams[n]))
                for group in clocks.periods(cams[name], utc_offset)]
        rows = []
        for i, (name, group) in enumerate(todo):
            start, end = group[0].ts, group[-1].ts
            near = [r for r in refs if start - clocks.SPAN_S - clocks.MATCH_S <= r.ts <= end + clocks.SPAN_S
                    + clocks.MATCH_S]
            found = clocks.estimate(group, near, similar if near else None)
            rows.append({"camera": name, "photos": len(group), "start": start, "end": end,
                         "utc_offset": utc_offset(start), **found})
            progress(len(windows) + i + 1, len(windows) + len(todo))
        return clocks.CameraClocks(rows), {
            "references": len(refs), "smart_search": smart["available"], "smart_search_error": smart["error"],
            "devices": sorted(devices.values(), key=lambda d: (d["phone"], -d["photos"]))}

    def _placed_by_hand(self, with_location: list[tuple[float, Asset]]) -> set[str]:
        """Photos whose location was written with this tool, or that share their exact point with photos
        taken hours apart (placed together on a map)."""
        points: dict[tuple[float, float], list[tuple[float, str]]] = {}
        for ts, a in with_location:
            points.setdefault((round(a.latitude, 5), round(a.longitude, 5)), []).append((ts, a.id))  # type: ignore[arg-type]
        placed = self.store.location_written_ids()
        for group in points.values():
            times = [ts for ts, _ in group]
            if len(group) >= SHARED_POINT_PHOTOS and max(times) - min(times) > SHARED_POINT_SPAN.total_seconds():
                placed.update(aid for _, aid in group)
        return placed

    @staticmethod
    def _on_tracks(t: datetime, tracks: list[tuple[str, str, Track]], tol: timedelta,
                   max_gap: timedelta) -> dict[str, Any] | None:
        best = None
        for tid, name, track in tracks:
            if not track.covers(t, tol):
                continue
            pos = track.position_at(t, tolerance=tol, max_gap=max_gap)
            if pos and (best is None or pos.time_diff_s < best[2].time_diff_s):
                best = (tid, name, pos)
        if best is None:
            return None
        tid, name, pos = best
        return {"source": "gpx", "lat": pos.lat, "lon": pos.lon,
                "ele": round(pos.ele, 1) if pos.ele is not None else None,
                "detail": name, "ref_id": tid, "time_diff_s": round(pos.time_diff_s), "method": pos.method}

    @classmethod
    def _nearby(cls, a: Asset, t: datetime, located: _Located, by_camera: dict[str, _Located],
                window: timedelta) -> dict[str, Any] | None:
        """Position from photos with a location taken shortly before/after.

        Photos of the same camera come first: they share its clock, so a wrong offset does not matter. Other
        cameras (e.g. a phone) only count if the same camera has nothing close enough, and give a lower
        confidence.
        """
        same = by_camera.get(a.camera) if a.camera else None
        match = cls._neighbours(t, same, window) if same else None
        if match:
            match["same_camera"] = True
            return match
        match = cls._neighbours(t, located, window)
        if match:
            match["same_camera"] = False
        return match

    @staticmethod
    def _neighbours(t: datetime, located: _Located, window: timedelta) -> dict[str, Any] | None:
        if not located.instants:
            return None
        ts, w = t.timestamp(), window.total_seconds()
        i = bisect.bisect_left(located.instants, ts)
        before = i - 1 if i > 0 and ts - located.instants[i - 1] <= w else None
        after = i if i < len(located.instants) and located.instants[i] - ts <= w else None
        if before is None and after is None:
            return None
        if before is not None and after is not None and located.instants[after] > located.instants[before]:
            a, b = located.assets[before], located.assets[after]
            gap = located.instants[after] - located.instants[before]
            pa = TrackPoint(a.latitude, a.longitude)  # type: ignore[arg-type]
            pb = TrackPoint(b.latitude, b.longitude)  # type: ignore[arg-type]
            if distance_m(pa, pb) / gap <= MAX_SPEED_M_S:
                f = (ts - located.instants[before]) / gap
                diff = min(ts - located.instants[before], located.instants[after] - ts)
                nearest = a if ts - located.instants[before] <= located.instants[after] - ts else b
                return {"source": "nearby", "lat": pa.lat + (pb.lat - pa.lat) * f,
                        "lon": pa.lon + (pb.lon - pa.lon) * f, "ele": None, "detail": nearest.file_name,
                        "ref_id": nearest.id, "time_diff_s": round(diff),
                        "method": "interpolated"}
            # Too far apart for the time between them (a wrong clock or a flight): take the nearer one.
            before, after = (before, None) if ts - located.instants[before] <= located.instants[after] - ts \
                else (None, after)
        k = before if before is not None else after
        ref = located.assets[k]  # type: ignore[index]
        return {"source": "nearby", "lat": ref.latitude, "lon": ref.longitude, "ele": None, "detail": ref.file_name,
                "ref_id": ref.id, "time_diff_s": round(abs(ts - located.instants[k])),  # type: ignore[index]
                "method": "nearest"}

    @staticmethod
    def _reason(t: datetime, tracks: list[tuple[str, str, Track]], use_nearby: bool) -> str:
        if not tracks:
            return "No photo with a location close enough in time." if use_nearby else "No GPX track used."
        if any(track.start <= t <= track.end for _, _, track in tracks):
            return "Taken during a long pause in the recording."
        return "Outside the tracks' time span."

    @staticmethod
    def _shift_hints(unlocated: list[tuple[Asset, datetime, datetime]], tracks: list[tuple[str, str, Track]],
                     tol: timedelta, max_gap: timedelta) -> list[dict[str, Any]]:
        """Per camera: if many more of its photos fit the tracks with its clock shifted by whole hours, its
        time zone (or summer time) is probably set wrong."""
        def fits(t: datetime) -> bool:
            return any(track.covers(t, tol) and track.position_at(t, tolerance=tol, max_gap=max_gap)
                       for _, _, track in tracks)

        by_camera: dict[str, list[datetime]] = {}
        for a, t, _ in unlocated:
            by_camera.setdefault(a.camera, []).append(t)
        hints = []
        for camera, times in sorted(by_camera.items()):
            counts = {h: sum(1 for t in times if fits(t + timedelta(hours=h))) for h in range(-14, 15)}
            best = max(counts, key=lambda h: (counts[h], -abs(h)))
            if best != 0 and counts[best] >= 3 and counts[best] >= 1.5 * counts[0] + 1:
                hints.append({"camera": camera, "hours": best, "matches": counts[best], "current": counts[0]})
        return hints

    @staticmethod
    def _camera_stats(unlocated: list[tuple[Asset, datetime, datetime]],
                      candidates: list[tuple[Asset, datetime, datetime]],
                      results: dict[str, dict[str, Any]], offsets: dict[str, int]) -> list[dict[str, Any]]:
        """The cameras of the photos without a location near the searched time, with a sample of their photos
        (for working out a clock offset, also when the offset is so wrong that none is in the time span)."""
        stats: dict[str, dict[str, Any]] = {}
        for a, t, raw in sorted(unlocated, key=lambda x: x[2]):
            s = stats.setdefault(a.camera, {"camera": a.camera, "without_location": 0, "in_scope": 0, "suggested": 0,
                                            "offset_s": 0, "photos": []})
            s["without_location"] += 1
            if len(s["photos"]) < 100:
                s["photos"].append({"id": a.id, "file_name": a.file_name, "type": a.type,
                                    "local": a.local_datetime.isoformat() if a.local_datetime else None,
                                    "instant": raw.isoformat()})
        used: dict[str, Counter[int]] = {}
        for a, _, _ in candidates or unlocated:
            used.setdefault(a.camera, Counter())[offsets[a.id]] += 1
        for a, _, _ in candidates:
            stats[a.camera]["in_scope"] += 1
            if results.get(a.id, {}).get("status") == "ok":
                stats[a.camera]["suggested"] += 1
        for camera, counts in used.items():  # the offset most of its photos got
            stats[camera]["offset_s"] = counts.most_common(1)[0][0]
        return sorted(stats.values(), key=lambda s: (-s["without_location"], s["camera"]))

    def forget_utc(self, assets: Iterable[Asset]) -> None:
        """Photos that had no time zone before this tool changed (and restored) their date still have none."""
        zoneless = self.store.zoneless_ids()
        for a in assets:
            if a.id in zoneless and lacks_zone(a.time_zone):
                a.time_zone = None

    def _read(self, scopes: list[tuple[datetime, datetime]], slack: timedelta, album_id: str | None,
              progress: Progress) -> tuple[dict[str, Asset], list[tuple[datetime, datetime]]]:
        """The photos in these time spans (widened by `slack`), and the spans read. Raises TooManyPhotos."""
        fetch = _merge([(a - slack, b + slack) for a, b in scopes])
        assets: dict[str, Asset] = {}
        for i, (a, b) in enumerate(fetch):
            for asset in self.immich.assets_taken_between(a, b, album_id):
                assets[asset.id] = asset
            if len(assets) > MAX_ASSETS:
                raise TooManyPhotos(f"More than {MAX_ASSETS} photos in this time span. Select fewer tracks "
                                    "or a shorter range.")
            progress(i + 1, len(fetch))
        return assets, fetch

    @staticmethod
    def _clock_stats(cameras: list[dict[str, Any]], unlocated: list[tuple[Asset, datetime, datetime]],
                     candidates: list[tuple[Asset, datetime, datetime]], opts: GeoOptions,
                     checked: clocks.CameraClocks, corrected: set[str]) -> None:
        """Per camera, where its clock offset comes from: "set" by the user, "detected", a "phone" (none
        needed), "unknown" (checked without a result) or "not checked"; and the checks its photos used."""
        phones = {a.camera for a, _, _ in unlocated if clocks.is_phone(a.camera_make, a.camera_model)}
        uses: dict[str, dict[int, dict[str, Any]]] = {}
        for a, _, raw in candidates or unlocated:
            if a.id not in corrected and (row := checked.at(a.camera, raw.timestamp())) is not None:
                uses.setdefault(a.camera, {})[id(row)] = row
        for c in cameras:
            rows = sorted(uses.get(c["camera"], {}).values(), key=lambda r: r["start"])
            c["checks"] = [{
                "start": datetime.fromtimestamp(r["start"], timezone.utc).isoformat(timespec="seconds"),
                "end": datetime.fromtimestamp(r["end"], timezone.utc).isoformat(timespec="seconds"),
                "offset_s": r["offset"], "confidence": r["confidence"] if r["offset"] is not None else "none",
                "moments": r["moments"], "pairs_agreeing": r["pairs_agreeing"],
                "inherited": r.get("inherited", False)} for r in rows]
            c["clock"] = "set" if c["camera"] in opts.camera_offsets else "phone" if c["camera"] in phones \
                else "detected" if any(r["offset"] is not None for r in rows) \
                else "unknown" if rows else "not checked"

    @staticmethod
    def _located_stats(cameras: list[dict[str, Any]], results: dict[str, dict[str, Any]]) -> None:
        """Per camera, the listed photos that already have a location: how many move to a track, and why the
        others keep theirs."""
        by_name = {c["camera"]: c for c in cameras}
        for item in results.values():
            if item.get("current_lat") is None:
                continue
            c = by_name.get(item["camera"])
            if c is None:
                c = by_name[item["camera"]] = {"camera": item["camera"], "without_location": 0, "in_scope": 0,
                                               "suggested": 0, "offset_s": item.get("offset_s", 0),
                                               "photos": []}
                cameras.append(c)
            c["with_location"] = c.get("with_location", 0) + 1
            if item.get("status") == "ok":
                c["moved"] = c.get("moved", 0) + 1
            else:
                reason = (item.get("keep_reason") or "kept").split(" (")[0]
                kept = c.setdefault("kept", {})
                kept[reason] = kept.get(reason, 0) + 1

    # --- clock offsets --------------------------------------------------------------------------

    def clock_candidates(self, asset_id: str, *, camera_tz: str, use_photo_tz: bool = True, hours: float = 6,
                         limit: int = 200) -> dict[str, Any]:
        """Photos of other cameras (e.g. a phone) taken around the time this photo's camera shows, to pick the
        one of the same moment: the difference of their times is the camera's clock offset."""
        tz = ZoneInfo(camera_tz)
        a = self.immich.asset(asset_id)
        self.forget_utc([a])
        t = photo_instant(a, tz, use_photo_tz)
        if t is None:
            raise ValueError("This photo has no date.")
        window = timedelta(hours=hours)
        others = []
        for o in self.immich.assets_taken_between(t - window - _TZ_SLACK, t + window + _TZ_SLACK):
            if o.id == a.id or not o.shown or o.camera == a.camera:
                continue
            ot = photo_instant(o, tz, use_photo_tz)
            if ot is None or abs(ot - t) > window:
                continue
            others.append({"id": o.id, "file_name": o.file_name, "camera": o.camera, "type": o.type,
                           "local": o.local_datetime.isoformat() if o.local_datetime else None,
                           "has_time_zone": bool(o.time_zone), "delta_s": round((ot - t).total_seconds())})
        # In time order, so the user can scan for the same moment however far off the clock is.
        others.sort(key=lambda x: x["delta_s"])
        photo = {"id": a.id, "file_name": a.file_name, "camera": a.camera,
                 "local": a.local_datetime.isoformat() if a.local_datetime else None}
        return {"photo": photo, "others": others[:limit]}

    # --- reviewing --------------------------------------------------------------------------

    def run(self) -> dict[str, Any] | None:
        return self.store.get_value(RUN_KEY)

    def suggestions(self) -> dict[str, dict[str, Any]]:
        return self.store.suggestions(TABLE)

    def place(self, asset_ids: list[str], lat: float, lon: float, label: str = "") -> int:
        """Put the given photos at a point chosen on the map (as a suggestion, still to be written)."""
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Invalid coordinates.")
        if lat == 0 and lon == 0:
            raise ValueError("Immich treats 0, 0 as “no location”. Choose another point.")
        stored = self.store.suggestions(TABLE, asset_ids)
        for item in stored.values():
            item.update(status="ok", source="map", lat=lat, lon=lon, ele=None, detail=label[:200], ref_id=None,
                        time_diff_s=0, method="manual", confidence="high")
            item.pop("reason", None)
        self.store.save_suggestions(TABLE, stored)
        return len(stored)

    def discard(self, asset_ids: list[str]) -> None:
        self.store.delete_suggestions(TABLE, asset_ids)

    def mark_no_location(self, asset_ids: list[str]) -> int:
        """Remember that these photos need no location (screenshots, documents …); later searches skip them."""
        stored = self.store.suggestions(TABLE, asset_ids)
        self.store.mark_no_location({aid: stored.get(aid, {}).get("file_name", "") for aid in asset_ids})
        self.store.delete_suggestions(TABLE, asset_ids)
        return len(asset_ids)

    def unmark_no_location(self, asset_ids: list[str]) -> None:
        self.store.unmark_no_location(asset_ids)

    def no_location(self) -> list[dict[str, str]]:
        return self.store.no_location()

    def apply(self, asset_ids: list[str], *, fix_time: bool = False, local_time: bool = False,
              fix_cameras: list[str] | None = None, progress: Progress = _noop) -> dict[str, Any]:
        """Write the accepted locations to Immich. If asked (for all photos, or those of `fix_cameras`), also the
        clock-corrected times: for photos without a time zone as the time at the place, in its time zone.
        `local_time` sets that time also for photos whose clock was right."""
        fix = set(fix_cameras or [])
        asset_ids = list(dict.fromkeys(asset_ids))
        stored = self.store.suggestions(TABLE, asset_ids)
        # (0, 0) is never suggested, and Immich would take it for "no location".
        todo = [aid for aid in asset_ids if (stored.get(aid) or {}).get("status") == "ok"
                and (stored[aid]["lat"], stored[aid]["lon"]) != (0, 0)]
        refusals = Refusals()
        old: dict[str, tuple[str, dict[str, Any]]] = {}
        located: set[str] = set()
        dated: dict[str, tuple[str, dict[str, Any]]] = {}  # photo → "clock" or "localtime", what was written

        def write(aid: str) -> None:
            s = stored[aid]
            old[aid] = self.history.before(aid)
            self.immich.set_location([aid], s["lat"], s["lon"])
            located.add(aid)
            lacks = lacks_zone(s.get("time_zone")) and s.get("instant")
            if local_time and lacks and (place := place_zone(s["lat"], s["lon"])):
                kind, stamp, tz = "localtime", local_stamp(s["instant"], place), place
            elif (fix_time or s.get("camera") in fix) and s.get("corrected"):
                kind, stamp, tz = "clock", s["corrected"], s.get("corrected_tz")
                if lacks and (place := place_zone(s["lat"], s["lon"])):
                    stamp, tz = local_stamp(s["instant"], place), place
            else:
                return
            self.immich.set_date([aid], stamp, tz)
            dated[aid] = kind, {"date": stamp, "time_zone": tz}

        Change = tuple[str, str, dict[str, Any], dict[str, Any]]
        done: dict[str, list[str]] = {}
        location_changes: dict[str, list[Change]] = {}
        date_changes: dict[str, list[Change]] = {"clock": [], "localtime": []}
        try:
            write_all(todo, write, progress, failed=refusals.add)
        finally:
            # Also after an error part-way: log, tag and clear what was written, so nothing is written twice.
            for aid in todo:
                if aid not in located:
                    continue
                s, (name, before) = stored[aid], old[aid]
                name = name or s.get("file_name", "")
                location_changes.setdefault(s["source"], []).append(
                    (aid, name, before,
                     {"latitude": s["lat"], "longitude": s["lon"], "source": s["source"], "detail": s.get("detail")}))
                done.setdefault(s["source"], []).append(aid)
                if aid in dated:
                    kind, new = dated[aid]
                    date_changes[kind].append((aid, name, before, new))
            times, local_times = date_changes["clock"], date_changes["localtime"]
            for source, changes in location_changes.items():
                label, tag = SOURCES.get(source, (source, f"Location/{source}"))
                self.history.log("location", source, f"Location: {label}", self._tag_value(tag), changes)
            if times:
                offsets = {stored[aid].get("offset_s", 0) for aid, *_ in times}
                label = (f"Clock corrected by {_format_offset(offsets.pop())}" if len(offsets) == 1
                         else f"Clock corrected ({len(offsets)} different offsets)")
                self.history.log("date", "clock", label, None, times)
            self.history.log("date", "localtime", "Local time of the place", None, local_times)
            for source, ids in done.items():
                tag_assets(self.immich, self._tag_value(SOURCES.get(source, ("", f"Location/{source}"))[1]), ids)
            self.store.delete_suggestions(TABLE, [aid for ids in done.values() for aid in ids])
        written = sum(len(ids) for ids in done.values())
        return {"written": written, "skipped": len(asset_ids) - len(todo), "times_fixed": len(times),
                "local_times": len(local_times), **refusals.result(written)}

    def _tag_value(self, name: str) -> str | None:
        return f"{self.settings.tag_root}/{name}" if self.settings.tag_root else None


def _format_span(span: timedelta) -> str:
    """3 min · 2 h 05 min · 3 days 4 h"""
    minutes = int(span.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    return f"{hours // 24} days {hours % 24} h"


def _format_offset(seconds: int) -> str:
    sign = "-" if seconds < 0 else "+"
    s = abs(int(seconds))
    return f"{sign}{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"

