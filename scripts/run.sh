#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"

if [ ! -f .env ]; then
    cp .env.example .env
    pw=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
    python3 - "$ROOT/.env" "$pw" <<'PY'
import re
import sys

path, password = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
text = re.sub(r"^POSTGRES_PASSWORD=.*$", "POSTGRES_PASSWORD=" + password, text, flags=re.MULTILINE)
open(path, "w", encoding="utf-8").write(text)
PY
    echo "[run] created .env with a random POSTGRES_PASSWORD" >&2
fi

chmod 600 .env 2>/dev/null || true

set -a
# shellcheck disable=SC1091
. ./.env
set +a

if [ -z "${POSTGRES_PASSWORD:-}" ]; then
    echo "POSTGRES_PASSWORD is empty in .env" >&2
    exit 1
fi

if ! command -v leash >/dev/null 2>&1; then
    echo "leash CLI not found; install it from https://github.com/strongdm/leash" >&2
    exit 1
fi
if ! docker info >/dev/null 2>&1; then
    echo "Docker daemon is not reachable" >&2
    exit 1
fi

TARGET_IMAGE=${TARGET_IMAGE:-artex-leashed:local}
LEASH_IMAGE=${LEASH_IMAGE:-public.ecr.aws/s5i7k8t3/strongdm/leash:latest}
LEASH_LISTEN=${LEASH_LISTEN:-127.0.0.1:18080}
export TARGET_IMAGE

if ! docker image inspect "$TARGET_IMAGE" >/dev/null 2>&1; then
    echo "image $TARGET_IMAGE not found; run ./scripts/build.sh first" >&2
    exit 1
fi

if [ "${SKIP_HOST_CHECK:-0}" != "1" ]; then
    "$ROOT/scripts/check-host.sh"
fi

# Preserve any previous crash leftovers before resetting Leash's ephemeral CA/work dirs.
RUN_ID=${RUN_ID:-"$(date -u +%Y%m%dT%H%M%SZ)"}
RUN_LOG_DIR="$ROOT/logs/runs/$RUN_ID"
mkdir -p "$RUN_LOG_DIR/leash"
chmod 0700 "$ROOT/logs" "$ROOT/logs/runs" "$RUN_LOG_DIR" 2>/dev/null || true

if [ -d "$ROOT/.runtime/leash-log" ] && [ -n "$(ls -A "$ROOT/.runtime/leash-log" 2>/dev/null || true)" ]; then
    ORPHAN_DIR="$ROOT/logs/runs/recovered-$(date -u +%Y%m%dT%H%M%SZ)"
    mkdir -p "$ORPHAN_DIR"
    cp -a "$ROOT/.runtime/leash-log" "$ORPHAN_DIR/leash" 2>/dev/null || true
fi

VERTEX_PROXY_PID=""
TARGET_CONTAINER=${TARGET_CONTAINER:-artex-leashed}
LEASH_CONTAINER=${LEASH_CONTAINER:-artex-leashed-manager}
export TARGET_CONTAINER LEASH_CONTAINER

cleanup() {
    local rc=$?
    if [ -n "$VERTEX_PROXY_PID" ] && kill -0 "$VERTEX_PROXY_PID" 2>/dev/null; then
        kill -TERM "$VERTEX_PROXY_PID" 2>/dev/null || true
        wait "$VERTEX_PROXY_PID" 2>/dev/null || true
    fi
    if docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx "$LEASH_CONTAINER"; then
        docker logs "$LEASH_CONTAINER" >"$RUN_LOG_DIR/leash/manager.log" 2>&1 || true
    fi
    if [ -d "$ROOT/.runtime/leash-log" ]; then
        cp -a "$ROOT/.runtime/leash-log/." "$RUN_LOG_DIR/leash/" 2>/dev/null || true
    fi
    if [ -f "$ROOT/scripts/review-run.sh" ]; then
        bash "$ROOT/scripts/review-run.sh" "$RUN_LOG_DIR" >&2 || true
    fi
    return "$rc"
}
trap cleanup EXIT

LLM_PROXY_ALLOW_HOSTS=${LLM_PROXY_ALLOW_HOSTS:-}

