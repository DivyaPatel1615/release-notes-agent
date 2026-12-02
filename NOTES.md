# NOTES — design log (raw material)

## Phase 1 (2026-12-02)

### Design decisions

- **Range definition: git ancestry, not dates.** "PRs between two tags" = PRs whose
  `merge_commit_sha` is among the commits from `GET /compare/{base}...{head}`, meaning commits reachable
  from head but not from base. Dates alone are wrong when tags sit on different branches (see the
  mistake below).
- **Retrieval = 3 tools.** `resolve_tag` (`/commits/{tag}` gives sha and date), `compare_commits`
  (paginated with `per_page=100`; logs `total_commits` against `fetched` and warns if they differ),
  `list_merged_prs` (`/pulls?state=closed&sort=updated&direction=desc`, paginated, filtered to
  `merged_at != null` and `merge_commit_sha` in the range).
- **Pagination stop rule.** Stop when a whole page has `updated_at` older than the oldest commit
  in the range. Why it's safe: an in-range PR has its merge commit in range, so
  `merged_at >= oldest range commit date`, and `updated_at >= merged_at`.
- **The LLM groups, the code writes.** Gemini returns `{summary, sections:[{title, prs:[int]}]}` as JSON
  (`response_mime_type=application/json`). Number, title and link are rendered from API data, so the
  "names every PR" outcome doesn't depend on the LLM. `reconcile` fixes invented, duplicate or
  missing numbers, and each fix is logged as an issue.
- **Data minimisation.** The LLM gets only `{number, title, labels}`. Bodies, authors and SHAs never
  leave. The secret keys are read only by python-dotenv.
- **Secrets never reach logs.** Headers aren't logged, and every log line is string-scrubbed of the
  `GITHUB_TOKEN` and `GEMINI_API_KEY` values before it is written. A grep for `ghp_|github_pat_|AIza`
  across the logs found 0 hits.
- **Verification is executable.** The final markdown is parsed back with a regex. Set equality with
  the API PR set, link/number consistency, the repo prefix and verbatim titles are checked. The exit
  code is 2 on failure.
- **Plan is deterministic.** The plan is a fixed list of steps written by code and logged. No
  LLM-generated plan.
- **Model:** `gemini-3.5-flash-lite`, overridable with `GEMINI_MODEL`. Temperature 0.2.

### Rejected alternatives

- **Search API (`is:pr is:merged merged:A..B`)**: date-based, so it gives the wrong answer for
  release branches and backports. It is also capped at 1000 results with a tighter rate limit.
- **Parsing `(#123)` / `Merge pull request #123` from commit messages**: a heuristic. It misses
  rebase merges and repos with other conventions, and it can pick up references to issues.
- **`/commits/{sha}/pulls` for every commit**: exact, but costs one HTTP call per commit (163 for
  flask 3.0.3..3.1.0 compared with 10 total). Kept as the *independent cross-check* instead (see below).
- **Letting the LLM write the full markdown, PR lines included**: it could drop, alter or invent
  PRs and links. Moving rendering into code makes the outcome deterministic.
- **LLM-generated plan / tool-calling loop**: the task is a fixed pipeline. An LLM planner adds
  tokens and failure modes without adding capability in Phase 1.
- **Frameworks (LangChain etc.)**: excluded by the brief. Not needed for 4 small modules.

### Things I got wrong

1. **Default model retired.** I hardcoded `gemini-2.5-flash` from memory. The first real run
   failed with `404 NOT_FOUND ... no longer available to new users. Please update your code to use
   models/gemini-3.5-flash-lite` (log `logs/run_20261202T181934Z.jsonl`). The default is now
   `gemini-3.5-flash-lite` and is overridable. That failure also showed LLM errors weren't logged as
   their own event, so I added an `llm_call` event with an `error` field.
2. **Unsafe pagination stop rule.** The first version stopped paging once PRs were older than the
   *base tag's date*. The log of the first successful run showed PR #5287 merged on 2023-10-07,
   six months *before* tag 3.0.3 (2024-04-07). Flask tags releases on a stable branch, so main
   holds in-range PRs that are older than the base tag. It was found only because that PR happened to be
   updated later. A PR that wasn't touched after its merge would have been dropped silently. Fixed by using
   the oldest commit date in the compare range as the bound. Cost: 6 pages scanned instead of 5.

