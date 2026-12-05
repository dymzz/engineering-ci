import os

import pytest

from engineering_ci import selection, source_inventory
from engineering_ci._paths import SourcePathError


def test_inventory_keeps_absent_root_distinct_from_an_empty_checkout(tmp_path):
    empty = source_inventory.observe_members(tmp_path)
    missing = source_inventory.observe_members(tmp_path / "missing", ["file"])

    assert empty.status == "complete"
    assert empty.members == ()
    assert missing.status == "unavailable"
    assert missing.members[0].status == "unreadable"
    assert source_inventory.content_binding(missing)["unverified_paths"] == ["file"]
    with pytest.raises(SourcePathError, match="root_missing"):
        source_inventory.content_id(missing, version=2)


def test_binary_source_identity_frames_the_complete_member_set(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    (first / "a").write_bytes(b"first\0b\0second")
    (second / "a").write_bytes(b"first")
    (second / "b").write_bytes(b"second")

    assert selection.directory_content_id(
        first, version=1
    ) == selection.directory_content_id(second, version=1)
    assert selection.directory_content_id(
        first, version=2
    ) != selection.directory_content_id(second, version=2)


def test_scan_failure_preserves_members_already_observed(tmp_path, monkeypatch):
    (tmp_path / "known").write_bytes(b"tracked")
    (tmp_path / "blocked").mkdir()
    real_scandir = os.scandir

    def scandir(path):
        if os.fspath(path) == os.fspath(tmp_path / "blocked"):
            raise PermissionError
        return real_scandir(path)

    monkeypatch.setattr(source_inventory.os, "scandir", scandir)
    observed = source_inventory.observe_members(tmp_path)

    assert observed.status == "partial"
    assert [(member.path, member.kind) for member in observed.members] == [
        ("blocked", "directory"),
        ("known", "file"),
    ]
    assert observed.issues == (("blocked", "directory_unreadable"),)


def test_subset_deletion_requires_a_proved_absence(tmp_path):
    (tmp_path / "known").write_bytes(b"tracked")
    binding = selection.worktree_content_binding(tmp_path, ["known", "removed"])
    paths = ("known", "removed")

    assert source_inventory.project_member_binding(binding, paths) is None
    projected = source_inventory.project_member_binding(
        binding, paths, proved_deleted=("removed",)
    )
    assert projected["paths"] == binding["paths"]
    assert projected["digest"] == binding["digest"]
    binding["unverified_paths"] = ["removed"]
    assert (
        source_inventory.project_member_binding(
            binding, paths, proved_deleted=("removed",)
        )
        is None
    )


def test_subset_rejects_unusable_observation_fields(tmp_path):
    (tmp_path / "known").write_bytes(b"tracked")
    binding = selection.worktree_content_binding(tmp_path, ["known"])
    binding["unverified_paths"] = 1
    assert source_inventory.project_member_binding(binding, ["known"]) is None
    binding["unverified_paths"] = []
    binding["link_bindings"] = {"known": {"components": []}}
    assert source_inventory.project_member_binding(binding, ["known"]) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash in a file name")
def test_source_members_preserve_posix_backslashes(tmp_path):
    (tmp_path / "a\\b").write_bytes(b"literal")
    (tmp_path / "a").mkdir()
    (tmp_path / "a/b").write_bytes(b"nested")
    binding = selection.worktree_content_binding(tmp_path, ["a\\b", "a/b"])
    projection = source_inventory.project_member_binding(binding, ["a\\b", "a/b"])

    assert projection["paths"]["a\\b"] != projection["paths"]["a/b"]
