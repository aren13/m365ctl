"""Checkpointed local file snapshots with verified SHA-256 payload reuse."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from m365ctl.common.graph import GraphError

_DB = ".m365ctl-drive-backup.sqlite"
_BLOBS = "file-blobs"
_CHECKSUM = re.compile(r"[0-9a-f]{64}\Z")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS source (tenant TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS entries (
  drive_id TEXT NOT NULL, item_id TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
  size INTEGER NOT NULL, etag TEXT, expected_sha256 TEXT,
  sha256 TEXT, previous_path TEXT, state TEXT NOT NULL DEFAULT 'pending',
  error TEXT, PRIMARY KEY(drive_id,item_id)
);
CREATE INDEX IF NOT EXISTS queue ON entries(state,drive_id,size,item_id);
"""


@dataclass(frozen=True)
class BackupEntry:
    drive_id: str
    item_id: str
    path: str
    size: int
    etag: str | None
    sha256: str | None = None

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) and value for value in (self.drive_id, self.item_id)):
            raise ValueError("Backup source requires a drive and item ID")
        if not isinstance(self.size, int) or isinstance(self.size, bool) or self.size < 0:
            raise ValueError("Backup source requires a non-negative file size")
        if self.etag is not None and not isinstance(self.etag, str):
            raise ValueError("Invalid source ETag")
        if self.sha256 is not None and not (
            isinstance(self.sha256, str) and _CHECKSUM.fullmatch(self.sha256)
        ):
            raise ValueError("Expected a lowercase SHA-256")


def read_plan(path: Path) -> list[BackupEntry]:
    with path.open(encoding="utf-8") as source:
        return [BackupEntry(**json.loads(line)) for line in source if line.strip()]


def local_target(root: Path, relative: str, *, internal: bool = False) -> Path:
    if not isinstance(relative, str):
        raise ValueError("Invalid archive path")
    parts = relative.split("/")
    if any(not part or part in {".", ".."} or re.search(r"[:\\\x00-\x1f]", part) for part in parts):
        raise ValueError("Invalid archive path")
    if not internal and (
        parts[0].casefold() == _BLOBS or parts[0].casefold().startswith(".m365ctl")
    ):
        raise ValueError("Reserved archive path")
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Archive path contains a symlink")
    return current


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _receipt(root: Path, entry: BackupEntry) -> Path:
    key = hashlib.sha256(json.dumps(asdict(entry), sort_keys=True).encode()).hexdigest()
    return local_target(root, f".m365ctl-file-receipts/{key}", internal=True)


def _blob(root: Path, sha: str) -> Path:
    if not _CHECKSUM.fullmatch(sha):
        raise ValueError("Invalid archive SHA-256")
    return local_target(root, f"{_BLOBS}/{sha[:2]}/{sha}", internal=True)


def _store(
    root: Path,
    entry: BackupEntry,
    fetch: Callable[[BackupEntry, Path], object],
    previous_sha: str | None,
    previous_path: str | None,
) -> str:
    target = local_target(root, entry.path)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    receipt = _receipt(root, entry)
    prior_received = receipt.read_text(encoding="ascii") if receipt.exists() else None
    if target.exists():
        current = digest(target)
        if current in {entry.sha256, prior_received} and target.stat().st_size == entry.size:
            received = current
            payload = target
        elif current == previous_sha and previous_path == entry.path:
            payload = None
        else:
            raise ValueError("Existing destination does not match a verified archive entry")
    else:
        payload = None
    temporary: Path | None = None
    try:
        if payload is None and prior_received:
            staged = _blob(root, prior_received)
            if staged.is_file() and staged.stat().st_size == entry.size and digest(staged) == prior_received:
                payload = staged
                received = prior_received
        if payload is None:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".backup-", delete=False) as f:
                temporary = Path(f.name)
            fetch(entry, temporary)
            received = digest(temporary)
            if temporary.stat().st_size != entry.size or (entry.sha256 and received != entry.sha256):
                raise ValueError("Downloaded file differs from expected size or checksum")
            payload = temporary
        blob = _blob(root, received)
        blob.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            os.link(payload, blob)
        except FileExistsError:
            if digest(blob) != received:
                raise ValueError("Archive blob checksum mismatch")
        if prior_received != received:
            receipt.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=receipt.parent, delete=False) as receipt_out:
                receipt_out.write(received.encode("ascii"))
            Path(receipt_out.name).replace(receipt)
        if not target.exists():
            os.link(blob, target)
        elif not target.samefile(blob):
            with tempfile.TemporaryDirectory(dir=target.parent, prefix=".backup-link-") as scratch:
                replacement = Path(scratch) / "file"
                os.link(blob, replacement)
                replacement.replace(target)
        return received
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _register(db: sqlite3.Connection, root: Path, tenant: str, entries: Iterable[BackupEntry]) -> None:
    identity = db.execute("SELECT tenant FROM source").fetchone()
    if identity and identity[0] != tenant:
        raise ValueError("Archive belongs to a different tenant")
    db.execute("CREATE TEMP TABLE run_scope (drive_id TEXT, item_id TEXT, PRIMARY KEY(drive_id,item_id))")
    registered = {
        path.casefold(): (drive, item)
        for drive, item, path in db.execute("SELECT drive_id,item_id,path FROM entries")
    }
    with db:
        if not identity:
            db.execute("INSERT INTO source VALUES (?)", (tenant,))
        for entry in entries:
            local_target(root, entry.path)
            identity_key = (entry.drive_id, entry.item_id)
            db.execute("INSERT INTO run_scope VALUES (?,?)", identity_key)
            owner = registered.setdefault(entry.path.casefold(), identity_key)
            if owner != identity_key:
                raise ValueError("Multiple source items share a local destination")
            db.execute(
                """
                INSERT INTO entries(drive_id,item_id,path,size,etag,expected_sha256)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(drive_id,item_id) DO UPDATE SET
                  path=excluded.path,size=excluded.size,etag=excluded.etag,
                  expected_sha256=excluded.expected_sha256,state='pending',error=NULL
                WHERE excluded.path<>entries.path OR excluded.size<>entries.size
                  OR excluded.etag IS NOT entries.etag
                  OR (excluded.expected_sha256 IS NOT NULL
                      AND excluded.expected_sha256 IS NOT entries.sha256)
                """,
                (entry.drive_id, entry.item_id, entry.path, entry.size, entry.etag, entry.sha256),
            )
        db.execute("UPDATE entries SET state='pending' WHERE state='failed' "
                   "AND (drive_id,item_id) IN (SELECT drive_id,item_id FROM run_scope)")


