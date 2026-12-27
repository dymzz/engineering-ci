"""Read-only GitHub Actions Run/Attempt pagination and membership validation.

This module owns the shared provider fact-observation primitives for exact
GitHub Actions Run Attempts (X01/X05/X26/X37, F06/F07, #131 NEW-061):

- ``paginate_provider_list``: bounded pagination for dict-wrapped or bare list
  endpoints with optional ``total_count`` stability tracking and explicit
  truncation reporting.
- ``validate_provider_pages``: offline captured-page completeness and
  ``total_count`` validation sharing the exact page-envelope rules of
  ``paginate_provider_list``.
- ``validate_attempt_membership``: strict Run/Attempt/Repository/SHA checks
  rejecting boolean/float aliases.
- ``validate_job_membership``: per-Job Run/Attempt/SHA membership validation
  that never skips jobs missing an ``id``.
- ``fetch_attempt_jobs`` / ``validate_attempt_jobs_pages``: online and offline
  Attempt Job snapshot validation separating pagination ``completeness`` from
  ``membership_status`` (missing IDs are tracked explicitly rather than hidden
  behind ``completeness == "complete"``).
- ``fetch_attempt_snapshot`` / ``validate_offline_attempt_snapshot``: exact
  Run/Attempt metadata plus paginated Jobs validation shared across online
  provider reads and offline Attempt witness reconciliation.

This module observes raw provider facts only; it never decides admission,
Required Gate status, or artifact provenance authentication.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
GITHUB_JOB_STATUSES = frozenset(
    {"queued", "in_progress", "completed", "waiting", "requested", "pending"}
)
DEFAULT_JOBS_PAGE_SIZE = 100


class AttemptProviderError(ValueError):
    """Malformed, incomplete, or mismatched GitHub provider observation."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _page_url(base_path: str, *, per_page: int, page: int) -> str:
    separator = "&" if "?" in base_path else "?"
    return f"{base_path}{separator}per_page={per_page}&page={page}"


def _strict_positive_int(
    value: object, code: str, *, allow_string: bool = False
) -> int:
    if type(value) is int and value >= 1:
        return value
    if allow_string and type(value) is str:
        text = value.strip()
        if text.isascii() and text.isdigit():
            parsed = int(text)
            if parsed >= 1:
                return parsed
    raise AttemptProviderError(code)


def _optional_membership_int(
    value: object, code: str, *, allow_string: bool = True
) -> int | None:
    if value is None:
        return None
    if type(value) is int:
        return value
    if allow_string and type(value) is str:
        text = value.strip()
        if text and (
            (text.isascii() and text.isdigit())
            or (text[0] == "-" and text[1:].isascii() and text[1:].isdigit())
        ):
            return int(text)
    raise AttemptProviderError(code)


@dataclass(frozen=True, slots=True)
class PaginatedProviderList:
    """Result of paginating one GitHub list endpoint."""

    items: tuple[Any, ...]
    page_count: int
    complete: bool
    total_count: int | None
    pages_sha256: tuple[dict[str, Any], ...]
    raw_pages: tuple[Any, ...]


def _validate_repository_name(
    value: object, *, code: str = "repository_invalid"
) -> str:
    if (
        not isinstance(value, str)
        or not REPOSITORY_RE.fullmatch(value)
        or any(part in {".", ".."} for part in value.split("/"))
    ):
        raise AttemptProviderError(code)
    return value


def parse_repository_url(
    value: object, *, code: str = "repository_url_invalid"
) -> tuple[str, str]:
    """Parse a GitHub or GitHub Enterprise repository web URL into ``(origin, owner/repo)``.

    Accepts ``http``/``https`` URLs with non-default hosts and explicit ports.
    Rejects credentials, query strings, fragments, whitespace/backslashes,
    malformed or out-of-range ports, ``.``/``..`` segments, and paths that are
    not an exact ``/<owner>/<repo>`` repository path.
    """
    if not isinstance(value, str) or not value:
        raise AttemptProviderError(code)
    if re.search(r"[\s\\]", value) or "?" in value or "#" in value:
        raise AttemptProviderError(code)
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.netloc.endswith(":")
        ):
            raise ValueError
        port = parts.port
        if port is not None and port < 1:
            raise ValueError
    except ValueError:
        raise AttemptProviderError(code) from None

    trimmed = parts.path.removesuffix("/")
    if not trimmed.startswith("/"):
        raise AttemptProviderError(code)
    segments = trimmed[1:].split("/")
    if len(segments) != 2:
        raise AttemptProviderError(code)
    owner_repo = _validate_repository_name(f"{segments[0]}/{segments[1]}", code=code)
    origin = f"{parts.scheme}://{parts.netloc.lower()}"
    return origin, owner_repo