### Phase 1 result: pallets/flask 3.0.3 → 3.1.0

- 163 commits in range, 55 merged PRs, verify PASS 55/55. Wall time ~25–28 s, 10 GitHub HTTP
  calls, ~3.07k Gemini tokens (2517 prompt + ~550 output).
- **Independent cross-check** (one-off script, not part of the agent): for each of the 163
  commits I called `/commits/{sha}/pulls` and kept PRs where `merge_commit_sha == sha`. The result
  was 55 PRs, the same set as the agent: 0 missed, 0 extra. 46 commits had no associated PR at all
  (direct pushes / release commits).
- Observations for later (not acted on): `list_merged_prs` is ~75% of wall time (scans 600 PRs
  to keep 55). Grouping quality is uneven, e.g. "Fix typo in the changelog" is under Documentation,
  which is fine, but "fix pyright type errors" is under Bug Fixes and "Added python type
  annotation" under Maintenance. The internal `verify` checks the output against the *retrieved* set,
  so it can't catch a retrieval bug by itself. The cross-check above is what covers that.

### Unconfirmed observations (to check in Phase 2)

- **Matched PRs merged before the base tag date.** In the flask 3.0.3 → 3.1.0 run, some matched PRs
  have `merged_at` dates earlier than the base tag's date. Example: #5287 was merged 2023-10-07,
  but tag 3.0.3 is dated 2024-04-07. Status: **unconfirmed, not fixed.** To be checked against the
  logs in Phase 2: `list_merged_prs` output in `logs/run_20261202T182010Z.jsonl` and
  `logs/run_20261202T182306Z.jsonl`.
  Open question: are these PRs genuinely new in 3.1.0, or already shipped in 3.0.x? They are in
  the git range (not ancestors of the 3.0.3 tag), but their changes could have reached a 3.0.x
  release some other way, e.g. a cherry-pick or backport onto the stable branch.
  Related: "Things I got wrong" #2 assumes these PRs are correct to include. That assumption is
  also unverified.

## Phase 2 (2026-12-03)

### Batch: inputs.json and run_all.py

`inputs.json` has 27 inputs. They cover: unprefixed / `v`-prefixed / `jq-` / `tokio-` tag styles; tags on
different branches (flask, numpy, rails, pydantic); squash (fastapi, ruff, cli) vs merge commits (flask,
rails, click); few or zero PRs (got, express, django); 1000+-PR repos (ruff, numpy, rails, deno, cpython);
a wrong tag style (express `v4.21.0`, where GitHub returns **422, not 404**); reversed; same tag;
nonexistent tag; nonexistent repo. `run_all.py` runs them one after another, one subprocess each,
and builds the table from each run's JSONL log rather than from stdout.

**The first batch did not finish.** Claude Code killed the batch process because the machine was low on
memory. cpython was mid-scan at the time: its log has no `run_end`, and the scan had covered 397 commits.
The last 4 inputs (reversed, same-tag, missing tag, missing repo) never ran.
21/27 inputs finished. I rebuilt the table from the logs (`logs/run_20261202T1832*`–`T1859*`):
19 PASS, 1 Gemini 503 crash, 1 expected 422 error.

### Unconfirmed observation from Phase 1: resolved

Claim: "matched PRs have merged_at earlier than the base tag date". Log evidence from
`logs/run_20261202T182306Z.jsonl` (`list_merged_prs` output against `resolve_tag 3.0.3` date
2024-04-07): **17 of the 55** matched PRs were merged before that date. Each was then checked against the API:
- 16/17 have `base=main`, their merge commit is not an ancestor of 3.0.3, and no 3.0.x commit has the
  same title (the one exception is #5331 "use ruff linter and formatter", where a similarly titled
  commit also exists on 3.0.x; that is tooling only). Flask releases 3.0.x from a maintenance branch,
  and these PRs first ship in 3.1.0. **Not a bug**: a date earlier than the base tag is expected when
  tags sit on different branches.
- **#5461 "release version 3.0.3" IS wrong output.** `base=3.0.x`, and its **head commit is
  `c12a5d874c` = the 3.0.3 tag itself**. Only its merge commit (`61182249cb`, made after tagging)
  is in the range. So the 3.1.0 notes list a PR whose whole content shipped in 3.0.3.
  Confirmed, **not fixed** (see below for why another bug was chosen). A possible fix: drop a PR whose
  head commit is reachable from base.