if [ "${VERTEX_PROXY_ENABLED:-0}" = "1" ]; then
    if [ -z "${VERTEX_PROJECT_ID:-}" ]; then
        echo "VERTEX_PROJECT_ID is required when VERTEX_PROXY_ENABLED=1" >&2
        exit 1
    fi
    if ! command -v gcloud >/dev/null 2>&1; then
        echo "gcloud CLI not found; install Google Cloud CLI for Vertex proxy auth" >&2
        exit 1
    fi
    if [ -n "${GOOGLE_APPLICATION_CREDENTIALS:-}" ]; then
        echo "GOOGLE_APPLICATION_CREDENTIALS must be unset when using short-lived gcloud auth" >&2
        exit 1
    fi

    VERTEX_PROXY_PORT=${VERTEX_PROXY_PORT:-18443}
    VERTEX_LOCATION=${VERTEX_LOCATION:-global}
    VERTEX_ALLOWED_MODELS=${VERTEX_ALLOWED_MODELS:-${ARTEX_LLM_MODEL:-}}
    if [ -z "$VERTEX_ALLOWED_MODELS" ]; then
        echo "Set VERTEX_ALLOWED_MODELS or ARTEX_LLM_MODEL when VERTEX_PROXY_ENABLED=1" >&2
        exit 1
    fi

    # Resolve how the container reaches the macOS/Linux host proxy (OrbStack, Lima, or Linux).
    VERTEX_CONTAINER_HOST=${VERTEX_CONTAINER_HOST:-}
    proxy_ips=""
    if [ -z "$VERTEX_CONTAINER_HOST" ]; then
        for candidate in host.docker.internal host.internal; do
            ip=$(docker run --rm --network bridge --entrypoint sh "$TARGET_IMAGE" -c \
                "getent ahostsv4 '$candidate' 2>/dev/null | awk '{print \$1; exit}'" 2>/dev/null || true)
            if [ -n "$ip" ]; then
                VERTEX_CONTAINER_HOST="$candidate"
                proxy_ips="$ip"
                break
            fi
        done
        if [ -z "$VERTEX_CONTAINER_HOST" ]; then
            gw=$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}' 2>/dev/null || true)
            if [ -n "$gw" ]; then
                VERTEX_CONTAINER_HOST="$gw"
                proxy_ips="$gw"
            fi
        fi
    else
        ip=$(docker run --rm --network bridge --entrypoint sh "$TARGET_IMAGE" -c \
            "getent ahostsv4 '$VERTEX_CONTAINER_HOST' 2>/dev/null | awk '{print \$1; exit}'" 2>/dev/null || true)
        proxy_ips="$ip"
    fi

    if [ -z "$VERTEX_CONTAINER_HOST" ]; then
        echo "Could not resolve container-to-host address; set VERTEX_CONTAINER_HOST explicitly" >&2
        exit 1
    fi

    LLM_PROXY_ALLOW_HOSTS="${LLM_PROXY_ALLOW_HOSTS:+$LLM_PROXY_ALLOW_HOSTS }${VERTEX_CONTAINER_HOST}:${VERTEX_PROXY_PORT}"
    if [ -n "$proxy_ips" ] && [ "$proxy_ips" != "$VERTEX_CONTAINER_HOST" ]; then
        LLM_PROXY_ALLOW_HOSTS="$LLM_PROXY_ALLOW_HOSTS ${proxy_ips}:${VERTEX_PROXY_PORT}"
    fi

    VERTEX_PROXY_LISTEN_HOST=${VERTEX_PROXY_LISTEN_HOST:-127.0.0.1}
    # Per-run ephemeral token in memory only (never written to .env).
    ARTEX_PROXY_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')

    VERTEX_PROXY_TOKEN="$ARTEX_PROXY_TOKEN" \
    VERTEX_LOG_FILE="$RUN_LOG_DIR/vertex-llm.jsonl" \
    python3 "$ROOT/scripts/vertex_proxy.py" \
        --project "$VERTEX_PROJECT_ID" \
        --location "$VERTEX_LOCATION" \
        --allowed-models "$VERTEX_ALLOWED_MODELS" \
        --gcloud-account "${VERTEX_GCLOUD_ACCOUNT:-}" \
        --listen-host "$VERTEX_PROXY_LISTEN_HOST" \
        --listen-port "$VERTEX_PROXY_PORT" \
        --max-ttl-seconds "${VERTEX_PROXY_MAX_TTL:-43200}" \
        2>"$RUN_LOG_DIR/vertex-proxy.stderr.log" &
    VERTEX_PROXY_PID=$!

    ready=0
    for _ in $(seq 1 40); do
        if ! kill -0 "$VERTEX_PROXY_PID" 2>/dev/null; then
            echo "[run] vertex_proxy.py exited early:" >&2
            cat "$RUN_LOG_DIR/vertex-proxy.stderr.log" >&2 || true
            exit 1
        fi
        if curl -fsS "http://${VERTEX_PROXY_LISTEN_HOST}:${VERTEX_PROXY_PORT}/healthz" >/dev/null 2>&1; then
            ready=1
            break
        fi
        sleep 0.25
    done
    if [ "$ready" -ne 1 ]; then
        echo "[run] vertex_proxy.py failed readiness check:" >&2
        cat "$RUN_LOG_DIR/vertex-proxy.stderr.log" >&2 || true
        exit 1
    fi
    echo "[run] host Vertex proxy ready on ${VERTEX_PROXY_LISTEN_HOST}:${VERTEX_PROXY_PORT} (container target ${VERTEX_CONTAINER_HOST}:${VERTEX_PROXY_PORT})" >&2

    export ARTEX_LLM_PROVIDER=anthropic
    export ARTEX_LLM_BASE_URL="http://${VERTEX_CONTAINER_HOST}:${VERTEX_PROXY_PORT}"
    export ANTHROPIC_API_KEY="$ARTEX_PROXY_TOKEN"
    unset ARTEX_LLM_PROXY
