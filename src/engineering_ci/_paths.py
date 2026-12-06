"""Source-checkout paths shared by local checks and release operations."""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ._io import ReadContract, observe_bytes

ROOT = Path(__file__).resolve().parents[2]


class SourcePathError(OSError):
    """A path cannot supply regular file bytes from the selected Source."""

    def __init__(self, kind, component):
        super().__init__(kind)
        self.kind = kind
        self.component = component


def _inspect_source_path(root, relative):
    if isinstance(relative, str) and os.name == "nt" and "\\" in relative:
        raise SourcePathError("invalid_path", Path(relative))
    path = Path(relative)
    if path.anchor or not path.parts or ".." in path.parts:
        raise SourcePathError("invalid_path", path)
    current = Path(root)
    for index, component in enumerate(path.parts, start=1):
        current /= component
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise SourcePathError("link", Path(*path.parts[:index]))
        if index < len(path.parts) and not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(current)
    return info


def stat_source_file(root, relative):
    """Inspect a repository-relative regular file without traversing links."""
    info = _inspect_source_path(root, relative)
    if not stat.S_ISREG(info.st_mode):
        raise SourcePathError("non_regular", Path(relative))
    return info


@dataclass(frozen=True, slots=True)
class MemberObservation:
    path: str
    status: str
    kind: str | None = None
    mode: int | None = None
    sha256: str | None = None
    length: int | None = None
    raw: bytes | None = None
    links: tuple[tuple[str, bytes], ...] = ()
    target_path: str | None = None
    reason: str | None = None


def _same_link(path, before, target):
    after = path.lstat()
    return (
        os.path.samestat(before, after)
        and before.st_mode == after.st_mode
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
        and os.fsencode(os.readlink(path)) == target
    )


def _observe_link(root, relative, component, policy, include_bytes):
    link_path = root / component
    links = ()
    path = relative.as_posix()
    try:
        info = link_path.lstat()
        target = os.fsencode(os.readlink(link_path))
        if not _same_link(link_path, info, target):
            raise SourcePathError("path_changed", component)
        links = ((component.as_posix(), target),)
        mode = stat.S_IMODE(info.st_mode)
        kind = "junction" if link_path.is_junction() else "link"
        resolved = None
        if policy == "internal":
            raw, resolved, observed_links = read_internal_linked_source(root, relative)
            if not observed_links or observed_links[0] != links[0]:
                raise SourcePathError("path_changed", component)
            links = tuple(observed_links)
        elif policy == "literal" and relative == component:
            raw = target
        else:
            return MemberObservation(
                path, "unmaterialized", kind, mode, links=links, reason="link"
            )
        return MemberObservation(
            path,
            "present",
            kind,
            mode,
            hashlib.sha256(raw).hexdigest(),
            len(raw),
            raw if include_bytes else None,
            links,
            resolved,
        )
    except (OSError, RuntimeError) as error:
        reason = getattr(error, "kind", "read_error")
        status = "changed" if reason == "path_changed" else "unreadable"
        return MemberObservation(path, status, links=links, reason=reason)


def observe_member(
    root,
    relative,
    *,
    link_policy: Literal["literal", "internal", "refuse"] = "literal",
    include_bytes: bool = False,
) -> MemberObservation:
    """Observe a Source member and keep absence, links, and read failures distinct."""
    root, relative = Path(root), Path(relative)
    path = relative.as_posix()
    if link_policy not in {"literal", "internal", "refuse"}:
        raise ValueError("unsupported Source link policy")
    observed = observe_bytes(
        root / relative,
        ReadContract(follow_symlinks=False, include_bytes=include_bytes),
        inspect=lambda: _inspect_source_path(root, relative),
    )
    if (
        observed.status == "unavailable"
        and isinstance(observed.error, SourcePathError)
        and observed.error.kind == "link"
    ):
        return _observe_link(
            root, relative, observed.error.component, link_policy, include_bytes
        )
    info = observed.identity
    if observed.status == "observed":
        return MemberObservation(
            path,
            "present",
            "file",
            stat.S_IMODE(info.st_mode),
            observed.sha256,
            observed.length,
            observed.raw,
        )
    if observed.reason == "non_regular" and info is not None:
        kind = "directory" if stat.S_ISDIR(info.st_mode) else "special"
        return MemberObservation(path, "present", kind, stat.S_IMODE(info.st_mode))
    reason = getattr(observed.error, "kind", observed.reason)
    status = (
        "invalid"
        if reason == "invalid_path"
        else {"missing": "missing", "changed": "changed"}.get(
            observed.status, "unreadable"
        )
    )
    if info is not None and stat.S_ISREG(info.st_mode):
        return MemberObservation(
            path, status, "file", stat.S_IMODE(info.st_mode), reason=reason
        )
    return MemberObservation(path, status, reason=reason)


def source_file_present(root, relative):
    """Return whether a declared file is present or has an unresolved type."""
    try:
        stat_source_file(root, relative)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass
    return True


def read_source_file(root, relative):
    """Read the inspected file only while its identity and version agree."""
    observed = observe_bytes(
        Path(root) / relative,
        ReadContract(follow_symlinks=False),
        inspect=lambda: stat_source_file(root, relative),
    )
    if observed.status == "changed":
        raise SourcePathError("path_changed", Path(relative)) from observed.error
    return observed.require_bytes()


def read_source_entry(root, relative):
    """Read regular bytes or the literal target of a direct link entry."""
    try:
        return read_source_file(root, relative), False
    except SourcePathError as error:
        if error.kind != "link" or error.component != Path(relative):
            raise
        member = _observe_link(
            Path(root), Path(relative), error.component, "literal", True
        )
        if member.raw is None:
            raise SourcePathError(member.reason, error.component) from error
        return member.raw, True


def read_internal_linked_source(
    root, relative, *, validate_link=None, validate_target=None
):
    """Read an internal target and retain the links used to reach it."""
    root = Path(root).resolve()
    current = Path(relative)
    links = []
    seen = set()
    for _ in range(40):
        try:
            stat_source_file(root, current)
        except SourcePathError as error:
            if error.kind != "link":
                raise
            component = error.component
            if component in seen:
                raise SourcePathError("link_cycle", component) from None
            seen.add(component)
            link_path = root / component
            before = link_path.lstat()
            target = os.readlink(link_path)
            raw_target = os.fsencode(target)
            if validate_link is not None:
                validate_link(component.as_posix(), raw_target)
            if os.name == "nt" and target.startswith("\\\\?\\"):
                target = target[4:]
                if target.startswith("UNC\\"):
                    target = "\\\\" + target[4:]
            absolute = Path(os.path.abspath(link_path.parent / target))
            try:
                target_path = absolute.relative_to(root)
            except ValueError:
                raise SourcePathError("link_outside_source", component) from None
            suffix = current.relative_to(component)
            current = target_path / suffix
            if any(part.lower() == ".git" for part in current.parts):
                raise SourcePathError("link_outside_source", component) from None
            links.append((component, raw_target, before))
        else:
            if validate_target is not None:
                validate_target(current.as_posix())
            content = read_source_file(root, current)
            for component, raw_target, before in links:
                link_path = root / component
                if not _same_link(link_path, before, raw_target):
                    raise SourcePathError("path_changed", component)
            return (
                content,
                current.as_posix(),
                [
                    (component.as_posix(), raw_target)
                    for component, raw_target, _ in links
                ],
            )
    raise SourcePathError("link_depth_exceeded", current)
