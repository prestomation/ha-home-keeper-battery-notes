#!/usr/bin/env bash
# HA-runtime integration tests against Home Keeper's real test fake.
#   HK_REF=v0.27.0 bash ci/test-integration.sh   # against another Home Keeper tag
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
pip install -q -r requirements-test.txt
if [ -n "${HK_REF:-}" ]; then
  # Every Home Keeper tag has the same package version, so pip needs the force.
  pip install -q --force-reinstall --no-deps \
    "home-keeper @ git+https://github.com/prestomation/ha-home-keeper@${HK_REF}"
fi
python -m pytest tests/integration -v
