"""Check the published IP00 Windows originals before native report readback."""

import argparse
import hashlib
import io
import json
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.request import urlopen
from zipfile import ZipFile

_PAGE = Path(__file__).resolve().parent
_REPOSITORY = "https://raw.githubusercontent.com/dymzz/engineering-ci"


def _digests(group, entry):
    if group == "windows_targeted":
        return {
            PurePosixPath(path).name: sha for path, sha in entry["originals"].items()
        }
    original_dir = PurePosixPath(entry["directory"])
    originals = {
        (
            PurePosixPath(entry["invocation"])
            / PurePosixPath(path).relative_to(original_dir)
        ).as_posix(): sha
        for path, sha in entry["originals"].items()
    }
    originals[entry["readback"]["archive_member"]] = entry["readback"]["sha256"]
    return originals


def _archive_bytes(archive, ref):
    if ref is None:
        return (_PAGE / "originals" / PurePosixPath(archive["path"]).name).read_bytes()
    with urlopen(f"{_REPOSITORY}/{ref}/{archive['path']}", timeout=30) as response:
        return response.read(archive["size_bytes"] + 1)


def _read_archive(group, entry, extract_to, ref):
    archive = entry["archive"]
    raw = _archive_bytes(archive, ref)
    sha = hashlib.sha256(raw).hexdigest()
    if len(raw) != archive["size_bytes"] or sha != archive["sha256"]:
        raise ValueError(f"{group} archive bytes differ from observations.json")
    expected = _digests(group, entry)
    destination = (
        extract_to / entry["invocation"] if group == "windows_targeted" else extract_to
    )
    with ZipFile(io.BytesIO(raw)) as bundle:
        names = bundle.namelist()
        if len(names) != archive["members"] or set(names) != expected.keys():
            raise ValueError(f"{group} archive members differ from observations.json")
        observed = {}
        for name, digest in expected.items():
            data = bundle.read(name)
            observed[name] = hashlib.sha256(data).hexdigest()
            if observed[name] != digest:
                raise ValueError(f"{group} member bytes differ: {name}")
            target = (destination / name).resolve()
            if not target.is_relative_to(destination):
                raise ValueError(f"{group} member escapes extraction path: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return {"archive_sha256": sha, "size_bytes": len(raw), "members_sha256": observed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("extract_to", type=Path)
    parser.add_argument("--published-ref")
    args = parser.parse_args()
    if args.published_ref and re.fullmatch(r"[0-9a-f]{40}", args.published_ref) is None:
        parser.error("--published-ref requires an exact Git commit SHA")
    destination = args.extract_to.resolve()
    destination.mkdir(parents=True)
    ledger = json.loads((_PAGE / "observations.json").read_bytes())
    result = {"published_ref": args.published_ref}
    for group in ("windows_verify", "windows_targeted"):
        result[group] = _read_archive(
            group, ledger[group], destination, args.published_ref
        )
    sys.stdout.buffer.write((json.dumps(result, indent=2) + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