def canonical_job_id(value: object) -> str | None:
    """Return canonical positive ASCII decimal GitHub Job ID text, or ``None``.

    Accepts strict positive ``int`` (excluding ``bool``) and non-leading-zero
    ASCII decimal strings so ``8501`` and ``"8501"`` share the canonical
    identity ``"8501"``. Rejects ``bool``, ``float``, ``0``, negative values,
    leading zeros (e.g. ``"08501"``), signed strings, non-ASCII digits, and
    non-decimal strings (e.g. ``"example"``).
    """
    if type(value) is int:
        return str(value) if value >= 1 else None
    if type(value) is str:
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit() or text.startswith("0"):
            return None
        return text
    return None


def _canonical_job_id(raw_job_id: object, *, require_job_id: bool) -> str | None:
    if raw_job_id is None:
        if require_job_id:
            raise AttemptProviderError("job_id_missing")
        return None
    job_id_text = canonical_job_id(raw_job_id)
    if job_id_text is None:
        raise AttemptProviderError("job_id_invalid")
    return job_id_text


def _consume_provider_page(
    payload: Any,
    *,
    page: int,
    items_key: str | None,
    track_total_count: bool,
    verify_total_count_if_present: bool,
    total_count: int | None,
    invalid_payload_code: str,
    total_count_invalid_code: str,
    inconsistent_code: str,
) -> tuple[list[Any], int | None, dict[str, Any]]:
    if items_key is not None:
        if not isinstance(payload, dict):
            raise AttemptProviderError(invalid_payload_code)
        batch = payload.get(items_key)
        if not isinstance(batch, list):
            raise AttemptProviderError(invalid_payload_code)
        has_total = "total_count" in payload
        if track_total_count or (
            verify_total_count_if_present and (has_total or total_count is not None)
        ):
            page_total = payload.get("total_count")
            if type(page_total) is not int or page_total < 0:
                raise AttemptProviderError(total_count_invalid_code)
            if total_count is None:
                total_count = page_total
            elif page_total != total_count:
                raise AttemptProviderError(inconsistent_code)
    else:
        if not isinstance(payload, list):
            raise AttemptProviderError(invalid_payload_code)
        batch = payload

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    digest_entry = {
        "page": page,
        "sha256": hashlib.sha256(canonical).hexdigest(),
        "item_count": len(batch),
    }
    return batch, total_count, digest_entry


def paginate_provider_list(
    fetch_page: Callable[[str], Any],
    base_path: str,
    *,
    items_key: str | None = None,
    per_page: int = DEFAULT_JOBS_PAGE_SIZE,
    max_pages: int = 100,
    track_total_count: bool = False,
    verify_total_count_if_present: bool = False,
    strict_limit: bool = True,
    invalid_payload_code: str = "provider_payload_invalid",
    total_count_invalid_code: str = "provider_total_count_invalid",
    inconsistent_code: str = "provider_snapshot_inconsistent",
    incomplete_code: str = "provider_page_incomplete",
    limit_exceeded_code: str = "provider_pagination_limit_exceeded",
) -> PaginatedProviderList:
    """Fetch bounded pages from a GitHub list endpoint.

    When ``items_key`` is given, each page must be a dict containing a list at
    ``items_key``. When ``track_total_count`` is True, every page's
    ``total_count`` must be a strict non-negative integer that stays constant
    across pages and equals the total number of observed items.
    """
    if type(per_page) is not int or per_page < 1:
        raise AttemptProviderError("provider_per_page_invalid")
    if type(max_pages) is not int or max_pages < 1:
        raise AttemptProviderError("provider_max_pages_invalid")

    items: list[Any] = []
    raw_pages: list[Any] = []
    page_digests: list[dict[str, Any]] = []
    total_count: int | None = None
    complete = False

    for page in range(1, max_pages + 1):
        payload = fetch_page(_page_url(base_path, per_page=per_page, page=page))
        batch, total_count, digest_entry = _consume_provider_page(
            payload,
            page=page,
            items_key=items_key,
            track_total_count=track_total_count,
            verify_total_count_if_present=verify_total_count_if_present,
            total_count=total_count,
            invalid_payload_code=invalid_payload_code,
            total_count_invalid_code=total_count_invalid_code,
            inconsistent_code=inconsistent_code,
        )
        page_digests.append(digest_entry)
        raw_pages.append(payload)
        items.extend(batch)

        if (
            track_total_count or verify_total_count_if_present
        ) and total_count is not None:
            if len(items) >= total_count:
                complete = True
                break
            if len(batch) < per_page:
                break
        elif len(batch) < per_page:
            complete = True
            break

    if (track_total_count or verify_total_count_if_present) and total_count is not None:
        if len(items) < total_count:
            raise AttemptProviderError(incomplete_code)
        if len(items) > total_count:
            raise AttemptProviderError(inconsistent_code)
        complete = True
    elif not complete and strict_limit:
        raise AttemptProviderError(limit_exceeded_code)

    return PaginatedProviderList(
        items=tuple(items),
        page_count=len(page_digests),
        complete=complete,
        total_count=total_count,
        pages_sha256=tuple(page_digests),
        raw_pages=tuple(raw_pages),
    )


