import sqlite3

import pytest

from m365ctl.mail.backup import capture


def mail(mid, date, folder="inbox", attachments=()):
    return {
        "id": mid, "receivedDateTime": date, "parentFolderId": folder,
        "subject": "Searchable subject",
        "body": {"contentType": "text", "content": "Archive message body"},
        "attachments": list(attachments),
    }


def attached(ident):
    return {
        "id": ident, "name": "document.txt", "size": 8,
        "contentType": "text/plain", "@odata.type": "#microsoft.graph.fileAttachment",
        "isInline": False,
    }


def test_incremental_mail_and_deduplicated_attachment_references(tmp_path):
    calls = []

    def read(start, end):
        calls.append((start, end))
        ident = str(len(calls))
        return [mail(ident, start, attachments=[attached(ident)])]

    def fetch(_message, _attachment):
        return b"contents"

    bounds = ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")
    args = (tmp_path, "tenant", "mailbox", read, fetch, {"inbox": "Inbox"})
    assert capture(*args, since=bounds[0], until=bounds[1])["messages"] == 1
    assert capture(*args, since=None, until=bounds[1])["messages"] == 1
    assert len(calls) == 1
    assert capture(*args, since=None, until="2026-01-03T00:00:00Z")["messages"] == 2
    assert calls[-1][0] == bounds[1]
    with sqlite3.connect(tmp_path / "mail.sqlite") as db:
        assert db.execute("SELECT count(*) FROM message_fts WHERE message_fts MATCH 'archive'").fetchone()[0] == 2
    with sqlite3.connect(tmp_path / "attachments.sqlite") as db:
        assert db.execute("SELECT count(*) FROM objects").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM message_attachments").fetchone()[0] == 2
        assert db.execute("PRAGMA foreign_key_check").fetchone() is None


def test_mail_omits_denied_paths_and_refuses_archive_for_another_mailbox(tmp_path):
    def read(start, end):
        return [mail("1", start, "sensitive"), mail("2", start)]

    cutoff = {"since": "2026-01-01T00:00:00Z", "until": "2026-01-02T00:00:00Z"}
    assert capture(tmp_path, "tenant", "mailbox", read, lambda *_: b"",
                   {"inbox": "Inbox", "sensitive": None}, **cutoff)["messages"] == 1
    with pytest.raises(ValueError, match="different mailbox or tenant"):
        capture(tmp_path, "tenant", "other", read, lambda *_: b"", {}, **cutoff)
