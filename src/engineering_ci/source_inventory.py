"""Observe Source members and project the existing path-binding wire format."""

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, replace
from pathlib import Path, PurePath, PureWindowsPath

from . import git_source
from ._paths import MemberObservation, SourcePathError, observe_member

_SHA256 = re.compile(r"[0-9a-f]{64}")
MEMBER_CONTENT_VERSION = 2


def content_version(declaration):
    version = declaration.get("source_tree_id_version", 1)
    if type(version) is not int or version not in {1, MEMBER_CONTENT_VERSION}:
        raise ValueError("unsupported Source content version")
    return version


def member_path(path):
    """Convert a host ``PurePath`` to a POSIX string; preserve logical ``str`` paths verbatim."""
    if isinstance(path, PurePath):
        return path.as_posix()
    return str(path)


def is_valid_logical_member_path(path):
    """Return whether ``path`` is a valid relative Git/POSIX logical member path."""
    if not isinstance(path, str) or not path:
        return False
    if "\0" in path or PureWindowsPath(path).drive:
        return False
    return not any(part in {"", ".", ".."} for part in path.split("/"))


def _path_key(path):
    return os.path.normcase(Path(path).as_posix())


def _has_path_collisions(paths):
    return len({_path_key(path) for path in paths}) != len(paths)


@dataclass(frozen=True, slots=True)
class MemberInventory:
    root: Path
    members: tuple[MemberObservation, ...]
    status: str
    issues: tuple[tuple[str, str], ...] = ()
    legacy_digest: str | None = None
    git_members: git_source.GitMembers | None = None

    @property
    def leaves(self):
        return tuple(member for member in self.members if member.kind != "directory")