def validate_provider_pages(
    pages: object,
    *,
    items_key: str | None = None,
    max_pages: int = 100,
    track_total_count: bool = True,
    verify_total_count_if_present: bool = False,
    invalid_payload_code: str = "provider_payload_invalid",
    total_count_invalid_code: str = "provider_total_count_invalid",
    inconsistent_code: str = "provider_snapshot_inconsistent",
    incomplete_code: str = "provider_page_incomplete",
    limit_exceeded_code: str = "provider_pagination_limit_exceeded",
) -> PaginatedProviderList:
    """Validate pre-captured offline pages using the exact online page rules.

    Rejects missing page lists (``pages == []``), drifting or invalid
    ``total_count``, undercount (``len(items) < total_count``), overcount
    (``len(items) > total_count``), and spurious empty pages.
    """
    if type(max_pages) is not int or max_pages < 1:
        raise AttemptProviderError("provider_max_pages_invalid")
    if not isinstance(pages, (list, tuple)):
        raise AttemptProviderError(invalid_payload_code)
    if not pages:
        raise AttemptProviderError(incomplete_code)
    if len(pages) > max_pages:
        raise AttemptProviderError(limit_exceeded_code)

    items: list[Any] = []
    raw_pages: list[Any] = []
    page_digests: list[dict[str, Any]] = []
    total_count: int | None = None

    for page, payload in enumerate(pages, start=1):
        batch, total_count, digest_entry = _consume_provider_page(
            payload,
            page=page,
            items_key=items_key,
            track_total_count=track_total_count,
            verify_total_count_if_present=verify_total_count_if_present,
            total_count=total_count,
            invalid_payload_code=invalid_payload_code,
            total_count_invalid_code=total_count_invalid_code,
            inconsistent_code=inconsistent_code,
        )
        page_digests.append(digest_entry)
        raw_pages.append(payload)
        items.extend(batch)

    if (track_total_count or verify_total_count_if_present) and total_count is not None:
        if len(items) < total_count:
            raise AttemptProviderError(incomplete_code)
        if len(items) > total_count:
            raise AttemptProviderError(inconsistent_code)
        if total_count == 0 and len(page_digests) > 1:
            raise AttemptProviderError(inconsistent_code)
        if total_count > 0 and any(entry["item_count"] == 0 for entry in page_digests):
            raise AttemptProviderError(inconsistent_code)

    return PaginatedProviderList(
        items=tuple(items),
        page_count=len(page_digests),
        complete=True,
        total_count=total_count,
        pages_sha256=tuple(page_digests),
        raw_pages=tuple(raw_pages),
    )


@dataclass(frozen=True, slots=True)
class AttemptMembership:
    """Validated Run/Attempt identity facts, separating endpoint attribution from raw payload fields."""

    run_id: int | str
    run_attempt: int
    repository: str | None = None
    head_sha: str | None = None
    payload_run_id: int | str | None = None
    payload_run_attempt: int | None = None
    payload_repository: str | None = None
    payload_head_sha: str | None = None


