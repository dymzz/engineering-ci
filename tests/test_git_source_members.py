import subprocess
from pathlib import Path

import pytest

from engineering_ci import git_source, hygiene, selection


def git(root, *args, data=None):
    return subprocess.run(
        ["git", *args], cwd=root, input=data, capture_output=True, check=True
    ).stdout


def _commit(root, message):
    git(
        root,
        "-c",
        "user.name=Source Test",
        "-c",
        "user.email=source@example.invalid",
        "commit",
        "--quiet",
        "-m",
        message,
    )
    return git(root, "rev-parse", "HEAD").strip().decode("ascii")


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_tree_members_use_native_paths_and_object_format(tmp_path, object_format):
    root = tmp_path / "checkout with spaces"
    root.mkdir()
    git(root, "init", "--quiet", f"--object-format={object_format}")
    relative = "nested directory/name with spaces.bin"
    file = root / relative
    file.parent.mkdir()
    content = b"original\x00 bytes\r\n"
    file.write_bytes(content)
    git(root, "add", "--", relative)
    tree = git(root, "write-tree").strip().decode("ascii")
    oid = git(root, "hash-object", "--", relative).strip().decode("ascii")

    argv = ["git", "ls-tree", "-r", "-z", tree]
    result = hygiene._run(argv, root)
    assert result.returncode == 0
    assert result.raw_stdout == git(root, *argv[1:])
    (member,) = git_source.parse_tree_members(result.raw_stdout)
    assert (member.raw_path, member.mode, member.kind, member.oid) == (
        relative.encode(),
        "100644",
        "blob",
        oid,
    )
    locator = git_source.locate_source(root, snapshot="commit", tree=tree)
    observation = git_source.observe_git_members(locator)
    assert set(git_source.read_blob_facts(observation)) == {oid}
    assert selection.tree_content_id(
        root, tree, version=2
    ) == selection.directory_content_id(root, version=2)
    with git_source.materialized_tree(root, tree) as (source, _):
        assert (source / relative).read_bytes() == content


def test_native_index_conflict_keeps_each_stage(tmp_path):
    git(tmp_path, "init", "--quiet")
    oids = [
        git(tmp_path, "hash-object", "-w", "--stdin", data=raw).strip()
        for raw in (b"base", b"ours", b"theirs")
    ]
    path = b"conflicted path.txt"
    records = b"".join(
        b"100644 " + oid + f" {stage}\t".encode() + path + b"\n"
        for stage, oid in enumerate(oids, 1)
    )
    git(tmp_path, "update-index", "--index-info", data=records)

    listing = git(tmp_path, "ls-files", "--stage", "-z")
    members = git_source.parse_index_members(listing)
    locator = git_source.locate_source(tmp_path, snapshot="index")
    observation = git_source.observe_git_members(locator, ["conflicted path.txt"])
    assert (observation.status, observation.reason, observation.members) == (
        "partial",
        "index_unmerged",
        members,
    )
    assert [(member.raw_path, member.stage, member.oid) for member in members] == [
        (path, stage, oid.decode("ascii")) for stage, oid in enumerate(oids, 1)
    ]

    def probe(*args):
        return hygiene._run(["git", *args], tmp_path)

    assert hygiene._forwarding_index_links(probe) is None
    with pytest.raises(git_source.GitSourceError, match="NUL-terminated"):
        git_source.parse_index_members(listing[:-1])


def test_linked_worktree_locator_reports_the_index_and_common_dir(tmp_path):
    main = tmp_path / "primary checkout"
    main.mkdir()
    git(main, "init", "--quiet")
    (main / "target.txt").write_text("version one", encoding="utf-8")
    git(main, "add", "--", "target.txt")
    head = _commit(main, "original")
    linked = tmp_path / "linked checkout"
    git(main, "worktree", "add", "--quiet", "--detach", str(linked), head)
    (linked / "target.txt").write_text("staged version two", encoding="utf-8")
    git(linked, "add", "--", "target.txt")

    locator = git_source.locate_source(linked, snapshot="index")
    expected_index = git(
        linked, "rev-parse", "--path-format=absolute", "--git-path", "index"
    )
    expected_common = git(
        main, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    assert locator.logical_root == linked.resolve()
    assert locator.index_file == Path(expected_index.decode().strip()).resolve()
    assert locator.common_dir == Path(expected_common.decode().strip()).resolve()
    assert locator.git_dir != locator.common_dir
    selected = git_source.observe_git_members(locator, ["target.txt"])
    assert selected.status == "complete"
    assert (
        selected.members[0].oid
        == git(linked, "rev-parse", ":target.txt").strip().decode()
    )


def test_changeset_reads_native_additions_and_deletions_together(tmp_path):
    git(tmp_path, "init", "--quiet")
    (tmp_path / "old name.txt").write_text("original", encoding="utf-8")
    git(tmp_path, "add", "--", "old name.txt")
    base = _commit(tmp_path, "before")
    (tmp_path / "old name.txt").rename(tmp_path / "new name.txt")
    git(tmp_path, "add", "-A")
    head = _commit(tmp_path, "after")

    diff = git_source.observe_changes(tmp_path, base, head, "--")
    assert diff.complete and diff.exit_code == 0
    assert [(item.path, item.change) for item in diff.members] == [
        ("new name.txt", "A"),
        ("old name.txt", "D"),
    ]
    selected = selection.changeset(tmp_path, base=base, head=head, mode="commit")
    assert selected.complete and selected.deleted_paths_resolved
    assert selected.paths == diff.paths
    assert selected.deleted_paths == ("old name.txt",)
    failed = git_source.observe_changes(tmp_path, "missing-ref", head, "--")
    assert not failed.complete and failed.exit_code != 0
    assert failed.deleted_paths == ()


def test_gitlink_requires_an_independently_materialized_source(tmp_path):
    git(tmp_path, "init", "--quiet")
    (tmp_path / "tracked.txt").write_text("original", encoding="utf-8")
    git(tmp_path, "add", "--", "tracked.txt")
    head = _commit(tmp_path, "original")
    git(
        tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{head},external link"
    )
    tree = git(tmp_path, "write-tree").strip().decode()

    assert selection.tree_content_id(tmp_path, tree, version=2) is None


def test_sc09_verify_files_enforces_regular_blob_executable_mode_on_posix(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    from engineering_ci import _paths

    git(tmp_path, "init", "--quiet")
    script = tmp_path / "run.sh"
    payload = b"#!/bin/sh\necho ok\n"
    script.write_bytes(payload)
    oid = git(tmp_path, "hash-object", "-w", "--stdin", data=payload).strip().decode()
    git(tmp_path, "update-index", "--add", "--cacheinfo", f"100755,{oid},run.sh")
    tree = git(tmp_path, "write-tree").strip().decode()
    records = git(tmp_path, "ls-tree", "-r", "-z", tree)

    real_observe = _paths.observe_member
    monkeypatch.setattr(git_source, "_enforce_posix_exec_mode", lambda: True)

    monkeypatch.setattr(
        _paths,
        "observe_member",
        lambda root, rel, **kw: replace(real_observe(root, rel, **kw), mode=0o100644),
    )
    with pytest.raises(
        git_source.GitSourceError, match="checkout_member_mode_mismatch"
    ):
        git_source._verify_files(tmp_path.resolve(), records, "sha1")

    monkeypatch.setattr(
        _paths,
        "observe_member",
        lambda root, rel, **kw: replace(real_observe(root, rel, **kw), mode=0o100755),
    )
    git_source._verify_files(tmp_path.resolve(), records, "sha1")
