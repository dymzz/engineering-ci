"""Observe and commit file bytes within a caller's storage boundary."""

import hashlib
import os
import stat
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

_CHUNK_SIZE = 1024 * 1024
ReadStatus = Literal["observed", "missing", "unavailable", "changed", "oversized"]


@dataclass(frozen=True, slots=True)
class ReadContract:
    max_bytes: int | None = None
    follow_symlinks: bool = True
    include_bytes: bool = True


@dataclass(frozen=True, slots=True)
class ByteObservation:
    status: ReadStatus
    length: int
    raw: bytes | None
    sha256: str | None
    identity: os.stat_result | None
    observed_interval_ns: tuple[int, int]
    reason: str | None = None
    error: OSError | None = None

    def require_bytes(self) -> bytes:
        if self.raw is not None:
            return self.raw
        if self.error is not None:
            raise self.error
        raise OSError(self.reason or "bytes_not_materialized")

    def matches_stat(self, current: os.stat_result) -> bool:
        """Compare a fresh path observation with the stat used for these bytes."""
        return (
            self.status == "observed"
            and self.identity is not None
            and _unchanged(self.identity, current)
        )


def _file_version(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_size,
        info.st_mtime_ns,
    )


def _unchanged(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        _file_version(before) == _file_version(after)
        and before.st_mode == after.st_mode
        and before.st_ctime_ns == after.st_ctime_ns
    )


def observe_bytes(
    locator: Path,
    contract: ReadContract,
    *,
    inspect: Callable[[], os.stat_result] | None = None,
) -> ByteObservation:
    """Read a regular file once, hashing the bytes from the same descriptor."""
    path = Path(locator)
    limit = contract.max_bytes
    if limit is not None and limit < 0:
        raise ValueError("byte limit must be nonnegative")
    inspect = inspect or (path.stat if contract.follow_symlinks else path.lstat)
    started = time.monotonic_ns()
    before = None
    length = 0

    def finish(
        status: ReadStatus,
        *,
        reason: str | None = None,
        error: OSError | None = None,
        raw: bytes | None = None,
        sha256: str | None = None,
    ) -> ByteObservation:
        return ByteObservation(
            status,
            length,
            raw,
            sha256,
            before,
            (started, time.monotonic_ns()),
            reason,
            error,
        )

    try:
        before = inspect()
        if not contract.follow_symlinks and (
            stat.S_ISLNK(before.st_mode)
            or getattr(before, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return finish("unavailable", reason="link")
        if not stat.S_ISREG(before.st_mode):
            return finish("unavailable", reason="non_regular")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        if not contract.follow_symlinks:
            flags |= getattr(os, "O_NOFOLLOW", 0)
        digest = hashlib.sha256()
        data = bytearray() if contract.include_bytes else None
        with os.fdopen(os.open(path, flags), "rb") as stream:
            # Windows path stat and descriptor stat can report different ctime fields.
            opened = os.fstat(stream.fileno())
            if _file_version(opened) != _file_version(before):
                return finish("changed", reason="file_changed")
            while chunk := stream.read(
                _CHUNK_SIZE if limit is None else min(_CHUNK_SIZE, limit + 1 - length)
            ):
                length += len(chunk)
                if limit is not None and length > limit:
                    return finish("oversized", reason="size_exceeded")
                digest.update(chunk)
                if data is not None:
                    data.extend(chunk)
            try:
                current = inspect()
            except OSError as error:
                return finish("changed", reason="file_changed", error=error)
            if not _unchanged(opened, os.fstat(stream.fileno())) or not _unchanged(
                before, current
            ):
                return finish("changed", reason="file_changed")
        return finish(
            "observed",
            raw=bytes(data) if data is not None else None,
            sha256=digest.hexdigest(),
        )
    except (FileNotFoundError, NotADirectoryError) as error:
        if before is not None:
            return finish("changed", reason="file_changed", error=error)
        return finish("missing", reason="file_missing", error=error)
    except OSError as error:
        return finish("unavailable", reason="read_error", error=error)


def commit_bytes(
    path: Path,
    raw: bytes,
    *,
    durability: Literal["close", "fsync_file", "best_effort_fsync"] = "close",
    replace_policy: Literal["replace", "create_only"] = "replace",
    mode: int = 0o666,
) -> None:
    """Publish one complete file using an exclusive temporary sibling."""
    if durability not in {
        "close",
        "fsync_file",
        "best_effort_fsync",
    } or replace_policy not in {"replace", "create_only"}:
        raise ValueError("invalid byte commit policy")
    path = Path(path)
    temporary = path.with_name(f".eci-{uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(temporary, flags, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            if durability != "close":
                stream.flush()
                try:
                    os.fsync(stream.fileno())
                except OSError:
                    if durability == "fsync_file":
                        raise
        if replace_policy == "replace":
            os.replace(temporary, path)
        elif os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
