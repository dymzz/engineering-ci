"""Temporary native Git checkouts for executing against verified source."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple


class GitSourceError(ValueError):
    """Git could not prepare or verify the requested source."""


_OBJECT_FORMATS = {40: "sha1", 64: "sha256"}
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MEMBER_KINDS = {
    "040000": "tree",
    "100644": "blob",
    "100755": "blob",
    "120000": "blob",
    "160000": "commit",
}


class GitMember(NamedTuple):
    raw_path: bytes
    mode: str
    kind: str
    oid: str
    stage: int | None = None

    @property
    def path(self) -> str:
        return os.fsdecode(self.raw_path)


class SourceLocator(NamedTuple):
    logical_root: Path
    git_dir: Path
    common_dir: Path
    object_format: str
    snapshot: str
    tree: str | None
    index_file: Path
    materialized_root: Path
    policy_scope: str = "repo_target_tree"


class GitMembers(NamedTuple):
    locator: SourceLocator
    members: tuple[GitMember, ...]
    status: str
    reason: str | None = None


class GitChange(NamedTuple):
    raw_path: bytes
    change: str

    @property
    def path(self):
        try:
            return os.fsdecode(self.raw_path)
        except UnicodeError:
            return None


class GitChanges(NamedTuple):
    members: tuple[GitChange, ...]
    complete: bool
    exit_code: int | None

    @property
    def paths(self):
        return tuple(
            sorted({member.path for member in self.members if member.path is not None})
        )

    @property
    def deleted_paths(self):
        if not self.complete:
            return ()
        return tuple(
            sorted({member.path for member in self.members if member.change == "D"})
        )


def _member_records(raw, command):
    if raw and not raw.endswith(b"\0"):
        raise GitSourceError(f"{command} listing is not NUL-terminated")
    for record in raw.split(b"\0")[:-1]:
        meta, separator, raw_path = record.partition(b"\t")
        if not separator or not raw_path:
            raise GitSourceError(f"{command} record missing path")
        fields = meta.decode("ascii").split(" ")
        if len(fields) != 3:
            raise GitSourceError(f"{command} record missing member fields")
        yield raw_path, fields


def parse_tree_members(
    raw: bytes, *, include_trees: bool = False
) -> tuple[GitMember, ...]:
    """Decode the exact members listed by native `git ls-tree -z`."""
    entries = {}
    kinds = {"blob", "commit", "tree"} if include_trees else {"blob", "commit"}
    for raw_path, (mode, kind, oid) in _member_records(raw, "ls-tree"):
        if kind not in kinds or not _OBJECT_ID.fullmatch(oid):
            raise GitSourceError("ls-tree record is not a valid Git member")
        if _MEMBER_KINDS.get(mode) != kind:
            raise GitSourceError("ls-tree mode does not match the entry type")
        if raw_path in entries:
            raise GitSourceError("ls-tree duplicate path")
        entries[raw_path] = GitMember(raw_path, mode, kind, oid)
    return tuple(entries.values())


def parse_index_members(raw: bytes) -> tuple[GitMember, ...]:
    """Decode native `git ls-files --stage -z`, including every conflict stage."""
    entries = {}
    for raw_path, (mode, oid, stage) in _member_records(raw, "ls-files"):
        kind = _MEMBER_KINDS.get(mode)
        if (
            kind is None
            or not _OBJECT_ID.fullmatch(oid)
            or stage not in {"0", "1", "2", "3"}
        ):
            raise GitSourceError("ls-files record is not a valid Index member")
        index_stage = int(stage)
        key = (raw_path, index_stage)
        if key in entries:
            raise GitSourceError("ls-files duplicate path and stage")
        entries[key] = GitMember(raw_path, mode, kind, oid, index_stage)
    return tuple(entries.values())


def _run(root, *args, env=None, data=None, stdin=None, stdout=subprocess.PIPE):
    return subprocess.run(
        ["git", *args],
        cwd=root,
        env=env,
        input=data,
        stdin=stdin,
        stdout=stdout,
        stderr=subprocess.PIPE,
        check=False,
    )


def _git(root, *args, env=None, data=None, stdin=None, stdout=subprocess.PIPE):
    result = _run(root, *args, env=env, data=data, stdin=stdin, stdout=stdout)
    if result.returncode:
        diagnostic = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitSourceError(f"git {args[0]} ({result.returncode}): {diagnostic}")
    return result.stdout


def _change_output(root, command, env):
    settings = {**os.environ, **(env or {}), "GIT_NO_LAZY_FETCH": "1"}
    try:
        result = _run(root, "--no-replace-objects", *command, env=settings)
    except OSError:
        return [], None, False
    raw = result.stdout
    return (
        raw.split(b"\0")[:-1],
        result.returncode,
        (result.returncode == 0 and (not raw or raw.endswith(b"\0"))),
    )


def observe_changes(root, *comparison, env=None):
    """Read changed and deleted names from the same native Git diff."""
    fields, exit_code, complete = _change_output(
        root, ("diff", "--no-renames", "--name-status", "-z", *comparison), env
    )
    members = []
    if len(fields) % 2:
        complete = False
    for status, path in zip(fields[::2], fields[1::2], strict=False):
        if status not in {b"A", b"D", b"M", b"T", b"U", b"X", b"B"} or not path:
            complete = False
            continue
        member = GitChange(path, status.decode("ascii"))
        members.append(member)
        if member.path is None or status in {b"U", b"X"}:
            complete = False
    return GitChanges(tuple(members), complete, exit_code)


def observe_worktree_changes(root, *, env=None):
    """Read the native working status without changing filename bytes."""
    fields, exit_code, complete = _change_output(
        root, ("status", "--porcelain=v1", "-z", "--untracked-files=all"), env
    )
    members = []
    index = 0
    unmerged = {b"DD", b"AU", b"UD", b"UA", b"DU", b"AA", b"UU"}
    while index < len(fields):
        field = fields[index]
        index += 1
        if len(field) < 4 or field[2:3] != b" ":
            complete = False
            continue
        status = field[:2]
        if any(code not in b" MADRCUT?!" for code in status):
            complete = False
            continue
        members.append(GitChange(field[3:], status.decode("ascii")))
        if status in unmerged:
            complete = False
        if b"R" in status or b"C" in status:
            if index >= len(fields) or not fields[index]:
                complete = False
            else:
                members.append(GitChange(fields[index], status.decode("ascii")))
                index += 1
    if any(member.path is None for member in members):
        complete = False
    return GitChanges(tuple(members), complete, exit_code)


def _clean_git_env():
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }


def locate_source(
    root, *, snapshot, tree=None, index_file=None, materialized_root=None
):
    """Bind the requested snapshot to its native repository and physical checkout."""
    if snapshot not in {"index", "worktree", "commit", "push", "pr_merge"}:
        raise GitSourceError("source_snapshot_unsupported")
    root = Path(root).resolve()
    values = os.fsdecode(
        _git(
            root,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
            "--git-path",
            "index",
            "--show-object-format",
            env=_clean_git_env(),
        )
    ).splitlines()
    if len(values) != 5 or Path(values[0]).resolve() != root:
        raise GitSourceError("source_git_root_mismatch")
    git_dir, common_dir, native_index = map(Path, values[1:4])
    object_format = values[4]
    if object_format not in _OBJECT_FORMATS.values():
        raise GitSourceError("checkout_object_format_unsupported")
    if tree is not None and (
        not isinstance(tree, str)
        or not _OBJECT_ID.fullmatch(tree)
        or _OBJECT_FORMATS[len(tree)] != object_format
    ):
        raise GitSourceError("source_tree_invalid")
    index = Path(index_file) if index_file is not None else native_index
    return SourceLocator(
        root,
        git_dir.resolve(),
        common_dir.resolve(),
        object_format,
        snapshot,
        tree,
        (root / index).resolve(),
        Path(materialized_root).resolve() if materialized_root is not None else root,
    )


def observe_git_members(locator, paths=(), *, include_trees=False):
    """List literal native Git members while retaining failed and unmerged states."""
    env = _clean_git_env()
    env["GIT_NO_LAZY_FETCH"] = "1"
    from_index = locator.snapshot in {"index", "worktree"}
    if from_index:
        env["GIT_INDEX_FILE"] = str(locator.index_file)
        operation = ("ls-files", "--stage", "-z")
    elif locator.tree is not None:
        operation = ("ls-tree", "-r", "-z", "--full-tree")
        if include_trees:
            operation += ("-t",)
        operation += (locator.tree,)
    else:
        return GitMembers(locator, (), "unavailable", "source_tree_missing")

    def index_version():
        try:
            info = locator.index_file.stat()
        except FileNotFoundError:
            return None
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    try:
        prior_index = index_version() if from_index else None
        result = _run(
            locator.logical_root,
            "--no-replace-objects",
            "--literal-pathspecs",
            *operation,
            "--",
            *paths,
            env=env,
        )
        if result.returncode:
            return GitMembers(
                locator, (), "unavailable", f"git_{operation[0]}_{result.returncode}"
            )
        members = (
            parse_index_members(result.stdout)
            if from_index
            else parse_tree_members(result.stdout, include_trees=include_trees)
        )
        if from_index and index_version() != prior_index:
            return GitMembers(locator, members, "partial", "index_changed")
    except (OSError, ValueError):
        return GitMembers(locator, (), "unavailable", "git_members_unreadable")
    if any(
        _OBJECT_FORMATS[len(member.oid)] != locator.object_format for member in members
    ):
        return GitMembers(
            locator, members, "partial", "git_member_object_format_mismatch"
        )
    if from_index and any(member.stage != 0 for member in members):
        return GitMembers(locator, members, "partial", "index_unmerged")
    return GitMembers(locator, members, "complete")


def read_blob_facts(observation):
    """Read and hash the exact raw Git blobs named by a complete Tree listing."""
    if observation.status != "complete":
        raise GitSourceError(observation.reason or "git_members_unreadable")
    if any(member.kind != "blob" for member in observation.members):
        raise GitSourceError("checkout_gitlink_requires_source")
    ids = dict.fromkeys(member.oid for member in observation.members)
    if not ids:
        return {}
    locator = observation.locator
    env = _clean_git_env()
    env["GIT_NO_LAZY_FETCH"] = "1"
    with tempfile.TemporaryFile() as requests, tempfile.TemporaryFile() as errors:
        requests.write(("\n".join(ids) + "\n").encode("ascii"))
        requests.seek(0)
        with (
            subprocess.Popen(
                ["git", "--no-replace-objects", "cat-file", "--batch"],
                cwd=locator.logical_root,
                env=env,
                stdin=requests,
                stdout=subprocess.PIPE,
                stderr=errors,
            ) as git,
            git.stdout as stream,
        ):
            facts = {}
            for oid in ids:
                facts[oid] = _read_blob_fact(stream, oid, locator.object_format)
            if stream.read(1):
                raise GitSourceError("git_blob_batch_extra_output")
            exit_code = git.wait()
        if exit_code:
            errors.seek(0)
            diagnostic = errors.read(4096).decode("utf-8", errors="replace").strip()
            raise GitSourceError(f"git cat-file ({exit_code}): {diagnostic}")
    return facts


def _read_blob_fact(stream, oid, object_format):
    header = stream.readline(128)
    fields = header.split()
    if (
        not header.endswith(b"\n")
        or len(fields) != 3
        or fields[:2] != [oid.encode("ascii"), b"blob"]
        or not fields[2].isdigit()
    ):
        raise GitSourceError("git_blob_unavailable")
    size = left = int(fields[2])
    git_hash = hashlib.new(
        object_format, f"blob {size}\0".encode("ascii"), usedforsecurity=False
    )
    raw_hash = hashlib.sha256()
    while left:
        raw = stream.read(min(left, 1024 * 1024))
        if not raw:
            raise GitSourceError("git_blob_truncated")
        left -= len(raw)
        git_hash.update(raw)
        raw_hash.update(raw)
    if stream.read(1) != b"\n" or git_hash.hexdigest() != oid:
        raise GitSourceError("git_blob_content_mismatch")
    return size, raw_hash.hexdigest()


def _git_common_dir(root, *, env):
    top, common = os.fsdecode(
        _git(
            root,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-common-dir",
            env=env,
        )
    ).splitlines()
    return Path(common).resolve() if Path(top).resolve() == root else None


def enclosing_git_checkout(path: Path) -> Path | None:
    """Return the nearest enclosing directory containing ``.git``, if any."""
    resolved = Path(path).resolve()
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def shared_git_common_dir(checkout, candidate):
    """Prove that two checkout roots share one Git common directory.

    This is strictly weaker than :func:`registered_worktree` (for example under
    ``--separate-git-dir`` without ``core.worktree``). Callers may use it for
    non-authorizing local diagnostics and environment attribution. It must not
    replace :func:`registered_worktree` for Dagger module admission.
    """
    env = _clean_git_env()
    try:
        checkout_root = Path(checkout).resolve()
        candidate_root = Path(candidate).resolve()
        common = _git_common_dir(checkout_root, env=env)
        return common is not None and _git_common_dir(candidate_root, env=env) == common
    except (OSError, RuntimeError, ValueError):
        return False


def _source_declaration(root: Path) -> bool:
    marker = ".eci-source"
    try:
        if (root / marker).read_bytes().rstrip(b"\r\n") == b"engineering-ci":
            return True
    except FileNotFoundError:
        pass
    if not (root / ".git").exists():
        return False
    declared = _run(root, "show", f"HEAD:{marker}", env=_clean_git_env())
    return (
        declared.returncode == 0
        and declared.stdout.rstrip(b"\r\n") == b"engineering-ci"
    )


def _project_name(content: bytes) -> str | None:
    import tomllib

    project = tomllib.loads(content.decode("utf-8")).get("project")
    name = project.get("name") if isinstance(project, dict) else None
    return re.sub(r"[-_.]+", "-", name).casefold() if isinstance(name, str) else None


def _source_project_name(root: Path) -> tuple[str | None, str | None]:
    try:
        name = _project_name((root / "pyproject.toml").read_bytes())
    except FileNotFoundError:
        return None, f"missing required pyproject.toml: {root}"
    except (OSError, ValueError) as exc:
        return None, f"cannot read pyproject.toml under {root}: {exc}"
    if name is None:
        return None, f"pyproject.toml is missing [project].name: {root}"
    return name, None


def _declared_or_committed_eci_source(root: Path) -> bool:
    if _source_declaration(root):
        return True
    # Existing checkouts can predate the declaration. Read identity from their
    # own committed manifest, independently of edits to the selected Source.
    if not (root / ".git").exists():
        return False
    baseline = _run(root, "show", "HEAD:pyproject.toml", env=_clean_git_env())
    if baseline.returncode:
        return False
    try:
        return _project_name(baseline.stdout) == "engineering-ci"
    except ValueError:
        return False


def eci_source_contract(
    root: Path, *, source_checkout: Path | None = None
) -> tuple[bool, str | None]:
    """Resolve managed identity and validate the selected Source's own manifest."""
    root = root.resolve()
    name, error = _source_project_name(root)
    checkout = Path(source_checkout).resolve() if source_checkout is not None else root
    managed = (
        name == "engineering-ci"
        or _declared_or_committed_eci_source(root)
        or (
            checkout != root
            and (
                _source_project_name(checkout)[0] == "engineering-ci"
                or _declared_or_committed_eci_source(checkout)
            )
        )
    )
    if not managed or name == "engineering-ci":
        return managed, None
    return True, (
        f"managed engineering-ci target {error}"
        if error
        else f"managed engineering-ci target has mismatched project.name {name!r}: {root}"
    )


