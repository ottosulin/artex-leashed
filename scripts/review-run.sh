#!/usr/bin/env bash
set -euo pipefail

RUN_DIR=${1:-}
if [ -z "$RUN_DIR" ]; then
    ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
    RUN_DIR=$(ls -1dt "$ROOT"/logs/runs/* 2>/dev/null | head -1 || true)
fi

if [ -z "$RUN_DIR" ] || [ ! -d "$RUN_DIR" ]; then
    echo "[review-run] no run log directory found" >&2
    exit 0
fi

echo "[review-run] archive: $RUN_DIR"

deny_count=0
if [ -d "$RUN_DIR/leash" ]; then
    deny_hits=$(grep -RihE 'Connect policy DENIED|no rule matched|Connection denied by security policy' "$RUN_DIR/leash" 2>/dev/null || true)
    if [ -n "$deny_hits" ]; then
        deny_count=$(printf '%s\n' "$deny_hits" | wc -l | tr -d ' ')
    fi
fi
echo "[review-run] leash egress denials: $deny_count"
if [ "$deny_count" -gt 0 ]; then
    printf '%s\n' "$deny_hits" | head -10 | sed 's/^/  /'
fi

if [ -f "$RUN_DIR/vertex-llm.jsonl" ]; then
    python3 - "$RUN_DIR/vertex-llm.jsonl" <<'PY'
import collections, json, sys

path = sys.argv[1]
calls = 0
errors = 0
in_tok = 0
out_tok = 0
cache_read = 0
stops = collections.Counter()

with open(path, encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        calls += 1
        status = rec.get("status")
        if isinstance(status, int) and status >= 400:
            errors += 1
        in_tok += rec.get("input_tokens") or 0
        out_tok += rec.get("output_tokens") or 0
        cache_read += rec.get("cache_read_input_tokens") or 0
        sr = rec.get("stop_reason")
        if sr:
            stops[str(sr)] += 1

stop_summary = ", ".join(f"{k}={v}" for k, v in stops.most_common()) or "none"
print(
    f"[review-run] vertex proxy calls={calls} errors={errors} "
    f"tokens(in={in_tok}, out={out_tok}, cache_read={cache_read}) "
    f"stop_reasons=({stop_summary})"
)
PY
fi
