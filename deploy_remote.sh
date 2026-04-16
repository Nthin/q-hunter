#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REMOTE_HOST="${REMOTE_HOST:-ali}"
REMOTE_BASE_DIR="${REMOTE_BASE_DIR:-/root/services}"
NETWORK_NAME="${NETWORK_NAME:-q_hunter_net}"
LOCAL_ENV_FILE="${LOCAL_ENV_FILE:-$ROOT_DIR/.env}"
SYNC_REMOTE_CONTEXT="${SYNC_REMOTE_CONTEXT:-1}"

QH_SERVICE_NAME="q-hunter"
QH_CONTAINER_NAME="${QH_CONTAINER_NAME:-q_hunter_app}"
QH_IMAGE_NAME="${QH_IMAGE_NAME:-q-hunter:latest}"
QH_REMOTE_DIR="${QH_REMOTE_DIR:-${REMOTE_BASE_DIR}/q-hunter}"
QH_PORT="${QH_PORT:-44000}"

QH_OPTIONAL_ENV_KEYS=(
    REDIS_PASSWORD
    LLM_PROVIDER_TYPE
    LLM_API_KEY
    LLM_BASE_URL
    LLM_MODEL
    LLM_TEMPERATURE
    LLM_MAX_TOKENS
    LLM_BATCH_SIZE
    LLM_TIMEOUT
    AKSHARE_CACHE_TO_LOCAL
    CNINFO_REQUEST_INTERVAL
    GMTRADE_BRIDGE_BEARER_TOKEN
    GMTRADE_BRIDGE_ACCOUNT_ID
    GMTRADE_BRIDGE_STRATEGY_ID
    PAPER_TRADING_SCHEDULER_ENABLED
    PAPER_TRADING_EXECUTE_HOUR
    PAPER_TRADING_EXECUTE_MINUTE
    PAPER_TRADING_MAX_BACKFILL_DAYS
    PAPER_TRADING_INTRADAY_INTERVAL_SECONDS
    PAPER_TRADING_INTRADAY_ENTRY_START
    PAPER_TRADING_INTRADAY_ENTRY_END
    PAPER_TRADING_INTRADAY_EXIT_START
    PAPER_TRADING_INTRADAY_EXIT_END
    PAPER_TRADING_INTRADAY_QUOTE_CACHE_SECONDS
    PYTDX_ENABLED
    PYTDX_HOSTS
    CACHE_SCHEDULER_ENABLED
    CACHE_SCHEDULER_HOUR
    CACHE_SCHEDULER_MINUTE
)

quote() {
    printf '%q' "$1"
}

log() {
    printf '[deploy] %s\n' "$1"
}

tar() {
    env COPYFILE_DISABLE=1 command tar --disable-copyfile --no-xattrs --no-mac-metadata "$@"
}

load_local_env_defaults() {
    local env_file="$LOCAL_ENV_FILE"

    if [[ ! -f "$env_file" ]]; then
        local search_dir="$ROOT_DIR"
        while [[ "$search_dir" != "/" ]]; do
            if [[ -f "$search_dir/.env" ]]; then
                env_file="$search_dir/.env"
                break
            fi
            search_dir="$(dirname "$search_dir")"
        done
    fi

    if [[ ! -f "$env_file" ]]; then
        return
    fi

    LOCAL_ENV_FILE="$env_file"

    eval "$(${PYTHON_BIN:-python3} - "$env_file" "${QH_OPTIONAL_ENV_KEYS[@]}" <<'PY'
import os
import shlex
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
allowed = set(sys.argv[2:])
if not env_path.exists():
    raise SystemExit(0)

for raw in env_path.read_text(encoding='utf-8').splitlines():
    line = raw.strip()
    if not line or line.startswith('#'):
        continue
    if line.startswith('export '):
        line = line[7:].strip()
    if '=' not in line:
        continue
    key, value = line.split('=', 1)
    key = key.strip()
    if key not in allowed or key in os.environ:
        continue
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    print(f'export {key}={shlex.quote(value)}')
PY
)"
}

refresh_runtime_defaults() {
    DATABASE_HOST="${DATABASE_HOST:-q_hunter_db}"
    DATABASE_PORT="${DATABASE_PORT:-5432}"
    DATABASE_NAME="${DATABASE_NAME:-q_hunter}"
    DATABASE_USER="${DATABASE_USER:-postgres}"
    DATABASE_PASSWORD="${DATABASE_PASSWORD:-postgres}"
    REDIS_HOST="${REDIS_HOST:-q_hunter_redis}"
    REDIS_PORT="${REDIS_PORT:-6379}"
    REDIS_DB="${REDIS_DB:-0}"
    GMTRADE_BRIDGE_BASE_URL="${GMTRADE_BRIDGE_BASE_URL:-http://host.docker.internal:47001}"
}

write_qhunter_runtime_env() {
    local env_file="$1"
    : > "$env_file"

    cat >> "$env_file" <<EOF
DATABASE_HOST=$DATABASE_HOST
DATABASE_PORT=$DATABASE_PORT
DATABASE_NAME=$DATABASE_NAME
DATABASE_USER=$DATABASE_USER
DATABASE_PASSWORD=$DATABASE_PASSWORD
REDIS_HOST=$REDIS_HOST
REDIS_PORT=$REDIS_PORT
REDIS_DB=$REDIS_DB
GMTRADE_BRIDGE_BASE_URL=$GMTRADE_BRIDGE_BASE_URL
EOF

    for key in "${QH_OPTIONAL_ENV_KEYS[@]}"; do
        if [[ -n "${!key+x}" ]]; then
            printf '%s=%s\n' "$key" "${!key}" >> "$env_file"
        fi
    done
}