def stale_source_paths(entries, *, project_root: Path, checkout: Path):
    """Attribute inherited paths to other ECI worktrees of the bound checkout."""
    runtime_roots = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}
    stale_owners = {}
    stale = set()
    for entry in entries:
        path = Path(entry or ".").resolve()
        if any(path.is_relative_to(runtime) for runtime in runtime_roots):
            continue
        owner = enclosing_git_checkout(path)
        if owner is None or owner == project_root:
            continue
        if owner not in stale_owners:
            stale_owners[owner] = owner == checkout or (
                shared_git_common_dir(checkout, owner) and eci_source_contract(owner)[0]
            )
        if stale_owners[owner]:
            stale.add(entry)
    return stale


def registered_worktree(checkout, candidate):
    """Prove that both checkout roots belong to one Git worktree registration."""
    env = _clean_git_env()
    try:
        common = _git_common_dir(checkout, env=env)
        if common is None or _git_common_dir(candidate, env=env) != common:
            return False
        worktrees = {
            Path(os.fsdecode(field.removeprefix(b"worktree "))).resolve()
            for field in _git(
                checkout, "worktree", "list", "--porcelain", "-z", env=env
            ).split(b"\0")
            if field.startswith(b"worktree ")
        }
        return checkout in worktrees and candidate in worktrees
    except (OSError, RuntimeError, ValueError):
        return False


