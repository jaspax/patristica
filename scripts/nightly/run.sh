#!/usr/bin/env bash
# Start the nightly machine-translation agent (#425).
#
# Run by the systemd user timer patristica-nightly-mt.timer (22:15
# America/Chicago), or by hand. It checks the tools the night needs, logs a
# start line, and starts a background Claude Code session running the project
# skill /nightly-translate, which does the rest and reports on the tracking
# issue. Install: docs/machine-translation.md -> "Nightly runs".
#
# The main checkout may be busy (a pipeline run, a branch with uncommitted
# changes): the agent reads and writes the corpus only in its own worktree off
# origin/master, and uses the main checkout for logs/ and the session itself.
#
#   scripts/nightly/run.sh            # start tonight's session
#   scripts/nightly/run.sh --check    # only the checks
set -euo pipefail

main="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$main"
mkdir -p logs
log="logs/nightly-mt-runs.log"
stamp() { date -u +%Y-%m-%dT%H:%M:%SZ; }
fail() {
    echo "$(stamp) not started: $*" >>"$log"
    echo "nightly-mt: $*" >&2
    exit 1
}

[[ -d .git && -f scripts/machine_translate.py ]] ||
    fail "$main is not the main checkout with scripts.machine_translate"
[[ -f .claude/skills/nightly-translate/SKILL.md ]] || fail "the /nightly-translate skill is missing"
gh auth status >/dev/null 2>&1 || fail "gh is not logged in"
command -v claude >/dev/null || fail "claude is not on PATH"
command -v uv >/dev/null || fail "uv is not on PATH"
# No check that the main checkout is clean, and no LFS pull into it: the agent
# materializes master's normalized files in its worktree (scripts.data pull
# --job mt, mostly a local copy from the shared .git/lfs store), so local
# changes here, or a pipeline run in progress, don't reach the night's work.

if [[ "${1:-}" == "--check" ]]; then
    echo "nightly-mt: checks passed"
    exit 0
fi

# The coordinating model: Opus by default, since the night's judgement calls
# (divergent versions, data-quality issues, blocking) need it; the translating
# itself is always Opus through local-opus. The service file can override it.
model="${NIGHTLY_MODEL:-opus}"
[[ "$model" =~ ^[a-z0-9.-]+$ ]] || fail "NIGHTLY_MODEL '$model' is not a model name"

name="nightly-mt-$(date +%F)"
echo "$(stamp) starting $name ($model)" >>"$log"
# dontAsk: what .claude/settings.json allows runs, and everything else is
# denied instead of waiting for a prompt nobody will answer.
claude --bg --name "$name" --model "$model" --permission-mode dontAsk "/nightly-translate" \
    >>"$log" 2>&1 || fail "claude --bg failed (see above)"
