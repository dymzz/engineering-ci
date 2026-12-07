import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from engineering_ci import _io


@pytest.mark.parametrize("raw", [b"", b"raw\r\n\x00\xff"])
def test_observed_bytes_and_digest_match_at_the_exact_limit(tmp_path, raw):
    path = tmp_path / "sample"
    path.write_bytes(raw)
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns - 2_000_000_000))

    result = _io.observe_bytes(path, _io.ReadContract(max_bytes=len(raw)))
    digest_only = _io.observe_bytes(path, _io.ReadContract(include_bytes=False))

    assert result.status == digest_only.status == "observed"
    assert result.raw == raw
    assert digest_only.raw is None
    assert result.length == digest_only.length == len(raw)
    assert result.sha256 == digest_only.sha256 == hashlib.sha256(raw).hexdigest()
    assert result.identity is not None
    assert result.observed_interval_ns[0] <= result.observed_interval_ns[1]


def test_missing_and_oversized_remain_distinct(tmp_path):
    path = tmp_path / "sample"
    contract = _io.ReadContract(max_bytes=3)
    assert _io.observe_bytes(path, contract).status == "missing"

    path.write_bytes(b"several bytes")
    result = _io.observe_bytes(path, contract)
    assert (result.status, result.length) == ("oversized", 4)
    assert result.raw is result.sha256 is None


def test_replaced_locator_does_not_return_a_different_file(tmp_path):
    path = tmp_path / "sample"
    path.write_bytes(b"before")
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"after")

    def inspect():
        initial = path.stat()
        replacement.replace(path)
        return initial

    result = _io.observe_bytes(path, _io.ReadContract(), inspect=inspect)

    assert result.status == "changed"
    assert result.raw is result.sha256 is None


def test_writer_cleans_its_sibling_when_replacement_fails(tmp_path, monkeypatch):
    path = tmp_path / "state"
    path.write_bytes(b"previous")

    def refuse(source, target):
        assert source.parent == target.parent == tmp_path
        assert source != path
        assert source.read_bytes() == b"next"
        raise PermissionError("sharing violation")

    monkeypatch.setattr(_io.os, "replace", refuse)
    with pytest.raises(PermissionError, match="sharing violation"):
        _io.commit_bytes(path, b"next", durability="fsync_file")

    assert path.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [path]


def test_concurrent_create_only_writers_publish_one_complete_intent(tmp_path):
    path = tmp_path / "intent"
    contenders = (b"first" * 1024, b"second" * 1024)
    start = Barrier(len(contenders))

    def try_publish(raw):
        start.wait(timeout=5)
        try:
            _io.commit_bytes(
                path, raw, durability="fsync_file", replace_policy="create_only"
            )
        except FileExistsError:
            return None
        return raw

    with ThreadPoolExecutor(max_workers=len(contenders)) as pool:
        winners = [
            result for result in pool.map(try_publish, contenders) if result is not None
        ]

    assert len(winners) == 1
    assert path.read_bytes() == winners[0]
    assert list(tmp_path.iterdir()) == [path]
