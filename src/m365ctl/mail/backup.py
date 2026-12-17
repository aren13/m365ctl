"""Incremental searchable mailbox snapshots and a separate attachment database."""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import re
import sqlite3
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from m365ctl.common.graph import GraphError
from m365ctl.common.retry import RetryExhausted

_MAIL = """
CREATE TABLE IF NOT EXISTS snapshot (
 tenant TEXT NOT NULL, mailbox TEXT NOT NULL, initial TEXT NOT NULL, checkpoint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
 id TEXT NOT NULL UNIQUE, received_at TEXT NOT NULL, folder TEXT NOT NULL,
 subject TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
 subject,body,content='messages',tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS messages_insert AFTER INSERT ON messages BEGIN
 INSERT INTO message_fts(rowid,subject,body) VALUES (new.rowid,new.subject,new.body);
END;
"""
_ATTACH = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS emails (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS objects (
 sha256 TEXT PRIMARY KEY, path TEXT NOT NULL, bytes INTEGER NOT NULL,
 media_type TEXT NOT NULL, description TEXT NOT NULL, inspection TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_attachments (
 email_id TEXT NOT NULL REFERENCES emails(id), attachment_id TEXT NOT NULL,
 name TEXT NOT NULL, media_type TEXT NOT NULL, inline INTEGER NOT NULL,
 graph_type TEXT NOT NULL, reported_bytes INTEGER, sha256 TEXT REFERENCES objects(sha256),
 status TEXT NOT NULL DEFAULT 'pending', detail TEXT, PRIMARY KEY(email_id,attachment_id)
);
CREATE INDEX IF NOT EXISTS attachment_queue ON message_attachments(status);
"""
_DECORATION = re.compile(
    r"(?:outlook[-_ ](?:phone|location|email|web|social)[-_ ]icon|"
    r"(?:email[-_ ]?)?signature[-_ ](?:icon|logo)|"
    r"(?:facebook|linkedin|twitter|instagram|whatsapp)[-_ ]icon)[-_.\w]*"
    r"\.(?:png|gif|jpe?g|svg|webp)\Z", re.IGNORECASE,
)
_TEXT = {"application/json", "application/xml", "application/rtf"}


def safe_child(root: Path, name: str) -> Path:
    item = root / name
    if item.is_symlink():
        raise ValueError("Archive path contains a symlink")
    return item


def timestamp(value: str) -> str:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Backup date must include a UTC offset")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stage(
    db: sqlite3.Connection,
    read: Callable[[str, str], Iterable[dict[str, Any]]],
    folders: dict[str, str | None],
    first: str,
    end: str,
) -> None:
    source: set[str] = set()
    with db:
        for row in read(first, end):
            mid = row["id"]
            received = timestamp(row["receivedDateTime"])
            if mid in source or not first <= received < end:
                raise ValueError("Microsoft returned a repeated message or a date outside the snapshot")
            source.add(mid)
            folder = folders.get(row.get("parentFolderId", ""), "Unresolved folder")
            if folder is None:
                continue
            body = row.get("body") or {}
            if body.get("contentType", "text").lower() != "text":
                raise ValueError("Microsoft did not return a plain-text message body")
            db.execute(
                "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?)",
                (mid, received, folder, row.get("subject") or "", body.get("content") or "",
                 json.dumps(row, ensure_ascii=False, separators=(",", ":"))),
            )
        db.execute("UPDATE snapshot SET checkpoint=?", (end,))


def _register(mail: sqlite3.Connection, attach: sqlite3.Connection) -> None:
    with attach:
        for mid, body in mail.execute("SELECT id,source FROM messages"):
            indexed = attach.execute("INSERT OR IGNORE INTO emails VALUES (?)", (mid,)).rowcount
            if not indexed:
                continue
            for item in json.loads(body).get("attachments", []):
                ident = item.get("id")
                if not ident:
                    raise ValueError("Microsoft attachment metadata has no stable ID")
                media, name = item.get("contentType") or "", item.get("name") or ""
                inline, size = bool(item.get("isInline")), item.get("size")
                kind = item.get("@odata.type") or ""
                state = "pending"
                if (
                    inline and media.startswith("image/") and isinstance(size, int)
                    and size <= 250_000 and _DECORATION.fullmatch(name)
                ):
                    state = "signature"
                elif kind.endswith("referenceAttachment"):
                    state = "cloud_reference"
                attach.execute(
                    """INSERT INTO message_attachments
                    (email_id,attachment_id,name,media_type,inline,graph_type,reported_bytes,status)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (mid, ident, name, media, inline, kind, size, state),
                )


def _description(data: bytes, media: str) -> tuple[str, str]:
    details = ""
    method = "media_type"
    if media.startswith("text/") or media in _TEXT:
        details = data[:8192].decode("utf-8-sig", errors="replace")
        method = "text_excerpt"
    elif media == "application/pdf" and len(data) <= 40_000_000:
        try:
            tool = subprocess.run(
                ["pdftotext", "-f", "1", "-l", "2", "-", "-"],
                input=data, capture_output=True, check=False, timeout=15,
            )
            if tool.returncode == 0:
                details = tool.stdout[:8192].decode(errors="replace")
                method = "pdf_excerpt"
        except (OSError, subprocess.TimeoutExpired):
            pass
    elif data.startswith(b"PK") and (
        "openxmlformats" in media or "macroEnabled" in media or "opendocument" in media
    ):
        try:
            markers = ("word/document.xml", "xl/workbook.xml", "xl/sharedStrings.xml",
                       "ppt/slides/slide1.xml", "content.xml")
            texts = []
            with zipfile.ZipFile(io.BytesIO(data)) as document:
                available = set(document.namelist())
                for path in markers:
                    if path in available and document.getinfo(path).file_size <= 8_000_000:
                        root = ET.fromstring(document.read(path))
                        for element in root.iter():
                            tag = element.tag.rsplit("}", 1)[-1]
                            value = element.attrib.get("name") if tag == "sheet" else element.text
                            if tag in {"t", "p", "h", "sheet"} and value and value.strip():
                                texts.append(value.strip())
                                if len(texts) >= 120:
                                    break
            if texts:
                details = " ".join(texts[:120])
                method = "office_excerpt"
        except (zipfile.BadZipFile, ET.ParseError, OSError, RuntimeError):
            pass
    summary = " ".join(details.split())[:240]
    return (summary, method) if summary else (media or "application/octet-stream", "media_type")


def _attachment_data(
    db: sqlite3.Connection, root: Path, fetch: Callable[[str, str], bytes],
) -> None:
    store = safe_child(root, "attachment-files")
    store.mkdir(mode=0o700, exist_ok=True)
    with db:
        db.execute("UPDATE message_attachments SET status='pending' WHERE status='failed'")
    rows = db.execute(
        "SELECT email_id,attachment_id,media_type FROM message_attachments WHERE status='pending'"
    ).fetchall()
    for mail, attachment, media in rows:
        try:
            data = fetch(mail, attachment)
            sha = hashlib.sha256(data).hexdigest()
            subfolder = safe_child(store, sha[:2])
            subfolder.mkdir(mode=0o700, exist_ok=True)
            destination = safe_child(subfolder, sha)
            if destination.is_file():
                with destination.open("rb") as existing:
                    if hashlib.file_digest(existing, "sha256").hexdigest() != sha:
                        raise ValueError("Existing attachment checksum mismatch")
            else:
                with tempfile.NamedTemporaryFile(dir=subfolder, delete=False) as stream:
                    stream.write(data)
                Path(stream.name).replace(destination)
            note, inspection = _description(data, media)
            with db:
                db.execute("INSERT OR IGNORE INTO objects VALUES (?,?,?,?,?,?)",
                           (sha, str(destination.relative_to(root)), len(data), media, note, inspection))
                db.execute("""UPDATE message_attachments SET sha256=?,status='saved',detail=NULL
                           WHERE email_id=? AND attachment_id=?""", (sha, mail, attachment))
        except (GraphError, RetryExhausted, OSError) as error:
            reason = error.code if isinstance(error, GraphError) else type(error).__name__
            state = "cloud_reference" if isinstance(error, GraphError) and error.status_code == 405 else "failed"
            with db:
                db.execute("""UPDATE message_attachments SET status=?,detail=?
                           WHERE email_id=? AND attachment_id=?""", (state, reason, mail, attachment))


def capture(
    root: Path, tenant: str, mailbox: str,
    read: Callable[[str, str], Iterable[dict[str, Any]]], fetch: Callable[[str, str], bytes],
    folders: dict[str, str | None], *, since: str | None, until: str,
) -> dict[str, int]:
    finish = timestamp(until)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    root = root.resolve(strict=True)
    with safe_child(root, ".m365ctl-mail-backup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another process is writing this mailbox backup") from error
        with (
            closing(sqlite3.connect(safe_child(root, "mail.sqlite"))) as mail,
            closing(sqlite3.connect(safe_child(root, "attachments.sqlite"))) as attach,
        ):
            mail.executescript(_MAIL)
            attach.executescript(_ATTACH)
            row = mail.execute("SELECT tenant,mailbox,initial,checkpoint FROM snapshot").fetchone()
            if row:
                if row[:2] != (tenant, mailbox):
                    raise ValueError("Snapshot belongs to a different mailbox or tenant")
                if since and timestamp(since) != row[2]:
                    raise ValueError("Initial snapshot date differs from this backup")
                start = row[3]
            else:
                if not since:
                    raise ValueError("The first mailbox backup requires --since")
                start = timestamp(since)
                if start > finish:
                    raise ValueError("Mailbox backup starts after its cutoff")
                with mail:
                    mail.execute("INSERT INTO snapshot VALUES (?,?,?,?)", (tenant, mailbox, start, start))
            if finish < start:
                raise ValueError("Backup cutoff precedes the verified mailbox checkpoint")
            while start < finish:
                date = datetime.fromisoformat(start.replace("Z", "+00:00"))
                end = min(finish, (date+timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ"))
                _stage(mail, read, folders, start, end)
                start = end
            _register(mail, attach)
            _attachment_data(attach, root, fetch)
            if attach.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Mailbox attachment catalog has broken references")
            result = dict(attach.execute("SELECT status,count(*) FROM message_attachments GROUP BY status"))
            result["messages"] = mail.execute("SELECT count(*) FROM messages").fetchone()[0]
            result["unique_attachments"] = attach.execute("SELECT count(*) FROM objects").fetchone()[0]
            return result