def validate_attempt_membership(
    payload: object,
    *,
    run_id: int | str | None = None,
    run_attempt: int | None = None,
    repository: str | None = None,
    head_sha: str | None = None,
    allow_string_ids: bool = False,
    allow_opaque_run_id: bool = False,
    require_payload_run_id: bool = False,
    attempt_field: str = "run_attempt",
    run_id_field: str = "id",
) -> AttemptMembership:
    """Validate that an Attempt/Run payload belongs to the exact Run and Attempt."""
    if not isinstance(payload, Mapping):
        raise AttemptProviderError("run_payload_invalid")

    expected_run: int | str | None = None
    if run_id is not None:
        if allow_opaque_run_id and isinstance(run_id, str) and run_id.strip():
            expected_run = run_id
        else:
            expected_run = _strict_positive_int(
                run_id, "run_id_invalid", allow_string=allow_string_ids
            )

    expected_attempt: int | None = None
    if run_attempt is not None:
        expected_attempt = _strict_positive_int(
            run_attempt, "run_attempt_invalid", allow_string=allow_string_ids
        )

    observed_repo: str | None = None
    remote = payload.get("repository")
    if isinstance(remote, Mapping) and isinstance(remote.get("full_name"), str):
        observed_repo = remote["full_name"]
    elif isinstance(payload.get("repository_full_name"), str):
        observed_repo = payload["repository_full_name"]
    if repository is not None:
        _validate_repository_name(repository, code="repository_invalid")
        if observed_repo is not None and observed_repo.lower() != repository.lower():
            raise AttemptProviderError("run_repository_mismatch")

    raw_run_id = payload.get(run_id_field)
    payload_run_id: int | str | None = None
    if allow_opaque_run_id:
        if not isinstance(raw_run_id, str) or not raw_run_id.strip():
            raise AttemptProviderError("run_id_invalid")
        observed_run: int | str = raw_run_id
        payload_run_id = raw_run_id
    else:
        if raw_run_id is None:
            if require_payload_run_id or expected_run is None:
                raise AttemptProviderError("run_id_invalid")
            observed_run = expected_run
        else:
            observed_run = _strict_positive_int(
                raw_run_id, "run_id_invalid", allow_string=allow_string_ids
            )
            payload_run_id = observed_run
    if expected_run is not None and observed_run != expected_run:
        raise AttemptProviderError("run_id_mismatch")

    raw_attempt = payload.get(attempt_field)
    if raw_attempt is None and attempt_field == "attempt":
        raw_attempt = payload.get("run_attempt")
    if raw_attempt is None:
        raise AttemptProviderError("missing_run_attempt")
    observed_attempt = _strict_positive_int(
        raw_attempt, "run_attempt_invalid", allow_string=allow_string_ids
    )
    if expected_attempt is not None and observed_attempt != expected_attempt:
        raise AttemptProviderError("run_attempt_mismatch")

    raw_head = payload.get("head_sha")
    observed_head = raw_head if isinstance(raw_head, str) else None
    if head_sha is not None and (
        observed_head is None or observed_head.lower() != head_sha.lower()
    ):
        raise AttemptProviderError("run_head_sha_mismatch")

    return AttemptMembership(
        run_id=observed_run,
        run_attempt=observed_attempt,
        repository=observed_repo or repository,
        head_sha=observed_head,
        payload_run_id=payload_run_id,
        payload_run_attempt=observed_attempt,
        payload_repository=observed_repo,
        payload_head_sha=observed_head,
    )


@dataclass(frozen=True, slots=True)
class JobMembershipResult:
    """Per-job membership validation fact, retaining missing-ID status explicitly."""

    job_id: str | None
    has_job_id: bool
    run_id: int | None
    run_attempt: int | None
    head_sha: str | None


