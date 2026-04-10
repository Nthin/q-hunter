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

QM_SERVICE_NAME="qmtrade-bridge"
QM_CONTAINER_NAME="${QM_CONTAINER_NAME:-qmtrade_bridge}"
QM_IMAGE_NAME="${QM_IMAGE_NAME:-qmtrade-bridge:latest}"
QM_REMOTE_DIR="${QM_REMOTE_DIR:-${REMOTE_BASE_DIR}/qmtrade-bridge}"
QM_PORT="${QM_PORT:-4400}"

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
    PAPER_TRADING_INTRADAY_ENABLED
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
    if [[ ! -f "$LOCAL_ENV_FILE" ]]; then
        return
    fi

    eval "$(${PYTHON_BIN:-python3} - "$LOCAL_ENV_FILE" "${QH_OPTIONAL_ENV_KEYS[@]}" <<'PY'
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
    GMTRADE_BRIDGE_BASE_URL="${GMTRADE_BRIDGE_BASE_URL:-http://${QM_CONTAINER_NAME}:${QM_PORT}}"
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
  ./deploy_remote.sh [q-hunter|qmtrade-bridge|all]

默认:
  service=q-hunter
  REMOTE_HOST=ali

可覆盖环境变量:
  REMOTE_HOST REMOTE_BASE_DIR NETWORK_NAME
  SYNC_REMOTE_CONTEXT(默认=1 上传本地代码并部署；设为 0 时跳过上传，直接使用远端 current 重建)
  QH_PORT QM_PORT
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
        qmtrade-bridge|qmtrade_bridge|gmtrade-bridge|gmtrade_bridge|qmtrade|gmtrade)
            printf '%s\n' 'qmtrade-bridge'
            ;;
        all)
            printf '%s\n' 'all'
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
    cp "$ROOT_DIR/Dockerfile" "$temp_dir/"
    cp "$ROOT_DIR/pyproject.toml" "$temp_dir/"
    cp "$ROOT_DIR/uv.lock" "$temp_dir/"
    cp "$ROOT_DIR/README.md" "$temp_dir/"
    cp -R "$ROOT_DIR/app" "$temp_dir/"
    write_qhunter_runtime_env "$temp_dir/runtime.env"
}

prepare_qmtrade_context() {
    local temp_dir="$1"
    mkdir -p "$temp_dir"
    cp "$ROOT_DIR/gmtrade_bridge/Dockerfile" "$temp_dir/"
    cp "$ROOT_DIR/gmtrade_bridge/main.py" "$temp_dir/"
    cp "$ROOT_DIR/gmtrade_bridge/requirements.txt" "$temp_dir/"
    cp "$ROOT_DIR/gmtrade_bridge/bridge_config.json" "$temp_dir/"
}

deploy_qhunter() {
    local temp_dir=""

    if [[ "$SYNC_REMOTE_CONTEXT" == "1" ]]; then
        temp_dir="$(mktemp -d)"
        log "打包 ${QH_SERVICE_NAME} 上传内容"
        prepare_qhunter_context "$temp_dir"
        sync_context "$temp_dir" "$QH_REMOTE_DIR/current"
    else
        log "跳过上传，使用远端现有 ${QH_REMOTE_DIR}/current 重建 ${QH_SERVICE_NAME}"
    fi

    log "部署 ${QH_SERVICE_NAME} 到 ${REMOTE_HOST}"
    ssh "$REMOTE_HOST" \
        "QH_REMOTE_DIR=$(quote "$QH_REMOTE_DIR") \
        QH_IMAGE_NAME=$(quote "$QH_IMAGE_NAME") \
        QH_CONTAINER_NAME=$(quote "$QH_CONTAINER_NAME") \
        NETWORK_NAME=$(quote "$NETWORK_NAME") \
        QH_PORT=$(quote "$QH_PORT") \
        bash -s" <<'EOF' || return 1
set -euo pipefail

[ -d "$QH_REMOTE_DIR/current" ] || { echo "远端目录不存在: $QH_REMOTE_DIR/current" >&2; exit 1; }
docker build --network host -t "$QH_IMAGE_NAME" "$QH_REMOTE_DIR/current"
docker rm -f "$QH_CONTAINER_NAME" >/dev/null 2>&1 || true
docker run -d \
    --name "$QH_CONTAINER_NAME" \
    --restart always \
    --network "$NETWORK_NAME" \
    -p "$QH_PORT:44000" \
    --env-file "$QH_REMOTE_DIR/current/runtime.env" \
    "$QH_IMAGE_NAME" >/dev/null

docker ps --filter "name=^/${QH_CONTAINER_NAME}$" --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'
EOF

    if [[ -n "$temp_dir" ]]; then
        rm -rf "$temp_dir"
    fi
}

deploy_qmtrade() {
    local temp_dir=""

    if [[ "$SYNC_REMOTE_CONTEXT" == "1" ]]; then
        temp_dir="$(mktemp -d)"
        log "打包 ${QM_SERVICE_NAME} 上传内容"
        prepare_qmtrade_context "$temp_dir"
        sync_context "$temp_dir" "$QM_REMOTE_DIR/current"
    else
        log "跳过上传，使用远端现有 ${QM_REMOTE_DIR}/current 重建 ${QM_SERVICE_NAME}"
    fi

    log "部署 ${QM_SERVICE_NAME} 到 ${REMOTE_HOST}"
    ssh "$REMOTE_HOST" \
        "QM_REMOTE_DIR=$(quote "$QM_REMOTE_DIR") \
        QM_IMAGE_NAME=$(quote "$QM_IMAGE_NAME") \
        QM_CONTAINER_NAME=$(quote "$QM_CONTAINER_NAME") \
        NETWORK_NAME=$(quote "$NETWORK_NAME") \
        bash -s" <<'EOF' || return 1
set -euo pipefail

[ -d "$QM_REMOTE_DIR/current" ] || { echo "远端目录不存在: $QM_REMOTE_DIR/current" >&2; exit 1; }
docker build --network host -t "$QM_IMAGE_NAME" "$QM_REMOTE_DIR/current"
docker rm -f "$QM_CONTAINER_NAME" >/dev/null 2>&1 || true
docker run -d \
    --name "$QM_CONTAINER_NAME" \
    --restart always \
    --network "$NETWORK_NAME" \
    "$QM_IMAGE_NAME" >/dev/null

docker ps --filter "name=^/${QM_CONTAINER_NAME}$" --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'
EOF

    if [[ -n "$temp_dir" ]]; then
        rm -rf "$temp_dir"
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
        qmtrade-bridge)
            deploy_qmtrade
            ;;
        all)
            deploy_qmtrade
            deploy_qhunter
            ;;
    esac
}

main "$@"
