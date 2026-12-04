#!/bin/sh

# Executed by lefthook.yml verify -> core-tests via `sh scripts/verify-core-tests.sh`
# so Windows Lefthook v2.2.2 does not strip embedded double quotes around
# ECI_VERIFY_CORE_TESTS_OUT when the checkout or output path contains spaces,
# and so the gate consumes the preflight-bound Python interpreter directly.
if [ -z "${ECI_VERIFY_CORE_TESTS_OUT:-}" ]; then
  exec dagger check --engineering-ci --check=tests
fi
dagger api call repository-test-artifacts --core-evidence=false export --path "$ECI_VERIFY_CORE_TESTS_OUT" || exit $?

if [ -n "${ECI_BOUND_PYTHON:-}" ]; then
  if [ ! -f "$ECI_BOUND_PYTHON" ]; then
    printf 'engineering-ci verify: bound Python interpreter is missing: %s\n' "$ECI_BOUND_PYTHON" >&2
    exit 1
  fi
  exec "$ECI_BOUND_PYTHON" "$ECI_VERIFY_CORE_TESTS_OUT/ci.py" gate "$ECI_VERIFY_CORE_TESTS_OUT"
fi

SCRIPT_DIR=$(dirname -- "$0")
SCRIPT_DIR=$(cd -- "$SCRIPT_DIR" && pwd -P)
if [ -f "$SCRIPT_DIR/eci-env.sh" ]; then
  # shellcheck disable=SC1091
  . "$SCRIPT_DIR/eci-env.sh"
  eci_entry_resolve hook || exit $?
  if ! _verify_python=$(eci_entry_python); then
    printf 'engineering-ci verify: selected environment has no Python interpreter: %s\n' "$ECI_ENV_DIR" >&2
    exit 1
  fi
  exec "$_verify_python" "$ECI_VERIFY_CORE_TESTS_OUT/ci.py" gate "$ECI_VERIFY_CORE_TESTS_OUT"
fi

printf 'engineering-ci verify: no bound Python interpreter is available for core-tests gate\n' >&2
exit 1