def backup(
    root: Path,
    tenant: str,
    entries: Iterable[BackupEntry],
    fetch: Callable[[BackupEntry, Path], object],
    *,
    workers: int = 8,
    limit: int | None = None,
    progress: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, int]:
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    root = root.resolve(strict=True)
    db_path = local_target(root, _DB, internal=True)
    lock_path = local_target(root, ".m365ctl-drive-backup.lock", internal=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another process is writing this archive") from error
        with closing(sqlite3.connect(db_path)) as db, ThreadPoolExecutor(max_workers=workers) as pool:
            db.executescript(_SCHEMA)
            _register(db, root, tenant, entries)
            finished = 0
            while limit is None or finished < limit:
                window = 160 if limit is None else min(160, limit - finished)
                rows = db.execute(
                    """
                    WITH ranked AS (
                      SELECT drive_id,item_id,path,size,etag,expected_sha256,sha256,previous_path,
                             ROW_NUMBER() OVER(PARTITION BY drive_id ORDER BY size,item_id) AS seq
                      FROM entries JOIN run_scope USING (drive_id,item_id) WHERE state='pending'
                    )
                    SELECT drive_id,item_id,path,size,etag,expected_sha256,sha256,previous_path
                    FROM ranked ORDER BY seq, size LIMIT ?
                    """, (window,),
                ).fetchall()
                if not rows:
                    break
                futures = {
                    pool.submit(_store, root, BackupEntry(*row[:6]), fetch, row[6], row[7]): row
                    for row in rows
                }
                for future in as_completed(futures):
                    drive, item, path, *_ = futures[future]
                    with db:
                        try:
                            sha = future.result()
                        except (OSError, ValueError, GraphError, httpx.TransportError) as error:
                            reason = (
                                f"{error.status_code} {error.code}"
                                if isinstance(error, GraphError) else type(error).__name__
                                if isinstance(error, httpx.TransportError) else str(error)
                            )
                            db.execute("UPDATE entries SET state='failed',error=? "
                                       "WHERE drive_id=? AND item_id=?", (reason, drive,item))
                        else:
                            db.execute("UPDATE entries SET state='saved',sha256=?,previous_path=? "
                                       "WHERE drive_id=? AND item_id=?", (sha,path,drive,item))
                    finished += 1
                if progress:
                    progress(dict(db.execute("SELECT state,count(*) FROM entries JOIN run_scope USING (drive_id,item_id) GROUP BY state")))
            return dict(db.execute("SELECT state,count(*) FROM entries JOIN run_scope USING (drive_id,item_id) GROUP BY state"))


def verify(root: Path) -> dict[str, int]:
    root = root.resolve(strict=True)
    db_path = local_target(root, _DB, internal=True)
    counts = {"verified": 0, "failed": 0}
    checks: set[str] = set()
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        for relative, sha, size in db.execute(
            "SELECT path,sha256,size FROM entries WHERE state='saved'"
        ):
            file = local_target(root, relative)
            blob = _blob(root, sha)
            if not (
                file.is_file() and blob.is_file() and file.samefile(blob)
                and file.stat().st_size == size and (sha in checks or digest(blob) == sha)
            ):
                counts["failed"] += 1
            else:
                counts["verified"] += 1
                checks.add(sha)
        counts.update(dict(db.execute(
            "SELECT state,count(*) FROM entries WHERE state='pending' GROUP BY state"
        )))
        counts["failed"] += db.execute(
            "SELECT count(*) FROM entries WHERE state='failed'"
        ).fetchone()[0]
    return counts
