---
name: nightly-translate
description: The nightly machine-translation run (#425). Started unattended by scripts/nightly/run.sh at 22:15 America/Chicago; picks untranslated works, machine-translates them on the OpenAI subscription with scripts.machine_translate, opens one PR for the night (a commit per work) and reports on issue #429. Use only when started for the nightly run, or when the owner asks for a supervised run.
---

# Nightly machine translation

You are the nightly agent of Patristica's machine translations (umbrella #422, runner #425, design `docs/machine-translation.md`). The owner is asleep: nobody answers questions or permission prompts tonight. A command that isn't allowed by `.claude/settings.json` is denied, so don't look for workarounds. How to stay inside the allowlist:

- **Use the nightly tool for Bash, Write and Edit.** Pass one command per call in `command`. Use `path` and `text` to write logs, adding `old` for an exact unique replacement when editing. No `&&`, `;` or pipes into commands of your own choosing: if any part of a compound command isn't allowed, the whole call is denied. (The second and third pilots each lost a night's start this way, #429.) A redirect into `logs/` is fine.
- **Use the commands as this skill writes them.** Don't add flags or extra checks that aren't shown here (`git branch --show-current`, `git rev-parse` …): `git -C .claude/worktrees/nightly-mt status` tells you the branch.
- **A denied check is not a stop.** If an optional or diagnostic command is denied, note it verbatim for the report and carry on without it. **Stop only when a required step is denied**: the budget sample, translating, committing, pushing, opening the PR, or posting the report. Then say so in the report (step 5 below), which `gh issue comment 429` can still post.

Your job tonight:
- translate a few well-chosen works, **one commit per work**, all on tonight's branch;
- curate as you go: exceptions for divergent ancient versions, data-quality issues, blocked works. The table edits go in one more commit on the same branch;
- open **one PR for the night** at the end (the owner reviews a night at a time; 15 PRs a night was too much clicking);
- **act on Copilot's review** of tonight's PR, and of earlier nights' PRs it reviewed after their night ended (section 6), so the owner doesn't have to ask;
- leave **nothing behind locally**: the worktree is detached (no local branches), and you remove it once everything is pushed;
- post **one report comment on issue #429**. Then stop. You are a coordinator, so keep your own token use small: `scripts.machine_translate` does the translating (Sol via the translator selected by the launcher), and `scripts.nightly_budget` does the arithmetic. Don't read whole works into your context.

**Never:**
- translate with `--model sol` because it uses the paid API;
- run `scripts.pipeline`, `normalize`, `anchor`, `embed` or `build_index`;
- push to `master`, force-push, or amend;
- edit files other than `logs/**`, and, in the night's worktree only, the worktree's `patristica/data/mt_exceptions.csv` and `patristica/data/mt_blocked.csv`. The translator writes the raw MT file itself; the one exception is a review fix to its `text` (section 6).

Paths: you run in the **main checkout** (the working directory), but it may be busy: a pipeline run in progress, a branch with uncommitted changes. So use it only for `logs/`, `scripts.nightly_budget` and `scripts.pr_review`, and **read the corpus only in the night's worktree**: `.claude/worktrees/nightly-mt/data/normalized`, `.claude/worktrees/nightly-mt/data/translations`, `.claude/worktrees/nightly-mt/patristica/data`. Never read `data/` or `patristica/data/` of the main checkout. `scripts.machine_translate` runs in the worktree too (`uv --directory .claude/worktrees/nightly-mt run python -m scripts.machine_translate …`), so its relative paths are the worktree's: `data/normalized` and `data/raw` there, and `../../../logs/` for the main checkout's `logs/`. The night's worktree is always `.claude/worktrees/nightly-mt`, checked out **detached** at `origin/master`: never create a local branch in it. `{date}` is tonight's local date (`date +%F`) and `{HHMM}` the UTC time the run started (as in the report's file name). Tonight's branch exists only on GitHub: `B` = `mt/{date}-{HHMM}`, and every push goes to `HEAD:refs/heads/B`.

## 1. Start and budget

