#!/usr/bin/env bash
# Mutation-test wrapper (EXECUTION_PROTOCOL.md section 7).
# Runs mutmut (via scripts/mutation_gate.py) in a DISPOSABLE git worktree, never in place: an interrupted run
# (Ctrl-C, OOM, timeout) would otherwise strand live mutations in the working tree.
# It measures COMMITTED state; commit first. The worktree is removed on exit.
# Usage: scripts/mutate.sh [git-ref]
set -euo pipefail

REF="${1:-HEAD}"
REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

if [ -n "$(git status --porcelain)" ]; then
  echo "warning: working tree is dirty; this run measures '$REF', not uncommitted changes." >&2
fi

WORKTREE="$(mktemp -d -t intempt-python-mutate-XXXXXX)"
cleanup() {
  cd "$REPO_ROOT"
  git worktree remove --force "$WORKTREE" >/dev/null 2>&1 || true
  rm -rf "$WORKTREE" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

echo "-> worktree: $WORKTREE (ref: $REF)"
git worktree add --detach "$WORKTREE" "$REF" >/dev/null
cd "$WORKTREE"

python3 -m venv .venv
.venv/bin/pip install --quiet -e ".[mutation]"
echo "-> running mutmut"
.venv/bin/python scripts/mutation_gate.py
