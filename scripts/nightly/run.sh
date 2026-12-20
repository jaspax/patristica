#!/usr/bin/env bash
# Start the nightly machine-translation agent (#425).
#
# Run by the systemd user timer patristica-nightly-mt.timer (22:15
# America/Chicago), or by hand. It checks the tools the night needs, logs a
# start line, and starts a non-interactive omp session running the project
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
command -v omp >/dev/null || fail "omp is not on PATH"
command -v python3 >/dev/null || fail "python3 is not on PATH"
command -v uv >/dev/null || fail "uv is not on PATH"
# No check that the main checkout is clean, and no LFS pull into it: the agent
# materializes master's normalized files in its worktree (scripts.data pull
# --job mt, mostly a local copy from the shared .git/lfs store), so local
# changes here, or a pipeline run in progress, don't reach the night's work.

model="${NIGHTLY_MODEL:-openai-codex/gpt-6.1-sol}"
[[ "$model" =~ ^openai-codex/[a-z0-9.-]+$ ]] || fail "expected an openai-codex model"
[[ -r scripts/nightly/tool.ts && -r scripts/nightly/tool.py && -r .claude/settings.json ]] ||
    fail "missing nightly tools or permissions"
if ! uv run python -c 'from scripts.nightly_budget import probe; probe()'; then
    if [[ "${1:-}" != "--check" ]]; then
        gh issue comment 429 --body "$(stamp) Nightly MT did not start: cannot read OpenAI subscription usage from omp." >>"$log" 2>&1 ||
            echo "$(stamp) unable to post the failure report to #429" >>"$log"
    fi
    fail "cannot read OpenAI subscription usage from omp"
fi

unset NIGHTLY_BATCH_DATE
translator=local-sol
night=$(TZ=America/Chicago date -d "12 hours ago" +%F)
if [[ -f .git/nightly-batch-date && $(<.git/nightly-batch-date) == "$night" ]]; then
    export NIGHTLY_BATCH_DATE="$night"
    translator=batch-sol
    uv run python -c 'from patristica.embedders import env_key; assert env_key("OPENAI_API_KEY")' ||
        fail "missing OpenAI API key for Batch"
fi
if [[ "${1:-}" == "--check" ]]; then
    echo "nightly-mt: checks passed ($model, $translator)"
    exit 0
fi

pending=$(python3 -c '
import json, pathlib
for path in pathlib.Path(".git/nightly-batches").glob("*.json"):
    state = json.loads(path.read_text())
    if state.get("id") and not state.get("collected"):
        print(state["work"])
')
name="nightly-mt-$(date +%F)"
echo "$(stamp) starting $name ($model, $translator)" >>"$log"
# Keep the process under systemd supervision. Only the restricted nightly
# tool may run commands or modify files.
omp --print --model "$model" --no-extensions --no-skills --no-rules --no-context-files \
    --extension ./scripts/nightly/tool.ts --tools nightly,read,grep,glob \
    "Run tonight's job now as coordinator $model. The selected translator is $translator. First resume these previously submitted works if still untranslated: $pending
The nightly tool automatically collects their paid results using the normal translation command.
Follow these instructions:
$(cat .claude/skills/nightly-translate/SKILL.md)" >>"$log" 2>&1 || fail "omp failed (see above)"
