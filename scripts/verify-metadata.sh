#!/bin/sh

# The module's own locked installation can fail before Dagger selects either
# Check. Retain that exit and expose the candidate's metadata in the same Job.
if dagger check --engineering-ci --check=version --check=lock; then
  exit 0
else
  dagger_status=$?
fi
printf 'metadata: Dagger exited %s; running independent candidate diagnostics\n' "$dagger_status" >&2

SCRIPT_DIR=$(dirname -- "$0")
SCRIPT_DIR=$(cd -- "$SCRIPT_DIR" && pwd -P)
# shellcheck disable=SC1091
. "$SCRIPT_DIR/eci-env.sh"
(
  eci_entry_resolve normal "${UV_PROJECT_ENVIRONMENT:-}" &&
    eci_entry_validate diagnostic &&
    eci_entry_export diagnostic &&
    "$ECI_PYTHON" -P -m engineering_ci.cli version check
)

# These are read-only diagnostics. Honor each project's effective cache
# configuration and let the original Dagger result decide the Job exit.
_eci_clear_uv_overrides
if ! command -v uv >/dev/null 2>&1; then
  printf 'metadata: host uv unavailable for independent lock diagnostics\n' >&2
  exit "$dagger_status"
fi
for project in "$SCRIPT_DIR/.." "$SCRIPT_DIR/../.dagger"; do
  ECI_PROJECT_ROOT=$(cd -- "$project" && pwd -P) || continue
  if _eci_require_persistent_cache; then
    native_project=$(_eci_native_path "$ECI_PROJECT_ROOT")
    printf 'metadata: uv lock --check in %s\n' "$native_project" >&2
    uv lock --project "$native_project" --directory "$native_project" --check --offline --no-python-downloads
  fi
done
exit "$dagger_status"