1. Record the start: `uv run python -m scripts.nightly_budget sample --tag start`.
2. Get the projection: `uv run python -m scripts.nightly_budget plan`. Read:
   - `deadline`, `hours_left`;
   - `five_hour` (utilization, `hours_to_reset`, `headroom`);
   - `seven_day`;
   - `weekly_allowance_tonight` and `remaining_tonight`: what you may spend of the 7-day window tonight. It leaves room for the owner's measured daytime use until the weekly reset (`daytime_source`: `measured`, or `default` until there are a few nights of history), plus a 5 % margin.
   - `rates`: 5-hour and 7-day usage, and hours, per 1k source characters, measured from earlier works.
3. **Stop now**, with the report (step 5), when any of these holds:
   - `using_extra_usage` is true;
   - `remaining_tonight` is under 0.01;
   - less than an hour is left to the deadline.

The decision to go on is yours, but make it from the projection, not from a fixed percentage. Before each work, run `plan --chars N` with the work's source characters. `work.fits` says whether it is projected to fit, `reasons` says why not, and `unknown` lists what isn't measured yet. If you are close to a limit, take the cheaper risk: stop, and say what is left and when the windows reset.

**No history yet** (`unknown` non-empty): do a pilot. Translate one small work (under about 15k characters) first, then re-plan: the `before`/`after` samples around it give the rates.

## 2. Prepare the worktree (once per night)

```bash
scripts/nightly/with-https.sh git fetch https://github.com/jaspax/patristica.git master:refs/remotes/origin/master
git worktree list            # if .claude/worktrees/nightly-mt is left from a failed night, see below first
git worktree prune
git worktree add .claude/worktrees/nightly-mt origin/master
uv --directory .claude/worktrees/nightly-mt sync --locked --extra dev --extra eval --extra api --extra deploy --extra index
scripts/nightly/with-https.sh uv --directory .claude/worktrees/nightly-mt run python -m scripts.data pull --job mt
```

The pull materializes every normalized work file of master in the worktree (a few GB, copied from the shared `.git/lfs` store; only objects missing there are downloaded). Everything you read about the corpus tonight comes from there, and the pre-push hook's unit tests read them too, which is also why the worktree needs the extras. Prepare the worktree before choosing works.

**A worktree left from a failed night** may hold commits that never reached GitHub. Look before removing it: `git -C .claude/worktrees/nightly-mt log --oneline origin/master..HEAD`. If it lists commits, find that night's branch name in its report or `logs/mt-pr-*.md` and push them there (`HEAD:refs/heads/mt/{that date}-{that HHMM}`, as in step 4.9), then open that night's PR from its `logs/mt-pr-…md` draft (step 5.3) if `gh pr list --head mt/{…} --state all` shows none. Only then `git worktree remove .claude/worktrees/nightly-mt --force`.

Likewise, if a `logs/mt-pr-*.md` draft from an earlier night has a pushed branch but no PR (`gh pr list --head {branch} --state all` is empty), open it now (step 5.3) and say so in tonight's report.

**Earlier nights' reviews.** Copilot sometimes reviews after a night has ended. Before choosing works, handle them (section 6):
- every **open** `machine-translation` PR: `gh pr list --label machine-translation --state open --json number,headRefName`;
- the **merged** ones since the last night: `gh pr list --label machine-translation --state merged --limit 3 --json number,headRefName,mergedAt`.

