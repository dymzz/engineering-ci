#!/bin/sh

# Shared host environment binding and readiness contract for the engineering-ci
# local entry and Git Hook adapter. This file is sourced; it performs no
# top-level work. It resolves the actual checkout/project/environment, validates
# the selected interpreter, candidate source and required native tools, and
# performs one read-only locked sync check per operation scope. It never creates
# or synchronizes an environment.

_eci_is_windows() {
  case "$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*) return 0 ;;
    *) return 1 ;;
  esac
}

_eci_native_path() {
  if _eci_is_windows && command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$1"
  else
    printf '%s\n' "$1"
  fi
}

_eci_unix_path() {
  if _eci_is_windows && command -v cygpath >/dev/null 2>&1; then
    cygpath -u "$1"
  else
    printf '%s\n' "$1"
  fi
}

_eci_abspath() {
  _eci_input=$1
  if _eci_is_windows; then
    case "$_eci_input" in
      *\\*) _eci_input=$(_eci_unix_path "$_eci_input") ;;
    esac
  fi
  case "$_eci_input" in
    /*|[A-Za-z]:/*|[A-Za-z]:\\*) ;;
    *) _eci_input="$PWD/$_eci_input" ;;
  esac
  if [ -d "$_eci_input" ]; then
    (cd "$_eci_input" 2>/dev/null && pwd -P)
    return $?
  fi
  _eci_dir=$(dirname "$_eci_input")
  _eci_base=$(basename "$_eci_input")
  if _eci_resolved=$(cd "$_eci_dir" 2>/dev/null && pwd -P); then
    printf '%s/%s\n' "$_eci_resolved" "$_eci_base"
  else
    printf '%s\n' "$_eci_input"
  fi
}

_eci_resolve_path_from() {
  _eci_base_dir=$1
  _eci_raw_path=$2
  if _eci_is_windows; then
    case "$_eci_raw_path" in
      *\\*) _eci_raw_path=$(_eci_unix_path "$_eci_raw_path") ;;
    esac
  fi
  case "$_eci_raw_path" in
    /*|[A-Za-z]:/*)
      _eci_abspath "$_eci_raw_path"
      ;;
    *)
      _eci_abspath "$_eci_base_dir/$_eci_raw_path"
      ;;
  esac
}

_eci_discover_project_root() {
  _eci_probe=$(_eci_abspath "$1")
  [ -d "$_eci_probe" ] || return 1
  while true; do
    if [ -f "$_eci_probe/pyproject.toml" ] || _eci_is_declared_checkout "$_eci_probe"; then
      printf '%s\n' "$_eci_probe"
      return 0
    fi
    _eci_parent=$(dirname "$_eci_probe")
    if [ "$_eci_parent" = "$_eci_probe" ]; then
      return 1
    fi
    _eci_probe=$_eci_parent
  done
}

_eci_error() {
  printf 'engineering-ci entry: %s\n' "$*" >&2
}

_eci_warn() {
  printf 'engineering-ci entry: %s\n' "$*" >&2
}

_eci_warn_uv_overrides() {
  _eci_override_scope=$1
  if [ -n "${UV_CACHE_DIR:-}" ] || [ -n "${UV_NO_CACHE:-}" ] || [ -n "${UV_CONFIG_FILE:-}" ] || [ -n "${UV_NO_CONFIG:-}" ] || [ -n "${UV_WORKING_DIR:-}" ]; then
    _eci_warn "ignoring inherited uv cache/config/working-dir overrides for the $_eci_override_scope; use host configuration or maintenance commands"
  fi
}

# -- Existing Hook binding helpers (#170 behavior preserved) -----------------

_resolve_primary_root() {
  common_dir=$1
  is_bare=$(git --git-dir="$common_dir" config --bool --get core.bare </dev/null 2>/dev/null)
  if [ "$is_bare" = "true" ]; then
    return 1
  fi
  configured_wt=$(git --git-dir="$common_dir" config --path --get core.worktree </dev/null 2>/dev/null)
  if [ -n "$configured_wt" ]; then
    case "$configured_wt" in
      /*|[A-Za-z]:/*|[A-Za-z]:\\*)
        printf '%s\n' "$configured_wt"
        ;;
      *)
        (cd "$common_dir" 2>/dev/null && cd "$configured_wt" 2>/dev/null && pwd -P)
        ;;
    esac
    return 0
  fi
  if [ "$(basename "$common_dir")" = ".git" ]; then
    dirname "$common_dir"
    return 0
  fi
  return 1
}

# The checkout declaration lets the bootstrap pin the source root before
# project discovery or Python startup, even if the working manifest is missing.
_eci_is_declared_checkout() {
  if [ -f "$1/.eci-source" ] && [ "$(tr -d '\r' < "$1/.eci-source")" = engineering-ci ]; then
    return 0
  fi
  [ -e "$1/.git" ] || return 1
  _eci_head_declaration=$(
    (
      unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_PREFIX
      unset GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE
      git -C "$1" show HEAD:.eci-source </dev/null 2>/dev/null
    )
  ) || return 1
  [ "$_eci_head_declaration" = engineering-ci ]
}

_eci_source_policy() {
  _eci_entry_dir=${SCRIPT_DIR:-$ECI_WORKTREE_ROOT/scripts}
  _eci_source_helper="$_eci_entry_dir/../src/engineering_ci/git_source.py"
  if [ -f "$_eci_entry_dir/eci-source.py" ]; then
    if [ ! -f "$_eci_source_helper" ] || ! _eci_is_declared_checkout "$_eci_entry_dir/.."; then
      _eci_source_helper="$_eci_entry_dir/eci-source.py"
    fi
  fi
  "$ECI_PYTHON" -I -S -X utf8 "$(_eci_native_path "$_eci_source_helper")" "$@" </dev/null
}

_eci_check_source_contract() {
  _eci_roles=$(_eci_source_policy identity \
    "$(_eci_native_path "$ECI_WORKTREE_ROOT")" "$(_eci_native_path "$ECI_PROJECT_ROOT")") || return 1
  ECI_IS_SOURCE_CHECKOUT=${_eci_roles%% *}
  ECI_IS_SOURCE_PROJECT=${_eci_roles#* }
}

_eci_bind_hook_pythonpath() {
  _eci_filtered_pypath=$(_eci_source_policy hook-pythonpath \
    "$(_eci_native_path "$ECI_SRC_DIR")" "$(_eci_native_path "$ECI_WORKTREE_ROOT")" "${PYTHONPATH:-}") || return 1
  PYTHONPATH="$_eci_filtered_pypath"
  export PYTHONPATH
  return 0
}

_eci_hook_env_failure() {
  _eci_fail_project=$(_eci_native_path "$1")
  _eci_fail_env=$(_eci_native_path "$2")
  _eci_fail_rc=$3
  printf 'engineering-ci hook: uv runtime environment is missing or does not satisfy %s/uv.lock: %s\n' "$_eci_fail_project" "$_eci_fail_env" >&2
  printf 'Note: runtime readiness uses --no-dev; Lefthook (lefthook==2.2.2) comes from --group dev in the prepared environment (inspect via: uv run --locked --no-sync lefthook version).\n' >&2
  _eci_install_opt=""
  if [ "${ECI_IS_SOURCE_PROJECT:-0}" = 1 ]; then
    _eci_install_opt=" --no-install-project"
  fi
  printf 'Prepare or update the shared environment from its managing checkout (preserving compatible superset packages):\n  uv sync --locked%s --inexact --group dev\n' "$_eci_install_opt" >&2
  printf 'To update compatible locked dependencies from another worktree:\n  UV_PROJECT_ENVIRONMENT=%s uv sync --locked --no-install-project --inexact --group dev\n' "$_eci_fail_env" >&2
  printf 'For a branch with incompatible locked dependencies, prepare and select a dedicated environment:\n  UV_PROJECT_ENVIRONMENT=<path> uv sync --locked%s --group dev\n' "$_eci_install_opt" >&2
  exit "$_eci_fail_rc"
}

_eci_clear_uv_overrides() {
  unset UV_CACHE_DIR UV_NO_CACHE UV_CONFIG_FILE UV_NO_CONFIG UV_WORKING_DIR
  unset UV_NO_DEV UV_NO_GROUP UV_PYTHON UV_PYTHON_PREFERENCE UV_NO_SYNC UV_ACTIVE UV_PYTHON_DOWNLOADS
}

_eci_clear_bound_tools() {
  unset ECI_BOUND_PYTHON ECI_BOUND_LEFTHOOK ECI_BOUND_WORKTREE_SH
  unset ECI_BOUND_ENV_SH ECI_BOUND_PROJECT_SH ECI_BOUND_UV_PROJECT ECI_BOUND_UV_ENV ECI_BOUND_HOOK_PREFLIGHT
}

_eci_export_bound_tools() {
  _eci_bind_mode=${1:-verify}
  ECI_BOUND_PYTHON=$(_eci_native_path "$ECI_PYTHON")
  ECI_BOUND_WORKTREE_SH=$(cd "$ECI_WORKTREE_ROOT" 2>/dev/null && pwd -P)
  export ECI_BOUND_PYTHON ECI_BOUND_WORKTREE_SH
  if [ -n "${ECI_LEFTHOOK_BIN:-}" ]; then
    ECI_BOUND_LEFTHOOK=$(_eci_native_path "$ECI_LEFTHOOK_BIN")
    export ECI_BOUND_LEFTHOOK
  else
    unset ECI_BOUND_LEFTHOOK
  fi
  if [ "$_eci_bind_mode" = hook ]; then
    ECI_BOUND_ENV_SH=$(_eci_abspath "$ECI_ENV_DIR")
    ECI_BOUND_PROJECT_SH=$(_eci_abspath "$ECI_PROJECT_ROOT")
    ECI_BOUND_UV_PROJECT=${UV_PROJECT:-}
    ECI_BOUND_UV_ENV=${UV_PROJECT_ENVIRONMENT:-}
    ECI_BOUND_HOOK_PREFLIGHT=1
    export ECI_BOUND_ENV_SH ECI_BOUND_PROJECT_SH ECI_BOUND_UV_PROJECT ECI_BOUND_UV_ENV ECI_BOUND_HOOK_PREFLIGHT
  else
    unset ECI_BOUND_ENV_SH ECI_BOUND_PROJECT_SH ECI_BOUND_UV_PROJECT ECI_BOUND_UV_ENV ECI_BOUND_HOOK_PREFLIGHT
  fi
}

# Hook bootstrap shares project/environment discovery, interpreter validation,
# source-environment composition, candidate source binding, persistent cache,
# runtime readiness, and exact Lefthook verification with the normal entry once
# per Hook invocation, then exports the bound interpreter and Lefthook
# executables for direct reuse.
_configure_worktree_uv_env() {
  _eci_clear_bound_tools
  _eci_warn_uv_overrides "Hook entry"
  eci_entry_resolve hook || exit $?

  _eci_native_project=$(_eci_native_path "$ECI_PROJECT_ROOT")
  _eci_native_env=$(_eci_native_path "$ECI_ENV_DIR")
  ECI_IS_SOURCE_PROJECT=$ECI_IS_SOURCE_CHECKOUT
  if [ "$ECI_PROJECT_ROOT" != "$ECI_WORKTREE_ROOT" ]; then
    ECI_IS_SOURCE_PROJECT=0
    if _eci_is_declared_checkout "$ECI_PROJECT_ROOT"; then
      ECI_IS_SOURCE_PROJECT=1
    fi
  fi
  _eci_has_lock=0
  if [ -f "$ECI_PROJECT_ROOT/pyproject.toml" ] && [ -f "$ECI_PROJECT_ROOT/uv.lock" ]; then
    _eci_has_lock=1
  fi

  if [ "$ECI_IS_SOURCE_PROJECT" = 1 ] && [ "$_eci_has_lock" != 1 ]; then
    _eci_error "project metadata (pyproject.toml and uv.lock) is missing under $ECI_PROJECT_ROOT"
    exit 1
  fi

  _hook_python=""
  if [ -n "$ECI_ENV_DIR" ] && [ -d "$ECI_ENV_DIR" ]; then
    _hook_python=$(_eci_find_env_python "$ECI_ENV_DIR" || true)
  fi
  if [ -z "$_hook_python" ]; then
    if [ "$_eci_has_lock" = 1 ]; then
      _eci_hook_env_failure "$ECI_PROJECT_ROOT" "$ECI_ENV_DIR" 1
    fi
    _eci_error "selected Hook environment is missing or has no Python interpreter: $ECI_ENV_DIR"
    exit 1
  fi

  # 1. Validate the selected interpreter prefix and any explicit .python-version pin.
  _eci_validate_interpreter || exit $?
  _eci_check_source_contract || exit $?
  if [ "$ECI_IS_SOURCE_CHECKOUT" = 1 ] && [ "$ECI_HOOK_AMBIGUOUS_DEFAULT" = 1 ]; then
    _eci_error "cannot resolve the primary checkout for linked worktree $ECI_WORKTREE_ROOT; set UV_PROJECT_ENVIRONMENT explicitly"
    exit 2
  fi

  if [ "$ECI_IS_SOURCE_PROJECT" = 1 ] && [ "$_eci_has_lock" != 1 ]; then
    _eci_error "project metadata (pyproject.toml and uv.lock) is missing under $ECI_PROJECT_ROOT"
    exit 1
  fi

  # 2. Enforce shared source-environment composition and actual candidate module
  #    binding once per Hook entry (before uv checks and Lefthook) whenever this
  #    Hook runs in or targets an ECI source checkout.
  if [ "$ECI_IS_SOURCE_CHECKOUT" = 1 ] || [ "$ECI_IS_SOURCE_PROJECT" = 1 ]; then
    _eci_check_source_env_composition "$ECI_ENV_DIR" "$ECI_PYTHON" || exit $?
  fi
  if [ "${ECI_IS_SOURCE_CHECKOUT:-0}" = 1 ]; then
    _eci_validate_candidate_source || exit $?
  fi

  # 3. For locked projects, enforce the shared persistent cache contract,
  #    read-only runtime readiness (`--no-dev`), and exact locked Lefthook
  #    executable/metadata/version inside the selected environment.
  ECI_LEFTHOOK_BIN=""
  if [ "$_eci_has_lock" = 1 ]; then
    _eci_require_persistent_cache || exit $?
    _eci_sync_check hook || exit $?
    _eci_require_lefthook || exit $?
  else
    if ! ECI_LEFTHOOK_BIN=$(_eci_find_env_tool lefthook); then
      _eci_error "lefthook is not available in $(eci_entry_bin_dir); the selected environment is not ready"
      exit 1
    fi
  fi

  # 4. Export effective uv scope first, then snapshot the validated Hook binding
  #    so internal Hook jobs reuse the exact preflight without re-running `uv`
  #    while explicit environment/project switches always re-bind.
  if [ "${ECI_HOOK_EXPORT_PROJECT:-0}" = 1 ]; then
    UV_PROJECT="$_eci_native_project"
    export UV_PROJECT
  fi
  if [ "${ECI_HOOK_EXPORT_ENV:-0}" = 1 ]; then
    UV_PROJECT_ENVIRONMENT="$_eci_native_env"
    export UV_PROJECT_ENVIRONMENT
  fi
  _eci_export_bound_tools hook
  _eci_clear_uv_overrides

  # 5. Independently bind candidate ECI source whenever executing inside an ECI
  #    checkout, stripping any stale ECI checkout roots from inherited PYTHONPATH.
  if [ "${ECI_IS_SOURCE_CHECKOUT:-0}" = 1 ]; then
    _eci_bind_hook_pythonpath || exit $?
  fi
}

# -- Shared project & environment resolution (normal entry and Git Hooks) ----

eci_entry_resolve() {
  eci_mode=${1:-normal}
  eci_explicit_env=${2:-}
  _eci_worktree=$(git rev-parse --path-format=absolute --show-toplevel </dev/null 2>/dev/null) || {
    _eci_error "not inside a Git checkout"
    return 2
  }
  _eci_git_dir=$(git rev-parse --path-format=absolute --git-dir </dev/null 2>/dev/null) || {
    _eci_error "cannot resolve the Git directory"
    return 2
  }
  _eci_common_dir=$(git rev-parse --path-format=absolute --git-common-dir </dev/null 2>/dev/null) || {
    _eci_error "cannot resolve the Git common directory"
    return 2
  }
  ECI_WORKTREE_ROOT=$_eci_worktree
  ECI_SRC_DIR="$ECI_WORKTREE_ROOT/src"
  ECI_IS_SOURCE_CHECKOUT=0
  if _eci_is_declared_checkout "$ECI_WORKTREE_ROOT"; then
    ECI_IS_SOURCE_CHECKOUT=1
  fi

  ECI_PROJECT_ROOT=$ECI_WORKTREE_ROOT
  ECI_PRIMARY_ROOT=""
  ECI_ENV_DIR=""
  ECI_PYTHON=""
  ECI_LEFTHOOK_BIN=""
  ECI_HOOK_EXPORT_PROJECT=0
  ECI_HOOK_EXPORT_ENV=0
  ECI_HOOK_AMBIGUOUS_DEFAULT=0

  if [ "$_eci_git_dir" != "$_eci_common_dir" ]; then
    ECI_PRIMARY_ROOT=$(_resolve_primary_root "$_eci_common_dir" 2>/dev/null || true)
  else
    ECI_PRIMARY_ROOT=$ECI_WORKTREE_ROOT
  fi

  if [ "$eci_mode" = hook ]; then
    if [ -n "${UV_PROJECT:-}" ]; then
      _eci_req_project=$(_eci_abspath "$UV_PROJECT")
      if [ ! -d "$_eci_req_project" ]; then
        _eci_error "explicit UV_PROJECT directory does not exist: $UV_PROJECT"
        return 1
      fi
      if _eci_found_project=$(_eci_discover_project_root "$_eci_req_project"); then
        ECI_PROJECT_ROOT=$_eci_found_project
      else
        _eci_error "explicit UV_PROJECT does not resolve to a uv project with pyproject.toml: $UV_PROJECT"
        return 1
      fi
      ECI_HOOK_EXPORT_PROJECT=1
    elif [ "$ECI_IS_SOURCE_CHECKOUT" = 1 ]; then
      ECI_PROJECT_ROOT=$ECI_WORKTREE_ROOT
    elif _eci_found_project=$(_eci_discover_project_root "$ECI_WORKTREE_ROOT"); then
      ECI_PROJECT_ROOT=$_eci_found_project
    fi

    if [ -n "$eci_explicit_env" ]; then
      ECI_ENV_DIR=$(_eci_resolve_path_from "$ECI_PROJECT_ROOT" "$eci_explicit_env")
      ECI_HOOK_EXPORT_ENV=1
    elif [ -n "${UV_PROJECT_ENVIRONMENT:-}" ]; then
      ECI_ENV_DIR=$(_eci_resolve_path_from "$ECI_PROJECT_ROOT" "$UV_PROJECT_ENVIRONMENT")
      ECI_HOOK_EXPORT_ENV=1
    elif [ -n "${UV_PROJECT:-}" ]; then
      ECI_ENV_DIR="$ECI_PROJECT_ROOT/.venv"
      ECI_HOOK_EXPORT_ENV=0
    elif [ "$_eci_git_dir" != "$_eci_common_dir" ]; then
      if [ -n "$ECI_PRIMARY_ROOT" ]; then
        ECI_ENV_DIR="$ECI_PRIMARY_ROOT/.venv"
        ECI_HOOK_EXPORT_ENV=1
      elif [ "$ECI_IS_SOURCE_CHECKOUT" = 1 ]; then
        _eci_error "cannot resolve the primary checkout for linked worktree $ECI_WORKTREE_ROOT; set UV_PROJECT_ENVIRONMENT explicitly"
        return 2
      else
        ECI_ENV_DIR="$ECI_PROJECT_ROOT/.venv"
        ECI_HOOK_EXPORT_ENV=0
        ECI_HOOK_AMBIGUOUS_DEFAULT=1
      fi
    else
      ECI_ENV_DIR="$ECI_PROJECT_ROOT/.venv"
      ECI_HOOK_EXPORT_ENV=0
    fi
    return 0
  fi

  if [ -n "$eci_explicit_env" ]; then
    ECI_ENV_DIR=$(_eci_abspath "$eci_explicit_env")
  elif [ "$_eci_git_dir" != "$_eci_common_dir" ]; then
    if [ -z "$ECI_PRIMARY_ROOT" ]; then
      _eci_error "cannot resolve the primary checkout for linked worktree $ECI_WORKTREE_ROOT"
      return 2
    fi
    ECI_ENV_DIR="$ECI_PRIMARY_ROOT/.venv"
  else
    ECI_ENV_DIR="$ECI_WORKTREE_ROOT/.venv"
  fi
  return 0
}

_eci_find_env_python() {
  _eci_py_root=$1
  for candidate in "$_eci_py_root/Scripts/python.exe" "$_eci_py_root/bin/python"; do
    if [ -f "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

_eci_check_source_env_composition() {
  _eci_comp_env=$1
  _eci_comp_python=$2
  _eci_comp_output=$(PYTHONPATH='' "$_eci_comp_python" -P -c '
import importlib.metadata as metadata
import importlib.util
import pathlib
import re
import sys
import sysconfig


def norm(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).casefold()


prefix = pathlib.Path(sys.prefix).resolve()
sites = {
    path
    for key in ("purelib", "platlib")
    if (path := pathlib.Path(sysconfig.get_path(key)).resolve()).is_relative_to(prefix)
}
dist = next(
    (
        item
        for item in (metadata.distributions(path=sorted(sites)) if sites else ())
        if norm(item.metadata.get("Name") or item.name or "") == "engineering-ci"
    ),
    None,
)
existing = importlib.util.find_spec("engineering_ci")
if existing is not None:
    print(f"the selected environment already binds engineering_ci: {existing.origin}")
    if dist is not None:
        dist_name = dist.metadata.get("Name") or dist.name
        dist_root = dist.locate_file("").resolve()
        print(f"installed distribution: {dist_name} {dist.version} ({dist_root})")
    print("  uv pip uninstall --python \"" + sys.executable + "\" engineering-ci")
    print("If an obsolete editable .pth or startup file remains, remove it without uninstalling shared dependencies.")
    print("Then prepare dependencies with uv sync --locked --no-install-project --inexact --group dev.")
    raise SystemExit(3)
if dist is not None:
    location = dist.locate_file("").resolve()
    print(f"the selected environment still has engineering-ci installed ({dist.version}) at {prefix}: {location}")
    print("  uv pip uninstall --python \"" + sys.executable + "\" engineering-ci")
    print("Then prepare dependencies with uv sync --locked --no-install-project --inexact --group dev.")
    raise SystemExit(4)
' </dev/null 2>&1) || {
    _eci_error "incompatible source-development environment composition: $_eci_comp_env"
    printf '%s\n' "$_eci_comp_output" >&2
    return 1
  }
  return 0
}

eci_entry_python() {
  _eci_find_env_python "$ECI_ENV_DIR"
}

eci_entry_bin_dir() {
  if [ -d "$ECI_ENV_DIR/Scripts" ]; then
    printf '%s\n' "$ECI_ENV_DIR/Scripts"
  else
    printf '%s\n' "$ECI_ENV_DIR/bin"
  fi
}

_eci_lock_version() {
  "$ECI_PYTHON" -I -S -c '
import sys
import tomllib

try:
    with open(sys.argv[1], "rb") as lock:
        packages = tomllib.load(lock).get("package")
except (FileNotFoundError, tomllib.TOMLDecodeError):
    raise SystemExit(2)

if not isinstance(packages, list):
    raise SystemExit(1)
versions = {
    package["version"]
    for package in packages
    if isinstance(package, dict)
    and package.get("name") == sys.argv[2]
    and isinstance(package.get("version"), str)
}
if len(versions) != 1:
    raise SystemExit(1)
print(versions.pop())
' "$(_eci_native_path "$1")" "$2" </dev/null
}

_eci_find_env_tool() {
  _eci_find_bin=$(eci_entry_bin_dir)
  for _eci_candidate in "$_eci_find_bin/$1.exe" "$_eci_find_bin/$1"; do
    if [ -f "$_eci_candidate" ]; then
      printf '%s\n' "$_eci_candidate"
      return 0
    fi
  done
  return 1
}

_eci_require_metadata_distribution() {
  _eci_dist_name=$1
  _eci_lock_name=$2
  _eci_dist_result=$(PYTHONPATH='' "$ECI_PYTHON" -P -c '
import importlib.metadata as metadata
import pathlib
import re
import sys


def norm(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).casefold()


target = norm(sys.argv[1])
distribution = next(
    (
        item
        for item in metadata.distributions()
        if norm(item.metadata.get("Name") or item.name or "") == target
    ),
    None,
)
if distribution is None:
    print(f"ERROR No package metadata was found for {sys.argv[1]}")
    raise SystemExit(2)
root = pathlib.Path(sys.argv[2]).resolve()
location = distribution.locate_file("").resolve()
if not (location == root or location.is_relative_to(root)):
    print(f"ERROR {sys.argv[1]} is installed outside {root}: {location}")
    raise SystemExit(3)
print(distribution.version)
' "$_eci_dist_name" "$(_eci_native_path "$ECI_ENV_DIR")" </dev/null 2>&1) || {
    _eci_error "$_eci_dist_name is not installed from $ECI_ENV_DIR: $_eci_dist_result"
    return 1
  }
  _eci_pin_file=uv.lock
  _eci_lock_status=0
  _eci_expected_version=$(_eci_lock_version "$ECI_PROJECT_ROOT/uv.lock" "$_eci_lock_name") || _eci_lock_status=$?
  if [ "$_eci_lock_status" = 2 ] && [ "${3:-}" = verify ]; then
    # A missing or malformed lock is diagnosed by the native metadata job.
    # Its host tool can still be checked against an exact manifest pin.
    _eci_expected_version=$("$ECI_PYTHON" -I -S -c '
import re
import sys
import tomllib

with open(sys.argv[1], "rb") as manifest:
    dev = tomllib.load(manifest).get("dependency-groups", {}).get("dev", [])
pattern = re.compile(r"lefthook\s*==\s*([\w.+!-]+)", re.IGNORECASE)
pins = set()
for requirement in dev:
    if isinstance(requirement, str) and (match := pattern.fullmatch(requirement.strip())):
        pins.add(match.group(1))
if len(pins) == 1:
    print(pins.pop())
' "$(_eci_native_path "$ECI_PROJECT_ROOT/pyproject.toml")") || return 1
    if [ -n "$_eci_expected_version" ]; then _eci_pin_file=pyproject.toml; fi
  fi
  if [ -z "$_eci_expected_version" ]; then
    _eci_error "cannot read the locked $_eci_lock_name version from $ECI_PROJECT_ROOT/uv.lock"
    return 1
  fi
  if [ "$_eci_dist_result" != "$_eci_expected_version" ]; then
    _eci_error "$_eci_dist_name distribution version mismatch: environment has $_eci_dist_result, $_eci_pin_file requires $_eci_expected_version"
    return 1
  fi
  return 0
}

_eci_require_distribution_tool() {
  _eci_dist_name=$1
  _eci_lock_name=$2
  _eci_bin_name=$3
  _eci_version_cmd=$4
  _eci_bin=$(eci_entry_bin_dir)
  if ! _eci_tool=$(_eci_find_env_tool "$_eci_bin_name"); then
    _eci_error "$_eci_bin_name is not available in $_eci_bin; the selected environment is not ready"
    return 1
  fi
  _eci_require_metadata_distribution "$_eci_dist_name" "$_eci_lock_name" "${5:-}" || return 1
  _eci_version_output=$(PYTHONPATH='' "$_eci_tool" "$_eci_version_cmd" </dev/null 2>&1) || {
    _eci_error "$_eci_bin_name version check failed for $_eci_tool"
    return 1
  }
  _eci_actual_version=$(printf '%s\n' "$_eci_version_output" | tr -d '\r' | awk 'NF { value=$NF } END { print value }')
  if [ "$_eci_actual_version" != "$_eci_expected_version" ]; then
    _eci_error "$_eci_bin_name version mismatch: $_eci_tool reports $_eci_actual_version, $_eci_pin_file requires $_eci_expected_version"
    return 1
  fi
  ECI_TOOL_BIN=$_eci_tool
  return 0
}

_eci_require_ruff() {
  # shellcheck disable=SC2034
  _eci_require_distribution_tool ruff ruff ruff --version && ECI_RUFF_BIN=$ECI_TOOL_BIN
}

_eci_require_lefthook() {
  # shellcheck disable=SC2034
  _eci_require_distribution_tool lefthook lefthook lefthook version "${1:-}" && ECI_LEFTHOOK_BIN=$ECI_TOOL_BIN
}

_eci_require_dagger() {
  if ! command -v dagger >/dev/null 2>&1; then
    _eci_error "dagger is not available on PATH; full verify requires the native Dagger engine entry"
    return 1
  fi
  return 0
}

_eci_validate_interpreter() {
  if [ -z "$ECI_ENV_DIR" ]; then
    _eci_error "no environment selected for $ECI_WORKTREE_ROOT"
    return 1
  fi
  if [ ! -d "$ECI_ENV_DIR" ]; then
    _eci_error "environment is missing: $ECI_ENV_DIR"
    _eci_maintenance_hint
    return 1
  fi
  if ! ECI_PYTHON=$(eci_entry_python); then
    _eci_error "no Python interpreter found in $ECI_ENV_DIR"
    _eci_maintenance_hint
    return 1
  fi
  _eci_prefix_check=$(PYTHONPATH='' "$ECI_PYTHON" -P -c '
import pathlib
import sys

actual = pathlib.Path(sys.prefix).resolve()
expected = pathlib.Path(sys.argv[1]).resolve()
if actual != expected:
    print(f"selected interpreter uses sys.prefix {sys.prefix} ({actual}), not {sys.argv[1]} ({expected})")
    raise SystemExit(2)
' "$(_eci_native_path "$ECI_ENV_DIR")" </dev/null 2>&1) || {
    if [ -n "$_eci_prefix_check" ]; then
      _eci_error "$_eci_prefix_check"
    else
      _eci_error "cannot start the selected interpreter: $ECI_PYTHON"
    fi
    _eci_maintenance_hint
    return 1
  }

  _eci_expected_python=""
  if [ -f "$ECI_PROJECT_ROOT/.python-version" ]; then
    _eci_expected_python=$(head -n 1 "$ECI_PROJECT_ROOT/.python-version" | tr -d '\r' | awk -F. '/^[0-9]+\.[0-9]+/ { print $1"."$2 }')
  fi
  if [ -n "$_eci_expected_python" ]; then
    _eci_actual_python=$(PYTHONPATH='' "$ECI_PYTHON" -P -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
    if [ "$_eci_actual_python" != "$_eci_expected_python" ]; then
      _eci_error "interpreter version mismatch: environment has $_eci_actual_python, project requires $_eci_expected_python"
      _eci_maintenance_hint
      return 1
    fi
  fi

  return 0
}

_eci_validate_candidate_source() {
  _eci_native_pkg=$(_eci_native_path "$ECI_SRC_DIR/engineering_ci")
  _eci_import_result=$(PYTHONPATH='' "$ECI_PYTHON" -P -c '
import importlib.util
import pathlib
import sys

expected = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(expected.parent))
for mod_name, rel_file in (
    ("engineering_ci", "__init__.py"),
    ("engineering_ci.cli", "cli/__init__.py"),
):
    spec = importlib.util.find_spec(mod_name)
    if spec is None or not spec.origin:
        print(f"MISSING {mod_name}")
        raise SystemExit(2)
    actual = pathlib.Path(spec.origin).resolve()
    if actual != expected / rel_file:
        print(f"MISMATCH {mod_name} {actual}")
        raise SystemExit(3)
import engineering_ci

actual_root = pathlib.Path(engineering_ci.__file__).resolve()
print("OK" if actual_root == expected / "__init__.py" else f"MISMATCH {actual_root}")
' "$_eci_native_pkg" </dev/null 2>&1) || {
    _eci_error "candidate source binding failed: $ECI_SRC_DIR"
    printf '%s\n' "$_eci_import_result" >&2
    return 1
  }
  if [ "$_eci_import_result" != "OK" ]; then
    _eci_error "candidate source binding points elsewhere: $_eci_import_result"
    return 1
  fi
  return 0
}

_eci_validate_environment() {
  case "$1" in
    runtime|source|verify)
      _eci_check_source_env_composition "$ECI_ENV_DIR" "$ECI_PYTHON" || return 1
      ;;
  esac
  _eci_validate_candidate_source || return 1
  return 0
}

_eci_require_persistent_cache() {
  _eci_native_project=$(_eci_native_path "$ECI_PROJECT_ROOT")
  # shellcheck disable=SC2030
  _eci_cache_first=$(
    (
      unset UV_CACHE_DIR UV_NO_CACHE UV_CONFIG_FILE UV_NO_CONFIG UV_WORKING_DIR
      uv cache dir --project "$_eci_native_project" --directory "$_eci_native_project" </dev/null
    ) 2>&1
  ) || {
    _eci_error "cannot resolve the effective uv cache for $ECI_PROJECT_ROOT: $_eci_cache_first"
    _eci_maintenance_hint
    return 1
  }
  _eci_cache_second=$(
    (
      unset UV_CACHE_DIR UV_NO_CACHE UV_CONFIG_FILE UV_NO_CONFIG UV_WORKING_DIR
      uv cache dir --project "$_eci_native_project" --directory "$_eci_native_project" </dev/null
    ) 2>&1
  ) || {
    _eci_error "cannot recheck the effective uv cache for $ECI_PROJECT_ROOT: $_eci_cache_second"
    _eci_maintenance_hint
    return 1
  }
  if [ "$_eci_cache_first" != "$_eci_cache_second" ]; then
    _eci_error "effective uv configuration disables or randomizes the cache (no stable cache directory); the normal entry requires a persistent host cache"
    _eci_error "first cache: $_eci_cache_first"
    _eci_error "second cache: $_eci_cache_second"
    _eci_maintenance_hint
    return 1
  fi
  return 0
}

_eci_sync_check() {
  _eci_scope=$1
  if [ ! -f "$ECI_PROJECT_ROOT/pyproject.toml" ] || [ ! -f "$ECI_PROJECT_ROOT/uv.lock" ]; then
    _eci_error "project metadata is missing under $ECI_PROJECT_ROOT"
    return 1
  fi
  if ! command -v uv >/dev/null 2>&1; then
    _eci_error "uv is not available on PATH"
    return 1
  fi
  _eci_group_args="--no-dev"
  _eci_native_env=$(_eci_native_path "$ECI_ENV_DIR")
  _eci_native_project=$(_eci_native_path "$ECI_PROJECT_ROOT")
  _eci_native_python=$(_eci_native_path "$ECI_PYTHON")
  # shellcheck disable=SC2030
  # The group choice is one of two fixed flags; intentional word splitting.
  # shellcheck disable=SC2086
  _eci_check_output=$(
    (
      unset UV_CACHE_DIR UV_NO_CACHE UV_CONFIG_FILE UV_NO_CONFIG UV_WORKING_DIR
      unset UV_NO_DEV UV_NO_GROUP UV_PYTHON UV_PYTHON_PREFERENCE UV_NO_SYNC UV_ACTIVE
      UV_PROJECT_ENVIRONMENT="$_eci_native_env" UV_PROJECT="$_eci_native_project" \
        UV_PYTHON_DOWNLOADS=never \
        uv sync --project "$_eci_native_project" --directory "$_eci_native_project" --python "$_eci_native_python" --no-python-downloads --locked --check --no-install-project --inexact --offline $_eci_group_args </dev/null
    ) 2>&1
  )
  _eci_check_rc=$?
  if [ "$_eci_check_rc" -ne 0 ]; then
    printf '%s\n' "$_eci_check_output" >&2
    if [ "$_eci_scope" = hook ]; then
      _eci_hook_env_failure "$ECI_PROJECT_ROOT" "$ECI_ENV_DIR" "$_eci_check_rc"
    fi
    _eci_error "locked environment readiness failed for $ECI_ENV_DIR (project: $ECI_PROJECT_ROOT)"
    _eci_maintenance_hint
    return "$_eci_check_rc"
  fi
  return 0
}

_eci_maintenance_hint() {
  _eci_hint_env=${ECI_ENV_DIR:-<environment>}
  printf 'Target environment: %s\n' "$_eci_hint_env" >&2
  printf 'Project: %s\n' "${ECI_PROJECT_ROOT:-$ECI_WORKTREE_ROOT}" >&2
  printf 'Prepare/update the shared dependencies from the managing checkout:\n  uv sync --locked --no-install-project --inexact --group dev\n' >&2
  printf 'Update compatible locked dependencies from another worktree:\n  UV_PROJECT_ENVIRONMENT=%s uv sync --locked --no-install-project --inexact --group dev\n' "$_eci_hint_env" >&2
  printf 'For incompatible locked dependencies, prepare a dedicated environment and pass it with --environment:\n  UV_PROJECT_ENVIRONMENT=<path> uv sync --locked --no-install-project --group dev\n' >&2
}

eci_entry_validate() {
  _eci_scope=$1
  _eci_validate_interpreter || return 1
  _eci_check_source_contract || return 1
  if [ "$ECI_IS_SOURCE_CHECKOUT" != 1 ]; then
    _eci_error "not an engineering-ci checkout: $ECI_WORKTREE_ROOT"
    return 2
  fi
  case "$_eci_scope" in
    ruff)
      _eci_require_ruff || return 1
      return 0
      ;;
    pytest-diagnostic)
      return 0
      ;;
  esac
  _eci_validate_environment "$_eci_scope" || return 1
  case "$_eci_scope" in
    diagnostic|source)
      return 0
      ;;
    verify)
      _eci_require_lefthook verify || return 1
      _eci_require_dagger
      return $?
      ;;
  esac
  _eci_require_persistent_cache || return 1
  _eci_sync_check "$_eci_scope" || return $?
  return 0
}

eci_entry_export() {
  _eci_scope=$1
  _eci_native_env=$(_eci_native_path "$ECI_ENV_DIR")
  _eci_native_project=$(_eci_native_path "$ECI_PROJECT_ROOT")
  case "$_eci_scope" in
    verify)
      _eci_export_bound_tools verify
      ;;
    *)
      _eci_clear_bound_tools
      ;;
  esac
  # shellcheck disable=SC2031
  export UV_PROJECT_ENVIRONMENT="$_eci_native_env"
  # shellcheck disable=SC2031
  export UV_PROJECT="$_eci_native_project"
  case "$_eci_scope" in
    pytest|pytest-diagnostic|ruff)
      unset PYTHONPATH
      ;;
    *)
      _eci_native_src=$(_eci_native_path "$ECI_SRC_DIR")
      export PYTHONPATH="$_eci_native_src"
      ;;
  esac
  export VIRTUAL_ENV="$_eci_native_env"
  _eci_bin=$(eci_entry_bin_dir)
  if _eci_is_windows && command -v cygpath >/dev/null 2>&1; then
    _eci_bin=$(_eci_unix_path "$_eci_bin")
  fi
  # Shell PATH uses colons under POSIX and MSYS. MSYS converts it for native children.
  export PATH="$_eci_bin:$PATH"
  _eci_clear_uv_overrides
}
