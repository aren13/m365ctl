import hashlib

import pytest

from m365ctl.onedrive.backup import BackupEntry, backup, local_target


def test_backup_resumes_and_adopts_verified_files(tmp_path):
    data = b"document"
    digest = hashlib.sha256(data).hexdigest()
    existing = tmp_path / "people" / "owner" / "existing.txt"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(data)
    entries = [
        BackupEntry("drive", "first", "people/owner/existing.txt", len(data), "v1", digest),
        BackupEntry("drive", "second", "shared/second.txt", len(data), "v1"),
    ]
    seen = []

    def fetch(entry, destination):
        seen.append(entry.item_id)
        destination.write_bytes(data)

    assert backup(tmp_path, "tenant", entries, fetch)["saved"] == 2
    assert backup(tmp_path, "tenant", entries, fetch)["saved"] == 2
    assert seen == ["second"]
    assert existing.samefile(tmp_path / "shared" / "second.txt")
    with pytest.raises(ValueError, match="different tenant"):
        backup(tmp_path, "another", entries, fetch)


def test_backup_retries_unfinished_and_keeps_previous_bytes(tmp_path):
    first = BackupEntry("drive", "item", "shared/file.txt", 3, "v1")
    assert backup(tmp_path, "tenant", [first], lambda _, dest: dest.write_bytes(b"old"))["saved"] == 1
    second = BackupEntry("drive", "item", "shared/file.txt", 3, "v2")
    assert backup(tmp_path, "tenant", [second], lambda _, dest: dest.write_bytes(b"x"))["failed"] == 1
    assert (tmp_path / "shared" / "file.txt").read_bytes() == b"old"
    assert backup(tmp_path, "tenant", [second], lambda _, dest: dest.write_bytes(b"new"))["saved"] == 1
    assert (tmp_path / "shared" / "file.txt").read_bytes() == b"new"


@pytest.mark.parametrize("bad", ["../secret", "/absolute", "space\\device", "folder/./file", ""])
def test_rejects_unsafe_targets(tmp_path, bad):
    with pytest.raises(ValueError):
        local_target(tmp_path, bad)


def test_rejects_symlink_targets(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    (root / "shared").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        local_target(root, "shared/private.txt")


def test_entry_requires_stable_ids_and_numeric_file_size():
    with pytest.raises(ValueError):
        BackupEntry("drive", "", "x", 1, None)
    with pytest.raises(ValueError):
        BackupEntry("drive", "item", "x", -1, None)