def _enforce_posix_exec_mode() -> bool:
    return os.name != "nt"


def _verify_files(worktree, records, object_format):
    # Source preflight also loads this file before binding the package.
    from engineering_ci._paths import observe_member

    enforce_exec_mode = _enforce_posix_exec_mode()
    seen = set()
    for member in parse_tree_members(records):
        if os.name == "nt" and "\\" in member.path:
            raise GitSourceError("checkout_member_unmaterializable_on_platform")
        relative = Path(member.path)
        path = worktree / relative
        if (
            relative.anchor
            or ".." in relative.parts
            or not path.resolve().is_relative_to(worktree)
        ):
            raise GitSourceError("checkout_member_outside_source")
        key = os.path.normcase(relative)
        if key in seen:
            raise GitSourceError("checkout_member_path_collision")
        seen.add(key)
        if member.kind != "blob":
            raise GitSourceError("checkout_gitlink_requires_source")
        if path.is_symlink() != (member.mode == "120000"):
            raise GitSourceError("checkout_member_mode_mismatch")
        observed = observe_member(worktree, relative, include_bytes=True)
        content = observed.raw
        if content is None or observed.status != "present":
            raise GitSourceError("checkout_member_unavailable")
        if (observed.kind == "link") != (
            member.mode == "120000"
        ) or observed.kind == "junction":
            raise GitSourceError("checkout_member_mode_mismatch")
        if (
            enforce_exec_mode
            and member.mode in {"100644", "100755"}
            and (
                observed.mode is None
                or bool(observed.mode & stat.S_IXUSR) != (member.mode == "100755")
            )
        ):
            raise GitSourceError("checkout_member_mode_mismatch")
        header = f"blob {len(content)}\0".encode("ascii")
        digest = hashlib.new(object_format, header, usedforsecurity=False)
        digest.update(content)
        if digest.hexdigest() != member.oid:
            raise GitSourceError("checkout_member_content_mismatch")


@contextmanager
def raw_checkout(root, tree, *, head=None):
    """Check out Tree bytes with no checkout filters or ambient Git policy."""
    root = Path(root).resolve()
    object_format = _git(root, "rev-parse", "--show-object-format").decode().strip()
    if object_format not in {"sha1", "sha256"}:
        raise GitSourceError("checkout_object_format_unsupported")
    object_dir = os.fsdecode(
        _git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    ).rstrip("\r\n")
    if not Path(object_dir).is_dir() or any(char in object_dir for char in "\r\n"):
        raise GitSourceError("checkout_object_directory_invalid")
    local_variables = _git(root, "rev-parse", "--local-env-vars").decode().splitlines()
    env = {
        key: value for key, value in os.environ.items() if key not in local_variables
    }
    with tempfile.TemporaryDirectory(prefix="eci-tree-") as directory:
        temporary = Path(directory).resolve()
        config = temporary / "gitconfig"
        attributes = temporary / "gitattributes"
        attributes.touch()
        config.write_text(
            f"[core]\n\tattributesFile = {attributes.as_posix()}\n",
            encoding="utf-8",
        )
        env.update(
            GIT_CONFIG_GLOBAL=str(config),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_ATTR_NOSYSTEM="1",
            PYTHONDONTWRITEBYTECODE="1",
        )
        worktree = temporary / "source"
        worktree.mkdir()
        _git(
            worktree,
            "init",
            "--quiet",
            "--template=",
            "--initial-branch=source",
            f"--object-format={object_format}",
            env=env,
        )
        alternates = worktree / ".git" / "objects" / "info" / "alternates"
        alternates.write_bytes(os.fsencode(Path(object_dir).as_posix()) + b"\n")
        if head is not None:
            _git(worktree, "update-ref", "--no-deref", "HEAD", head, env=env)
        else:
            branch = subprocess.run(
                ["git", "symbolic-ref", "--quiet", "HEAD"],
                cwd=root,
                env=env,
                capture_output=True,
                check=False,
            )
            ref = branch.stdout.decode("utf-8", errors="replace").strip()
            if branch.returncode == 0 and ref.startswith("refs/heads/"):
                _git(worktree, "symbolic-ref", "HEAD", ref, env=env)
        empty = _git(worktree, "mktree", env=env, data=b"").decode().strip()
        _git(worktree, "read-tree", tree, env=env)
        _git(
            worktree,
            f"--attr-source={empty}",
            "checkout-index",
            "--all",
            "--index",
            env=env,
        )
        actual = _git(worktree, "write-tree", env=env).decode().strip()
        if actual != tree:
            raise GitSourceError("checkout_index_tree_mismatch")
        yield worktree, env, object_format


@contextmanager
def materialized_tree(root, tree, *, head=None):
    """Yield a byte-verified checkout and its isolated subprocess environment.

    Native checks can read the checkout's tracked attributes using clean Git
    defaults. Checkout itself always uses the original Git blob bytes.
    """
    with raw_checkout(root, tree, head=head) as (worktree, env, object_format):
        records = _git(worktree, "ls-tree", "-r", "-z", tree, env=env)
        _verify_files(worktree, records, object_format)
        yield worktree, env


