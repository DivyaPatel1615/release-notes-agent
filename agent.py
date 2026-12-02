"""Release-notes agent.

Usage: python agent.py OWNER/REPO BASE_TAG HEAD_TAG [-o release_notes.md]

Flow: input -> plan -> retrieval tools -> LLM groups -> render -> verify -> output.
The LLM only decides grouping/summary; every PR line (number, title, link) is rendered
by code from GitHub API data, then verified against the retrieved PR set.
"""
import argparse
import re
import sys

from dotenv import load_dotenv

from github_tools import GitHub, pr_ref
from llm import group_prs
from runlog import RunLog

# Per-commit lookup costs one call per commit. Above this many commits, the paginated PR scan
# (cost ~ PRs updated since the oldest commit) is likely cheaper and uses less rate limit.
PER_COMMIT_MAX = 500


def make_plan(repo, base, head):
    return [
        f"resolve_tag: {repo}@{base} -> base sha",
        f"resolve_tag: {repo}@{head} -> head sha",
        "compare_commits: list every commit in base...head (paginated)",
        f"find merged PRs whose merge_commit_sha is in range: prs_by_commit (parallel "
        f"/commits/{{sha}}/pulls) if <= {PER_COMMIT_MAX} commits, else list_merged_prs (paginated "
        "scan of closed PRs, stop once a page is older than the oldest range commit)",
        "prs_from_commit_subjects: range commits no PR accounts for (cherry-picked backports) -> "
        "PR number from subject, confirmed merged via /pulls/N",
        "llm: group PRs (number, title, labels only) into sections + summary",
        "render: write markdown with number/title/link from API data",
        "verify: rendered PR set == API PR set, links match; every PR named in a range commit "
        "subject is in the notes or explicitly rejected",
    ]


def reconcile(sections, prs):
    """Repair LLM output: drop unknown/duplicate numbers, put missing PRs in 'Other'."""
    known = {p["number"] for p in prs}
    seen, fixed, issues = set(), [], []
    for s in sections:
        nums = []
        for n in s.get("prs", []):
            try:
                n = int(n)
            except (TypeError, ValueError):
                issues.append(f"non-integer PR ref {n!r}")
                continue
            if n not in known:
                issues.append(f"LLM invented PR #{n}")
            elif n in seen:
                issues.append(f"LLM duplicated PR #{n}")
            else:
                seen.add(n)
                nums.append(n)
        if nums:
            fixed.append({"title": s.get("title") or "Other", "prs": nums})
    missing = sorted(known - seen)
    if missing:
        issues.append(f"LLM omitted {len(missing)} PRs: {missing}")
        fixed.append({"title": "Other", "prs": missing})
    return fixed, issues


def render(repo, base, head, summary, sections, prs):
    by_num = {p["number"]: p for p in prs}
    out = [f"# Release notes: {repo} {base} → {head}", ""]
    if summary:
        out += [summary.strip(), ""]
    for s in sections:
        out += [f"## {s['title']}", ""]
        for n in s["prs"]:
            p = by_num[n]
            out.append(f"- {p['title']} ([#{n}]({p['url']}))")
        out.append("")
    out.append(f"_{len(prs)} merged pull requests._")
    return "\n".join(out) + "\n"


LINE_RE = re.compile(r"\[#(\d+)\]\((https://github\.com/[^)]+/pull/(\d+))\)")


