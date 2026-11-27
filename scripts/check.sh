#!/usr/bin/env bash
# The single check. Local, pre-commit (--fast) and CI all run this.
# Full: syntax, structure, types, lint, dead code, metric ratchet, anti-weakening, tests.
# Missing mypy/ruff/vulture is a SKIP locally and a FAIL when CI is set.
set -u
cd "$(dirname "$0")/.."
fast=0
[ "${1:-}" = "--fast" ] && fast=1
fail=0

step() { printf '\n== %s\n' "$1"; }
run() { "$@" || { echo "FAIL: $*"; fail=1; }; }
tool() { # tool <python module> <command...>
  local mod=$1; shift
  if python3 -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('$mod') else 1)"; then
    run "$@"
  elif [ -n "${CI:-}" ]; then
    echo "FAIL: $mod is not installed (required in CI)"; fail=1
  else
    echo "SKIP: $mod is not installed locally (CI requires it)"
  fi
}

step "syntax";                         run python3 -m compileall -q riddles scripts tests
step "layers, layout, rules, paths";   run python3 scripts/boundaries.py

if [ "$fast" = 0 ]; then
  step "types (mypy strict)";          tool mypy python3 -m mypy
  step "lint (ruff)";                  tool ruff python3 -m ruff check .
  step "dead code (vulture)";          tool vulture python3 -m vulture riddles scripts --min-confidence 80
  step "metric ratchet";               run scripts/audit.sh
  step "anti-weakening";               run python3 scripts/weakening.py
  step "tests";                        run python3 -m unittest discover -s tests
fi

echo; [ "$fail" = 0 ] && echo "CHECK OK" || echo "CHECK FAILED"
exit "$fail"
