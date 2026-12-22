"""Shared live-collector process setup.

The two live tests keep their own requests and assertions. This module only
holds the docker arguments and health wait that Pylint R0801 already showed
were the same.
"""

from __future__ import annotations

import http.client
import time
import urllib.error
import urllib.request


def docker_run_args(
    *,
    image: str,
    cfg_dir,
    grpc_endpoint: str,
    secret: str,
    command: tuple[str, ...],
    name: str | None = None,
    publish: str | None = None,
    org: str = "dymzz",
) -> list[str]:
    args = ["docker", "run", "--rm"]
    if name:
        args.extend(["--name", name])
    if publish:
        args.extend(["-p", publish])
    args.extend(
        [
            "-e",
            f"GITHUB_WEBHOOK_SECRET={secret}",
            "-e",
            f"GITHUB_SCRAPER_ORG={org}",
            "-e",
            f"ECI_OTLP_GRPC_ENDPOINT={grpc_endpoint}",
            "-v",
            f"{cfg_dir}:/cfg:ro",
            image,
            *command,
        ]
    )
    return args


def wait_http_ok(url: str, *, timeout_s: float = 30) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return True
        except (
            http.client.HTTPException,
            urllib.error.URLError,
            TimeoutError,
            OSError,
        ):
            time.sleep(0.25)
    return False