def add_git_context(source, destination, git):
    """Supply the exact Index/Ref and comparison objects without host Git metadata."""
    tree = git["execution_tree"]
    roots = {tree}
    if git.get("base_tree"):
        roots.add(git["base_tree"])
    objects = {git[key] for key in ("base_commit", "head_commit") if git.get(key)}
    for commit in objects:
        roots.add(
            _git(source, "rev-parse", "--verify", f"{commit}^{{tree}}").decode().strip()
        )
    objects.update(roots)
    for root in roots:
        records = _git(source, "ls-tree", "-r", "-t", "-z", root)
        for member in parse_tree_members(records, include_trees=True):
            if member.kind != "commit":
                objects.add(member.oid)
    object_format = _git(source, "rev-parse", "--show-object-format").decode().strip()
    destination_env = _clean_git_env()
    _git(
        destination,
        "init",
        "--quiet",
        "--template=",
        "--initial-branch=source",
        f"--object-format={object_format}",
        env=destination_env,
    )
    membership = ("\n".join(sorted(objects)) + "\n").encode("ascii")
    # Git indexes the pack in the destination object store, which may be on another volume.
    with tempfile.TemporaryFile(dir=destination / ".git" / "objects") as pack:
        _git(source, "pack-objects", "--stdout", data=membership, stdout=pack)
        pack.seek(0)
        _git(destination, "index-pack", "--stdin", stdin=pack, env=destination_env)
    if git.get("head_commit"):
        _git(
            destination,
            "-c",
            "core.logAllRefUpdates=false",
            "update-ref",
            "--no-deref",
            "HEAD",
            git["head_commit"],
            env=destination_env,
        )
    _git(destination, "read-tree", tree, env=destination_env)


@contextmanager
def isolated_index_comparison(source, git, *, exported):
    """Compare the captured Git trees with fresh Git configuration and objects only."""
    source = Path(source).resolve()
    objects = source / ".git" / "objects"
    if not objects.is_dir() or objects.resolve() != objects:
        raise GitSourceError("whitespace_object_store_unavailable")
    if exported:
        # The Hook exports a self-contained object store. Git metadata outside
        # that export must not affect the native comparison.
        if any(
            (objects / "info" / name).exists()
            for name in ("alternates", "http-alternates")
        ):
            raise GitSourceError("whitespace_export_object_store_not_self_contained")
        for directory, subdirs, files in objects.walk():
            if any(
                (entry := directory / name).is_symlink() or entry.is_junction()
                for name in (*subdirs, *files)
            ):
                raise GitSourceError("whitespace_export_object_store_linked")

    target = git.get("execution_tree")
    object_format = (
        _OBJECT_FORMATS.get(len(target)) if isinstance(target, str) else None
    )
    if (
        git.get("snapshot") != "index"
        or not object_format
        or not re.fullmatch(r"[0-9a-f]+", target)
        or git.get("index_tree") != target
    ):
        raise GitSourceError("whitespace_index_tree_unverified")

    with tempfile.TemporaryDirectory(prefix="eci-git-comparison-") as directory:
        workspace = Path(directory).resolve()
        checkout = workspace / "comparison"
        checkout.mkdir()
        config = workspace / "gitconfig"
        attributes = workspace / "attributes"
        config.touch()
        attributes.touch()
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("GIT_")
        }
        env.update(
            GIT_CONFIG_GLOBAL=str(config),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_ATTR_NOSYSTEM="1",
            GIT_NO_REPLACE_OBJECTS="1",
        )
        _git(
            checkout,
            "init",
            "--quiet",
            "--template=",
            f"--object-format={object_format}",
            env=env,
        )
        _git(
            checkout,
            "config",
            "--local",
            "core.attributesFile",
            attributes.as_posix(),
            env=env,
        )
        env["GIT_OBJECT_DIRECTORY"] = objects.as_posix()

        if _git(checkout, "cat-file", "-t", target, env=env).strip() != b"tree":
            raise GitSourceError("whitespace_index_tree_unverified")
        records = _git(checkout, "ls-tree", "-r", "-z", target, env=env)
        _verify_files(source, records, object_format)

        base = git.get("base_commit")
        if base is None:
            empty = _git(
                checkout, "hash-object", "-t", "tree", "--stdin", data=b"", env=env
            )
            base_tree = empty.decode("ascii").strip()
            if (
                git.get("baseline_status") != "unborn"
                or git.get("head_commit") is not None
                or git.get("base_tree") != base_tree
            ):
                raise GitSourceError("whitespace_baseline_unverified")
        else:
            if (
                not isinstance(base, str)
                or len(base) != len(target)
                or not re.fullmatch(r"[0-9a-f]+", base)
            ):
                raise GitSourceError("whitespace_baseline_unverified")
            if _git(checkout, "cat-file", "-t", base, env=env).strip() != b"commit":
                raise GitSourceError("whitespace_baseline_unverified")
            base_tree = (
                _git(checkout, "rev-parse", "--verify", f"{base}^{{tree}}", env=env)
                .decode("ascii")
                .strip()
            )
        if _git(checkout, "cat-file", "-t", base_tree, env=env).strip() != b"tree":
            raise GitSourceError("whitespace_baseline_unverified")
        yield checkout, env, base_tree


def whitespace_diff_args(base, *, tree=None, paths=None):
    if tree is None:
        args = ["diff", "--check", base]
    else:
        args = [
            f"--attr-source={tree}",
            "diff",
            "--check",
            "--no-ext-diff",
            "--no-textconv",
            base,
            tree,
        ]
    args.append("--")
    if paths is not None:
        args.extend(f":(literal){path}" for path in paths)
    return args


def whitespace_settings(root, paths, *, tree=None, env=None):
    """Observe the policy and Git-resolved attributes of the actual diff inputs."""
    root = Path(root)

    def config_value(*args):
        result = _run(root, "config", *args, env=env)
        if result.returncode == 1:
            return None
        if result.returncode != 0:
            raise GitSourceError("whitespace_config_unreadable")
        return result.stdout.decode("utf-8", errors="replace").strip()

    def file_digest(path, *, prefixed=False):
        if not path:
            return None
        candidate = root / path
        if not candidate.exists():
            return f"missing:{candidate.as_posix()}" if prefixed else None
        if not candidate.is_file():
            raise GitSourceError("whitespace_config_unreadable")
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
        return f"sha256:{digest}" if prefixed else digest

    info = (
        _git(root, "rev-parse", "--git-path", "info/attributes", env=env)
        .decode("utf-8", errors="replace")
        .strip()
    )
    if not info:
        raise GitSourceError("whitespace_config_unreadable")
    paths = sorted({str(path) for path in paths if path})
    triples = []
    if paths:
        attr_source = [f"--attr-source={tree}"] if tree is not None else []
        payload = b"".join(path.encode("utf-8") + b"\0" for path in paths)
        output = _git(
            root,
            *attr_source,
            "check-attr",
            "-a",
            "-z",
            "--stdin",
            env=env,
            data=payload,
        )
        fields = output.decode("utf-8", errors="replace").split("\0")
        if fields[-1] == "":
            fields.pop()
        if len(fields) % 3 or set(fields[::3]) - set(paths):
            raise GitSourceError("whitespace_config_unreadable")
        triples = sorted(
            fields[index : index + 3] for index in range(0, len(fields), 3)
        )
    attrs = json.dumps(triples, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "core.whitespace": config_value("--get", "core.whitespace"),
        "info_attributes_sha256": file_digest(info),
        "core_attributes_file_sha256": file_digest(
            config_value("--path", "--get", "core.attributesfile"), prefixed=True
        ),
        "effective_git_attributes_sha256": f"sha256:{hashlib.sha256(attrs).hexdigest()}",
    }