def validate_job_membership(
    job: object,
    *,
    run_id: int | None = None,
    run_attempt: int | None = None,
    head_sha: str | None = None,
    require_run_fields: bool = False,
    require_job_id: bool = False,
    allow_string_ids: bool = True,
) -> JobMembershipResult:
    """Validate one Job's Run/Attempt/SHA membership without skipping missing IDs."""
    if not isinstance(job, Mapping):
        raise AttemptProviderError("jobs_payload_invalid")
    expected_run = (
        _strict_positive_int(run_id, "run_id_invalid") if run_id is not None else None
    )
    expected_attempt = (
        _strict_positive_int(run_attempt, "run_attempt_invalid")
        if run_attempt is not None
        else None
    )

    observed_run: int | None = None
    if expected_run is not None or require_run_fields:
        observed_run = _optional_membership_int(
            job.get("run_id"), "job_membership_invalid", allow_string=allow_string_ids
        )
        if require_run_fields and (
            observed_run is None or (expected_run is None and observed_run < 1)
        ):
            raise AttemptProviderError("job_membership_invalid")
        if (
            expected_run is not None
            and observed_run is not None
            and observed_run != expected_run
        ):
            raise AttemptProviderError("job_run_mismatch")

    observed_attempt: int | None = None
    if expected_attempt is not None or require_run_fields:
        observed_attempt = _optional_membership_int(
            job.get("run_attempt"),
            "job_membership_invalid",
            allow_string=allow_string_ids,
        )
        if require_run_fields and (
            observed_attempt is None
            or (expected_attempt is None and observed_attempt < 1)
        ):
            raise AttemptProviderError("job_membership_invalid")
        if (
            expected_attempt is not None
            and observed_attempt is not None
            and observed_attempt != expected_attempt
        ):
            raise AttemptProviderError("job_attempt_mismatch")

    raw_head = job.get("head_sha")
    if raw_head is not None and not isinstance(raw_head, str):
        raise AttemptProviderError("job_head_sha_mismatch")
    observed_head = raw_head if isinstance(raw_head, str) else None
    if head_sha is not None and (
        observed_head is None or observed_head.lower() != head_sha.lower()
    ):
        raise AttemptProviderError("job_head_sha_mismatch")

    job_id_text = _canonical_job_id(job.get("id"), require_job_id=require_job_id)
    return JobMembershipResult(
        job_id=job_id_text,
        has_job_id=job_id_text is not None,
        run_id=observed_run,
        run_attempt=observed_attempt,
        head_sha=observed_head,
    )


@dataclass(frozen=True, slots=True)
class AttemptJobsSnapshot:
    """Paginated Job facts with pagination completeness separated from membership."""

    jobs: tuple[dict[str, Any], ...]
    total_count: int | None
    page_count: int
    pages_sha256: tuple[dict[str, Any], ...]
    raw_pages: tuple[Any, ...]
    completeness: Literal["complete", "incomplete"]
    membership_status: Literal["complete", "partial_missing_ids"]
    missing_job_id_indexes: tuple[int, ...]

    def as_telemetry_snapshot(self) -> dict[str, Any]:
        """Project to the historical telemetry snapshot dict plus membership axes."""
        return {
            "total_count": self.total_count,
            "page_count": self.page_count,
            "pages_sha256": [
                {
                    "page": page["page"],
                    "sha256": page["sha256"],
                    "job_count": page["item_count"],
                }
                for page in self.pages_sha256
            ],
            "completeness": self.completeness,
            "membership_status": self.membership_status,
            "missing_job_id_indexes": list(self.missing_job_id_indexes),
            "github_authenticated": False,
            "raw_pages": list(self.raw_pages),
        }


def _build_attempt_jobs_snapshot(
    paginated: PaginatedProviderList,
    *,
    run_id: int | None = None,
    run_attempt: int | None = None,
    head_sha: str | None = None,
    check_job_head_sha_if_present: bool = False,
    validate_statuses: bool = True,
    require_run_fields: bool = False,
    require_job_ids: bool = False,
    allow_string_ids: bool = True,
) -> AttemptJobsSnapshot:
    validated_run_id = (
        _strict_positive_int(run_id, "run_id_invalid") if run_id is not None else None
    )
    validated_attempt = (
        _strict_positive_int(run_attempt, "run_attempt_invalid")
        if run_attempt is not None
        else None
    )
    seen_ids: set[str] = set()
    missing_id_indexes: list[int] = []
    validated_jobs: list[dict[str, Any]] = []

    for index, job in enumerate(paginated.items):
        if not isinstance(job, dict):
            raise AttemptProviderError("jobs_payload_invalid")
        if validate_statuses:
            status = job.get("status")
            if type(status) is not str or status not in GITHUB_JOB_STATUSES:
                raise AttemptProviderError("jobs_payload_invalid")
        effective_head_sha = head_sha
        if (
            check_job_head_sha_if_present
            and head_sha is not None
            and job.get("head_sha") is None
            and "head_sha" not in job
        ):
            effective_head_sha = None
        if (
            validated_run_id is not None
            or validated_attempt is not None
            or effective_head_sha is not None
            or require_run_fields
        ):
            membership = validate_job_membership(
                job,
                run_id=validated_run_id,
                run_attempt=validated_attempt,
                head_sha=effective_head_sha,
                require_run_fields=require_run_fields,
                require_job_id=require_job_ids,
                allow_string_ids=allow_string_ids,
            )
            job_id_key = membership.job_id
        else:
            job_id_key = _canonical_job_id(
                job.get("id"), require_job_id=require_job_ids
            )

        if job_id_key is None:
            missing_id_indexes.append(index)
        else:
            if job_id_key in seen_ids:
                raise AttemptProviderError("jobs_snapshot_inconsistent")
            seen_ids.add(job_id_key)
        validated_jobs.append(job)

    return AttemptJobsSnapshot(
        jobs=tuple(validated_jobs),
        total_count=paginated.total_count,
        page_count=paginated.page_count,
        pages_sha256=paginated.pages_sha256,
        raw_pages=paginated.raw_pages,
        completeness="complete" if paginated.complete else "incomplete",
        membership_status=("partial_missing_ids" if missing_id_indexes else "complete"),
        missing_job_id_indexes=tuple(missing_id_indexes),
    )


