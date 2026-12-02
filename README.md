# release-notes-agent

Given a public GitHub repo and two tags, produces release notes that name every merged pull
request between them (number, title, link), verified against the GitHub API.

## Run it (Python 3.11; works in bash and PowerShell)

```
pip install -r requirements.txt
cp .env.example .env
# now open .env and replace the two placeholders with your GitHub token and Gemini API key
python agent.py pallets/flask 3.0.3 3.1.0 -o release_notes.md
```

The notes go to stdout (and to `-o FILE` if given). A `[verify] PASS/FAIL` line goes to stderr,
and the exit code is 0 for a pass, 2 if verification failed, 1 on error.
Optional: set `GEMINI_MODEL` in `.env` (default `gemini-3.5-flash-lite`).

## How it works

```
input -> plan -> resolve_tag x2 -> compare_commits (paginated)
      -> prs_by_commit (parallel /commits/{sha}/pulls; <= 500 commits)
         or list_merged_prs (paginated scan of closed PRs; > 500 commits)
      -> prs_from_commit_subjects (cherry-picked backports: PR # from the commit subject,
         confirmed merged via /pulls/N)
      -> Gemini groups PRs into sections (sees only number, title, labels)
      -> code renders each line from API data -> verify -> output
```

* The LLM only picks the section for each PR and writes a short summary. Every PR line
  (number, title, link) is written by code from GitHub data, so the LLM can't produce a wrong link.
* `reconcile` repairs the LLM output: unknown or duplicate numbers are dropped, and missing PRs go to "Other".
* `verify` parses the final markdown and checks that the set of linked PRs equals the set retrieved
  from the API, with no extras or duplicates, every link pointing at the right repo and number,
  and every title present word for word. It also checks against the commit range itself: every PR number named in the
  subject of a commit that no listed PR accounts for must be in the notes, or must have been explicitly rejected.

## Logs

Each run writes `logs/run_<UTC timestamp>_<pid>.jsonl`, one JSON event per line: `input`, `plan`,
`strategy`, `tool_call` (input, output, ms; long fields are truncated), `llm_call` (prompt, response,
token counts), `reconcile`, `verify`, `final_output` (full notes and PR numbers, never truncated),
`run_end` (wall time, tokens, HTTP call count).
Tokens are never logged: request headers aren't recorded, and every line is scrubbed of the
`.env` secret values before it is written.

## Batch evaluation

```bash
python run_all.py                       # every input in inputs.json (27 inputs; slow: big repos)
python run_all.py --only rails-stable,pydantic-patch
```
This prints a table (repo, tags, exit code, PRs, verify, wall time, tokens, GitHub calls, error), built from
each run's log, and saves it to `logs/results_<time>.json`.
`examples/before_fix.jsonl` / `examples/after_fix.jsonl` show the cherry-pick bug before and after
the fix. `examples/before_fix_src/` is the pre-fix code (`python examples/before_fix_src/agent.py …`).

Files: `agent.py` (flow, strategy, reconcile, render, verify), `github_tools.py` (retrieval tools),
`run_all.py` + `inputs.json` (batch),
`llm.py` (Gemini), `runlog.py` (JSONL logger).