def whitespace_comparison_ref(checkout, env, *, base, target, paths):
    paths = sorted({str(path) for path in paths})
    return {
        "kind": "git_whitespace_comparison",
        "base_tree": base,
        "target_tree": target,
        "paths": paths,
        "git_config": whitespace_settings(checkout, paths, tree=target, env=env),
    }


def run_exported_index_whitespace(source, git, paths):
    """Run one native diff and retain the settings measured in its Git process environment."""
    try:
        with isolated_index_comparison(source, git, exported=True) as (
            checkout,
            env,
            base,
        ):
            target = git["execution_tree"]
            before = whitespace_comparison_ref(
                checkout, env, base=base, target=target, paths=paths
            )
            result = _run(
                checkout,
                *whitespace_diff_args(base, tree=target, paths=before["paths"]),
                env=env,
            )
            try:
                after = whitespace_comparison_ref(
                    checkout, env, base=base, target=target, paths=paths
                )
            except (GitSourceError, OSError):
                after = None
            return {
                "exit_code": result.returncode,
                "stdout": result.stdout.decode("utf-8", errors="replace"),
                "stderr": result.stderr.decode("utf-8", errors="replace"),
                "comparison": before if before == after else None,
            }
    except (GitSourceError, OSError) as error:
        return {"exit_code": None, "stderr": str(error)}


def _check_source_environment():
    """Use the interpreter's unbound startup paths to detect installed ECI Source."""
    import sysconfig
    from importlib import metadata
    from importlib.util import find_spec

    prefix = Path(sys.prefix).resolve()
    sites = {
        str(path)
        for key in ("purelib", "platlib")
        if (path := Path(sysconfig.get_path(key)).resolve()).is_relative_to(prefix)
    }
    dist = next(metadata.distributions(name="engineering-ci", path=sites), None)
    existing = find_spec("engineering_ci")
    if existing is None and dist is None:
        return 0
    if existing is not None:
        print(
            f"the selected environment already binds engineering_ci: {existing.origin}"
        )
        if dist is not None:
            print(
                f"installed distribution: {dist.name} {dist.version} ({dist.locate_file('').resolve()})"
            )
    else:
        print(
            f"the selected environment still has engineering-ci installed ({dist.version}) at {prefix}: {dist.locate_file('').resolve()}"
        )
    print(f'  uv pip uninstall --python "{sys.executable}" engineering-ci')
    if existing is not None:
        print(
            "If an obsolete editable .pth or startup file remains, remove it without uninstalling shared dependencies."
        )
    print(
        "Then prepare dependencies with uv sync --locked --no-install-project --inexact --group dev."
    )
    return 1


def _source_entry(arguments):
    operation, *args = arguments
    if operation == "check-environment":
        return _check_source_environment()
    if operation == "identity":
        worktree, project = map(Path, args)
        roles = {}
        for directory in (worktree, project):
            if directory in roles:
                continue
            managed, error = eci_source_contract(directory)
            if error:
                print(error, file=sys.stderr)
                return 1
            roles[directory] = int(managed)
        print(roles[worktree], roles[project])
    elif operation == "hook-pythonpath":
        source, checkout, inherited = args
        checkout = Path(checkout).resolve()
        candidate = Path(source).resolve()
        entries = inherited.split(os.pathsep) if inherited else []
        stale = stale_source_paths(entries, project_root=checkout, checkout=checkout)
        print(
            os.pathsep.join(
                [
                    source,
                    *(
                        entry
                        for entry in entries
                        if entry not in stale
                        and Path(entry or ".").resolve() != candidate
                    ),
                ]
            )
        )
    return 0


ZERO_OID = "0" * 40


def is_zero_oid(value: object) -> bool:
    return isinstance(value, str) and len(value) in {40, 64} and set(value) == {"0"}


@dataclass(frozen=True)
class ChangeSet:
    root: Path
    base_ref: str
    head_ref: str
    base_commit: str | None
    head_commit: str | None
    tree: str | None
    paths: tuple[str, ...]
    worktree_dirty: bool
    complete: bool
    error: str | None = None
    snapshot: str = "worktree"
    index_tree: str | None = None
    index_file: str | None = None
    merge_tree: str | None = None
    references: tuple[dict, ...] = ()
    base_tip: str | None = None
    source_refusal: str | None = None
    deleted_paths: tuple[str, ...] = ()
    deleted_paths_resolved: bool = False
    generated_paths: tuple[str, ...] = ()
    ref_action: str | None = None
    object_type: str | None = None
    force_push: bool = False
    baseline_status: str | None = None
    non_check_obligations: tuple[str, ...] = ()
    base_tree: str | None = None
    raw_before: str | None = None
    raw_after: str | None = None

    @property
    def execution_tree(self) -> str | None:
        if self.snapshot == "pr_merge":
            return self.merge_tree
        if self.snapshot in {"commit", "push"}:
            return self.tree
        if self.snapshot == "index":
            return self.index_tree
        return None

    @property
    def comparison_status(self) -> str:
        if self.ref_action == "delete":
            return "deleted"
        return "complete" if self.complete else "incomplete"

    @property
    def comparison_reason(self) -> str | None:
        return self.error

    @property
    def deleted_scope_status(self) -> str:
        return "resolved" if self.deleted_paths_resolved else "unknown"


def run_git_text(root, *args, env=None, data=None):
    environment = {**os.environ, **env} if env else None
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=environment,
            input=data,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            ["git", *args], 127, "", "missing executable: git"
        )


def run_git_bytes(root, *args, env=None):
    environment = {**os.environ, **env} if env else None
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            check=False,
            env=environment,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            ["git", *args], 127, b"", b"missing executable: git"
        )