def fetch_attempt_jobs(
    api_get: Callable[[str], Any],
    jobs_path: str,
    *,
    run_id: int | None = None,
    run_attempt: int | None = None,
    head_sha: str | None = None,
    check_job_head_sha_if_present: bool = False,
    per_page: int = DEFAULT_JOBS_PAGE_SIZE,
    max_pages: int = 100,
    require_total_count: bool = True,
    validate_statuses: bool = True,
    require_run_fields: bool = False,
    require_job_ids: bool = False,
    allow_string_ids: bool = True,
) -> AttemptJobsSnapshot:
    """Fetch an Attempt's paginated Job list and separate completeness from membership."""
    paginated = paginate_provider_list(
        api_get,
        jobs_path,
        items_key="jobs",
        per_page=per_page,
        max_pages=max_pages,
        track_total_count=require_total_count,
        verify_total_count_if_present=not require_total_count,
        strict_limit=True,
        invalid_payload_code="jobs_payload_invalid",
        total_count_invalid_code="jobs_total_count_invalid",
        inconsistent_code="jobs_snapshot_inconsistent",
        incomplete_code="jobs_page_incomplete",
        limit_exceeded_code="jobs_pagination_limit_exceeded",
    )
    return _build_attempt_jobs_snapshot(
        paginated,
        run_id=run_id,
        run_attempt=run_attempt,
        head_sha=head_sha,
        check_job_head_sha_if_present=check_job_head_sha_if_present,
        validate_statuses=validate_statuses,
        require_run_fields=require_run_fields,
        require_job_ids=require_job_ids,
        allow_string_ids=allow_string_ids,
    )


def validate_attempt_jobs_pages(
    pages: object,
    *,
    run_id: int | None = None,
    run_attempt: int | None = None,
    head_sha: str | None = None,
    check_job_head_sha_if_present: bool = False,
    max_pages: int = 100,
    require_total_count: bool = True,
    validate_statuses: bool = True,
    require_run_fields: bool = False,
    require_job_ids: bool = False,
    allow_string_ids: bool = True,
) -> AttemptJobsSnapshot:
    """Validate offline captured Attempt Job pages with online parity."""
    paginated = validate_provider_pages(
        pages,
        items_key="jobs",
        max_pages=max_pages,
        track_total_count=require_total_count,
        verify_total_count_if_present=not require_total_count,
        invalid_payload_code="jobs_payload_invalid",
        total_count_invalid_code="jobs_total_count_invalid",
        inconsistent_code="jobs_snapshot_inconsistent",
        incomplete_code="jobs_page_incomplete",
        limit_exceeded_code="jobs_pagination_limit_exceeded",
    )
    return _build_attempt_jobs_snapshot(
        paginated,
        run_id=run_id,
        run_attempt=run_attempt,
        head_sha=head_sha,
        check_job_head_sha_if_present=check_job_head_sha_if_present,
        validate_statuses=validate_statuses,
        require_run_fields=require_run_fields,
        require_job_ids=require_job_ids,
        allow_string_ids=allow_string_ids,
    )


@dataclass(frozen=True, slots=True)
class AttemptSnapshot:
    """Exact Run Attempt metadata + Jobs snapshot bound to one Attempt."""

    repository: str | None
    run_id: int
    run_attempt: int
    run: dict[str, Any]
    jobs: tuple[dict[str, Any], ...]
    jobs_snapshot: AttemptJobsSnapshot
    completeness: Literal["complete", "incomplete"]
    membership_status: Literal["complete", "partial_missing_ids"]
    missing_job_id_indexes: tuple[int, ...]


