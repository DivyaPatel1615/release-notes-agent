"""Gemini call: groups PRs into sections. Sees only number, title, labels."""
import json
import os
import time

from google import genai
from google.genai import types

DEFAULT_MODEL = "gemini-3.5-flash-lite"

PROMPT = """You are writing release notes for the GitHub repository {repo}, {base} -> {head}.
Below is a JSON list of every merged pull request in that range (number, title, labels).

Group them into sections such as "Features", "Bug Fixes", "Documentation",
"Maintenance / CI / Dependencies". Use labels when present, otherwise infer from the title.
Rules:
- Every PR number must appear in exactly one section. Do not invent numbers.
- Omit empty sections.
- Also write a 1-3 sentence "summary" of the release, based only on the titles.
Return JSON: {{"summary": str, "sections": [{{"title": str, "prs": [int, ...]}}]}}

PRs:
{prs}
"""


def group_prs(log, repo: str, base: str, head: str, prs: list[dict]) -> dict:
    model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    # Data minimisation: only these three fields ever leave for the LLM.
    llm_view = [{"number": p["number"], "title": p["title"], "labels": p["labels"]} for p in prs]
    prompt = PROMPT.format(repo=repo, base=base, head=head, prs=json.dumps(llm_view, indent=1))

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    t = time.perf_counter()
    try:
        resp = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2),
        )
    except Exception as e:
        log.event("llm_call", model=model, input=prompt, error=repr(e),
                  ms=round((time.perf_counter() - t) * 1000))
        raise
    ms = round((time.perf_counter() - t) * 1000)
    u = resp.usage_metadata
    tokens = {
        "prompt": getattr(u, "prompt_token_count", None),
        "output": getattr(u, "candidates_token_count", None),
        "thinking": getattr(u, "thoughts_token_count", None),
        "total": getattr(u, "total_token_count", None),
    }
    log.event("llm_call", model=model, input=prompt, output=resp.text, tokens=tokens, ms=ms)
    return {"result": json.loads(resp.text), "tokens": tokens, "model": model}
