#!/usr/bin/env bash
# Repro for audit bounty #16471: the RTC reward money step in
# .github/workflows/rtc-reward.yml ran with `continue-on-error: true`, so when
# the rtc-reward action crashed (historically: "Error: GITHUB_TOKEN not set")
# the job stayed GREEN while no RTC was ever paid -- success reported, effect
# absent. This script fails LOUD (exit 2) while the masking line exists and
# goes green (exit 0) once it is removed.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WF="${1:-$REPO_ROOT/.github/workflows/rtc-reward.yml}"

fail_open_line="$(grep -n "continue-on-error" "$WF" 2>/dev/null || true)"
if [ -n "$fail_open_line" ]; then
  echo "REPRO (unpatched): money step ignores its failure -> run stays green while no RTC is paid:"
  echo "  $WF:$fail_open_line"
  # Semantic demo: the action fails (GITHUB_TOKEN missing / VPS unreachable),
  # the runner masks the step exit code (same job as `|| true`), and the job's
  # final exit code is 0.
  award_step() { return 1; }                       # the reward effect never happens
  run_masked() { "$@" || true; }                   # = continue-on-error semantics
  run_masked award_step                            # green exit, no RTC sent
  echo "job exit code with continue-on-error masking: $?"
  exit 2
fi

echo "REPRO (patched): no continue-on-error on the money step; a failed award fails the job:"
award_step() { return 1; }
if ! award_step; then
  echo "  award step failed -> job would be RED (fail closed)"
fi
echo "  $WF: no continue-on-error on the money step"
exit 0