def validate_offline_attempt_snapshot(
    raw_witness: object,
    *,
    repository: str | None = None,
    repository_url: str | None = None,
    run_id: int | str | None = None,
    run_attempt: int | str | None = None,
    head_sha: str | None = None,
    max_job_pages: int = 100,
    require_total_count: bool = True,
    validate_statuses: bool = True,
    require_run_fields: bool = False,
    require_job_ids: bool = False,
    allow_string_ids: bool = False,
) -> AttemptSnapshot:
    """Validate an offline Attempt witness using the shared Attempt/Jobs rules (E03).

    Enforces exact Run/Attempt/Repository/SHA membership, non-empty paginated
    Job pages, constant ``total_count`` without undercount or overcount, valid
    GitHub Job statuses, and canonical unique Job IDs while keeping missing IDs
    explicit in ``membership_status``. Offline validation remains unauthenticated
    and diagnostic; it never asserts formal admission.
    """
    if not isinstance(raw_witness, Mapping):
        raise AttemptProviderError("witness_payload_invalid")
    run_obj = raw_witness.get("attempt")
    pages = raw_witness.get("job_pages")
    if not isinstance(run_obj, dict) or not isinstance(pages, (list, tuple)):
        raise AttemptProviderError("witness_payload_invalid")

    expected_repo_name = (
        _validate_repository_name(repository, code="repository_invalid")
        if repository is not None
        else None
    )
    expected_url_origin: str | None = None
    expected_url_repo: str | None = None
    if repository_url is not None:
        expected_url_origin, expected_url_repo = parse_repository_url(
            repository_url, code="repository_url_invalid"
        )
    if (
        expected_repo_name is not None
        and expected_url_repo is not None
        and expected_repo_name.lower() != expected_url_repo.lower()
    ):
        raise AttemptProviderError("run_repository_mismatch")
    caller_expected_repo = expected_repo_name or expected_url_repo

    remote = run_obj.get("repository")
    if remote is not None and not isinstance(remote, Mapping):
        raise AttemptProviderError("repository_invalid")

    nested_full_name: str | None = None
    if isinstance(remote, Mapping) and remote.get("full_name") is not None:
        nested_full_name = _validate_repository_name(
            remote.get("full_name"), code="repository_invalid"
        )

    top_full_name: str | None = None
    if run_obj.get("repository_full_name") is not None:
        top_full_name = _validate_repository_name(
            run_obj.get("repository_full_name"), code="repository_invalid"
        )

    if (
        nested_full_name is not None
        and top_full_name is not None
        and nested_full_name.lower() != top_full_name.lower()
    ):
        raise AttemptProviderError("run_repository_mismatch")
    payload_full_name = nested_full_name or top_full_name

    payload_html_origin: str | None = None
    payload_html_repo: str | None = None
    if isinstance(remote, Mapping) and remote.get("html_url") is not None:
        payload_html_origin, payload_html_repo = parse_repository_url(
            remote.get("html_url"), code="repository_url_invalid"
        )

    if (
        payload_full_name is not None
        and payload_html_repo is not None
        and payload_full_name.lower() != payload_html_repo.lower()
    ):
        raise AttemptProviderError("run_repository_mismatch")

    observed_payload_repo = payload_full_name or payload_html_repo
    if caller_expected_repo is not None:
        if observed_payload_repo is None:
            raise AttemptProviderError("run_repository_mismatch")
        if observed_payload_repo.lower() != caller_expected_repo.lower():
            raise AttemptProviderError("run_repository_mismatch")
    if (
        expected_url_origin is not None
        and payload_html_origin is not None
        and expected_url_origin != payload_html_origin
    ):
        raise AttemptProviderError("repository_host_mismatch")

    expected_attempt: int | None = None
    if run_attempt is not None:
        expected_attempt = _strict_positive_int(
            run_attempt, "run_attempt_invalid", allow_string=allow_string_ids
        )

    membership = validate_attempt_membership(
        run_obj,
        run_id=run_id,
        run_attempt=expected_attempt,
        repository=caller_expected_repo,
        head_sha=head_sha,
        allow_string_ids=allow_string_ids,
        require_payload_run_id=True,
    )
    assert type(membership.run_id) is int
    resolved_run_id = membership.run_id
    resolved_attempt = membership.run_attempt

    raw_run_head = run_obj.get("head_sha")
    if raw_run_head is not None and (
        not isinstance(raw_run_head, str) or not SHA1_RE.fullmatch(raw_run_head.lower())
    ):
        raise AttemptProviderError("run_head_sha_mismatch")
    resolved_head_sha = head_sha if head_sha is not None else membership.head_sha

    jobs_snapshot = validate_attempt_jobs_pages(
        pages,
        run_id=resolved_run_id,
        run_attempt=resolved_attempt,
        head_sha=resolved_head_sha,
        check_job_head_sha_if_present=(head_sha is None),
        max_pages=max_job_pages,
        require_total_count=require_total_count,
        validate_statuses=validate_statuses,
        require_run_fields=require_run_fields,
        require_job_ids=require_job_ids,
        allow_string_ids=True,
    )
    return AttemptSnapshot(
        repository=observed_payload_repo,
        run_id=resolved_run_id,
        run_attempt=resolved_attempt,
        run=run_obj,
        jobs=jobs_snapshot.jobs,
        jobs_snapshot=jobs_snapshot,
        completeness=jobs_snapshot.completeness,
        membership_status=jobs_snapshot.membership_status,
        missing_job_id_indexes=jobs_snapshot.missing_job_id_indexes,
    )