### Bug: cherry-picked backports are silently dropped (wrong output, PASS anyway)

**Symptom (log).** `logs/run_20261202T184652Z.jsonl`, rails/rails v7.2.0..v7.2.1, saved as
`examples/before_fix.jsonl`:
```
compare_commits  -> total_commits 58, fetched 58
list_merged_prs  -> pages 59, prs_scanned 5900, matched 0        (161 s)
reconcile        -> issues null
verify           -> ok true, expected 0, found 0
final_output     -> "No merged pull requests in this range."
```
A patch release with 58 commits and no PRs, from the most PR-driven repo in the set, looked wrong.
pydantic v2.9.0..v2.9.1 (`logs/run_20261202T185330Z.jsonl`) showed the same thing: 7 commits, 0 PRs, PASS.
django 5.1..5.1.1 and got v14.4.0..v14.4.1 also gave 0, so I needed to tell real zeros from false ones.

**Hypothesis 1: pagination stopped too early** (the stop rule from Phase 1). *Killed.* The rails log shows
59 pages / 5900 PRs scanned, back to the oldest range commit (2024-08-06). An independent per-commit
check (`/commits/{sha}/pulls` for all 58 commits, keeping only PRs where `merge_commit_sha == sha`)
also finds **0**. So retrieval did exactly what it was designed to do. The design is what's wrong.

**Hypothesis 2: backports are cherry-picks with new SHAs.** *Confirmed.*
- rails: **44/58** range commits have subjects naming a PR ("Merge pull request #52524 from …").
  Range commit `b5a24fa15a` "Merge pull request #52524" has **1 parent**, so it is a
  cherry-pick of a merge, not a real merge. PR #52524: `base=main`, `merge_commit_sha=e27e39be40`,
  which is in neither tag's history ("diverged" vs v7.2.0). Its change shipped in v7.2.1, but the
  "merge_commit_sha in range" rule can never see it.
