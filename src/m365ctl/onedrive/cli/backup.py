"""Read a drive snapshot or backup plan into a resumable local archive."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from threading import local
from urllib.parse import quote, urlsplit

import httpx

from m365ctl.common.auth import AppOnlyCredential, AuthError
from m365ctl.common.config import ConfigError, load_config
from m365ctl.common.graph import GraphClient, GraphError
from m365ctl.common.read_backup import pages, refreshable_token
from m365ctl.common.retry import RetryExhausted, with_retry
from m365ctl.common.safety import _confirm_via_tty
from m365ctl.onedrive.backup import BackupEntry, backup, local_target, read_plan, verify


def component(value: str, identity: str) -> str:
    name = re.sub(r'[/\\:\x00-\x1f]', "_", value).strip(" .")
    token = hashlib.sha256(identity.encode()).hexdigest()[:12]
    return (name.encode()[:154].decode(errors="ignore") or "item") + "--" + token


def inventory(graph: GraphClient, drive_id: str) -> tuple[list[BackupEntry], list[str]]:
    drive = quote(drive_id, safe="")
    meta = graph.get(f"/drives/{drive}", params={"$select": "id,name,owner,driveType,webUrl"})
    if meta.get("id") != drive_id:
        raise ValueError("Microsoft Graph returned a different library")
    prefix = "shared" if meta["driveType"] == "documentLibrary" else "people"
    user = (meta.get("owner") or {}).get("user") or {}
    label = user.get("displayName") or meta["name"]
    if prefix == "shared":
        source_path = urlsplit(meta.get("webUrl") or "").path.strip("/").split("/")
        if len(source_path) >= 2 and source_path[0] in {"sites", "teams"}:
            label = f"{source_path[1]}--{label}"
    root_folder = f"{prefix}/{component(label, drive_id)}"
    entries: dict[str, dict] = {}
    complete = False
    for page in pages(
        graph, f"/drives/{drive}/root/delta",
        params={"$select": "id,name,root,file,folder,remoteItem,deleted,parentReference,size,eTag"},
    ):
        for row in page["value"]:
            if "deleted" in row:
                entries.pop(row["id"], None)
            else:
                entries[row["id"]] = row
        complete = bool(page.get("@odata.deltaLink"))
    roots = [key for key, row in entries.items() if "root" in row]
    if not complete or len(roots) != 1:
        raise ValueError("Drive snapshot ended without a complete root and delta receipt")
    root, = roots
    paths = {root: root_folder}

    def build_path(key: str, visiting: set[str]) -> str:
        if key in paths:
            return paths[key]
        if key in visiting or key not in entries:
            raise ValueError("Drive contains an unresolved or cyclic parent")
        row = entries[key]
        parent = build_path(row["parentReference"]["id"], visiting | {key})
        path = f"{parent}/{component(row['name'], key)}"
        paths[key] = path
        return path

    files = [
        BackupEntry(drive_id, item, build_path(item, set()), row["size"], row.get("eTag"))
        for item, row in entries.items() if "file" in row and "remoteItem" not in row
    ]
    directories = {root_folder}
    directories.update(
        build_path(item, set()) for item, row in entries.items()
        if "folder" in row and "remoteItem" not in row
    )
    return files, sorted(directories)


def _download(graph: GraphClient, entry: BackupEntry, output: Path) -> None:
    drive, item = quote(entry.drive_id, safe=""), quote(entry.item_id, safe="")
    origin = f"https://graph.microsoft.com/v1.0/drives/{drive}/items/{item}/content"

    def transfer() -> None:
        url = origin
        headers = graph._auth_headers()
        for _ in range(5):
            with graph._client.stream("GET", url, headers=headers, follow_redirects=False) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    target = urlsplit(response.headers.get("location", ""))
                    host = target.hostname or ""
                    if not (
                        target.scheme == "https" and target.netloc == host
                        and (host == "graph.microsoft.com" or host.endswith(
                            (".sharepoint.com", ".sharepointonline.com", ".1drv.com")
                        ))
                    ):
                        raise ValueError("Unexpected Microsoft download redirect")
                    url, headers = target.geturl(), {}
                    continue
                if response.status_code != 200:
                    response.read()
                    graph._maybe_raise(response)
                    raise ValueError(f"Unexpected Microsoft download status {response.status_code}")
                with output.open("wb") as stream:
                    amount = 0
                    for chunk in response.iter_bytes(1024 * 1024):
                        amount += len(chunk)
                        if amount > entry.size:
                            raise ValueError("Microsoft download exceeded inventoried file size")
                        stream.write(chunk)
                return
        raise ValueError("Too many Microsoft download redirects")

    def transient(error: Exception) -> bool:
        return isinstance(error, httpx.TransportError) or (
            isinstance(error, GraphError) and error.status_code in {429, 500, 502, 503, 504}
        )

    try:
        with_retry(transfer, max_attempts=4, is_transient=transient,
                   retry_after_of=lambda e: e.retry_after_seconds if isinstance(e, GraphError) else None)
    except RetryExhausted as error:
        if error.__cause__ is not None:
            raise error.__cause__
        raise


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="m365ctl od backup")
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--config", default="config.toml")
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--from-plan", type=Path, help="JSONL file plan with optional existing SHA-256")
    sources.add_argument("--drive-id", action="append", help="Drive or library to snapshot; repeatable")
    sources.add_argument("--site-id", action="append", help="SharePoint site with libraries; repeatable")
    sources.add_argument("--user-id", action="append", help="Microsoft Entra user with OneDrive; repeatable")
    sources.add_argument("--verify", action="store_true", help="Check a local archive without network access")
    parser.add_argument("--unsafe-scope", action="store_true")
    parser.add_argument("--assume-yes", action="store_true")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--limit", type=int, help="Process at most this many pending files")
    parser.add_argument("--minimum-free-gib", type=int, default=0)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if (args.workers < 1 or args.minimum_free_gib < 0
            or (args.limit is not None and args.limit < 1)):
        parser.error("workers and limit must be positive, and minimum free space non-negative")
    try:
        if args.verify:
            result = verify(args.dest)
            print(json.dumps(result))
            return int(bool(result.get("failed") or result.get("pending")))
        cfg = load_config(args.config)
        entries = read_plan(args.from_plan) if args.from_plan else []
        ids = set(args.drive_id or [item.drive_id for item in entries])
        credential = AppOnlyCredential(cfg)
        token = refreshable_token(credential.get_token)
        errors: dict[str, str] = {}
        if args.site_id or args.user_id:
            graph = GraphClient(token_provider=token)
            scope = "sites" if args.site_id else "users"
            try:
                for target in args.site_id or args.user_id:
                    route = f"/{scope}/{quote(target, safe='')}/drives"
                    try:
                        for page in pages(graph, route, params={"$select": "id"}):
                            ids.update(item["id"] for item in page["value"])
                    except GraphError as error:
                        errors[target] = f"{error.status_code} {error.code}"
            finally:
                graph.close()
        outside = ids.difference(cfg.scope.allow_drives)
        if args.assume_yes and not cfg.safety.allow_no_tty_confirm:
            parser.error("--assume-yes requires [safety].allow_no_tty_confirm")
        if outside:
            if not args.unsafe_scope:
                parser.error("selected libraries are outside the configured drive scope")
            if not args.assume_yes and not _confirm_via_tty(
                f"Back up {len(outside)} explicitly selected libraries outside the drive scope? [y/N] "
            ):
                parser.error("outside-scope library backup was declined")
        if not args.from_plan:
            graph = GraphClient(token_provider=token)
            try:
                args.dest.mkdir(parents=True, mode=0o700, exist_ok=True)
                target_root = args.dest.resolve(strict=True)
                for drive_id in sorted(ids):
                    try:
                        files, directories = inventory(graph, drive_id)
                        entries.extend(files)
                        for folder in directories:
                            path = local_target(target_root, folder)
                            path.mkdir(parents=True, mode=0o700, exist_ok=True)
                    except GraphError as error:
                        errors[drive_id] = f"{error.status_code} {error.code}"
            finally:
                graph.close()
        connections = local()

        def fetch(entry: BackupEntry, output: Path) -> None:
            if shutil.disk_usage(output.parent).free < entry.size + args.minimum_free_gib * 1024**3:
                raise OSError("Insufficient space for the inventoried file")
            if not hasattr(connections, "graph"):
                connections.graph = GraphClient(token_provider=token, timeout=120, max_attempts=4)
            _download(connections.graph, entry, output)

        result = backup(args.dest, cfg.tenant_id, entries, fetch, workers=args.workers,
                        limit=args.limit, progress=lambda status: print(json.dumps(status), flush=True))
        if errors:
            print(json.dumps({"unavailable_sources": errors}), file=sys.stderr)
        print(json.dumps(result))
        return int(bool(errors or result.get("failed") or (not args.limit and result.get("pending"))))
    except (AuthError, ConfigError, GraphError, RetryExhausted, ValueError, OSError, sqlite3.Error) as error:
        print(f"od backup: {error}", file=sys.stderr)
        return 1
