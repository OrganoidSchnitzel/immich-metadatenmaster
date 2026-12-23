"""Log of everything this tool writes to Immich, with the previous values, so that changes can be undone."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .immich import Asset, ImmichClient, ImmichError
from .parallel import read_all, write_all
from .store import Store

log = logging.getLogger(__name__)

Progress = Callable[[int, int], None]
# Photos noted in the History at a time, before they are written.
CHUNK = 50
_BULK = 500
_UTC_OFFSET = re.compile(r"^UTC([+-])(\d{1,2})(?::?(\d{2}))?$")


def _noop(done: int, total: int) -> None:
    pass


def snapshot(asset: Asset) -> dict[str, Any]:
    """What an undo needs to restore: the capture time, its time zone, description and location."""
    return {
        "taken_at": asset.taken_at.isoformat() if asset.taken_at else None,
        "local": asset.local_datetime.isoformat() if asset.local_datetime else None,
        "time_zone": asset.time_zone,
        "description": asset.description,
        "latitude": asset.latitude,
        "longitude": asset.longitude,
    }


def zone_of(name: str | None) -> timezone | ZoneInfo | None:
    """An IANA zone ("Europe/Berlin") or Immich's fixed offsets ("UTC+2", "UTC-03:30")."""
    if not name:
        return None
    if m := _UTC_OFFSET.match(name.strip()):
        delta = timedelta(hours=int(m[2]), minutes=int(m[3] or 0))
        return timezone(-delta if m[1] == "-" else delta)
    if name.strip().upper() in {"UTC", "Z", "GMT"}:
        return timezone.utc
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None


def iana_name(name: str | None) -> str | None:
    """The name to send as Immich's timeZone field, or None if it is not an IANA zone."""
    return name if isinstance(zone_of(name), ZoneInfo) else None


def restore_stamp(old: dict[str, Any]) -> str | None:
    """The dateTimeOriginal to write to put a photo back at its old place in the timeline."""
    if not old.get("taken_at"):
        return None
    when = datetime.fromisoformat(old["taken_at"])
    zone = zone_of(old.get("time_zone")) or timezone.utc
    return when.astimezone(zone).isoformat(timespec="milliseconds")


class Refusals:
    """Photos Immich refused to change while writing many (deleted since, or somebody else's): they are
    skipped and counted. Any other error stops the job."""

    def __init__(self) -> None:
        self.ids: list[str] = []
        self._last: ImmichError | None = None

    def add(self, asset_id: str, exc: Exception) -> None:
        if not isinstance(exc, ImmichError) or not exc.refused:
            raise exc
        log.warning("Immich refused to change %s: %s", asset_id, exc)
        self.ids.append(asset_id)
        self._last = exc

    def result(self, written: int) -> dict[str, int]:
        """For the job's result. If nothing at all could be written, that is an error."""
        if self._last is not None and not written:
            raise self._last
        return {"refused": len(self.ids)} if self.ids else {}


@dataclass(frozen=True)
class Change:
    """A change to one photo, and the batch of the History it belongs to."""

    kind: str  # "date" or "location"
    source: str
    label: str
    tag: str | None
    # "date": {date, time_zone, description?}, "location": {latitude, longitude}; more is only for the log.
    new: dict[str, Any]

    @property
    def batch(self) -> tuple[str, str, str, str | None]:
        return self.kind, self.source, self.label, self.tag


@dataclass
class Written:
    """What a job has written, photo by photo in the order given."""

    changes: dict[str, list[Change]] = field(default_factory=dict)
    refusals: Refusals = field(default_factory=Refusals)

    def count(self, kind: str, source: str | None = None) -> int:
        return sum(1 for own in self.changes.values() for c in own
                   if c.kind == kind and source in (None, c.source))

    def refused(self) -> dict[str, int]:
        """See Refusals.result."""
        return self.refusals.result(len(self.changes))


