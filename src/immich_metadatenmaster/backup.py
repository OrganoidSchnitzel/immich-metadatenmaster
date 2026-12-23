"""Backups of the tool's own database: the History (which undo needs), GPX tracks and suggestions.

A copy is made every day on which something changed, checked, compressed and kept in `backups/` of the
data folder, or in BACKUP_DIR (e.g. a folder on another disk). Everything of the last 7 days is kept, then
one per week and one per month. A damaged database is never backed up, so it cannot push out good copies.

Logins are left out: the token of a connected Komoot account is taken out of the copy, and the Immich
sessions and the API key are in other files.
"""

from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .store import SECRET_KEYS, Store

log = logging.getLogger(__name__)

EVERY = timedelta(days=1)
KEEP_ALL = timedelta(days=7)
KEEP_WEEKS = 5
KEEP_MONTHS = 12
# The state just before a backup was restored.
BEFORE_RESTORE = "before-restore"
_NAME = re.compile(rf"^metadatenmaster-(\d{{8}}-\d{{6}})(?:-({BEFORE_RESTORE}))?\.sqlite\.gz$")
_STAMP = "%Y%m%d-%H%M%S"
# One at a time, whoever asks (the daily run or a person).
_lock = threading.Lock()


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class Backup:
    path: Path
    created: datetime
    kind: str  # "" or BEFORE_RESTORE

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.path.name, "created_at": self.created.isoformat(), "kind": self.kind,
                "size": self.path.stat().st_size}


def folder_for(data_dir: Path, backup_dir: str = "") -> Path:
    """Where the backups of a data folder (the tool's, or one person's in `users/`) go."""
    if not backup_dir:
        return data_dir / "backups"
    return Path(backup_dir) / "users" / data_dir.name if data_dir.parent.name == "users" else Path(backup_dir)


def to_delete(backups: list[Backup], now: datetime) -> list[Backup]:
    """The backups no longer needed: older than a week, and not the last one of a recent week or month."""
    newest_first = sorted(backups, key=lambda b: b.created, reverse=True)
    keep = {b.path for b in newest_first if now - b.created <= KEEP_ALL}
    for period, count in (("%G-%V", KEEP_WEEKS), ("%Y-%m", KEEP_MONTHS)):
        last: dict[str, Path] = {}
        for b in newest_first:
            last.setdefault(b.created.strftime(period), b.path)
        keep.update(list(last.values())[:count])
    return [b for b in newest_first if b.path not in keep]


def _check(db: sqlite3.Connection) -> None:
    try:
        result = db.execute("PRAGMA quick_check(1)").fetchone()[0]
        db.execute("SELECT COUNT(*) FROM change_batch").fetchone()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"The database is damaged: {exc}") from exc
    if result != "ok":
        raise BackupError(f"The database is damaged: {result}")


