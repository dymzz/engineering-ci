import subprocess

import pytest

from engineering_ci import git_source, hygiene


def git(root, *args, data=None):
    return subprocess.run(
        ["git", *args], cwd=root, input=data, capture_output=True, check=True
    ).stdout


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
    assert [(member.raw_path, member.stage, member.oid) for member in members] == [
        (path, stage, oid.decode("ascii")) for stage, oid in enumerate(oids, 1)
    ]

    def probe(*args):
        return hygiene._run(["git", *args], tmp_path)

    assert hygiene._forwarding_index_links(probe) is None
    with pytest.raises(git_source.GitSourceError, match="NUL-terminated"):
        git_source.parse_index_members(listing[:-1])