fi

export LLM_PROXY_ALLOW_HOSTS
"$ROOT/scripts/render-policy.sh"

"$ROOT/scripts/stop.sh" >/dev/null 2>&1 || true
rm -rf "$ROOT/.runtime/leash-share" "$ROOT/.runtime/leash-work" "$ROOT/.runtime/leash-cfg" "$ROOT/.runtime/leash-log" "$ROOT/.runtime/leash-workspace"
docker volume create artex-leashed-pgdata >/dev/null
mkdir -p data keys .runtime/leash-share .runtime/leash-work .runtime/leash-cfg .runtime/leash-log .runtime/leash-workspace
chmod 0700 keys 2>/dev/null || true

export LEASH_SHARE_DIR="$ROOT/.runtime/leash-share"
export LEASH_WORK_DIR="$ROOT/.runtime/leash-work"
export LEASH_CFG_DIR="$ROOT/.runtime/leash-cfg"
export LEASH_LOG_DIR="$ROOT/.runtime/leash-log"
export LEASH_WORKSPACE_DIR="$ROOT/.runtime/leash-workspace"

env_args=(-e POSTGRES_PASSWORD)
for key in \
    ANTHROPIC_API_KEY \
    OPENAI_API_KEY \
    ARTEX_LLM_PROVIDER \
    ARTEX_LLM_MODEL \
    ARTEX_LLM_BASE_URL \
    ARTEX_LLM_PROXY \
    ARTEX_LLM_STREAM \
    ARTEX_TASK_BUDGET_TOKENS \
    ARTEX_TASK_BUDGET_TURNS \
    ARTEX_INTENT_BUDGET_TOKENS \
    ARTEX_INTENT_BUDGET_TURNS \
    ARTEX_NOISE_PROFILE \
    ARTEX_TARGET_USER_AGENT \
    ARTEX_UNTRUSTED_BOUNDARY \
    DROP_NET_RAW; do
    if [ -n "${!key:-}" ]; then
        env_args+=(-e "$key")
    fi
done
if [ -z "${ARTEX_UPDATE_CHECK:-}" ]; then
    env_args+=(-e ARTEX_UPDATE_CHECK=0)
else
    env_args+=(-e ARTEX_UPDATE_CHECK)
fi

echo "[run] run archive: $RUN_LOG_DIR" >&2

cd "$ROOT/.runtime"
leash -I \
    --image "$TARGET_IMAGE" \
    --leash-image "$LEASH_IMAGE" \
    --policy "$ROOT/policy/generated.cedar" \
    --listen "$LEASH_LISTEN" \
    -p 127.0.0.1:8787:8787 \
    -p 127.0.0.1:8788:8788 \
    -v "$ROOT/data:/app/data" \
    -v "$ROOT/keys:/app/keys" \
    -v "artex-leashed-pgdata:/app/pgdata" \
    "${env_args[@]}" \
    -- /app/artex-entrypoint.sh -addr :8787 -proxy :8788
