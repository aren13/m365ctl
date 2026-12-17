"""Tenant-wide SharePoint and OneDrive administration."""
from __future__ import annotations

import argparse
import json
import sys
from uuid import uuid4

from m365ctl.common.audit import AuditLogger, log_mutation_end, log_mutation_start
from m365ctl.common.auth import AppOnlyCredential, AuthError
from m365ctl.common.config import load_config
from m365ctl.onedrive.admin import SharePointAdmin, SharePointAdminError, site_url


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="m365ctl od admin")
    parser.add_argument("--admin-url", required=True)
    parser.add_argument("--config", default="config.toml")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sites", help="List SharePoint sites and personal OneDrives")
    detail = commands.add_parser("site", help="Show an individual site's current admin state")
    detail.add_argument("url")
    lock = commands.add_parser("lock", help="Preview or apply a lock-state change")
    lock.add_argument("url")
    lock.add_argument("state", choices=["Unlock", "ReadOnly", "NoAccess"])
    lock.add_argument("--expected-state", choices=["Unlock", "ReadOnly", "NoAccess"])
    lock.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
        credential = AppOnlyCredential(cfg)
        client = SharePointAdmin(args.admin_url, credential.get_sharepoint_token)
        if args.command == "sites":
            print(json.dumps(client.sites(), ensure_ascii=False))
            return 0
        url = site_url(client.origin, args.url)
        before = client.site(url)
        if args.command == "site":
            print(json.dumps(before, ensure_ascii=False))
            return 0
        now = str(before.get("LockState") or "")
        if not args.confirm:
            print(json.dumps({"site": url, "current": now, "requested": args.state,
                              "archive_status": before.get("ArchiveStatus"), "dry_run": True}))
            return 0
        if not args.expected_state or now.casefold() != args.expected_state.casefold():
            parser.error("--confirm requires the current lock state as --expected-state")
        if str(before.get("ArchiveStatus") or "").casefold() in {
            "archived", "archiving", "reactivating", "recentlyarchived", "fullyarchived",
        }:
            parser.error("The site is managed by Microsoft 365 Archive")
        if now.casefold() == args.state.casefold():
            print(json.dumps(before, ensure_ascii=False))
            return 0
        logger = AuditLogger(cfg.logging.ops_dir)
        operation = uuid4().hex
        log_mutation_start(logger, op_id=operation, cmd="od-admin-lock", args={"state": args.state},
                           drive_id="", item_id=url, before=before)
        try:
            updated = client.set_lock(url, args.state, args.expected_state)
            if str(updated.get("LockState", "")).casefold() != args.state.casefold():
                raise SharePointAdminError("Requested lock state is still unverified")
        except (SharePointAdminError, AuthError) as error:
            log_mutation_end(logger, op_id=operation, after=None, result="unverified", error=str(error))
            raise
        log_mutation_end(logger, op_id=operation, after=updated, result="ok")
        print(json.dumps(updated, ensure_ascii=False))
        return 0
    except (AuthError, SharePointAdminError, ValueError, OSError) as error:
        print(f"od admin: {error}", file=sys.stderr)
        return 1