def resolve_git_dir(root):
    root = Path(root).resolve()
    if not (root / ".git").exists():
        return None
    top = run_git_text(root, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        return None
    if Path(top.stdout.strip()).resolve() != root:
        return None
    result = run_git_text(root, "rev-parse", "--absolute-git-dir")
    if result.returncode == 0 and result.stdout.strip():
        candidate = Path(result.stdout.strip())
        if candidate.is_dir():
            return candidate
    git_dir = root / ".git"
    return git_dir if git_dir.is_dir() else None


def rev_parse(root, ref):
    result = run_git_text(root, "rev-parse", "--verify", str(ref))
    if result.returncode:
        return None
    return result.stdout.strip() or None


def object_type(root, ref):
    result = run_git_text(root, "cat-file", "-t", str(ref))
    if result.returncode:
        return None
    return result.stdout.strip() or None


def resolve_commit(root, ref):
    result = run_git_text(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if result.returncode:
        return None
    return result.stdout.strip() or None


def tree_of(root, commit):
    result = run_git_text(root, "rev-parse", "--verify", f"{commit}^{{tree}}")
    return result.stdout.strip() or None if result.returncode == 0 else None


def unborn_index_base(root, *, base="HEAD"):
    """Return Git's empty tree for the current unborn branch, if applicable."""
    branch = run_git_text(root, "symbolic-ref", "--quiet", "HEAD")
    ref = branch.stdout.strip()
    if branch.returncode or not ref.startswith("refs/heads/"):
        return None
    if base not in ("HEAD", ref):
        return None
    if run_git_text(root, "show-ref", "--exists", ref).returncode != 2:
        return None
    empty = run_git_text(root, "mktree", data="")
    return (empty.stdout.strip() or None) if empty.returncode == 0 else None


def _hidden_worktree_refusal(
    root,
    target_prefix,
    *,
    env=None,
    skip_reason,
    assume_reason,
    error_reason,
    git_runner=None,
):
    git_fn = git_runner or run_git_text
    tracked = git_fn(root, "ls-files", "-v", "-z", env=env)
    if tracked.returncode != 0:
        return error_reason
    for entry in tracked.stdout.split("\0"):
        if not entry:
            continue
        tag, path = entry[0], entry[2:]
        if tag != "S" and not tag.islower():
            continue
        blob = run_git_bytes(
            root, "cat-file", "blob", f"{target_prefix}{path}", env=env
        )
        try:
            from engineering_ci._paths import read_source_entry

            content, _ = read_source_entry(root, path)
        except OSError:
            content = None
        if blob.returncode != 0 or content != blob.stdout:
            return skip_reason if tag == "S" else assume_reason
    return None


def index_source_refusal(root, expected_tree, *, index_file=None, git_runner=None):
    """One Index source judgment shared by selection and execution."""
    if not expected_tree:
        return "index_tree_missing"
    if resolve_git_dir(root) is None:
        return "index_git_check_failed"
    git_fn = git_runner or run_git_text
    env = (
        {"GIT_INDEX_FILE": str(Path(index_file).resolve())}
        if index_file is not None
        else None
    )
    written = git_fn(root, "write-tree", env=env)
    if written.returncode != 0:
        return "index_tree_unavailable"
    if written.stdout.strip() != expected_tree:
        return "index_tree_mismatch"
    diff = git_fn(root, "diff", "--quiet", "--", env=env)
    if diff.returncode == 1:
        return "index_worktree_mismatch"
    if diff.returncode != 0:
        return "index_git_check_failed"
    untracked = git_fn(
        root, "ls-files", "--others", "--exclude-standard", "-z", env=env
    )
    if untracked.returncode != 0:
        return "index_git_check_failed"
    if untracked.stdout:
        return "index_untracked_inputs"
    return _hidden_worktree_refusal(
        root,
        ":",
        env=env,
        skip_reason="index_skip_worktree_bytes_mismatch",
        assume_reason="index_assume_unchanged_bytes_mismatch",
        error_reason="index_git_check_failed",
        git_runner=git_fn,
    )


def worktree_tree_refusal(root, expected_tree, *, git_runner=None):
    """Refuse immutable commit/push/pr_merge execution when the worktree diverges."""
    if not expected_tree:
        return "checkout_tree_missing"
    if resolve_git_dir(root) is None:
        return "source_git_root_mismatch"
    if tree_of(root, "HEAD") != expected_tree:
        return "checkout_tree_mismatch"
    git_fn = git_runner or run_git_text
    diff = git_fn(root, "diff-index", "--quiet", expected_tree, "--")
    if diff.returncode == 1:
        return "worktree_tree_mismatch"
    if diff.returncode != 0:
        return "worktree_git_query_failed"
    untracked = git_fn(root, "ls-files", "--others", "--exclude-standard", "-z")
    if untracked.returncode != 0:
        return "worktree_git_query_failed"
    if untracked.stdout:
        return "worktree_untracked_inputs"
    return _hidden_worktree_refusal(
        root,
        f"{expected_tree}:",
        skip_reason="checkout_skip_worktree_bytes_mismatch",
        assume_reason="checkout_assume_unchanged_bytes_mismatch",
        error_reason="worktree_git_query_failed",
        git_runner=git_fn,
    )


def _resolve_new_ref_baseline(
    config=None, *, remote_ref=None, local_ref=None, explicit_baseline=None
):
    """Pure push-baseline rule. Config loading stays with the caller.

    Owned here so Git Source does not import Selection configuration.
    """
    if explicit_baseline:
        return explicit_baseline
    push_cfg = getattr(config, "push", None)
    if push_cfg is None:
        return None
    target_ref = str(remote_ref or local_ref or "")
    if target_ref:
        if target_ref in push_cfg.target_baselines:
            return push_cfg.target_baselines[target_ref]
        for pattern, baseline in push_cfg.target_baselines.items():
            if pattern.endswith("/*") and target_ref.startswith(pattern[:-1]):
                return baseline
    return getattr(push_cfg, "new_ref_baseline", None)


def parse_pre_push_stdin(text, *, error_type: type[ValueError] = GitSourceError):
    """Parse Git pre-push hook 4-tuple lines into structured ref updates."""
    updates = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 4:
            raise error_type("pre_push_input_invalid")
        local_ref, local_oid, remote_ref, remote_oid = parts
        updates.append(
            {
                "local_ref": local_ref,
                "local_oid": local_oid,
                "remote_ref": remote_ref,
                "remote_oid": remote_oid,
                "before": remote_oid,
                "after": local_oid,
            }
        )
    return updates


def _normalize_push_ref(
    item, default_baseline=None, *, error_type: type[ValueError] = GitSourceError
):
    if isinstance(item, dict):
        before = item.get("remote_oid", item.get("before"))
        after = item.get("local_oid", item.get("after"))
        return {
            "before": before,
            "after": after,
            "local_ref": item.get("local_ref"),
            "remote_ref": item.get("remote_ref"),
            "new_ref_baseline": item.get("new_ref_baseline", default_baseline),
        }
    if isinstance(item, (tuple, list)) and len(item) == 4:
        local_ref, local_oid, remote_ref, remote_oid = item
        return {
            "before": remote_oid,
            "after": local_oid,
            "local_ref": local_ref,
            "remote_ref": remote_ref,
            "new_ref_baseline": default_baseline,
        }
    if isinstance(item, (tuple, list)) and len(item) == 2:
        before, after = item
        return {
            "before": before,
            "after": after,
            "local_ref": None,
            "remote_ref": None,
            "new_ref_baseline": default_baseline,
        }
    raise error_type("multi_ref_item_invalid")


def ref_changeset(root, ref):
    """Build an authoritative per-ref ChangeSet from a multi-ref reference entry."""
    root = Path(root) if root is not None else Path(".")
    ref_action = ref.get("ref_action")
    is_delete = ref_action == "delete"
    ref_complete = bool(ref.get("complete", True))
    if not is_delete and (
        ref.get("baseline_status") in {"unknown", "old_object_unavailable"}
        or ref.get("object_type") in {"blob", "tree", "unknown"}
        or not ref.get("before")
        or not ref.get("after")
        or not ref.get("tree")
    ):
        ref_complete = False
    raw_paths = ref.get("paths")
    raw_deleted = ref.get("deleted_paths")
    del_scope_status = ref.get("deleted_scope_status")
    if del_scope_status == "resolved":
        deleted_resolved = isinstance(raw_deleted, (list, tuple))
    elif del_scope_status == "unknown":
        deleted_resolved = False
    else:
        deleted_resolved = "deleted_paths" in ref and isinstance(
            raw_deleted, (list, tuple)
        )
    return ChangeSet(
        root=root,
        base_ref=str(ref.get("raw_before") or ref.get("before") or ""),
        head_ref=str(
            ref.get("remote_ref")
            or ref.get("local_ref")
            or ref.get("source_ref")
            or ref.get("after")
            or ""
        ),
        base_commit=ref.get("before"),
        head_commit=None if is_delete else ref.get("after"),
        tree=None if is_delete else ref.get("tree"),
        paths=()
        if not isinstance(raw_paths, (list, tuple))
        else tuple(str(p) for p in raw_paths),
        worktree_dirty=False,
        complete=True if is_delete else ref_complete,
        error=ref.get("error")
        or (None if (is_delete or ref_complete) else "ref_incomplete"),
        snapshot="push",
        deleted_paths=()
        if not isinstance(raw_deleted, (list, tuple))
        else tuple(str(p) for p in raw_deleted),
        deleted_paths_resolved=deleted_resolved,
        ref_action=ref_action,
        object_type=ref.get("object_type"),
        force_push=bool(ref.get("force_push", False)),
        baseline_status=ref.get("baseline_status"),
        non_check_obligations=tuple(ref.get("non_check_obligations") or ()),
        raw_before=ref.get("raw_before"),
        raw_after=ref.get("raw_after"),
    )


def _push_changeset(
    root,
    *,
    before=None,
    after=None,
    local_ref=None,
    remote_ref=None,
    new_ref_baseline=None,
):
    head_label = remote_ref or local_ref or (after or "")
    if after and is_zero_oid(after):
        before_commit = (
            resolve_commit(root, before) if before and not is_zero_oid(before) else None
        )
        return ChangeSet(
            root=root,
            base_ref=before or "",
            head_ref=head_label,
            base_commit=before_commit,
            head_commit=None,
            tree=None,
            paths=(),
            worktree_dirty=False,
            complete=True,
            error=None,
            snapshot="push",
            deleted_paths_resolved=True,
            ref_action="delete",
            object_type="delete",
            baseline_status="not_applicable",
            non_check_obligations=("ref_deletion",),
            raw_before=before,
            raw_after=after,
        )
    after_oid = rev_parse(root, after) if after else None
    if after_oid is None:
        return ChangeSet(
            root=root,
            base_ref=before or "",
            head_ref=head_label,
            base_commit=None,
            head_commit=None,
            tree=None,
            paths=(),
            worktree_dirty=False,
            complete=False,
            error="push_ref_unresolved",
            snapshot="push",
            baseline_status="unknown",
            raw_before=before,
            raw_after=after,
        )
    obj_type = object_type(root, after_oid) or "unknown"
    after_commit = resolve_commit(root, after_oid)
    if obj_type in {"blob", "tree"} or after_commit is None:
        return ChangeSet(
            root=root,
            base_ref=before or "",
            head_ref=head_label,
            base_commit=None,
            head_commit=None,
            tree=None,
            paths=(),
            worktree_dirty=False,
            complete=False,
            error="non_commit_object",
            snapshot="push",
            object_type=obj_type,
            baseline_status="unknown",
            raw_before=before,
            raw_after=after,
        )
    target_tree = tree_of(root, after_commit)
    if before and is_zero_oid(before):
        if not new_ref_baseline:
            return ChangeSet(
                root=root,
                base_ref="",
                head_ref=head_label,
                base_commit=None,
                head_commit=after_commit,
                tree=target_tree,
                paths=(),
                worktree_dirty=False,
                complete=False,
                error="new_ref_baseline_unknown",
                snapshot="push",
                ref_action="create",
                object_type=obj_type,
                baseline_status="unknown",
                raw_before=before,
                raw_after=after,
            )
        before_commit = resolve_commit(root, new_ref_baseline)
        if before_commit is None:
            return ChangeSet(
                root=root,
                base_ref=str(new_ref_baseline),
                head_ref=head_label,
                base_commit=None,
                head_commit=after_commit,
                tree=target_tree,
                paths=(),
                worktree_dirty=False,
                complete=False,
                error="new_ref_baseline_unresolved",
                snapshot="push",
                ref_action="create",
                object_type=obj_type,
                baseline_status="unknown",
                raw_before=before,
                raw_after=after,
            )
        base_label = str(new_ref_baseline)
        ref_action = "create"
        force_push = False
        baseline_status = "policy"
    else:
        before_commit = resolve_commit(root, before) if before else None
        if before_commit is None:
            return ChangeSet(
                root=root,
                base_ref=before or "",
                head_ref=head_label,
                base_commit=None,
                head_commit=after_commit,
                tree=target_tree,
                paths=(),
                worktree_dirty=False,
                complete=False,
                error="old_object_unavailable",
                snapshot="push",
                ref_action="update",
                object_type=obj_type,
                baseline_status="old_object_unavailable",
                raw_before=before,
                raw_after=after,
            )
        ancestor = run_git_text(
            root, "merge-base", "--is-ancestor", before_commit, after_commit
        )
        if ancestor.returncode not in {0, 1}:
            return ChangeSet(
                root=root,
                base_ref=before or "",
                head_ref=head_label,
                base_commit=before_commit,
                head_commit=after_commit,
                tree=target_tree,
                paths=(),
                worktree_dirty=False,
                complete=False,
                error="ancestry_check_failed",
                snapshot="push",
                ref_action="update",
                object_type=obj_type,
                baseline_status="unknown",
                raw_before=before,
                raw_after=after,
            )
        force_push = ancestor.returncode == 1
        ref_action = "force_update" if force_push else "update"
        base_label = before or ""
        baseline_status = "resolved"
    diff = observe_changes(root, before_commit, after_commit, "--")
    return ChangeSet(
        root=root,
        base_ref=base_label,
        head_ref=head_label,
        base_commit=before_commit,
        head_commit=after_commit,
        tree=target_tree,
        paths=diff.paths,
        worktree_dirty=False,
        complete=diff.complete,
        error=None if diff.complete else "push_diff_failed",
        snapshot="push",
        deleted_paths=diff.deleted_paths,
        deleted_paths_resolved=diff.complete,
        ref_action=ref_action,
        object_type=obj_type,
        force_push=force_push,
        baseline_status=baseline_status,
        raw_before=before,
        raw_after=after,
    )


def changeset(
    root,
    *,
    base,
    head="HEAD",
    include_worktree=True,
    mode="worktree",
    before=None,
    after=None,
    index_file=None,
    local_ref=None,
    remote_ref=None,
    new_ref_baseline=None,
    config=None,
):
    """Describe the Git snapshot behind a change set."""
    root = Path(root)
    if mode == "push":
        resolved_baseline = _resolve_new_ref_baseline(
            config,
            remote_ref=remote_ref,
            local_ref=local_ref,
            explicit_baseline=new_ref_baseline,
        )
        return _push_changeset(
            root,
            before=before,
            after=after,
            local_ref=local_ref,
            remote_ref=remote_ref,
            new_ref_baseline=resolved_baseline,
        )
    head_commit = resolve_commit(root, head)
    base_tree = (
        unborn_index_base(root, base=base)
        if mode == "index" and head == "HEAD" and head_commit is None
        else None
    )
    if head_commit is None and base_tree is None:
        return ChangeSet(
            root,
            base,
            head,
            None,
            None,
            None,
            (),
            False,
            False,
            "head_unresolved",
            snapshot=mode,
        )
    tree = None
    base_commit = None
    if head_commit is not None:
        tree = tree_of(root, head_commit)
        merge = run_git_text(root, "merge-base", head_commit, base)
        base_commit = merge.stdout.strip() if merge.returncode == 0 else None
    if base_commit is None and base_tree is None:
        return ChangeSet(
            root,
            base,
            head,
            None,
            head_commit,
            tree,
            (),
            False,
            False,
            "base_unresolved",
            snapshot=mode,
        )
    if mode == "commit":
        diff = observe_changes(root, base_commit, head_commit, "--")
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            diff.paths,
            False,
            diff.complete,
            None if diff.complete else "diff_failed",
            snapshot="commit",
            deleted_paths=diff.deleted_paths,
            deleted_paths_resolved=diff.complete,
        )
    if mode == "index":
        baseline = base_commit or base_tree
        index_env = (
            {"GIT_INDEX_FILE": str(Path(index_file).resolve())}
            if index_file is not None
            else None
        )
        write_tree = run_git_text(root, "write-tree", env=index_env)
        index_tree = write_tree.stdout.strip() if write_tree.returncode == 0 else None
        comparison = (baseline, index_tree) if index_tree else ("--cached", baseline)
        diff = observe_changes(root, *comparison, "--", env=index_env)
        status = observe_worktree_changes(root, env=index_env)
        if index_tree is None:
            refusal = "index_tree_unavailable"
        elif not diff.complete:
            refusal = "index_diff_failed"
        else:
            refusal = index_source_refusal(root, index_tree, index_file=index_file)
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            diff.paths,
            bool(status.members),
            diff.complete and refusal is None,
            refusal,
            snapshot="index",
            index_tree=index_tree,
            index_file=str(Path(index_file).resolve())
            if index_file is not None
            else None,
            source_refusal=refusal,
            deleted_paths=diff.deleted_paths,
            deleted_paths_resolved=diff.complete,
            base_tree=base_tree,
            baseline_status="unborn" if base_tree is not None else None,
        )
    if mode == "pr":
        base_tip = resolve_commit(root, base)
        if base_tip is None:
            return ChangeSet(
                root,
                base,
                head,
                base_commit,
                head_commit,
                tree,
                (),
                False,
                False,
                "base_tip_unresolved",
                snapshot="pr_merge",
            )
        merged = run_git_text(root, "merge-tree", "--write-tree", base_tip, head_commit)
        merge_tree = merged.stdout.splitlines()[0].strip() if merged.stdout else None
        if merged.returncode != 0 or not merge_tree:
            return ChangeSet(
                root,
                base,
                head,
                base_commit,
                head_commit,
                tree,
                (),
                False,
                False,
                "merge_tree_failed" if merged.returncode else "merge_tree_missing",
                snapshot="pr_merge",
                base_tip=base_tip,
            )
        diff = observe_changes(root, base_tip, merge_tree, "--")
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            diff.paths,
            False,
            diff.complete,
            None if diff.complete else "diff_failed",
            snapshot="pr_merge",
            merge_tree=merge_tree,
            base_tip=base_tip,
            deleted_paths=diff.deleted_paths,
            deleted_paths_resolved=diff.complete,
        )
    if mode != "worktree":
        return ChangeSet(
            root,
            base,
            head,
            base_commit,
            head_commit,
            tree,
            (),
            False,
            False,
            "snapshot_mode_unsupported",
            snapshot=mode,
        )
    diff = observe_changes(root, base_commit, head_commit, "--")
    paths = set(diff.paths)
    complete = diff.complete
    error = None if complete else "diff_failed"
    worktree_dirty = False
    if include_worktree and head_commit == resolve_commit(root, "HEAD"):
        status = observe_worktree_changes(root)
        worktree_dirty = bool(status.members)
        paths.update(status.paths)
        if not status.complete:
            complete, error = False, "worktree_unresolved"
    return ChangeSet(
        root=root,
        base_ref=base,
        head_ref=head,
        base_commit=base_commit,
        head_commit=head_commit,
        tree=tree,
        paths=tuple(sorted(paths)),
        worktree_dirty=worktree_dirty,
        complete=complete,
        error=error,
        snapshot="worktree",
    )


