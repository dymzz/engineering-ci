"""Standalone stdlib entry point; scanning does not start a Dagger Engine."""

import argparse
import os
from pathlib import Path

from ..dependency_security import scan_and_observe, write_scan_bundle


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path("."))
    parser.add_argument("--mode", default="off")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--exceptions", type=Path)
    parser.add_argument("--scanner", type=Path)
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--max-findings", type=int, default=100)
    parser.add_argument("--workspace-root", type=Path)
    parser.add_argument("--public-index", action="append", default=[])
    parser.add_argument(
        "--git-policy",
        type=Path,
        help="Explicit exact Git repository/commit scan policy",
    )
    parser.add_argument(
        "--helper-ref",
        default=os.environ.get("ENGINEERING_CI_SECURITY_HELPER_REF") or None,
        help="Declared security helper ref (recorded alongside resolved commit)",
    )
    parser.add_argument(
        "--helper-commit",
        default=os.environ.get("ENGINEERING_CI_SECURITY_HELPER_COMMIT") or None,
        help="Resolved 40-hex commit SHA of the checked-out security helper",
    )
    args = parser.parse_args(argv)
    report, observation = scan_and_observe(
        args.project,
        mode=args.mode,
        scanner=args.scanner,
        uv=args.uv,
        exceptions=args.exceptions,
        cache=args.cache,
        timeout=args.timeout,
        max_findings=args.max_findings,
        workspace_root=args.workspace_root,
        public_indexes=args.public_index,
        git_policy_path=args.git_policy,
        helper_ref=args.helper_ref,
        helper_commit=args.helper_commit,
    )
    write_scan_bundle(args.out, report, observation=observation)
    print(
        f"Lock integrity: {report['integrity']['status']}; dependency security: {report['status']}; mode: {report['gate']['mode']}"
    )
    return report["gate"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