def verify(markdown, prs, repo, subjects=(), rejected=()):
    """Parse the final markdown back and compare to the API-retrieved PR set.
    Also check against the commit range itself (not only the retrieved set): every PR number named
    by the subject of a commit no listed PR accounts for must be in the notes or explicitly rejected."""
    expected = {p["number"]: p for p in prs}
    found = {}
    problems = []
    for m in LINE_RE.finditer(markdown):
        n, url, url_n = int(m.group(1)), m.group(2), int(m.group(3))
        if n != url_n:
            problems.append(f"#{n} links to pull/{url_n}")
        if not url.lower().startswith(f"https://github.com/{repo.lower()}/pull/"):
            problems.append(f"#{n} link points outside {repo}")
        found[n] = found.get(n, 0) + 1
    missing = sorted(set(expected) - set(found))
    extra = sorted(set(found) - set(expected))
    dupes = sorted(n for n, c in found.items() if c > 1)
    for n in set(expected) & set(found):
        if expected[n]["title"] not in markdown:
            problems.append(f"#{n} title not present verbatim")
    named = {n for s in subjects if (n := pr_ref(s)) is not None}
    unaccounted = sorted(named - set(found) - set(rejected))
    ok = not (missing or extra or dupes or problems or unaccounted)
    return {"ok": ok, "expected": len(expected), "found": len(found),
            "missing": missing, "extra": extra, "duplicates": dupes, "problems": problems,
            "subject_refs": len(named), "unaccounted_subject_refs": unaccounted}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("repo", help="OWNER/REPO, e.g. pallets/flask")
    ap.add_argument("base", help="older tag")
    ap.add_argument("head", help="newer tag")
    ap.add_argument("-o", "--out", help="write notes to this file")
    args = ap.parse_args(argv)

    load_dotenv()
    log = RunLog()
    log.event("input", repo=args.repo, base=args.base, head=args.head)
    plan = make_plan(args.repo, args.base, args.head)
    log.event("plan", steps=plan)

    gh = GitHub(log)
    tokens = None
    try:
        base = gh.resolve_tag(args.repo, args.base)
        head = gh.resolve_tag(args.repo, args.head)
        cmp_ = gh.compare_commits(args.repo, base["sha"], head["sha"])
        if cmp_["fetched"] < cmp_["total_commits"]:
            log.event("warning", msg="compare returned fewer commits than total",
                      fetched=cmp_["fetched"], total=cmp_["total_commits"])
        if len(cmp_["shas"]) <= PER_COMMIT_MAX:
            log.event("strategy", choice="prs_by_commit", commits=len(cmp_["shas"]),
                      reason=f"<= {PER_COMMIT_MAX} commits: cost bounded by commit count")
            pr_res = gh.prs_by_commit(args.repo, cmp_["shas"])
        else:
            log.event("strategy", choice="list_merged_prs", commits=len(cmp_["shas"]),
                      reason=f"> {PER_COMMIT_MAX} commits: paginated scan likely cheaper")
            since = cmp_["oldest_commit_date"] or base["date"]
            pr_res = gh.list_merged_prs(args.repo, since, set(cmp_["shas"]))
        prs = pr_res["prs"]
        # Commits accounted for: merge commits of listed PRs, plus (per-commit strategy only)
        # commits that belong to a listed PR. The scan fallback can't see membership.
        accounted = {p["merge_commit_sha"] for p in prs} | set(pr_res.get("accounted_commits", []))
        unmatched = [(sha, subj) for sha, subj in zip(cmp_["shas"], cmp_["subjects"])
                     if sha not in accounted]
        rec = gh.prs_from_commit_subjects(args.repo, unmatched, {p["number"] for p in prs})
        prs = sorted(prs + rec["prs"], key=lambda p: p["number"])
        rejected = [r["number"] for r in rec["rejected"]]

        if prs:
            llm = group_prs(log, args.repo, args.base, args.head, prs)
            tokens = llm["tokens"]
            sections, issues = reconcile(llm["result"].get("sections", []), prs)
            summary = llm["result"].get("summary", "")
        else:
            sections, issues, summary = [], [], "No merged pull requests in this range."
        log.event("reconcile", issues=issues)

        notes = render(args.repo, args.base, args.head, summary, sections, prs)
        check = verify(notes, prs, args.repo, [subj for _, subj in unmatched], rejected)
        log.event("verify", **check)

        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(notes)
        log.event("final_output", notes=notes, pr_numbers=[p["number"] for p in prs],
                  via={p["number"]: p.get("via") for p in prs if p.get("via") != "merge_commit"},
                  verified=check["ok"])
        log.event("run_end", status="ok", wall_time_s=log.elapsed(), tokens=tokens,
                  github_http_calls=gh.http_calls, prs=len(prs))
        sys.stdout.reconfigure(encoding="utf-8")
        print(notes)
        print(f"[verify] {'PASS' if check['ok'] else 'FAIL'}: {check['found']}/{check['expected']} PRs"
              f" | log: {log.path}", file=sys.stderr)
        return 0 if check["ok"] else 2
    except Exception as e:
        log.event("run_end", status="error", error=repr(e), wall_time_s=log.elapsed(),
                  tokens=tokens, github_http_calls=gh.http_calls)
        print(f"error: {e} | log: {log.path}", file=sys.stderr)
        return 1
    finally:
        log.close()


if __name__ == "__main__":
    sys.exit(main())
