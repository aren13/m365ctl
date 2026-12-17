"""Local Exchange backup CLI with a UTC checkpoint and attachment catalog."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from m365ctl.common.auth import AuthError
from m365ctl.common.graph import GraphClient, GraphError
from m365ctl.common.read_backup import pages, refreshable_token
from m365ctl.common.retry import RetryExhausted
from m365ctl.common.safety import ScopeViolation, is_folder_denied
from m365ctl.mail.backup import capture
from m365ctl.mail.cli._common import add_common_args, load_and_authorize
from m365ctl.mail.endpoints import user_base

_HEADERS = {"Prefer": 'IdType="ImmutableId", outlook.body-content-type="text"'}
_ATTACHMENTS = "attachments($select=id,name,contentType,size,isInline)"
_FIELDS = (
    "id,receivedDateTime,sentDateTime,parentFolderId,hasAttachments,subject,body,"
    "from,sender,toRecipients,ccRecipients,bccRecipients,internetMessageId,conversationId,isDraft"
)


def _mail_folders(graph: GraphClient, base: str, cfg) -> dict[str, str | None]:
    folders: dict[str, str | None] = {}

    def visit(endpoint: str, parent: str, denied: bool) -> None:
        for page in pages(graph, endpoint,
                          params={"includeHiddenFolders": "true", "$top": 100}, headers=_HEADERS):
            for row in page["value"]:
                identity, name = row["id"], row["displayName"]
                if identity in folders:
                    raise ValueError("Microsoft repeated a mailbox folder identity")
                path = f"{parent}/{name}" if parent else name
                excluded = denied or any(is_folder_denied(value, cfg) for value in (path, name))
                folders[identity] = None if excluded else path
                if row.get("childFolderCount"):
                    visit(f"{base}/mailFolders/{quote(identity, safe='')}/childFolders", path,
                          excluded)

    visit(f"{base}/mailFolders", "", False)
    return folders


def _read_mail(
    graph: GraphClient, endpoint: str, first: str, end: str, folders: dict[str, str | None],
    deny_unmapped: bool,
) -> Iterator[dict[str, Any]]:
    parameters = {
        "$filter": f"receivedDateTime ge {first} and receivedDateTime lt {end}",
        "$count": "true", "$top": 60, "$select": _FIELDS, "$expand": _ATTACHMENTS,
    }
    count = 0
    expected = None
    for page in pages(graph, endpoint, params=parameters, headers=_HEADERS):
        if expected is None:
            expected = page.get("@odata.count")
            if not isinstance(expected, int):
                raise ValueError("Microsoft did not return a verified message count")
        for row in page["value"]:
            identity = row.get("id")
            if not identity:
                raise ValueError("Microsoft returned a message without an immutable ID")
            item_url = f"{endpoint}/{quote(identity, safe='')}"
            if not row.get("receivedDateTime"):
                row = graph.get(item_url, params={"$select": _FIELDS, "$expand": _ATTACHMENTS},
                                headers=_HEADERS)
                if row.get("id") != identity:
                    raise ValueError("Microsoft returned a different message on recovery")
            folder = row.get("parentFolderId")
            if deny_unmapped and folder not in folders:
                raise ValueError("Unable to verify source folder against configured exclusions")
            if row.get("attachments@odata.nextLink") or (row.get("hasAttachments") and not row.get("attachments")):
                row["attachments"] = [
                    item for part in pages(
                        graph, f"{item_url}/attachments",
                        params={"$select": "id,name,contentType,size,isInline"}, headers=_HEADERS,
                    ) for item in part["value"]
                ]
                if row["hasAttachments"] and not row["attachments"]:
                    raise ValueError("Microsoft reported attachments without attachment metadata")
            count += 1
            yield row
    if count != expected:
        raise ValueError("Captured message count differs from Microsoft Graph")


def _date(value: str) -> str:
    return f"{value}T00:00:00Z" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="m365ctl mail backup")
    add_common_args(parser)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--since", help="First UTC date or timestamp for a new backup")
    parser.add_argument("--until", help="Exclusive UTC cutoff; defaults to the current time")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        cfg, mode, credential = load_and_authorize(args)
        base = user_base(args.mailbox, auth_mode=mode)
        if base.startswith("/users/"):
            base = "/users/" + quote(base.removeprefix("/users/"), safe="")
        graph = GraphClient(token_provider=refreshable_token(credential.get_token))
        try:
            folders = _mail_folders(graph, base, cfg)
            endpoint = f"{base}/messages"

            def body(first: str, end: str) -> Iterator[dict[str, Any]]:
                return _read_mail(graph, endpoint, first, end, folders, bool(cfg.scope.deny_folders))

            def attachment(message: str, item: str) -> bytes:
                source = f"{endpoint}/{quote(message, safe='')}/attachments/{quote(item, safe='')}"
                return graph.get_bytes(source + "/$value", headers=_HEADERS)

            result = capture(
                args.dest, cfg.tenant_id, args.mailbox.casefold(), body, attachment, folders,
                since=_date(args.since) if args.since else None,
                until=_date(args.until) if args.until else datetime.now(timezone.utc).isoformat(),
            )
        finally:
            graph.close()
    except (AuthError, ScopeViolation, GraphError, RetryExhausted, ValueError, OSError, sqlite3.Error) as error:
        print(f"mail backup: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return int(bool(result.get("failed") or result.get("pending")))
