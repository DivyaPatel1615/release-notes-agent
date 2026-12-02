"""Run every input in inputs.json through agent.py and print a results table.

Usage: python run_all.py [inputs.json] [--only id1,id2] [--timeout SECONDS]

Runs are sequential: each is a separate process with its own log, and running them one at a
time keeps us under GitHub and Gemini free-tier rate limits. The table is built from each
run's JSONL log, not from stdout, so it shows what the logs actually recorded.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time

LOG_RE = re.compile(r"log: (\S+\.jsonl)")


def summarize(log_path):
    row = {"prs": None, "verify": None, "wall_s": None, "tokens": None, "gh_calls": None,
           "pages": None, "error": None, "warnings": []}
    with open(log_path, encoding="utf-8") as f:
        events = [json.loads(l) for l in f if l.strip()]
    for e in events:
        if e["event"] == "tool_call" and e.get("tool") == "list_merged_prs" and "output" in e:
            row["pages"] = e["output"]["pages"]
        if e["event"] == "warning":
            row["warnings"].append(e.get("msg"))
        if e["event"] == "verify":
            row["verify"] = "PASS" if e["ok"] else "FAIL"
        if e["event"] == "run_end":
            row["wall_s"] = e.get("wall_time_s")
            row["tokens"] = (e.get("tokens") or {}).get("total")
            row["gh_calls"] = e.get("github_http_calls")
            row["prs"] = e.get("prs")
            row["error"] = e.get("error")
    row["events"] = len(events)
    row["inputs_in_log"] = sum(e["event"] == "input" for e in events)
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="?", default="inputs.json")
    ap.add_argument("--only", help="comma-separated input ids")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args()

    with open(args.inputs, encoding="utf-8") as f:
        inputs = json.load(f)
    if args.only:
        keep = set(args.only.split(","))
        inputs = [i for i in inputs if i["id"] in keep]

    rows = []
    for inp in inputs:
        before = set(glob.glob("logs/*.jsonl"))
        t = time.perf_counter()
        try:
            p = subprocess.run([sys.executable, "agent.py", inp["repo"], inp["base"], inp["head"]],
                               capture_output=True, text=True, encoding="utf-8",
                               timeout=args.timeout)
            code, err = p.returncode, p.stderr
        except subprocess.TimeoutExpired:
            code, err = "timeout", ""
        m = LOG_RE.search(err)
        new = sorted(set(glob.glob("logs/*.jsonl")) - before)
        log_path = m.group(1) if m else (new[-1] if new else None)
        row = {"id": inp["id"], "repo": inp["repo"], "tags": f"{inp['base']}..{inp['head']}",
               "exit": code, "log": log_path, "outer_s": round(time.perf_counter() - t, 1)}
        if log_path and os.path.exists(log_path):
            row.update(summarize(log_path))
        rows.append(row)
        print(f"  done {inp['id']:<20} exit={code} prs={row.get('prs')} "
              f"verify={row.get('verify')} {row['outer_s']}s", file=sys.stderr, flush=True)

    cols = [("id", 20), ("tags", 26), ("exit", 7), ("prs", 5), ("verify", 6), ("wall_s", 7),
            ("tokens", 6), ("gh_calls", 8), ("pages", 5), ("error", 60)]
    print(" ".join(f"{c:<{w}}" for c, w in cols))
    for r in rows:
        print(" ".join(f"{str(r.get(c) if r.get(c) is not None else '-')[:w]:<{w}}" for c, w in cols))
    os.makedirs("logs", exist_ok=True)
    out = f"logs/results_{time.strftime('%Y%m%dT%H%M%S')}.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    print(f"\nresults: {out}")


if __name__ == "__main__":
    main()
