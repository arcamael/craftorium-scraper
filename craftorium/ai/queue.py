"""Offline AI request queue — the bridge between the pipeline and local Claude Code.

In offline mode the AI modules don't call the Anthropic API. Instead they append the
request (keyed by a content hash) to ``ai_pending.jsonl`` and raise ``AIDeferred``. Claude
Code then analyzes the pending requests and writes ``ai_results.jsonl``, which
``import-results`` folds into the on-disk caches. A second pipeline pass finds cache hits
and completes with zero API calls.

Pending line:  {"kind": "questionnaire"|"adult"|"topics", "key": "<hash>", "input": {...}}
Result line:   {"kind": ..., "key": "<hash>", "result": <dict|list|null>}
"""

import json

from craftorium import config


class AIDeferred(Exception):
    """Raised when an AI request has been queued for offline analysis."""

    def __init__(self, key: str):
        super().__init__(f"AI request deferred to offline queue: {key}")
        self.key = key


_seen: set | None = None


def _load_seen() -> set:
    global _seen
    if _seen is None:
        _seen = set()
        if config.AI_PENDING_FILE.exists():
            for line in config.AI_PENDING_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        _seen.add(json.loads(line)["key"])
                    except (json.JSONDecodeError, KeyError):
                        pass
    return _seen


def defer(kind: str, key: str, inp: dict) -> None:
    """Append a request (deduped by key) and raise AIDeferred."""
    seen = _load_seen()
    if key not in seen:
        with config.AI_PENDING_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, "key": key, "input": inp},
                               ensure_ascii=False) + "\n")
        seen.add(key)
    raise AIDeferred(key)


def pending() -> list[dict]:
    if not config.AI_PENDING_FILE.exists():
        return []
    out = []
    for line in config.AI_PENDING_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def counts_by_kind() -> dict:
    c: dict = {}
    for r in pending():
        c[r["kind"]] = c.get(r["kind"], 0) + 1
    return c


def results() -> list[dict]:
    if not config.AI_RESULTS_FILE.exists():
        return []
    out = []
    for line in config.AI_RESULTS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def prune(resolved_keys: set) -> int:
    """Drop resolved requests from the pending file. Returns how many remain."""
    global _seen
    remaining = [r for r in pending() if r["key"] not in resolved_keys]
    config.AI_PENDING_FILE.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in remaining),
        encoding="utf-8")
    _seen = {r["key"] for r in remaining}
    return len(remaining)
