#!/bin/sh

# Direct execution bridge for lefthook.yml Hook jobs.
# Reuses the interpreter and Lefthook executables bound once by
# lefthook-arguments.sh so internal capture/prepare/skip/run/reconcile/consume
# jobs never re-invoke `uv run` and Windows Lefthook v2.2.2 cannot strip quotes
# around spaced executable paths. When a hook is invoked directly without
# lefthook-arguments.sh, runs the same single preflight once for this checkout.

tool=${1:-}
if [ -z "$tool" ]; then
  printf 'engineering-ci hook: missing bound tool name (expected python or lefthook)\n' >&2
  exit 2
fi
shift

_eci_has_valid_hook_binding() {
  [ "${ECI_BOUND_HOOK_PREFLIGHT:-}" = 1 ] \
    && [ -n "${ECI_BOUND_WORKTREE_SH:-}" ] \
    && [ "$ECI_BOUND_WORKTREE_SH" = "$(pwd -P)" ] \
    && [ -n "${ECI_BOUND_ENV_SH:-}" ] \
    && [ -n "${ECI_BOUND_PROJECT_SH:-}" ] \
    && [ -n "${ECI_BOUND_PYTHON:-}" ] \
    && [ -n "${ECI_BOUND_LEFTHOOK:-}" ] \
    && [ "${UV_PROJECT:-}" = "${ECI_BOUND_UV_PROJECT:-}" ] \
    && [ "${UV_PROJECT_ENVIRONMENT:-}" = "${ECI_BOUND_UV_ENV:-}" ]
}

_eci_ensure_hook_binding() {
  SCRIPT_DIR=$(dirname -- "$0")
  SCRIPT_DIR=$(cd -- "$SCRIPT_DIR" && pwd -P)
  # shellcheck disable=SC1091
  . "$SCRIPT_DIR/eci-env.sh"
  _configure_worktree_uv_env
}

case "$tool" in
  python)
    if ! _eci_has_valid_hook_binding; then
      _eci_ensure_hook_binding
    fi
    if [ ! -f "$ECI_BOUND_PYTHON" ]; then
      printf 'engineering-ci hook: bound Python interpreter is missing: %s\n' "$ECI_BOUND_PYTHON" >&2
      exit 1
    fi
    exec "$ECI_BOUND_PYTHON" "$@"
    ;;
  lefthook)
    if ! _eci_has_valid_hook_binding; then
      _eci_ensure_hook_binding
    fi
    if [ ! -f "$ECI_BOUND_LEFTHOOK" ]; then
      printf 'engineering-ci hook: bound Lefthook executable is missing: %s\n' "$ECI_BOUND_LEFTHOOK" >&2
      exit 1
    fi
    exec "$ECI_BOUND_LEFTHOOK" "$@"
    ;;
  *)
    printf 'engineering-ci hook: unsupported bound tool: %s\n' "$tool" >&2
    exit 2
    ;;
esac