def tag_assets(immich: ImmichClient, tag: str | None, asset_ids: list[str]) -> None:
    """Tag changed assets. Tagging is a convenience: failures are logged, the change itself stands."""
    if not tag or not asset_ids:
        return
    try:
        for i in range(0, len(asset_ids), _BULK):
            immich.tag_assets(tag, asset_ids[i:i + _BULK])
    except Exception as exc:
        log.warning("Tagging failed: %s", exc)


class History:
    """Writes changes to Immich, logs them and undoes them.

    Immich's API rejects an empty location, but Immich treats exactly (0, 0) as "no GPS" and clears it
    when it processes the change (seen in Immich 3.x). Undoing a location written to a photo that had
    none therefore writes (0, 0) and reads the photo back; if (0, 0) stays, the written location is
    put back so that no photo is left in the Atlantic.
    """

    # How long to wait for Immich to drop (0, 0): this much, plus a little per photo for its job queue.
    clear_poll_s = 0.5
    clear_timeout_s = 15.0

    def __init__(self, store: Store, immich: ImmichClient) -> None:
        self.store = store
        self.immich = immich

    def write(self, asset_ids: list[str], plan: Callable[[str, dict[str, Any]], list[Change]], progress: Progress, *,
              names: Callable[[str], str] = lambda aid: "", settled: Callable[[list[str]], None] = lambda ids: None,
              together: bool = False) -> Written:
        """Change photos in Immich. `plan` tells a photo's changes from its state before (see snapshot).

        The changes are logged before they are written, a group of photos at a time: even if the tool is
        killed, everything it wrote can be undone (see recover). After each group, `settled` gets the photos
        that were changed. On an error or a cancel, the photos on their way are finished and the error is
        raised; the log then holds exactly what was written. With `together`, all photos get the same single
        change, in one request per group. `names` gives a file name if a photo cannot be read.
        """
        ids = list(dict.fromkeys(asset_ids))
        out = Written()
        batches: dict[tuple[str, str, str, str | None], int] = {}
        size = _BULK if together else CHUNK
        progress(0, len(ids))
        with self.store.writing():
            try:
                for start in range(0, len(ids), size):
                    chunk = ids[start:start + size]
                    before = dict(zip(chunk, read_all(chunk, self._before)))
                    plans = {aid: plan(aid, before[aid][1]) for aid in chunk}
                    self.store.plan_changes(batches, [
                        (c.batch, aid, before[aid][0] or names(aid), before[aid][1], c.new)
                        for aid in chunk for c in plans[aid]])
                    done: dict[str, list[Change]] = {}
                    unanswered: list[tuple[str, Change]] = []
                    try:
                        self._write(plans, done, unanswered, together, out.refusals,
                                    lambda n, _, start=start: progress(start + n, len(ids)))
                    finally:
                        unknown = self._ask(unanswered, done)
                        self.store.settle_changes([
                            (batches[c.batch], aid, c in done.get(aid, []) or (aid, c) in unknown)
                            for aid in chunk for c in plans[aid]])
                        changed = {aid: done[aid] for aid in chunk if aid in done}
                        out.changes.update(changed)
                        if changed:
                            settled(list(changed))
            finally:
                self.store.close_batches(list(batches.values()))
                for batch in batches:
                    tag_assets(self.immich, batch[3], [aid for aid, own in out.changes.items()
                                                       if any(c.batch == batch for c in own)])
        return out

    def _write(self, plans: dict[str, list[Change]], done: dict[str, list[Change]],
               unanswered: list[tuple[str, Change]], together: bool, refusals: Refusals, progress: Progress) -> None:
        def write(aid: str) -> None:
            for c in plans[aid]:
                try:
                    if c.kind == "location":
                        self.immich.set_location([aid], c.new["latitude"], c.new["longitude"])
                    else:
                        self.immich.set_date([aid], c.new["date"], c.new["time_zone"])
                except ImmichError as exc:
                    if not exc.refused:
                        unanswered.append((aid, c))
                    raise
                done.setdefault(aid, []).append(c)
                if "description" in c.new:
                    self.immich.set_description(aid, c.new["description"])

        if together:
            progress(0, len(plans))
            new = next(iter(plans.values()))[0].new
            try:
                self.immich.set_date(list(plans), new["date"], new["time_zone"])
                done.update(plans)
                progress(len(plans), len(plans))
                return
            except ImmichError as exc:
                if not exc.refused:
                    unanswered += [(aid, c) for aid, own in plans.items() for c in own]
                    raise
                # Immich refuses them all if it refuses one: find out which.
        write_all(plans, write, progress, failed=refusals.add)

    def _ask(self, unanswered: list[tuple[str, Change]], done: dict[str, list[Change]]) -> list[tuple[str, Change]]:
        """After an error such as a timeout, Immich may still have made the change: those are added to `done`.
        Returns the ones Immich cannot tell now. They stay in the log, as an undo leaves unchanged photos alone."""
        reachable = True

        def arrived(item: tuple[str, Change]) -> bool | None:
            nonlocal reachable
            aid, c = item
            if not reachable:
                return None
            try:
                return _shows(self.immich.asset(aid), c.kind, c.new)
            except ImmichError as exc:
                if exc.refused:
                    return False
                reachable = False
                return None

        answers = list(zip(unanswered, read_all(unanswered, arrived)))
        for (aid, c), answer in answers:
            if answer:
                done.setdefault(aid, []).append(c)
        return [item for item, answer in answers if answer is None]

    def recover(self, progress: Progress = _noop) -> dict[str, int]:
        """Complete the log of jobs that were interrupted, e.g. because the tool was killed. For the last few
        photos it is not known whether they were written: Immich tells."""
        with self.store.writing(alone=True):
            return self._recover(progress)

    def _recover(self, progress: Progress) -> dict[str, int]:
        interrupted = self.store.interrupted_batches()
        kept = 0
        for i, (batch_id, unknown) in enumerate(interrupted.items()):
            progress(i, len(interrupted))
            batch = self.store.change_batch(batch_id)
            changes = {c["asset_id"]: c for c in batch["changes"]} if batch else {}

            def written(aid: str) -> bool:
                try:
                    current = self.immich.asset(aid)
                except ImmichError as exc:
                    if not exc.refused:
                        raise
                    return False  # deleted in Immich since
                return _shows(current, batch["kind"], changes[aid]["new"])  # type: ignore[index]

            unknown = [aid for aid in unknown if aid in changes]
            self.store.settle_changes(
                [(batch_id, aid, there) for aid, there in zip(unknown, read_all(unknown, written))])
            self.store.close_batches([batch_id], interrupted=True)
            if batch and (after := self.store.change_batch(batch_id)):
                kept += after["count"]
                tag_assets(self.immich, batch["tag"], [c["asset_id"] for c in after["changes"]])
        progress(len(interrupted), len(interrupted))
        return {"batches": len(interrupted), "changes": kept}

    def _before(self, asset_id: str) -> tuple[str, dict[str, Any]]:
        """File name and current state of an asset about to be changed (empty state if it cannot be read)."""
        try:
            a = self.immich.asset(asset_id)
            return a.file_name, snapshot(a)
        except Exception as exc:
            log.warning("Cannot read %s before changing it: %s", asset_id, exc)
            return "", {}

    @staticmethod
    def undoable(batch: dict[str, Any]) -> bool:
        if batch.get("undone_at"):
            return False
        if batch["kind"] == "date":  # photos whose previous date is unknown are skipped
            return any(c["old"].get("taken_at") for c in batch["changes"])
        return True

    def undo(self, batch_id: int, progress: Progress = _noop) -> dict[str, Any]:
        """Put the previous values back. Photos changed in Immich since are left alone. If Immich fails on
        some photos, the others are still restored, and the undo can be repeated for the rest."""
        batch = self.store.change_batch(batch_id)
        if batch is None:
            raise ValueError("Unknown change")
        if batch.get("undone_at"):
            raise ValueError("This change was already undone.")
        changes = batch["changes"]
        counts = {"restored": 0, "skipped": 0, "changed": 0, "failed": 0}
        outcomes: dict[str, str] = {}

        def restore(c: dict[str, Any]) -> None:
            aid = c["asset_id"]
            try:
                outcome = self._restore(batch["kind"], aid, c["old"], c["new"])
                if outcome == "clear":
                    self.immich.set_location([aid], 0.0, 0.0)
                outcomes[aid] = outcome
            except ImmichError as exc:
                log.warning("Cannot restore %s: %s", aid, exc)
                outcomes[aid] = "failed"

        write_all(changes, restore, progress)
        errors = "failed" in outcomes.values()
        restored = [aid for aid, outcome in outcomes.items() if outcome == "restored"]
        # Locations to remove: (0, 0) was written to all of them first, now Immich gets time to clear them.
        to_clear = {c["asset_id"]: (c["new"]["latitude"], c["new"]["longitude"]) for c in changes
                    if outcomes[c["asset_id"]] == "clear"}
        for outcome in outcomes.values():
            if outcome != "clear":
                counts[outcome] += 1
        if to_clear:
            cleared = self._await_cleared(to_clear)
            restored += cleared
            counts["restored"] += len(cleared)
            counts["failed"] += len(to_clear) - len(cleared)
        if batch["kind"] == "date":
            self.store.delete_dated(restored)
        if batch.get("tag") and restored:
            try:
                self.immich.untag_assets(batch["tag"], restored)
            except Exception as exc:  # the old values are back; only the clean-up failed
                log.warning("Removing tag %s failed: %s", batch["tag"], exc)
        if not errors:
            self.store.mark_undone(batch_id)
        return counts

    def _restore(self, kind: str, aid: str, old: dict[str, Any], new: dict[str, Any]) -> str:
        try:
            current = self.immich.asset(aid)
        except ImmichError as exc:
            if not exc.refused:
                raise
            log.warning("Cannot read %s for undo: %s", aid, exc)  # e.g. deleted in Immich since
            return "changed"
        if kind == "date":
            stamp = restore_stamp(old)
            if stamp is None:
                return "skipped"
            if not _shows(current, kind, new):
                return "changed"
            self.immich.set_date([aid], stamp, iana_name(old.get("time_zone")))
            if "description" in new and old.get("description") is not None:
                self.immich.set_description(aid, old["description"])
            return "restored"
        if not _shows(current, kind, new):
            return "changed"
        if old.get("latitude") is not None and old.get("longitude") is not None:
            self.immich.set_location([aid], old["latitude"], old["longitude"])
            return "restored"
        return "clear"

    def _await_cleared(self, pending: dict[str, tuple[float, float]]) -> list[str]:
        """Wait until Immich has dropped (0, 0) from the photos. Photos where it stays get the written
        location back. Returns the cleared ones."""
        def is_cleared(aid: str) -> bool:
            try:
                return not self.immich.asset(aid).has_location
            except ImmichError as exc:
                log.warning("Cannot read %s: %s", aid, exc)
                return False

        pending = dict(pending)
        cleared: list[str] = []
        deadline = time.monotonic() + self.clear_timeout_s + 0.1 * len(pending)
        while True:
            for aid, gone in zip(list(pending), read_all(list(pending), is_cleared)):
                if gone:
                    cleared.append(aid)
                    del pending[aid]
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(self.clear_poll_s)
        for aid, (lat, lon) in pending.items():
            log.warning("Immich kept (0, 0) on %s; putting the written location back", aid)
            try:
                self.immich.set_location([aid], lat, lon)
            except ImmichError as exc:
                log.error("Could not put the location of %s back: %s", aid, exc)
        return cleared


def _shows(asset: Asset, kind: str, new: dict[str, Any]) -> bool:
    """Whether Immich shows what was written."""
    if kind == "date":
        return _same_instant(asset.taken_at, new.get("date"))
    return _same_degrees(asset.latitude, new.get("latitude")) and _same_degrees(asset.longitude, new.get("longitude"))


def _same_degrees(a: float | None, b: float | None) -> bool:
    # Immich may round what it stores; 1e-5° is about a metre.
    return a is not None and b is not None and abs(a - b) < 1e-5


def _same_instant(current: datetime | None, written: str | None) -> bool:
    if current is None or not written:
        return False
    try:
        when = datetime.fromisoformat(written.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return abs((current - when).total_seconds()) <= 60
