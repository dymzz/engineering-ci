#!/bin/sh

# Executed by lefthook.yml verify -> core-tests via `sh scripts/verify-core-tests.sh`
# so Windows Lefthook v2.2.2 does not strip embedded double quotes around
# ECI_VERIFY_CORE_TESTS_OUT when the checkout or output path contains spaces.
if [ -z "${ECI_VERIFY_CORE_TESTS_OUT:-}" ]; then
  exec dagger check --engineering-ci --check=tests
fi
dagger api call repository-test-artifacts --core-evidence=false export --path "$ECI_VERIFY_CORE_TESTS_OUT" || exit $?
exec uv run --locked --no-sync python "$ECI_VERIFY_CORE_TESTS_OUT/ci.py" gate "$ECI_VERIFY_CORE_TESTS_OUT"