def changeset_multi(
    root,
    refs,
    *,
    new_ref_baseline=None,
    config=None,
    error_type: type[ValueError] = GitSourceError,
):
    """Union of several push ref updates; execution still requires per-ref runs."""
    root = Path(root)
    normalized_refs = [
        _normalize_push_ref(item, new_ref_baseline, error_type=error_type)
        for item in refs
    ]
    parts = [
        changeset(
            root,
            base=entry["before"] or "",
            head=entry["after"] or "HEAD",
            mode="push",
            before=entry["before"],
            after=entry["after"],
            local_ref=entry["local_ref"],
            remote_ref=entry["remote_ref"],
            new_ref_baseline=entry["new_ref_baseline"],
            config=config,
        )
        for entry in normalized_refs
    ]
    paths = sorted({path for part in parts for path in part.paths})
    deleted_paths = sorted({path for part in parts for path in part.deleted_paths})
    non_check = tuple(
        sorted({ob for part in parts for ob in part.non_check_obligations})
    )
    references = []
    for entry, part in zip(normalized_refs, parts, strict=True):
        before_id = part.base_commit or (
            entry["before"]
            if entry["before"] and not is_zero_oid(entry["before"])
            else "0" * 40
        )
        after_id = part.head_commit or (
            entry["after"]
            if entry["after"] and not is_zero_oid(entry["after"])
            else "0" * 40
        )
        source_ref = (
            entry["remote_ref"] or entry["local_ref"] or part.head_ref or after_id
        )
        references.append(
            {
                "local_ref": entry["local_ref"],
                "remote_ref": entry["remote_ref"],
                "source_ref": source_ref,
                "baseline_ref": f"{before_id} -> {after_id}",
                "before": part.base_commit,
                "after": part.head_commit,
                "raw_before": entry["before"],
                "raw_after": entry["after"],
                "tree": part.tree,
                "ref_action": part.ref_action,
                "object_type": part.object_type,
                "force_push": part.force_push,
                "baseline_status": part.baseline_status,
                "non_check_obligations": list(part.non_check_obligations),
                "paths": list(part.paths),
                "deleted_paths": list(part.deleted_paths),
                "deleted_scope_status": part.deleted_scope_status,
                "complete": part.complete,
                "error": part.error,
            }
        )
    all_complete = all(part.complete for part in parts) and bool(parts)
    all_deleted_resolved = all(part.deleted_paths_resolved for part in parts) and bool(
        parts
    )
    return ChangeSet(
        root=root,
        base_ref=",".join(str(entry["before"] or "") for entry in normalized_refs),
        head_ref=",".join(str(entry["after"] or "") for entry in normalized_refs),
        base_commit=None,
        head_commit=None,
        tree=None,
        paths=tuple(paths),
        worktree_dirty=False,
        complete=all_complete,
        error=None if all_complete else "multi_ref_incomplete",
        snapshot="multi",
        references=tuple(references),
        deleted_paths=tuple(deleted_paths),
        deleted_paths_resolved=all_deleted_resolved,
        non_check_obligations=non_check,
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(newline="\n")
    raise SystemExit(_source_entry(sys.argv[1:]))
