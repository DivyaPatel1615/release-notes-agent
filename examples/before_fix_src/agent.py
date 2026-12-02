"""Release-notes agent.

Usage: python agent.py OWNER/REPO BASE_TAG HEAD_TAG [-o notes.md]

Flow: input -> plan -> retrieval tools -> LLM groups -> render -> verify -> output.
The LLM only decides grouping/summary; every PR line (number, title, link) is rendered
by code from GitHub API data, then verified against the retrieved PR set.
"""
import argparse
import re
import sys

from dotenv import load_dotenv

from github_tools import GitHub
from llm import group_prs
from runlog import RunLog


def make_plan(repo, base, head):
    return [
        f"resolve_tag: {repo}@{base} -> base sha",
        f"resolve_tag: {repo}@{head} -> head sha",
        "compare_commits: list every commit in base...head (paginated)",
        "list_merged_prs: closed PRs (paginated, newest-updated first) whose merge_commit_sha "
        "is in the compare range; stop once a page is older than the oldest range commit",
        "llm: group PRs (number, title, labels only) into sections + summary",
        "render: write markdown with number/title/link from API data",
        "verify: rendered PR set == API PR set, links match",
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


def verify(markdown, prs, repo):
    """Parse the final markdown back and compare to the API-retrieved PR set."""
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
    ok = not (missing or extra or dupes or problems)
    return {"ok": ok, "expected": len(expected), "found": len(found),
            "missing": missing, "extra": extra, "duplicates": dupes, "problems": problems}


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
        since = cmp_["oldest_commit_date"] or base["date"]
        pr_res = gh.list_merged_prs(args.repo, since, set(cmp_["shas"]))
        prs = pr_res["prs"]

        if prs:
            llm = group_prs(log, args.repo, args.base, args.head, prs)
            tokens = llm["tokens"]
            sections, issues = reconcile(llm["result"].get("sections", []), prs)
            summary = llm["result"].get("summary", "")
        else:
            sections, issues, summary = [], [], "No merged pull requests in this range."
        log.event("reconcile", issues=issues)

        notes = render(args.repo, args.base, args.head, summary, sections, prs)
        check = verify(notes, prs, args.repo)
        log.event("verify", **check)

        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(notes)
        log.event("final_output", notes=notes, verified=check["ok"])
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