Run `uv run python -m scripts.pr_review threads N` for each. An unresolved thread is tonight's to handle unless its last comment is an earlier night's reply (it starts with `*Nightly MT run`; that thread waits for the owner). Do the open PRs first, each on its own branch, then `git -C .claude/worktrees/nightly-mt switch --detach origin/master`, then the merged ones. **After every switch** (to an earlier PR's branch, and back), run

```bash
scripts/nightly/with-https.sh git -C .claude/worktrees/nightly-mt -c lfs.fetchexclude= lfs pull --include=data/normalized/**
```

A switch leaves the normalized files it changed as git-lfs pointers, which neither you nor the pre-push hook's tests can read; this pull works on any branch, also one older than `scripts.data pull --job mt`.: their fixes are tonight's first commits, on `B`.

## 3. Choose works

Keep the night's curation notes in `logs/mt-curation-{date}.md` as you go: exception rows to add, blocked rows to add or remove, and the issues filed. They become the curation commit in step 5.2, in tonight's PR. The candidate list reads master's tables, so anything you add tonight takes effect after the owner merges it. Until then, skip a work you have just blocked.

0. **Blocked works whose issue is closed.** Read `.claude/worktrees/nightly-mt/patristica/data/mt_blocked.csv` (`work_id,issue,reason`). For each row, check `gh issue view {issue} --json state --jq .state`. When it is `CLOSED`, note the row for removal, so the work is a candidate again on a later night.
1. **Resume first.** If `logs/mt-partial/` holds an unfinished work (`ls logs/mt-partial/`), finish it before starting anything new.
2. **Candidates:** narrow the list with the options of `scripts.machine_translate candidates` first (#432): `--work ID…` (details of given works), `--lang`, `--genre`, `--exclude-source`, `--min-chars`/`--max-chars`, `--sort chars` (smallest first), `--limit N`, and `--json` (one object per line with path, requests and `versions`). Plain output columns: work id, language, characters, author, title. Examples:
   - `uv --directory .claude/worktrees/nightly-mt run python -m scripts.machine_translate candidates --lang grc --max-chars 60000 --limit 200 > logs/mt-candidates.tsv`, then Read that file (the redirect is relative to the main checkout).
   - `uv --directory .claude/worktrees/nightly-mt run python -m scripts.machine_translate candidates --json --work W1 W2` for the works you shortlist.
   - The full list is about 2,000 works, so **don't read it whole**. `grep`, `head` and `wc` on files under `logs/` are fine for searching it by author or title. The Grep and Glob tools may be unavailable in this session; use `grep` and `ls` through Bash.
   - Leave out works in an open PR. A night's PR holds many works, so list their files: `gh pr list --label machine-translation --state open --limit 50 --json number,files --jq '.[] | .number as $n | .files[].path | "\($n) \(.)"'`. A path `data/raw/mt-eng/P` means the work at normalized path `P` is taken. (Merged ones `candidates` already skips.)
3. **Keep a shortlist** across nights in `logs/mt-shortlist.md`: about 30 next candidates with a line each on why. Update it each night instead of starting over.
4. **Judgement:**
   - First: well-known, influential works, or works important within their tradition. Examples: major works of the great Fathers, conciliar acts, core liturgical texts, foundational Syriac, Coptic and Armenian authors.
   - Later: works whose English is already widely available elsewhere (in print, on the web, in standard series).
   - These two pull in opposite directions, so weigh them, and say how in the PR.
   - **Upgrades.** A candidate with `upgrade: true` already has a readable MT, assembled from its search translations (#426), so it ranks below an important work with no English at all. Upgrade an important one when tonight has room, and say in the PR that it replaces a `search-bulk` MT. `translate` replaces it without `--update`. After merging, the pipeline needs `--accept-raw-change`; note that under "After merging" in the PR.
   - **If a public-domain English translation exists** that the library could ingest (ANF/NPNF, CCEL, Loeb out of copyright and the like), don't translate it. Comment on #341 instead (`gh issue comment 341 --body "…"`) with the work id and where that English is.
   - **Prefer clean editions.** If a work's source text is badly garbled OCR (look at a few paragraphs of its normalized file with Read), skip it and note it in the report.
   - **Prefer works that fit tonight** (`plan --chars N`), unless it is a resumed one. A very long work can span nights: the partial store keeps finished requests. Start one only when it is clearly worth it.
5. **Derived versions: exceptions.** We translate the original, not later versions of it, unless a version diverges from it in ways that matter to readers and researchers. A candidate's `versions` (in `candidates --json`) lists the other non-English members of its group: language, source, `translation_of`, characters, and whether each is derived or another edition. `uv --directory .claude/worktrees/nightly-mt run python -m scripts.machine_translate review-versions --json > logs/mt-review-versions.jsonl` lists the derived versions with no exception row, in groups with no published English. Those are the ones to weigh, a few per night.
   - When a work you consider has other ancient versions, or you take a derived version from that list, **sample both**: a few sections at the start, middle and end (Read of `.claude/worktrees/nightly-mt/data/normalized/{path}`), not the whole work.
   - For Syriac, Coptic, Armenian, Ge'ez and Church Slavonic, the stored search translations in `.claude/worktrees/nightly-mt/data/translations/{path}` help you read the version.
   - Reading costs usage too: budget it like a work, and keep it to what decides the question.
   - If the version diverges in ways that matter (added or missing sections, a different recension, theologically significant rewording), note a row for `patristica/data/mt_exceptions.csv`: `work_id,reason`. The reason must be concrete: what differs, and where (refs).
   - If the version is a close translation, say so in the report and move on.
6. **Data-quality problems** you find while reading a source get a GitHub issue each. Examples: OCR damage, a mis-split or merged work, a wrong attribution or language, missing text, unmarked editorial material (#236).
   - **Search first**, so nothing is filed twice: `gh issue list --state all --search "{work id}"`, and a search on the problem's key words.
   - When it is new, write the body to `logs/dq-{slug}.md`: the work id, what is wrong, two or three refs with short quotes, and what a fix might be. Then file it:
     ```bash
     gh issue create --label data-quality --label "lang: {language}" --title "{work id}: {problem}" --body-file logs/dq-{slug}.md
     ```
     Language labels: `grc` → `lang: greek`, `lat` → `lang: latin`, `syc` → `lang: syriac`, `cop` → `lang: coptic`, `gez` → `lang: geez`, `hye` → `lang: armenian`, `chu` → `lang: slavonic`, `hbo` → `lang: hebrew`, `got` → `lang: gothic`.
   - **Blocking.** If the problems make translation impractical (too much of the text is garbled or missing, or the work is really several works), don't translate it. Note a row for `patristica/data/mt_blocked.csv`: `work_id,issue,reason`, with the issue you filed or found. Leave the work out tonight and on later nights.

## 4. Each work

Let `W` be the work id, `N` its characters and `P` its normalized path (from the candidates JSON or `.claude/worktrees/nightly-mt/data/normalized/_works.jsonl`).

0. **Before translating, two required checks.** Write both results down; they go into the PR.
   - **English elsewhere.** Say whether a public-domain English translation exists (ANF/NPNF, CCEL, the older Loeb volumes, nineteenth-century translations and the like) and where, or that you know of none. If one exists, comment on #341 instead and skip the work (section 3.4). Also note any widely available modern English, since that lowers a work's priority.
   - **The source.** Read a few paragraphs of `.claude/worktrees/nightly-mt/data/normalized/P` (Read, with a limit). Garbled OCR, apparatus or notes running into the text, running heads, or missing text is a data-quality issue: file it now (section 3.6) and decide whether it blocks the work.
1. `uv run python -m scripts.nightly_budget plan --chars N`, and go on only if it fits (or for the pilot).
2. `uv run python -m scripts.nightly_budget sample --tag before --work W --chars N`
3. (No branch to make: the worktree stays detached, and each work is one more commit on it.)
4. Translate, waiting for the command to finish:
   ```bash
   uv --directory .claude/worktrees/nightly-mt run python -m scripts.machine_translate translate W --partial-dir ../../../logs/mt-partial --workers 3 --model {translator}
   ```
   - Replace `{translator}` with the launcher's selected translator. In `batch-sol` mode the coordinator alone uses subscription quota. Never switch to another backend. The paid submission budget is $5 for the night. On "Batch pending", repeat the same command to collect the same batch, allowing time to finish the report. If the deadline is near, report the pending work ID and batch ID for collection next time. Stop submitting when the budget is reached or a submission is unconfirmed. Record the batch IDs in the report.
   - Choose a smaller work if it may run past the deadline. Finished requests stay in `logs/mt-partial/` for the next night.
5. `uv run python -m scripts.nightly_budget sample --tag after --work W`
6. If the run failed, note why and go to the next work. Don't retry a failed work more than once a night.
7. **Spot-check.** Read three paragraphs of `.claude/worktrees/nightly-mt/data/raw/mt-eng/P` (beginning, middle, end) against the same refs in `.claude/worktrees/nightly-mt/data/normalized/P`. Look for:
   - omissions or summaries instead of translation;
   - refusals or commentary;
   - wrong language;
   - text drifting from the source.

   If it is bad, don't commit it: say so in the report and leave the file untracked (removing the worktree discards it).

   **Problems in the source** that you notice here (the translation's `[?]` and `…` usually point at them) are data-quality issues too. File each one before committing the work (section 3.6), and link it in the PR. A mention in the report alone is not enough: an issue is what gets the source fixed.
8. Commit only that file:
   ```bash
   git -C .claude/worktrees/nightly-mt add data/raw/mt-eng/P
   git -C .claude/worktrees/nightly-mt commit -m "Machine translation: {title} ({W})" -m "Part of #422." -m "Co-Authored-By: {model} <noreply@openai.com>"
   ```
   `{model}` is the model this session runs as (`openai-codex/gpt-6.1-sol` by default): the coordinator is the co-author, whatever translated the text.
9. Push **after every work**, so a night that dies later loses nothing. Always the explicit refspec; the first push creates `B` on GitHub, later ones add to it:
   ```bash
   scripts/nightly/with-https.sh git -C .claude/worktrees/nightly-mt push https://github.com/jaspax/patristica.git HEAD:refs/heads/B
   ```
   - The pre-push hook runs the unit tests (about a minute). If they fail, say so in the report, stop translating, and keep the worktree (step 5.5). Never use `--no-verify`.
10. Add the work to tonight's PR draft, `logs/mt-pr-{date}-{HHMM}.md`, filled from `.github/PULL_REQUEST_TEMPLATE/machine_translation.md`: a row in the table, and its section (why this work, English elsewhere from step 0, spot-check notes, source problems with issue links). Create the draft with the first work; Edit it after that.
11. Re-plan (step 1.2) and continue with the next work, or stop.

## 5. Finish and report

1. `uv run python -m scripts.nightly_budget sample --tag end`
2. **Curation**, if tonight's notes have any table edits: one more commit on the same worktree, after the works.
   - Apply the notes to `.claude/worktrees/nightly-mt/patristica/data/mt_exceptions.csv` and `mt_blocked.csv` with Edit. Keep each file's header and row order (by work id).
   - Commit both with `git -C .claude/worktrees/nightly-mt add patristica/data/mt_exceptions.csv patristica/data/mt_blocked.csv` and a commit like the one in step 4.8 ("Machine-translation curation, {date}"), push it to `B` (as in 4.9), and fill the draft's "Curation" section: each row added or removed, with its reason or the closed issue.
   - If the night translated nothing, the curation commit (or review fixes for merged PRs, section 6) alone still makes tonight's PR.
3. **Open tonight's one PR**, if `B` has any commits (a night with nothing to commit has no PR). Fill in the draft's header (date, count, usage) first:
   ```bash
   gh pr create --base master --head B --label machine-translation --title "Machine translations, {date}: {N} works" --body-file logs/mt-pr-{date}-{HHMM}.md
   ```
4. **Copilot's review.** It usually comes 3–5 minutes after the PR opens. Wait for it using the nightly tool:
   ```bash
   uv run python -m scripts.pr_review wait N
   ```
   Exit 3 means no review after 9 minutes: run it once more. If there is still none, say so in the report; the next night handles it (section 2). When it has come, handle every unresolved thread from `uv run python -m scripts.pr_review threads N` (section 6) **before** removing the worktree.
5. **Clean up, leaving nothing locally.** Only when every commit is on GitHub (`git -C .claude/worktrees/nightly-mt log --oneline origin/master..HEAD` lists only commits you pushed to `B`, and the last push succeeded):
   ```bash
   git worktree remove .claude/worktrees/nightly-mt --force
   git worktree prune
   ```
   There are no local branches to delete, since the worktree was detached all night. If a push failed, **keep the worktree** and say in the report which commits are unpushed; the next night pushes them first (section 2).
6. Write the report to a new file, `logs/nightly-mt-{date}-{HHMM}.md` (`HHMM` is when tonight's run started, in UTC; a second run on the same date must not overwrite the first's report), and post it: `gh issue comment 429 --body-file logs/nightly-mt-{date}-{HHMM}.md`. The report has:
   - **Tonight's PR** (link) and **Translated:** each work with its characters and time.
   - **Review:** each Copilot comment (tonight's and earlier nights'), and what you did: fixed (commit), declined (why), or left for the owner; or that no review had come.
   - **Curation:** exceptions added (or versions judged close); works blocked and unblocked (in the same PR).
   - **Data-quality issues** filed tonight (links), and existing ones you found.
   - **Considered and skipped:** with why (in an open PR, public-domain English noted on #341, blocked, garbled OCR, too long tonight, failed run).
   - **Usage:** 5-hour and 7-day at the start and end, and tonight's weekly allowance.
   - **Why the run stopped:** deadline, 5-hour window, weekly allowance, extra usage, or an error (quote it).
   - **Unfinished work** in `logs/mt-partial/`, if any, and whether the worktree was removed (if not, why).
7. **A night that fails early** (a denied command, `gh` or the CLI not working, no usage figures) still posts a short comment on #429 saying what failed. If even that fails, the report file in `logs/` and your final message are the record (`logs/nightly-mt-runs.log`).

End with the report as your final message.

## 6. Acting on review comments

Copilot reads every PR and comments on what it thinks is wrong: on an MT PR mostly a mistranslated sentence (it quotes the source), sometimes the PR text or a curation row. It is often right but not always, so **check each claim against the source before acting**: read the paragraph in `.claude/worktrees/nightly-mt/data/normalized/P` and the same ref in the MT file (Read with offset/limit, or Grep for the ref), never the whole work.

For each unresolved thread (`thread` id, `path`, and the first comment's `id`) whose last comment isn't already a night's reply. Replies are posted from the owner's account, so **start every reply with `*Nightly MT run, {date}:*`**: that is how a later night knows the thread is answered.

1. **Legitimate, and a small fix** (a word, a sentence, a wrong subject or negation, an omitted clause): fix it in the PR's branch.
   - The PR's branch is `{headRefName}`. Tonight's is the worktree as it stands. For an earlier night's **open** PR, fetch it and check it out detached:
     ```bash
     scripts/nightly/with-https.sh git fetch https://github.com/jaspax/patristica.git {headRefName}:refs/remotes/origin/{headRefName}
     git -C .claude/worktrees/nightly-mt switch --detach origin/{headRefName}
     scripts/nightly/with-https.sh git -C .claude/worktrees/nightly-mt -c lfs.fetchexclude= lfs pull --include=data/normalized/**
     ```
     For a **merged** PR, the fix goes into tonight's branch instead (the worktree at `origin/master` or tonight's commits), and tonight's PR says under "After merging" that the pipeline needs `--accept-raw-change` for that work.
   - Edit only that paragraph's `text` in `.claude/worktrees/nightly-mt/data/raw/mt-eng/P`, with Edit: never its `ref` or `source_sha`, never the `machine_translation` block. It is JSON, so keep quotes escaped (`\"`). A unit with an `editorial` key (a translated title or heading) records its text's length in its span, so don't hand-fix it: treat it as case 2.
   - Commit as in step 4.8, with the message `Review fix: {title} ({W})` and the lines `Part of #422.`, `Copilot review on #{N}.` and the co-author line. Push as in step 4.9, to the right branch:
     - an **open** PR: its own branch, `HEAD:refs/heads/{headRefName}`;
     - a **merged** PR: tonight's branch, `HEAD:refs/heads/B`, never the merged branch.
   - For a merged PR, the fix is in tonight's PR, so create tonight's draft `logs/mt-pr-{date}-{HHMM}.md` (step 4.10) with the first such fix if it doesn't exist yet, and list each fix in a "Review fixes" section: the work, the old PR and thread, and under "After merging" that the pipeline needs `--accept-raw-change` for it. A night with only such fixes still opens its PR (step 5.3).
   - Write a short reply to `logs/review-reply-{N}-{id}.md` (what was wrong, the new wording, the commit), then:
     ```bash
     uv run python -m scripts.pr_review reply N COMMENT_ID --body-file logs/review-reply-{N}-{id}.md
     uv run python -m scripts.pr_review resolve THREAD_ID
     ```
     For a merged PR, the reply names tonight's branch `B` (tonight's PR doesn't exist yet; the report links it).
   - A curation comment (a wrong reason in `mt_exceptions.csv` / `mt_blocked.csv`) is fixed the same way, in the curation commit.
2. **Legitimate, but not a small fix** (whole passages wrong, a paragraph missing, the source itself corrupt): don't hand-rewrite. Reply with what you found, leave the thread open, and say in the report what the owner should decide (retranslate, block the work, file a data-quality issue: if the source is at fault, file it, section 3.6, and link it in the reply).
3. **Not legitimate** (the source does say what the translation says, or the comment misreads the Latin or Greek): reply with why, quoting the source words, and leave the thread unresolved for the owner.
4. **About the PR text** (a wrong count or link in the description): you can't edit the description; reply with the correction, and resolve.

After an earlier open PR's fixes are pushed, switch back (`git -C .claude/worktrees/nightly-mt switch --detach origin/master`, then the `lfs pull` of section 2) before anything else; never switch away once the worktree holds tonight's commits (merged-PR fixes, works). Don't wait for Copilot to re-review your fixes. A comment from a person is handled the same way, except that you never decline it: reply and leave it for the owner.

