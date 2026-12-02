"""Retrieval tools over the GitHub REST API. Each tool call is logged with input and output."""
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

API = "https://api.github.com"

# A commit subject that names the PR it came from: a (possibly cherry-picked) GitHub merge commit,
# or a squash commit "Title (#123)". Only the subject line, only these two shapes.
PR_REF_RE = re.compile(r"^Merge pull request #(\d+) from |\(#(\d+)\)\s*$")


def pr_ref(subject: str) -> int | None:
    m = PR_REF_RE.search(subject)
    return int(m.group(1) or m.group(2)) if m else None


def _pr_record(p: dict, via: str) -> dict:
    return {"number": p["number"], "title": p["title"], "url": p["html_url"],
            "labels": [l["name"] for l in p.get("labels", [])],
            "merged_at": p["merged_at"], "merge_commit_sha": p["merge_commit_sha"],
            "author": (p.get("user") or {}).get("login"), "via": via}


class GitHub:
    def __init__(self, log):
        self.log = log
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        })
        self.http_calls = 0
        self._lock = threading.Lock()  # http_calls is bumped from worker threads

    def _get(self, path: str, params: dict | None = None) -> requests.Response:
        # Headers (with the token) are never logged; only path + params.
        r = self.session.get(f"{API}{path}", params=params, timeout=30)
        with self._lock:
            self.http_calls += 1
        if r.status_code == 404:
            raise LookupError(f"404 Not Found: {path}")
        r.raise_for_status()
        return r

    def _tool(self, name, inputs, fn):
        t = time.perf_counter()
        try:
            out = fn()
        except Exception as e:
            self.log.event("tool_call", tool=name, input=inputs, error=repr(e),
                           ms=round((time.perf_counter() - t) * 1000))
            raise
        self.log.event("tool_call", tool=name, input=inputs, output=out,
                       ms=round((time.perf_counter() - t) * 1000))
        return out

    # ---- tool: resolve a tag (or any ref) to a commit sha + committer date ----
    def resolve_tag(self, repo: str, tag: str) -> dict:
        def run():
            c = self._get(f"/repos/{repo}/commits/{tag}").json()
            return {"tag": tag, "sha": c["sha"], "date": c["commit"]["committer"]["date"]}
        return self._tool("resolve_tag", {"repo": repo, "tag": tag}, run)

    # ---- tool: all commits reachable from head but not base (paginated) ----
    def compare_commits(self, repo: str, base_sha: str, head_sha: str) -> dict:
        def run():
            shas, subjects, dates, page, pages = [], [], [], 1, 0
            total = None
            while True:
                data = self._get(f"/repos/{repo}/compare/{base_sha}...{head_sha}",
                                 {"per_page": 100, "page": page}).json()
                pages += 1
                total = data["total_commits"]
                batch = [c["sha"] for c in data["commits"]]
                shas.extend(batch)
                subjects.extend((c["commit"]["message"].splitlines() or [""])[0]
                                for c in data["commits"])
                dates.extend(c["commit"]["committer"]["date"] for c in data["commits"])
                if len(batch) < 100 or len(shas) >= total:
                    break
                page += 1
            return {"total_commits": total, "fetched": len(shas), "pages": pages,
                    "status": data["status"], "oldest_commit_date": min(dates, default=None),
                    "shas": shas, "subjects": subjects}
        return self._tool("compare_commits", {"repo": repo, "base": base_sha, "head": head_sha}, run)

    # ---- tool: merged PRs whose merge commit lies in the compare range (paginated) ----
    def list_merged_prs(self, repo: str, since_iso: str, commit_shas: set[str]) -> dict:
        """Walk closed PRs newest-updated first. A PR in range has its merge commit in range, so
        merged_at >= oldest range commit date (since_iso), and updated_at >= merged_at. Once a page
        is entirely older than since_iso, no later page can hold a PR in range.
        (Not the base tag's date: the base tag may sit on another branch, so in-range PRs can
        predate it -- seen with pallets/flask #5287, merged 6 months before tag 3.0.3.)"""
        def run():
            prs, page, scanned = [], 1, 0
            while True:
                batch = self._get(f"/repos/{repo}/pulls", {
                    "state": "closed", "sort": "updated", "direction": "desc",
                    "per_page": 100, "page": page}).json()
                scanned += len(batch)
                for p in batch:
                    if p.get("merged_at") and p.get("merge_commit_sha") in commit_shas:
                        prs.append(_pr_record(p, "merge_commit"))
                if len(batch) < 100 or all(p["updated_at"] < since_iso for p in batch):
                    break
                page += 1
            prs.sort(key=lambda p: p["number"])
            return {"pages": page, "prs_scanned": scanned, "matched": len(prs), "prs": prs}
        return self._tool("list_merged_prs", {"repo": repo, "since": since_iso,
                                              "range_commits": len(commit_shas)}, run)

    # ---- tool: merged PRs found per commit, in parallel (cost ~ commits, not repo churn) ----
    def prs_by_commit(self, repo: str, shas: list[str], workers: int = 6) -> dict:
        """For each range commit, GET /commits/{sha}/pulls and keep merged PRs whose
        merge_commit_sha == sha. Same match rule as list_merged_prs, but the number of calls is
        bounded by the commit count. The scan's cost grows with how many PRs were *updated* since
        the oldest commit (ruff 0.6.0..0.6.1: 14 commits, 137 pages, 326 s). Calls are independent
        reads, so they run on a small thread pool, kept small to respect GitHub's secondary rate limits."""
        def one(sha):
            return sha, self._get(f"/repos/{repo}/commits/{sha}/pulls", {"per_page": 100}).json()

        def run():
            prs, member_of = {}, {}
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for sha, pulls in pool.map(one, shas):
                    member_of[sha] = {p["number"] for p in pulls if p.get("merged_at")}
                    for p in pulls:
                        if p.get("merged_at") and p.get("merge_commit_sha") == sha:
                            prs[p["number"]] = _pr_record(p, "merge_commit")
            out = sorted(prs.values(), key=lambda p: p["number"])
            # A commit inside a listed PR (e.g. a cherry-pick inside a backport PR) is accounted
            # for; its subject must not add the original PR again (numpy v2.1.1: #27266 + #27249).
            accounted = [s for s in shas if member_of[s] & prs.keys()]
            return {"calls": len(shas), "workers": workers, "matched": len(out),
                    "accounted_commits": accounted, "prs": out}
        return self._tool("prs_by_commit", {"repo": repo, "range_commits": len(shas),
                                            "workers": workers}, run)

    # ---- tool: PRs named by subjects of range commits that no merged PR accounts for ----
    def prs_from_commit_subjects(self, repo: str, commits: list[tuple[str, str]],
                                 known: set[int]) -> dict:
        """Backports cherry-picked onto a release branch get new SHAs, so the original PR's
        merge_commit_sha is never in range (rails v7.2.0..v7.2.1: 44/58 commits, 0 PRs found).
        Recover them from the commit subject, then confirm each number via the API: it must be a
        PR in this repo and merged. Issue numbers or unmerged PRs are rejected and logged."""
        def run():
            refs = {}
            for sha, subj in commits:
                n = pr_ref(subj)
                if n is not None and n not in known:
                    refs.setdefault(n, sha)
            prs, rejected = [], []
            for n, sha in sorted(refs.items()):
                try:
                    p = self._get(f"/repos/{repo}/pulls/{n}").json()
                except LookupError:
                    rejected.append({"number": n, "commit": sha, "reason": "not a PR (404)"})
                    continue
                if not p.get("merged_at"):
                    rejected.append({"number": n, "commit": sha, "reason": "PR not merged"})
                    continue
                # merge_commit_sha == this range commit: a direct match the commit->PR index missed
                # (fastapi #12278: /commits/{sha}/pulls returned [] for its own merge commit).
                via = "merge_commit" if p["merge_commit_sha"] == sha else "commit_subject"
                rec = _pr_record(p, via)
                rec["range_commit"] = sha
                prs.append(rec)
            return {"unmatched_commits": len(commits), "candidates": len(refs),
                    "recovered": len(prs), "rejected": rejected, "prs": prs}
        return self._tool("prs_from_commit_subjects",
                          {"repo": repo, "unmatched_commits": len(commits), "known": len(known)}, run)