def fetch_attempt_snapshot(
    repository: str,
    run_id: int | str,
    *,
    attempt: int | str | None = None,
    api_get: Callable[[str], Any],
    path_prefix: str | None = None,
    head_sha: str | None = None,
    per_page: int = DEFAULT_JOBS_PAGE_SIZE,
    max_job_pages: int = 100,
    require_total_count: bool = True,
    validate_statuses: bool = True,
    require_run_fields: bool = False,
    require_job_ids: bool = False,
    allow_string_ids: bool = False,
) -> AttemptSnapshot:
    """Fetch exact Attempt metadata and its exact paginated Jobs (F06/X01/#131)."""
    _validate_repository_name(repository, code="repository_invalid")
    resolved_run_id = _strict_positive_int(
        run_id, "run_id_invalid", allow_string=allow_string_ids
    )
    prefix = (
        f"repos/{repository}/"
        if path_prefix is None
        else (
            path_prefix
            if not path_prefix or path_prefix.endswith("/")
            else path_prefix + "/"
        )
    )

    if attempt is None:
        latest = api_get(f"{prefix}actions/runs/{resolved_run_id}")
        if not isinstance(latest, dict):
            raise AttemptProviderError("run_payload_invalid")
        raw_attempt = latest.get("run_attempt")
        if raw_attempt is None:
            raise AttemptProviderError("missing_run_attempt")
        resolved_attempt = _strict_positive_int(
            raw_attempt, "run_attempt_invalid", allow_string=allow_string_ids
        )
    else:
        resolved_attempt = _strict_positive_int(
            attempt, "run_attempt_invalid", allow_string=allow_string_ids
        )

    attempt_path = f"{prefix}actions/runs/{resolved_run_id}/attempts/{resolved_attempt}"
    run_payload = api_get(attempt_path)
    membership = validate_attempt_membership(
        run_payload,
        run_id=resolved_run_id,
        run_attempt=resolved_attempt,
        repository=repository,
        head_sha=head_sha,
        allow_string_ids=allow_string_ids,
    )
    assert isinstance(run_payload, dict)

    jobs_snapshot = fetch_attempt_jobs(
        api_get,
        f"{attempt_path}/jobs",
        run_id=resolved_run_id,
        run_attempt=resolved_attempt,
        head_sha=membership.head_sha if head_sha is None else head_sha,
        check_job_head_sha_if_present=head_sha is None,
        per_page=per_page,
        max_pages=max_job_pages,
        require_total_count=require_total_count,
        validate_statuses=validate_statuses,
        require_run_fields=require_run_fields,
        require_job_ids=require_job_ids,
    )
    return AttemptSnapshot(
        repository=repository,
        run_id=resolved_run_id,
        run_attempt=resolved_attempt,
        run=run_payload,
        jobs=jobs_snapshot.jobs,
        jobs_snapshot=jobs_snapshot,
        completeness=jobs_snapshot.completeness,
        membership_status=jobs_snapshot.membership_status,
        missing_job_id_indexes=jobs_snapshot.missing_job_id_indexes,
    )
