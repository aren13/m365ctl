"""SharePoint tenant administration over the supported PnP CSOM interface."""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

_ADMIN_HOST = re.compile(r"(?P<tenant>[a-z0-9][a-z0-9-]*)-admin\.sharepoint\.com\Z")

# Input arrives through stdin. Never put an access token into PowerShell arguments.
_TENANT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {
    Import-Module PnP.PowerShell -ErrorAction Stop
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $connection = Connect-PnPOnline -Url $request.origin -AccessToken $request.token -ReturnConnection
    $fields = 'Url','Title','Owner','Template','LockState','ArchiveStatus','StorageUsageCurrent'
    if ($request.operation -eq 'sites') {
        $result = @(Get-PnPTenantSite -IncludeOneDriveSites -Detailed -Connection $connection |
            Select-Object -Property $fields)
    } elseif ($request.operation -eq 'site') {
        $result = @(Get-PnPTenantSite -Identity $request.site -Detailed -Connection $connection |
            Select-Object -Property $fields)
    } elseif ($request.operation -eq 'lock') {
        $current = Get-PnPTenantSite -Identity $request.site -Detailed -Connection $connection
        if ($current.LockState.ToString() -ne $request.expected) { exit 12 }
        if ($current.ArchiveStatus -in @('Archived','Archiving','Reactivating','RecentlyArchived','FullyArchived')) { exit 13 }
        Set-PnPTenantSite -Identity $request.site -LockState $request.lock -Wait -Connection $connection
        $result = @(Get-PnPTenantSite -Identity $request.site -Detailed -Connection $connection |
            Select-Object -Property $fields)
    } else {
        throw 'Unsupported tenant operation'
    }
    ConvertTo-Json -InputObject $result -Depth 3 -Compress -EnumsAsStrings
} catch {
    [Console]::Error.WriteLine($_.Exception.GetType().Name)
    if ($_.Exception.Message -match 'Unauthorized|Access denied|Forbidden|401|403') { exit 11 }
    exit 1
}
"""


class SharePointAdminError(RuntimeError):
    """The SharePoint tenant administration service rejected the operation."""


def admin_origin(value: str) -> str:
    parsed = urlsplit(value)
    if not (
        parsed.scheme == "https" and _ADMIN_HOST.fullmatch(parsed.netloc)
        and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment
    ):
        raise ValueError("Expected an HTTPS SharePoint tenant admin origin")
    return f"https://{parsed.netloc}"


def site_url(origin: str, value: str) -> str:
    match = _ADMIN_HOST.fullmatch(urlsplit(admin_origin(origin)).netloc)
    assert match is not None
    tenant = match["tenant"]
    parsed = urlsplit(value)
    if not (
        parsed.scheme == "https"
        and parsed.netloc in {f"{tenant}.sharepoint.com", f"{tenant}-my.sharepoint.com"}
        and not parsed.query and not parsed.fragment
        and all(part not in {".", ".."} for part in parsed.path.split("/"))
        and not re.search(r"%2[eEfF]|%5[cC]|[\\\x00-\x1f]", parsed.path)
    ):
        raise ValueError("Site URL must belong to the same SharePoint tenant")
    return value.rstrip("/")


class SharePointAdmin:
    def __init__(self, origin: str, token: Callable[[str], str]) -> None:
        self.origin = admin_origin(origin)
        self.token = token

    def _invoke(self, operation: str, **options: str) -> list[dict[str, Any]]:
        command = ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _TENANT_SCRIPT]
        request = {"origin": self.origin, "operation": operation, **options}
        try:
            result = subprocess.run(
                command, input=json.dumps({**request, "token": self.token(self.origin)}),
                capture_output=True, text=True, timeout=300, check=False,
            )
        except FileNotFoundError as error:
            raise SharePointAdminError("PowerShell with the PnP.PowerShell module is required") from error
        except subprocess.TimeoutExpired as error:
            raise SharePointAdminError("SharePoint admin operation timed out") from error
        if result.returncode == 11:
            raise SharePointAdminError(
                "SharePoint denied tenant administration. Verify the configured app's "
                "SharePoint application permission and admin consent."
            )
        if result.returncode == 12:
            raise SharePointAdminError("The site lock state changed since it was reviewed")
        if result.returncode == 13:
            raise SharePointAdminError("The site is managed by Microsoft 365 Archive")
        if result.returncode:
            raise SharePointAdminError("SharePoint admin operation failed. Verify PnP setup.")
        try:
            rows = json.loads(result.stdout)
        except ValueError as error:
            raise SharePointAdminError("Invalid response from PnP.PowerShell") from error
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise SharePointAdminError("Invalid response from PnP.PowerShell")
        return rows

    def sites(self) -> list[dict[str, Any]]:
        return self._invoke("sites")

    def site(self, url: str) -> dict[str, Any]:
        target = site_url(self.origin, url)
        rows = self._invoke("site", site=target)
        if len(rows) != 1 or str(rows[0].get("Url", "")).rstrip("/") != target:
            raise SharePointAdminError("SharePoint returned a different site identity")
        return rows[0]

    def set_lock(self, url: str, state: str, expected: str) -> dict[str, Any]:
        target = site_url(self.origin, url)
        if state not in {"Unlock", "ReadOnly", "NoAccess"}:
            raise ValueError("Invalid SharePoint lock state")
        rows = self._invoke("lock", site=target, lock=state, expected=expected)
        if len(rows) != 1 or str(rows[0].get("Url", "")).rstrip("/") != target:
            raise SharePointAdminError("SharePoint returned a different site identity")
        return rows[0]
