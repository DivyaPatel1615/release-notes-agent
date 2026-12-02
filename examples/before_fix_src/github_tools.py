"""Retrieval tools over the GitHub REST API. Each tool call is logged with input and output."""
import os
import time

import requests

API = "https://api.github.com"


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

    def _get(self, path: str, params: dict | None = None) -> requests.Response:
        # Headers (with the token) are never logged; only path + params.
        r = self.session.get(f"{API}{path}", params=params, timeout=30)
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
            shas, dates, page, pages = [], [], 1, 0
            total = None
            while True:
                data = self._get(f"/repos/{repo}/compare/{base_sha}...{head_sha}",
                                 {"per_page": 100, "page": page}).json()
                pages += 1
                total = data["total_commits"]
                batch = [c["sha"] for c in data["commits"]]
                shas.extend(batch)
                dates.extend(c["commit"]["committer"]["date"] for c in data["commits"])
                if len(batch) < 100 or len(shas) >= total:
                    break
                page += 1
            return {"total_commits": total, "fetched": len(shas), "pages": pages,
                    "status": data["status"], "oldest_commit_date": min(dates, default=None),
                    "shas": shas}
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
                        prs.append({
                            "number": p["number"], "title": p["title"], "url": p["html_url"],
                            "labels": [l["name"] for l in p.get("labels", [])],
                            "merged_at": p["merged_at"], "merge_commit_sha": p["merge_commit_sha"],
                            "author": (p.get("user") or {}).get("login"),
                        })
                if len(batch) < 100 or all(p["updated_at"] < since_iso for p in batch):
                    break
                page += 1
            prs.sort(key=lambda p: p["number"])
            return {"pages": page, "prs_scanned": scanned, "matched": len(prs), "prs": prs}
        return self._tool("list_merged_prs", {"repo": repo, "since": since_iso,
                                              "range_commits": len(commit_shas)}, run)