usage() {
    cat <<'EOF'
用法:
  ./deploy_remote.sh [q-hunter]

默认:
  service=q-hunter
  REMOTE_HOST=ali

可覆盖环境变量:
  REMOTE_HOST REMOTE_BASE_DIR NETWORK_NAME
  SYNC_REMOTE_CONTEXT(默认=1 上传本地代码并部署；设为 0 时跳过上传，直接使用远端 current 重建)
  QH_PORT
  DATABASE_HOST DATABASE_PORT DATABASE_NAME DATABASE_USER DATABASE_PASSWORD
  REDIS_HOST REDIS_PORT REDIS_DB
  GMTRADE_BRIDGE_BASE_URL
EOF
}

normalize_service() {
    case "$1" in
        q-hunter|q_hunter|qhunter)
            printf '%s\n' 'q-hunter'
            ;;
        *)
            printf '不支持的服务: %s\n\n' "$1" >&2
            usage >&2
            exit 1
            ;;
    esac
}

ensure_remote_network() {
    local network_q
    network_q="$(quote "$NETWORK_NAME")"
    ssh "$REMOTE_HOST" "docker network inspect ${network_q} >/dev/null 2>&1 || docker network create ${network_q} >/dev/null"
}

sync_context() {
    local source_dir="$1"
    local remote_dir="$2"
    local remote_dir_q
    remote_dir_q="$(quote "$remote_dir")"

    tar -C "$source_dir" -cf - . | ssh "$REMOTE_HOST" "rm -rf ${remote_dir_q} && mkdir -p ${remote_dir_q} && tar -xf - -C ${remote_dir_q}"
}

prepare_qhunter_context() {
    local temp_dir="$1"
    mkdir -p "$temp_dir"
    cat > "$temp_dir/Dockerfile" <<'EOF'
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
ENV UV_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
ENV UV_LINK_MODE=copy

WORKDIR /app

RUN pip install --no-cache-dir uv==0.11.6

COPY requirements.deploy.txt README.md ./
RUN uv venv .venv && uv pip install --python .venv/bin/python -r requirements.deploy.txt

COPY app ./app

EXPOSE 44000

CMD [".venv/bin/python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "44000"]
EOF
    if ! command -v uv >/dev/null 2>&1; then
        echo "错误：未找到 uv，无法导出部署依赖清单 requirements.deploy.txt" >&2
        return 1
    fi
    if ! uv export --frozen --no-dev --output-file "$temp_dir/requirements.deploy.txt"; then
        echo "错误：uv 导出部署依赖清单失败，已终止上传" >&2
        return 1
    fi
    cp "$ROOT_DIR/README.md" "$temp_dir/"
    cp -R "$ROOT_DIR/app" "$temp_dir/"
    write_qhunter_runtime_env "$temp_dir/runtime.env"
}

deploy_qhunter() {
    local temp_dir=""
    trap 'if [[ -n "$temp_dir" ]]; then rm -rf "$temp_dir"; fi; trap - RETURN' RETURN

    if [[ "$SYNC_REMOTE_CONTEXT" == "1" ]]; then
        temp_dir="$(mktemp -d)"
        log "打包 ${QH_SERVICE_NAME} 上传内容"
        if ! prepare_qhunter_context "$temp_dir"; then
            return 1
        fi
        if ! sync_context "$temp_dir" "$QH_REMOTE_DIR/current"; then
            return 1
        fi
    else
        log "跳过上传，使用远端现有 ${QH_REMOTE_DIR}/current 重建 ${QH_SERVICE_NAME}"
    fi

    log "部署 ${QH_SERVICE_NAME} 到 ${REMOTE_HOST}"
    if ! ssh "$REMOTE_HOST" \
        "QH_REMOTE_DIR=$(quote "$QH_REMOTE_DIR") \
        QH_IMAGE_NAME=$(quote "$QH_IMAGE_NAME") \
        QH_CONTAINER_NAME=$(quote "$QH_CONTAINER_NAME") \
        NETWORK_NAME=$(quote "$NETWORK_NAME") \
        QH_PORT=$(quote "$QH_PORT") \
        bash -s" <<'EOF'
set -euo pipefail

[ -d "$QH_REMOTE_DIR/current" ] || { echo "远端目录不存在: $QH_REMOTE_DIR/current" >&2; exit 1; }
docker build --network host -t "$QH_IMAGE_NAME" "$QH_REMOTE_DIR/current"
docker rm -f "$QH_CONTAINER_NAME" >/dev/null 2>&1 || true
docker run -d \
    --name "$QH_CONTAINER_NAME" \
    --restart always \
    --network "$NETWORK_NAME" \
    --add-host "host.docker.internal:host-gateway" \
    -p "$QH_PORT:44000" \
    --env-file "$QH_REMOTE_DIR/current/runtime.env" \
    "$QH_IMAGE_NAME" >/dev/null

docker ps --filter "name=^/${QH_CONTAINER_NAME}$" --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'
EOF
    then
        return 1
    fi
}

main() {
    local raw_service="${1:-q-hunter}"
    local service

    case "$raw_service" in
        -h|--help|help)
            usage
            exit 0
            ;;
    esac

    service="$(normalize_service "$raw_service")"

    load_local_env_defaults
    refresh_runtime_defaults
    ensure_remote_network

    case "$service" in
        q-hunter)
            deploy_qhunter
            ;;
    esac
}

main "$@"