- pydantic: **6/7** range commits are cherry-picked squash commits ("Fix `Predicate` issue in
  `v2.9.0` (#10321)", …).
- django (28 commits) and got (2 commits): **0** subjects name a PR. Their zeros are correct.

**Why verify passed.** `verify` compares the notes against the set the agent *retrieved*. An empty
retrieval gives an empty, self-consistent output. (Phase 1 already flagged this as a limit.)

**Fix (small, two parts).**
1. New tool `prs_from_commit_subjects` (`github_tools.py`). It looks at range commits that no PR's
   `merge_commit_sha` accounts for and reads a PR number from the subject line. Only two shapes count:
   `^Merge pull request #N from ` and a trailing `(#N)`. Each number is **confirmed through the API**
   with `GET /pulls/N`: it must be in this repo and merged. A 404 or an unmerged PR is rejected
   and logged with the commit. Recovered PRs carry `"via": "commit_subject"` and the range commit
   SHA, so they can be told apart from `"via": "merge_commit"` in the log.
2. `verify` now also checks against the **commit range itself**, not only the retrieved set. Every PR
   number named in a range commit subject must be in the notes or in the `rejected` list
   (`unaccounted_subject_refs`). On the pre-fix rails run this check would have failed with 43
   unaccounted numbers instead of passing.

**After (log).** `logs/run_20261202T190826Z.jsonl`, saved as `examples/after_fix.jsonl`:
```
list_merged_prs           -> matched 0                      (unchanged: the original rule finds none)
prs_from_commit_subjects  -> unmatched 58, candidates 43, recovered 43, rejected []
verify                    -> ok true, expected 43, found 43, subject_refs 43, unaccounted []
```
pydantic v2.9.0..v2.9.1 (`logs/run_20261202T190713Z.jsonl`): 0 → **6** PRs (#10321, #10327, #10331,
#10337, #10339, #10347).
**Regression check** (`logs/results_20261203T004424.json`): flask ×3, httpx, jq, mdBook, got and
ripgrep give the same PR counts as before the fix (55/12/23/34/56/14/0/20). `recovered 0`,
`rejected []` on every one, so no extra PRs were added.

**Fixes considered and rejected.**
- *Match PRs by title against commit subjects*: titles change after merge and aren't unique
  ("Bump the github-actions group with 2 updates" appears 4× in flask 3.0.3..3.1.0).
- *Search API `"<sha>" type:pr`, or `/commits/{sha}/pulls` on the cherry-picked commit*: GitHub
  doesn't link a cherry-picked SHA to the original PR. The independent cross-check of all 58 rails
  commits returned 0 associated PRs.
- *Follow `(cherry picked from commit X)` trailers to the original SHA, then look up its PR*:
  more exact, but rails' cherry-picked merges don't carry the trailer (`b5a24fa15a`'s message ends
  "remove redundant comment"), and pydantic's squash cherry-picks don't either. It would cover neither failing case.
- *Trust subject numbers without the `/pulls/N` check*: `(#N)` can be an issue number, and
  unconfirmed numbers would break "verified against the GitHub API".
- *Use dates instead of ancestry*: already rejected in Phase 1, and backports can be merged long after
  the original PR.

**Known limits of the fix.** It only works when the backport subject keeps the PR number. It also lists
the *original* PR (merged into main), which is what a reader of the release notes wants, but that PR's
`merge_commit_sha` is not in the range, by definition. The #5461 class (PR whose head is already in
base) is still open.

### I got this wrong: my fix double-listed a backport (caught by the feature's comparison)

When I compared the old scan with the new per-commit lookup, numpy v2.1.0..v2.1.1 went 10 → 11. The
extra PR was **#27249**, added by `prs_from_commit_subjects`
(`logs/run_20261202T191752Z.jsonl`). Range commit "BUG: fix reference counting bug in
__array_interface__ implementation (#27249)" is a cherry-pick *inside* backport PR **#27266**, which
was already listed. So the same change appeared twice. My regression set for the fix had not included
numpy, which is the one repo with backport PRs. **Fix:** `prs_by_commit` records which merged PRs
each commit belongs to. A commit inside a listed PR counts as accounted for, and its subject is not used
for recovery, nor by the `verify` subject check. After: numpy back to 10 (`logs/results_20261203T005057.json`).
The paginated-scan fallback can't see PR membership, so for ranges over 500 commits this duplicate
can still happen.

### Feature: per-commit PR lookup in parallel (the costliest step)

**Log evidence.** In all 21 completed first-batch runs, `list_merged_prs` was **85–98% of wall time**.
Its cost follows repo churn (every PR *updated* since the oldest range commit), not the range:

| input | commits | scan pages | scan step | wall |
|---|---|---|---|---|
| ruff 0.6.0..0.6.1 | 14 | 137 | 325.7 s | 330.2 s |
| cli v2.60.0..v2.60.1 | 2 | 22 | 64.7 s | 69.1 s |
| express 4.21.0..4.21.1 | 2 | 12 | 43.6 s | 47.6 s |
| rails v7.2.0..v7.2.1 | 58 | 59 | 161.2 s | 163.6 s |
| cpython v3.13.0..v3.13.1 | 397 | n/a | never finished (process killed mid-scan) | n/a |

**Feature.** New tool `prs_by_commit`: `GET /commits/{sha}/pulls` for each range commit, on a
6-thread pool. It keeps merged PRs with `merge_commit_sha == sha` (the same rule as the scan). Cost is
about one call per commit. Ranges over `PER_COMMIT_MAX = 500` commits fall back to the scan. A
`strategy` event logs which path was taken and why.

**Result** (same inputs, from logs; "before" is the latest pre-feature run of each input):

| input | commits | wall before → after | PR-finding step | HTTP calls | PRs |
|---|---|---|---|---|---|
| ruff | 14 | 330.2 → **6.8 s** | 325.7 → 2.4 s | 140 → 17 | 14 = 14 |
| deno | 62 | 160.1 → 13.1 s | 152.7 → 7.9 s | 67 → 65 | 62 = 62 |
| rails | 58 | 171.6 → 37.3 s | 141.8 → 4.8 s | 105 → 104 | 43 = 43 |
| numpy | 22 | 123.5 → 6.6 s | 118.6 → 2.7 s | 51 → 25 | 10 = 10 |
| django | 28 | 119.4 → 4.7 s | 117.5 → 3.0 s | 43 → 31 | 0 = 0 |
| fastapi | 82 | 117.3 → 14.4 s | 111.1 → 8.0 s | 38 → 86 | 40 = 40 |
| flask | 163 | 26.2 → 22.4 s | 21.1 → 17.0 s | **10 → 167** | 55 = 55 |

12 inputs in total: **1360 s → 148 s**, same PR counts. Where both logged lists are complete (≤ 50 PRs),
the sets are identical for ruff, cli, django, express, numpy, click and tokio.

**Costs and what I found out.**
- flask is the counterexample. Its scan is cheap (6 pages), while per-commit needs 163 calls. Wall
  time still drops a little because of parallelism, but rate-limit use goes up 17×. That is why the
  500-commit cap exists. It's a guess, not a measured cutoff.
- **GitHub's commit→PR index is incomplete.** fastapi #12278: `GET /commits/0030f17…/pulls` returns
  `[]` for that PR's *own* merge commit. The scan found it, but per-commit didn't (39 vs 40). The subject
  recovery caught it (`(#12278)`), so the final notes are unchanged, and it is now logged as
  `via: merge_commit`. A PR whose merge commit has neither an index entry nor a PR number in its
  subject would be missed. This also weakens Phase 1's "independent cross-check", which used the same
  endpoint.
- rails is now dominated by `prs_from_commit_subjects` (43 sequential `/pulls/N` calls, ~25 s). It
  could run on the same pool. Not done, to keep the change small.

**Rejected alternatives for the feature.**
- *GraphQL `associatedPullRequests` with 100 commits per query*: fewer calls, but it's a second API
  surface and query language, and it depends on the same incomplete association index.
- *Search API `merged:>=date`*: date-based (rejected in Phase 1), capped at 1000 results, and has no
  `merge_commit_sha` (one extra call per PR).
- *On-disk cache of PR pages*: helps repeated runs only (flask was run 6+ times), and does nothing
  for the first run on ruff.
- *Retry/fallback for the LLM (the other failure in the logs)*: a real problem (below), but it
  happened once in 21 runs. The scan cost hit every run.

### Found in the logs, not fixed (the brief was one bug + one feature)

- **Gemini 503 kills the whole run.** requests v2.31.0..v2.32.0 (`logs/run_20261202T183455Z.jsonl`):
  `llm_call error=ServerError('503 UNAVAILABLE … high demand')` came 28 s *after* retrieval had found all
  64 PRs, and the run exited 1 with no notes. The notes can be produced without the LLM, because the
  code owns every PR line. Proposed: one retry with backoff, then render all PRs ungrouped under a single
  heading and log `degraded: true`.
- **Reversed tags give silent empty notes.** flask 3.1.0..3.0.3 exits 0, "No merged pull requests",
  PASS. The compare `status` is logged as `behind`, but nothing acts on it. Proposed: fail (or swap the
  tags) when status is `behind`, and warn when it is `diverged`.
- **Missing tag returns 422, not 404.** flask `v99.0.0` and express `v4.21.0` give
  `HTTPError('422 Client Error…')`, which is unclear for the user. Proposed: map 404/422 on `resolve_tag` to "tag
  not found in OWNER/REPO".
- **#5461 "release version 3.0.3" listed in 3.1.0 notes** (see above): PR head already in base.
- **Log filename collisions** (fixed, one line): files were named to the second and opened in
  append mode, so two runs started in the same second would share a file. The name now includes the PID.
- **Logged final output was truncated** (fixed): `final_output.notes` was cut at 4000 chars, so for
  deno/fastapi the log couldn't show the full output. `notes` and the new `pr_numbers` list are now
  logged in full.

### Parallelism: what runs in parallel and what must not

- **Parallel:** only the `/commits/{sha}/pulls` calls inside `prs_by_commit`. They are independent
  read-only GETs and order doesn't matter (results go into a dict keyed by PR number, then get sorted). The pool
  has 6 workers, kept small because GitHub's secondary rate limits penalise concurrency. The shared
  `http_calls` counter is behind a lock. The tool logs **one** event after all calls finish, so worker
  threads never write to the log file.
- **Must stay sequential:**
  - `resolve_tag` → `compare_commits` → PR lookup → subject recovery → LLM → render → verify.
    Each step needs the previous one's output: SHAs, then the commit list, then which commits are
    still unaccounted for.
  - Pagination inside `compare_commits` / `list_merged_prs`: the scan's stop rule depends on the
    previous page.
  - The LLM call: one call, and the free tier is rate-limited (it already returned a 503 under load).
  - The batch in `run_all.py`: runs are sequential so that they don't share GitHub and Gemini rate
    limits, and because the machine already ran out of memory once during a batch.
- **Could be parallel but isn't:** the `/pulls/N` calls in `prs_from_commit_subjects` (rails: ~25 s).

### What the LLM sees

Only `{number, title, labels}` for each PR, plus the repo name and the two tag names. It does not see
bodies, authors, SHAs, dates, URLs or tokens. Its output is used only to *group* the PRs and write a 1–3 sentence summary.
Every PR line is rendered by code. `reconcile` drops invented or duplicate numbers and puts omitted
ones under "Other". No run so far has needed a reconcile fix (`issues: []` everywhere).

### What the logs keep

One JSONL file per run (`logs/run_<UTC>_<pid>.jsonl`), one event per line:
- `input`, `plan`, `strategy` (which PR-finding path and why)
- `tool_call` (tool, input, output, ms, or `error`): `resolve_tag`, `compare_commits`, `prs_by_commit`
  or `list_merged_prs`, `prs_from_commit_subjects` (with `rejected` numbers and reasons)
- `llm_call` (model, full prompt, raw response, token counts, ms, or `error`), `reconcile` (repairs)
- `verify` (all checks, including `unaccounted_subject_refs`), `final_output` (full notes, `pr_numbers`,
  and `via` for any PR not found by its merge commit), `run_end` (status, wall time, tokens, GitHub
  call count)

Strings over 4000 chars and lists over 50 items are truncated (marked `[truncated N …]`), except
the final output. Secret values are scrubbed from every line. HTTP headers are never logged.

### Error handling choices

- **Fail loudly and log it:** any HTTP error, a missing tag or repo, or an LLM error ends the run with exit 1, a
  `run_end status=error` event with `repr(e)`, and the log path on stderr. The failing tool also logs its
  own `tool_call` with `error`.
- **Verify failure = exit 2,** separate from a crash, so a batch can tell "wrong output" from "no output".
- **Recover only what can be confirmed:** subject-derived PR numbers are kept only after `/pulls/N`
  confirms they are merged. Rejections are logged, never silently dropped.
- **Repair LLM output, never trust it:** see `reconcile`.
- **No retries yet** (see the 503 above). That's a deliberate gap, not an oversight: I wanted to see
  failures in the logs first.

### Final batch (final code, 26 inputs, cpython excluded)

`examples/results_table.txt` / `logs/results_20261203T010902.json`. 23/26 exit 0 with verify PASS.
3/26 exit 1, all of them input errors: express `v4.21.0` and flask `v99.0.0` (`HTTPError 422`), and
`pallets/no-such-repo-xyz` (`LookupError 404`). Total wall time 240.7 s, 35,802 Gemini tokens,
1,125 GitHub calls. flask-reversed exits 0 with 0 PRs and PASS (the known unfixed issue). cpython was
excluded because its first-batch run was killed for low memory.

### Wrong output in the final code: requests #6587 missed (commit->PR index, second case)

requests v2.31.0..v2.32.0: the Phase 2 scan run found **64** PRs (`logs/run_20261202T183455Z.jsonl`),
but the final code finds **63** (`logs/run_20261202T193509Z_14212.jsonl`, verify PASS). The missing
one is **#6587** "Unit test for string containing multi-byte UTF-8 #6586" (`base=main`, merge commit
`f6707042d8`, which is in range). `GET /commits/f6707042d8/pulls` returns only **#6589**, a different
merged PR that also contains that commit. So:
1. `prs_by_commit` never sees #6587.
2. The commit counts as "accounted for" by #6589. The log shows `prs_from_commit_subjects
   unmatched_commits: 0`.
3. Its subject has no `(#N)` either.
The notes therefore miss a merged PR, and verify passes. This is the same weakness as fastapi #12278 (an
incomplete commit->PR index), but here the subject backstop can't help. **Not fixed.** One possible fix:
for each listed PR, also check the scan's rule (`merge_commit_sha` in range) for PRs that GitHub
reports as containing a range commit. That still wouldn't surface #6587, because the index never names it.
The only reliable option is the paginated scan, which is the slow path the feature replaced.