def _list_directory_members(
    root, *, exclude_root_git, exclude_nested_git_dirs, skip_name
):
    members, issues = [], []
    directories = [(root, "")]
    while directories:
        directory, parent = directories.pop()
        try:
            before = directory.lstat()
            if not stat.S_ISDIR(before.st_mode) or (
                getattr(before, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                issues.append((parent or ".", "directory_changed"))
                continue
            with os.scandir(directory) as iterator:
                entries = list(iterator)
            after = directory.lstat()
        except OSError:
            issues.append((parent or ".", "directory_unreadable"))
            continue
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
        ):
            issues.append((parent or ".", "directory_changed"))
        for entry in entries:
            if (exclude_root_git and not parent and entry.name == ".git") or (
                skip_name is not None and skip_name(entry.name)
            ):
                continue
            path = f"{parent}/{entry.name}" if parent else entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                issues.append((path, "member_unreadable"))
                members.append(
                    MemberObservation(path, "unreadable", reason="member_unreadable")
                )
                continue
            attributes = getattr(info, "st_file_attributes", 0)
            if getattr(info, "st_reparse_tag", None) == getattr(
                stat, "IO_REPARSE_TAG_MOUNT_POINT", 0
            ):
                kind = "junction"
            elif (
                stat.S_ISLNK(info.st_mode)
                or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                kind = "link"
            elif stat.S_ISDIR(info.st_mode):
                kind = "directory"
            else:
                kind = "file" if stat.S_ISREG(info.st_mode) else "special"
            if kind == "directory" and exclude_nested_git_dirs and entry.name == ".git":
                continue
            members.append(
                MemberObservation(path, "present", kind, stat.S_IMODE(info.st_mode))
            )
            if kind == "directory":
                directories.append((Path(entry.path), path))
    return tuple(sorted(members, key=lambda item: item.path)), tuple(sorted(issues))


def _unavailable(root, paths, reason):
    requested = sorted({member_path(path) for path in paths or ()})
    members = tuple(
        MemberObservation(path, "unreadable", reason=reason) for path in requested
    )
    return MemberInventory(root, members, "unavailable", ((".", reason),))


def _root_observation(root, paths=None):
    try:
        if not stat.S_ISDIR(root.stat().st_mode):
            return _unavailable(root, paths, "root_not_directory")
    except FileNotFoundError:
        return _unavailable(root, paths, "root_missing")
    except OSError:
        return _unavailable(root, paths, "root_unreadable")
    return None


def discover_members(
    root, *, exclude_root_git=True, exclude_nested_git_dirs=False, skip_name=None
):
    """Observe directory membership and metadata before file contents are needed."""
    root = Path(root).resolve()
    if unavailable := _root_observation(root):
        return unavailable
    members, issues = _list_directory_members(
        root,
        exclude_root_git=exclude_root_git,
        exclude_nested_git_dirs=exclude_nested_git_dirs,
        skip_name=skip_name,
    )
    return MemberInventory(root, members, "partial" if issues else "complete", issues)


def observe_members(
    root,
    paths=None,
    *,
    link_policy="literal",
    legacy=False,
    exclude_nested_git_dirs=False,
):
    root = Path(root).resolve()
    if paths is None:
        listing = discover_members(
            root, exclude_nested_git_dirs=exclude_nested_git_dirs
        )
        if listing.status == "unavailable":
            return listing
        requested = {member.path for member in listing.members}
        issues = list(listing.issues)
    else:
        if unavailable := _root_observation(root, paths):
            return unavailable
        requested = {member_path(path) for path in paths}
        issues = []
    seen = {}
    members = []
    legacy_hash = hashlib.sha256() if legacy else None
    for path in sorted(requested):
        if not is_valid_logical_member_path(path):
            members.append(MemberObservation(path, "invalid", reason="invalid_path"))
            issues.append((path, "invalid_path"))
            continue
        if os.name == "nt" and "\\" in path:
            members.append(
                MemberObservation(
                    path, "unmaterialized", reason="git_path_not_representable"
                )
            )
            issues.append((path, "git_path_not_representable"))
            continue
        key = _path_key(path)
        if key in seen:
            first = seen[key]
            members[first] = replace(
                members[first], status="invalid", reason="path_collision"
            )
            members.append(MemberObservation(path, "invalid", reason="path_collision"))
            issues.append((path, "path_collision"))
            continue
        seen[key] = len(members)
        member = observe_member(
            root, path, link_policy=link_policy, include_bytes=legacy
        )
        if member.path != path:
            member = replace(
                member, path=path, status="invalid", reason="path_not_canonical"
            )
        if member.status != "present":
            issues.append((path, member.reason or member.status))
        if legacy_hash is not None and member.raw is not None:
            if member.kind in {"link", "junction"}:
                legacy_hash.update(b"\0symlink\0")
            legacy_hash.update(os.fsencode(path))
            legacy_hash.update(b"\0")
            legacy_hash.update(member.raw)
            legacy_hash.update(b"\0")
            member = replace(member, raw=None)
        members.append(member)
    return MemberInventory(
        root,
        tuple(members),
        "partial" if issues else "complete",
        tuple(sorted(issues)),
        legacy_hash.hexdigest() if legacy_hash is not None and not issues else None,
    )


def observe_git_view(git_members):
    """Observe the materialized paths alongside their native Git declarations."""
    root = git_members.locator.materialized_root
    if git_members.status == "unavailable":
        return MemberInventory(
            root,
            (),
            "unavailable",
            ((".", git_members.reason),),
            git_members=git_members,
        )
    declared = {}
    unmaterialized = []
    for member in git_members.members:
        try:
            path = member.path
        except UnicodeError:
            unmaterialized.append((member.raw_path.hex(), "git_path_not_representable"))
            continue
        if os.name == "nt" and "\\" in path:
            unmaterialized.append((path, "git_path_not_representable"))
        else:
            declared.setdefault(path, []).append(member)
    observed = observe_members(root, declared, link_policy="refuse")
    members = [
        MemberObservation(path, "unmaterialized", reason=reason)
        for path, reason in unmaterialized
    ]
    issues = [*observed.issues, *unmaterialized]
    if git_members.status != "complete":
        issues.append((".", git_members.reason or "git_members_incomplete"))
    for item in observed.members:
        entries = declared[item.path]
        mode = entries[0].mode
        if len(entries) != 1 or any(entry.stage not in {0, None} for entry in entries):
            item = replace(item, status="unmaterialized", reason="index_unmerged")
        elif mode == "160000":
            item = replace(
                item,
                status="unmaterialized",
                kind="gitlink",
                reason="gitlink_requires_source",
            )
        elif mode == "120000" and item.kind not in {"link", "junction"}:
            item = replace(
                item,
                status="unmaterialized",
                kind="link",
                reason="git_link_not_materialized",
            )
        if item.reason is not None and item.status != "present":
            issues.append((item.path, item.reason))
        members.append(item)
    return replace(
        observed,
        members=tuple(sorted(members, key=lambda item: item.path)),
        status="partial" if issues else observed.status,
        issues=tuple(sorted(set(issues))),
        git_members=git_members,
    )


def content_id(inventory, *, version):
    if type(version) is not int or version not in {1, MEMBER_CONTENT_VERSION}:
        raise ValueError("unsupported Source content version")
    if inventory.status != "complete":
        path, reason = inventory.issues[0]
        raise SourcePathError(reason, Path(path))
    if version == 1:
        if inventory.legacy_digest is None:
            raise ValueError("legacy Source bytes were not observed")
        return inventory.legacy_digest
    digest = hashlib.sha256(b"engineering-ci-source-members\0v2\0")
    kinds = {"file": b"f", "link": b"l", "junction": b"j"}
    for member in inventory.leaves:
        kind = kinds.get(member.kind)
        if kind is None or member.length is None or member.sha256 is None:
            raise SourcePathError("unmaterialized_member", Path(member.path))
        path = os.fsencode(member.path)
        digest.update(kind)
        digest.update(len(path).to_bytes(8, "big"))
        digest.update(path)
        digest.update(member.length.to_bytes(8, "big"))
        digest.update(bytes.fromhex(member.sha256))
    return digest.hexdigest()


def git_content_id(root, tree, *, observation=None):
    """Frame native Tree membership and raw ODB bytes in the current version."""
    if observation is None:
        locator = git_source.locate_source(root, snapshot="commit", tree=tree)
        observation = git_source.observe_git_members(locator)
    else:
        if observation.status != "complete" or observation.locator.tree != tree:
            raise SourcePathError(
                observation.reason or "git_members_unreadable", Path(root)
            )
        locator = observation.locator
        if any(member.kind == "tree" for member in observation.members):
            observation = observation._replace(
                members=tuple(
                    member for member in observation.members if member.kind != "tree"
                )
            )
    facts = git_source.read_blob_facts(observation)
    members = tuple(
        MemberObservation(
            member.path,
            "present",
            "link" if member.mode == "120000" else "file",
            length=facts[member.oid][0],
            sha256=facts[member.oid][1],
        )
        for member in sorted(observation.members, key=lambda entry: entry.path)
    )
    if _has_path_collisions([member.path for member in members]):
        raise SourcePathError("path_collision", Path(root))
    return content_id(
        MemberInventory(
            locator.logical_root, members, "complete", git_members=observation
        ),
        version=MEMBER_CONTENT_VERSION,
    )


def canonical_path_map_digest(payload):
    """Canonical SHA-256 digest of a path-map JSON payload."""
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


_path_digest = canonical_path_map_digest


def content_binding(inventory, *, require_files=False):
    """Project the existing Source path-map encoding from observed members."""
    entries = {}
    unverified = []
    link_bindings = {}
    for member in inventory.members:
        path = member.path
        entries[path] = (
            member.sha256
            if member.status == "present"
            and (member.kind == "file" or (member.target_path and not require_files))
            else None
        )
        if (member.status != "missing" or require_files) and (
            member.kind != "file" or member.status != "present"
        ):
            unverified.append(path)
        if member.links:
            link_bindings[path] = {
                "components": [
                    {"path": name, "sha256": hashlib.sha256(target).hexdigest()}
                    for name, target in member.links
                ]
            }
            if member.target_path is not None:
                link_bindings[path]["target_path"] = member.target_path
    payload = (
        {"paths": entries, "unverified_paths": unverified} if unverified else entries
    )
    if link_bindings:
        payload["link_bindings"] = link_bindings
    result = {
        "algorithm": "sha256-paths",
        "digest": _path_digest(payload),
        "paths": entries,
    }
    if unverified:
        result["unverified_paths"] = unverified
    if link_bindings:
        result["link_bindings"] = link_bindings
    return result


def _normalized_digest(value):
    if not isinstance(value, str):
        return None
    digest = value.removeprefix("sha256:").lower()
    return digest if _SHA256.fullmatch(digest) else None


def project_member_binding(binding, subset_paths, *, proved_deleted=()):
    """Project a verified subset, including independently proved deletions."""
    if not isinstance(binding, dict) or binding.get("algorithm") != "sha256-paths":
        return None
    paths = binding.get("paths")
    if not isinstance(paths, dict) or not all(isinstance(path, str) for path in paths):
        return None
    declined = binding.get("unverified_paths")
    links = binding.get("link_bindings")
    if declined is not None and (
        not isinstance(declined, (list, tuple))
        or not all(isinstance(path, str) for path in declined)
    ):
        return None
    if links is not None and (
        not isinstance(links, dict) or not all(isinstance(path, str) for path in links)
    ):
        return None
    requested = set()
    for raw in subset_paths:
        if not isinstance(raw, (str, PurePath)):
            return None
        path = member_path(raw)
        if not is_valid_logical_member_path(path):
            return None
        requested.add(path)
    if not requested:
        return None
    deleted = set()
    for raw in proved_deleted:
        if not isinstance(raw, (str, PurePath)):
            return None
        path = member_path(raw)
        if not is_valid_logical_member_path(path):
            return None
        deleted.add(path)
    unverified = set(declined or ())
    unverified.update(links or ())
    entries = {}
    for path in sorted(requested):
        if path in unverified:
            return None
        stored = paths.get(path)
        if (sha := _normalized_digest(stored)) is not None:
            entries[path] = sha
        elif stored is None and path in deleted:
            entries[path] = None
        else:
            return None
    return {
        "algorithm": "sha256-paths",
        "digest": _path_digest(entries),
        "paths": entries,
    }
