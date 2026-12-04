#!/bin/sh

# Thin local engineering-ci entry. It resolves and validates the host
# environment before any operation, then delegates to the bound interpreter or
# native tool. It never creates or synchronizes an environment.

SCRIPT_DIR=$(dirname -- "$0")
SCRIPT_DIR=$(cd -- "$SCRIPT_DIR" && pwd -P)
# shellcheck disable=SC1091
. "$SCRIPT_DIR/eci-env.sh"

usage() {
  cat <<'EOF'
Usage: engineering-ci.sh [--environment <path>] <operation> [arguments...]

Operations:
  verify [arguments...]   run engineering-ci verify through the bound environment
  cli <arguments...>      run the engineering-ci CLI through the bound environment
  pytest [arguments...]   run pytest through the bound environment
  ruff [arguments...]     run ruff through the bound environment

The default environment is the primary managing checkout's .venv for a linked
worktree, or the current checkout's .venv in the primary checkout. Pass
--environment to select an explicitly prepared environment. No environment is
created or synchronized by this entry; readiness failures stop before the
operation and print the maintenance commands.
EOF
}

environment=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --environment)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        printf 'engineering-ci entry: --environment requires a path\n' >&2
        exit 2
      fi
      environment=$2
      shift 2
      ;;
    --environment=*)
      environment=${1#*=}
      if [ -z "$environment" ]; then
        printf 'engineering-ci entry: --environment requires a path\n' >&2
        exit 2
      fi
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      break
      ;;
    -*)
      printf 'engineering-ci entry: unknown option %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
    *)
      break
      ;;
  esac
done

if [ "$#" -lt 1 ]; then
  usage >&2
  exit 2
fi

operation=$1
shift

if [ "$operation" = verify ]; then
  operation=cli
  set -- verify "$@"
fi

case "$operation" in
  cli)
    case "${1:-}" in
      ''|-h|--help|version) scope=diagnostic ;;
      ci-applicability|sources|hygiene|policy|release|download) scope=source ;;
      dagger-telemetry)
        case "${2:-}" in
          capabilities|correlate|verify-a1|a1-scope) scope=source ;;
          *) scope=runtime ;;
        esac
        ;;
      select)
        scope=source
        for argument in "$@"; do
          # argparse also accepts --ru as the unambiguous form of --run.
          case "$argument" in
            --) break ;;
            --run|--ru) scope=runtime; break ;;
          esac
        done
        ;;
      verify)
        case "${2:-}" in
          report) scope=diagnostic ;;
          *) scope=verify ;;
        esac
        ;;
      *) scope=runtime ;;
    esac
    for argument in "$@"; do
      case "$argument" in
        --) break ;;
        -h|--help) scope=diagnostic; break ;;
      esac
    done
    ;;
  pytest)
    scope=pytest
    for argument in "$@"; do
      case "$argument" in
        --) break ;;
        --version|-h|--help) scope=pytest-diagnostic; break ;;
      esac
    done
    ;;
  ruff)
    scope=ruff
    ;;
  *)
    printf 'engineering-ci entry: unknown operation %s\n' "$operation" >&2
    usage >&2
    exit 2
    ;;
esac

_eci_warn_uv_overrides "normal entry"

eci_entry_resolve normal "$environment" || exit $?
eci_entry_validate "$scope" || exit $?
# Preserve inherited consumer inputs before stripping interpreter startup paths.
pytest_pythonpath=${PYTHONPATH-}
eci_entry_export "$scope"

case "$operation" in
  cli)
    case "${1:-}" in
      select|execute) export ECI_PYTEST_SESSION_PYTHONPATH="$pytest_pythonpath" ;;
    esac
    exec "$ECI_PYTHON" -P -m engineering_ci.cli "$@"
    ;;
  pytest)
    launcher=$(_eci_native_path "$SCRIPT_DIR/../src/engineering_ci/pytest_tool.py")
    source_dir=$(_eci_native_path "$ECI_SRC_DIR")
    checkout=""
    if [ "$scope" != pytest-diagnostic ]; then
      checkout=$(_eci_native_path "$ECI_PROJECT_ROOT")
    fi
    lock_path=$(_eci_native_path "$ECI_PROJECT_ROOT/uv.lock")
    ECI_PYTEST_SESSION_PYTHONPATH=$pytest_pythonpath \
      exec "$ECI_PYTHON" -X utf8 -P "$launcher" "$source_dir" "$lock_path" "" "$checkout" "$@"
    ;;
  ruff)
    exec "$ECI_RUFF_BIN" "$@"
    ;;
esac