class Backups:
    """The backups of one database."""

    def __init__(self, database: Path, folder: Path) -> None:
        self.database = database
        self.folder = folder

    def list(self) -> list[Backup]:
        """Newest first."""
        out = []
        for path in self.folder.glob("*.sqlite.gz") if self.folder.is_dir() else ():
            if m := _NAME.match(path.name):
                created = datetime.strptime(m[1], _STAMP).replace(tzinfo=timezone.utc)
                out.append(Backup(path, created, m[2] or ""))
        return sorted(out, key=lambda b: b.created, reverse=True)

    def get(self, name: str) -> Backup:
        """Raises KeyError if there is no such backup."""
        for b in self.list():
            if b.path.name == name:
                return b
        raise KeyError(name)

    def due(self, now: datetime | None = None) -> bool:
        """A day has passed since the last backup, and the database has changed since."""
        if not self.database.exists():
            return False
        existing = self.list()
        if not existing:
            return True
        changed = datetime.fromtimestamp(self.database.stat().st_mtime, timezone.utc)
        return (now or datetime.now(timezone.utc)) - existing[0].created >= EVERY and changed > existing[0].created

    def create(self, kind: str = "") -> Backup:
        """Back up now, and delete backups that are no longer needed. Raises BackupError."""
        with _lock:
            return self._create(kind)

    def _create(self, kind: str) -> Backup:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            created = datetime.now(timezone.utc).replace(microsecond=0)
            taken = {b.created for b in self.list()}
            while created in taken:
                created += timedelta(seconds=1)
            name = f"metadatenmaster-{created.strftime(_STAMP)}{f'-{kind}' if kind else ''}.sqlite.gz"
            target = self.folder / name
            with tempfile.TemporaryDirectory(dir=self.folder, prefix=".tmp-") as tmp:  # only the owner can read it
                copy, packed = Path(tmp) / "copy.sqlite", Path(tmp) / name
                self._copy(copy)
                with copy.open("rb") as src, gzip.open(packed, "wb", compresslevel=6) as dst:
                    shutil.copyfileobj(src, dst)
                packed.chmod(0o600)
                os.replace(packed, target)
        except OSError as exc:
            raise BackupError(f"Cannot write the backup to {self.folder}: {exc.strerror or exc}") from exc
        for old in to_delete(self.list(), created):
            old.path.unlink(missing_ok=True)
        log.info("Backed up %s to %s", self.database, target)
        return Backup(target, created, kind)

    def _copy(self, target: Path) -> None:
        """A consistent copy of the database (also while it is in use), without logins."""
        try:
            with closing(sqlite3.connect(f"{self.database.resolve().as_uri()}?mode=rw", uri=True, timeout=30)) as src, \
                    closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                _check(dst)
                dst.executemany("DELETE FROM kv WHERE key = ?", [(k,) for k in SECRET_KEYS])
                dst.commit()
                dst.execute("VACUUM")  # deleted values would otherwise stay in the file
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"The database cannot be read: {exc}") from exc

    def _unpack(self, backup: Backup, target: Path) -> None:
        try:
            with gzip.open(backup.path, "rb") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        except (OSError, EOFError) as exc:
            raise BackupError(f"The backup {backup.path.name} cannot be read: {exc}") from exc
        with closing(sqlite3.connect(target)) as db:
            _check(db)

    def restore(self, name: str, store: Store) -> dict[str, Any]:
        """Put a backup back into the open database. Its present state is backed up first."""
        with _lock, tempfile.TemporaryDirectory(prefix="metadatenmaster-") as tmp:
            backup = self.get(name)
            copy = Path(tmp) / "restore.sqlite"
            self._unpack(backup, copy)
            try:
                before = self._create(BEFORE_RESTORE).path.name
            except BackupError as exc:  # damaged: the reason to restore, so keep the file as it is
                log.warning("Keeping the damaged database: %s", exc)
                before = self._set_aside(shutil.copyfile).name
            with closing(sqlite3.connect(copy)) as db:
                store.replace_with(db)
        log.info("Restored %s", backup.path)
        return {"restored": backup.path.name, "created_at": backup.created.isoformat(), "before": before}

    def _set_aside(self, how: Callable[[Path, Path], Any]) -> Path:
        stamp = datetime.now(timezone.utc).strftime(_STAMP)
        target = self.database.with_name(f"{self.database.stem}-{stamp}-damaged.sqlite")
        how(self.database, target)
        return target

    def recover(self) -> Backup | None:
        """Replace a database that cannot be opened with the newest good backup; the damaged file is kept.
        None (and nothing changed) if there is no good backup."""
        with _lock:
            for backup in self.list():
                fd, name = tempfile.mkstemp(dir=self.database.parent, prefix=".tmp-")
                os.close(fd)
                copy = Path(name)
                try:
                    self._unpack(backup, copy)
                except BackupError as exc:
                    log.warning("%s", exc)
                    copy.unlink(missing_ok=True)
                    continue
                aside = self._set_aside(os.replace)
                self.database.with_name(f"{self.database.name}-journal").unlink(missing_ok=True)
                os.replace(copy, self.database)
                log.error("The database was damaged. Restored the backup %s; the damaged file is %s",
                          backup.path.name, aside)
                return backup
        return None


class DailyBackups:
    """Backs up all databases of the data folder once a day, in the background."""

    def __init__(self, databases: Callable[[], Iterator[Backups]], *, first_s: float = 120,
                 every_s: float = 3600) -> None:
        self._databases = databases
        self._first_s, self._every_s = first_s, every_s
        self._stop = threading.Event()
        self.errors: dict[Path, str] = {}  # database -> why its last backup failed

    def start(self) -> None:
        threading.Thread(target=self._run, name="backups", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        wait = self._first_s
        while not self._stop.wait(wait):
            self.run_due()
            wait = self._every_s

    def run_due(self) -> None:
        for b in self._databases():
            try:
                if b.due():
                    self.create(b)
            except BackupError as exc:
                log.error("Backup of %s failed: %s", b.database, exc)
            except Exception:
                log.exception("Backup of %s failed", b.database)

    def create(self, backups: Backups) -> Backup:
        try:
            done = backups.create()
        except BackupError as exc:
            self.errors[backups.database] = str(exc)
            raise
        self.errors.pop(backups.database, None)
        return done


def all_databases(data_dir: Path, backup_dir: str, file_name: str) -> Iterator[Backups]:
    """The tool's database and, with several users, one per person."""
    for folder in [data_dir, *sorted((data_dir / "users").glob("*"))]:
        if (folder / file_name).is_file():
            yield Backups(folder / file_name, folder_for(folder, backup_dir))
