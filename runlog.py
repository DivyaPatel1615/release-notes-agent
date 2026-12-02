"""One JSONL log file per run. Every event is one line: {"ts", "event", ...}."""
import json
import os
import time
from datetime import datetime, timezone

MAX_FIELD_CHARS = 4000  # truncate any single string/list repr beyond this
FULL_FIELDS = {"notes", "pr_numbers"}  # the final output is never truncated: logs must check it


def _secrets() -> list[str]:
    return [v for k in ("GITHUB_TOKEN", "GEMINI_API_KEY") if (v := os.environ.get(k))]


def _scrub(text: str) -> str:
    for s in _secrets():
        text = text.replace(s, "[REDACTED]")
    return text


def _truncate(obj):
    """Keep logs readable: long strings/lists are cut and marked."""
    if isinstance(obj, str):
        if len(obj) > MAX_FIELD_CHARS:
            return obj[:MAX_FIELD_CHARS] + f"...[truncated {len(obj) - MAX_FIELD_CHARS} chars]"
        return obj
    if isinstance(obj, list):
        if len(obj) > 50:
            return [_truncate(x) for x in obj[:50]] + [f"...[truncated {len(obj) - 50} items]"]
        return [_truncate(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _truncate(v) for k, v in obj.items()}
    return obj


class RunLog:
    def __init__(self, log_dir: str = "logs"):
        os.makedirs(log_dir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        # pid in the name: two runs started in the same second must not share (append to) a file.
        self.path = os.path.join(log_dir, f"run_{stamp}_{os.getpid()}.jsonl")
        self.t0 = time.perf_counter()
        self._fh = open(self.path, "a", encoding="utf-8")

    def event(self, event: str, **fields):
        fields = {k: (v if k in FULL_FIELDS else _truncate(v)) for k, v in fields.items()}
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        # Scrub after serialising so a secret can never reach disk, wherever it hides.
        self._fh.write(_scrub(json.dumps(rec, default=str)) + "\n")
        self._fh.flush()

    def elapsed(self) -> float:
        return round(time.perf_counter() - self.t0, 3)

    def close(self):
        self._fh.close()
