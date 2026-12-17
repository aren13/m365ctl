import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from m365ctl.onedrive.admin import SharePointAdmin, admin_origin, site_url


@pytest.mark.parametrize("bad", [
    "http://contoso-admin.sharepoint.com/",
    "https://contoso.sharepoint.com/",
    "https://contoso-admin.sharepoint.com.evil.example/",
    "https://name@contoso-admin.sharepoint.com/",
    "https://contoso-admin.sharepoint.com:444/",
    "https://contoso-admin.sharepoint.com/?x=1",
])
def test_admin_origin_is_a_tenant_admin_host(bad):
    with pytest.raises(ValueError):
        admin_origin(bad)


def test_site_must_belong_to_same_tenant():
    origin = admin_origin("https://contoso-admin.sharepoint.com")
    assert site_url(origin, "https://contoso-my.sharepoint.com/personal/user") == (
        "https://contoso-my.sharepoint.com/personal/user"
    )
    with pytest.raises(ValueError):
        site_url(origin, "https://different.sharepoint.com/sites/team")


def test_tenant_admin_uses_stdin_for_token_and_returns_status(monkeypatch):
    sent = []

    def run(command, **kwargs):
        sent.append((command, kwargs))
        return CompletedProcess(command, 0, json.dumps([{"LockState": "NoAccess"}]), "")

    monkeypatch.setattr("m365ctl.onedrive.admin.subprocess.run", run)
    admin = SharePointAdmin("https://contoso-admin.sharepoint.com", lambda _: "private-token")
    assert admin.sites() == [{"LockState": "NoAccess"}]
    command, options = sent[0]
    assert "private-token" not in " ".join(command)
    assert json.loads(options["input"])["token"] == "private-token"
    assert options["check"] is False
    assert Path(command[0]).name == "pwsh"


def test_lock_preview_and_confirm_are_scoped_and_audited(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from m365ctl.common.audit import AuditLogger, iter_audit_entries
    from m365ctl.onedrive.cli import admin as cli

    origin = "https://contoso-admin.sharepoint.com"
    target = "https://contoso-my.sharepoint.com/personal/user"
    cfg = SimpleNamespace(logging=SimpleNamespace(ops_dir=tmp_path))
    client = MagicMock(origin=origin)
    client.site.return_value = {"Url": target, "LockState": "NoAccess"}
    client.set_lock.return_value = {"Url": target, "LockState": "ReadOnly"}
    monkeypatch.setattr(cli, "load_config", lambda _: cfg)
    monkeypatch.setattr(cli, "AppOnlyCredential", MagicMock())
    monkeypatch.setattr(cli, "SharePointAdmin", lambda *_: client)
    command = ["--admin-url", origin, "lock", target, "ReadOnly"]
    assert cli.main(command) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    client.set_lock.assert_not_called()
    with pytest.raises(SystemExit):
        cli.main(command + ["--confirm", "--expected-state", "Unlock"])
    client.set_lock.assert_not_called()
    assert cli.main(command + ["--confirm", "--expected-state", "NoAccess"]) == 0
    client.set_lock.assert_called_once_with(target, "ReadOnly", "NoAccess")
    entries = list(iter_audit_entries(AuditLogger(tmp_path)))
    assert entries[0]["before"]["LockState"] == "NoAccess"
    assert entries[1]["after"]["LockState"] == "ReadOnly"


def test_sharepoint_admin_requests_tenant_root_token(monkeypatch):
    from m365ctl.common.auth import AppOnlyCredential, AuthError

    credential = object.__new__(AppOnlyCredential)
    monkeypatch.setattr(credential, "_get_token", lambda scopes: scopes[0])
    assert credential.get_sharepoint_token("https://contoso-admin.sharepoint.com") == (
        "https://contoso.sharepoint.com/.default"
    )
    with pytest.raises(AuthError):
        credential.get_sharepoint_token("https://other.example.com")
