#!/usr/bin/env python3
"""Pick OpenRouter models that are free *and actually answering* right now.

Why this exists: the Graphify workflow used to hard-code one ":free" model.
OpenRouter rotates its free models in and out, so every few weeks the pinned
one got pulled (404 "This model is unavailable for free") and every run failed
until someone edited the workflow by hand. This script asks OpenRouter which
models are free today, sends each a tiny test request, and prints the ones
that respond, best first. The workflow then tries them in order.

Inputs (environment):
  OPENROUTER_API_KEY   required, used for the test requests
  PREFERRED_MODEL      optional, tried first (repo variable GRAPHIFY_OPENROUTER_MODEL)
  MAX_MODELS           optional, how many working models to return (default 3)

Output: the working model ids, one per line, on stdout. Also written to
$GITHUB_OUTPUT as "models" when running inside GitHub Actions.
Exits 1 if no free model answered, except when the account's free daily
request limit is used up: then it exits 0 with no models and writes
"limited=true", so the workflow can skip the build instead of failing.

Standard library only, so it runs before anything is pip-installed.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "https://openrouter.ai/api/v1"
MIN_CONTEXT = 32_000      # graphify sends sizeable chunks of notes per request
MAX_PROBES = 10           # don't burn the free daily request allowance on probing
FREE_ROUTER = "openrouter/free"  # OpenRouter's own "any free model" router


def log(msg):
    print(f"[pick-model] {msg}", file=sys.stderr)


def http_json(url, payload=None, key=None, timeout=45):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def is_free(model):
    """Only OpenRouter's ":free" variants, with every listed price at zero.

    Some paid models (e.g. per-request or audio-priced ones) show zero
    prompt/completion prices but still need credits, so the slug matters.
    """
    if not model.get("id", "").endswith(":free"):
        return False
    p = model.get("pricing") or {}
    try:
        return all(float(v) == 0 for v in p.values() if v not in (None, ""))
    except (TypeError, ValueError):
        return False


def is_text_model(model):
    arch = model.get("architecture") or {}
    ins = arch.get("input_modalities") or ["text"]
    outs = arch.get("output_modalities") or ["text"]
    return "text" in ins and "text" in outs


def expiring_soon(model):
    exp = model.get("expiration_date")
    if not exp:
        return False
    try:
        t = time.mktime(time.strptime(str(exp)[:10], "%Y-%m-%d"))
    except ValueError:
        return False
    return t - time.time() < 3 * 86400


def free_candidates(models):
    """Free text models, largest context first, newest first on ties."""
    picks = [
        m for m in models
        if is_free(m)
        and is_text_model(m)
        and (m.get("context_length") or 0) >= MIN_CONTEXT
        and not expiring_soon(m)
        and not m["id"].startswith("openrouter/")
    ]
    picks.sort(key=lambda m: (m.get("context_length") or 0, m.get("created") or 0), reverse=True)
    return [m["id"] for m in picks]


DAILY_LIMIT_MARKER = "free-models-per-day"


class DailyLimitReached(Exception):
    """The account has used its free-model requests for today (all models)."""


def probe(model_id, key):
    """True if the model answers a tiny chat request right now."""
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        "max_tokens": 32,
    }
    try:
        out = http_json(f"{API}/chat/completions", payload, key=key)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        log(f"  {model_id}: HTTP {e.code} {body[:200]}")
        if e.code == 429 and DAILY_LIMIT_MARKER in body:
            raise DailyLimitReached()
        return False
    except Exception as e:  # network error, timeout, bad JSON
        log(f"  {model_id}: {type(e).__name__} {e}")
        return False
    if out.get("error"):
        log(f"  {model_id}: error {str(out['error'])[:200]}")
        return False
    if not out.get("choices"):
        log(f"  {model_id}: no choices in response")
        return False
    return True


def main():
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        log("OPENROUTER_API_KEY is not set")
        return 1
    preferred = os.environ.get("PREFERRED_MODEL", "").strip()
    want = int(os.environ.get("MAX_MODELS", "3") or 3)

    try:
        listing = http_json(f"{API}/models")["data"]
    except Exception as e:
        log(f"could not list OpenRouter models: {e}")
        listing = []
    ids = {m["id"] for m in listing}

    candidates = []
    if preferred:
        candidates.append(preferred)
    candidates += free_candidates(listing)
    if FREE_ROUTER in ids or not listing:
        candidates.append(FREE_ROUTER)
    # de-duplicate, keep order
    seen = set()
    candidates = [c for c in candidates if not (c in seen or seen.add(c))]
    log(f"{len(candidates)} candidate model(s); probing up to {MAX_PROBES}")

    working = []
    gh_out = os.environ.get("GITHUB_OUTPUT")
    try:
        for model_id in candidates[:MAX_PROBES]:
            if probe(model_id, key):
                log(f"  {model_id}: OK")
                working.append(model_id)
                if len(working) >= want:
                    break
    except DailyLimitReached:
        log("OpenRouter's free daily request limit is used up; skipping today's build")
        if gh_out:
            with open(gh_out, "a") as f:
                f.write("limited=true\n")
        return 0
    # The free router is a good last resort even if we already have picks.
    if FREE_ROUTER in candidates and FREE_ROUTER not in working and FREE_ROUTER not in candidates[:MAX_PROBES]:
        working.append(FREE_ROUTER)

    if not working:
        log("no free OpenRouter model answered; check the API key and https://openrouter.ai/models?q=free")
        return 1

    print("\n".join(working))
    if gh_out:
        with open(gh_out, "a") as f:
            f.write("models<<EOF\n" + "\n".join(working) + "\nEOF\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
