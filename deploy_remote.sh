#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REMOTE_HOST="${REMOTE_HOST:-qh}"
REMOTE_BASE_DIR="${REMOTE_BASE_DIR:-/root/services/q-hunter}"
REMOTE_BUILD_ROOT="${REMOTE_BUILD_ROOT:-${REMOTE_BASE_DIR}/builds}"
IMAGE_REPO="${IMAGE_REPO:-q-hunter}"
CONTAINER_NAME="${CONTAINER_NAME:-q_hunter_app}"
NETWORK_NAME="${NETWORK_NAME:-q_hunter_net}"
APP_PORT="${APP_PORT:-44000}"
LOCAL_ENV_FILE="${LOCAL_ENV_FILE:-$ROOT_DIR/.env}"
PIP_INDEX_URL="${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}"
SSH_OPTS=(-o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4)
BUILD_CONTEXT=""
BUILD_ARCHIVE=""

log() {
    printf '[deploy] %s\n' "$1"
}

fail() {
    printf '错误：%s\n' "$1" >&2
    exit 1
}

require_cmd() {
    if ! command -v "$1" >/dev/null 2>&1; then
        printf '错误：缺少命令 %s\n' "$1" >&2
        exit 1
    fi
}

tar() {
    env COPYFILE_DISABLE=1 command tar --disable-copyfile --no-xattrs --no-mac-metadata "$@"
}

cleanup_build_context() {
    if [[ -n "${BUILD_CONTEXT:-}" ]]; then
        rm -rf "$BUILD_CONTEXT"
    fi
    if [[ -n "${BUILD_ARCHIVE:-}" ]]; then
        rm -f "$BUILD_ARCHIVE"
    fi
}

trap cleanup_build_context EXIT

check_prerequisites() {
    require_cmd ssh
    require_cmd scp
    require_cmd tar
    require_cmd uv
    require_cmd python3

    if [[ ! -f "$LOCAL_ENV_FILE" ]]; then
        fail "本地 .env 不存在: $LOCAL_ENV_FILE"
    fi

    if ! ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "command -v docker >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1 && (docker network inspect '$NETWORK_NAME' >/dev/null 2>&1 || docker network create '$NETWORK_NAME' >/dev/null 2>&1)"; then
        fail "远端主机 $REMOTE_HOST 缺少 docker/curl/tar，或网络 $NETWORK_NAME 创建失败"
    fi
}

prepare_build_context() {
    local build_dir="$1"

    mkdir -p "$build_dir"
    cp "$ROOT_DIR/Dockerfile" "$build_dir/Dockerfile"
    cp -R "$ROOT_DIR/app" "$build_dir/app"
    # 构建元数据自动生成在临时上下文中，不修改工作区、不要求手填配置。
    python3 - "$ROOT_DIR" "$build_dir/app/build_metadata.json" <<'PY'
import json, pathlib, subprocess, sys
from datetime import datetime, timezone
root, output = sys.argv[1:]
def git(*args):
    try:
        return subprocess.check_output(["git", "-C", root, *args], text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None
revision = git("rev-parse", "HEAD")
status = git("status", "--porcelain", "--", "app", "Dockerfile", "deploy_remote.sh", "uv.lock")
pathlib.Path(output).write_text(json.dumps({
    "status": "known" if revision and status is not None else "unknown",
    "revision": revision,
    "dirty": bool(status) if status is not None else None,
    "built_at": datetime.now(timezone.utc).isoformat(),
}, ensure_ascii=False))
PY
    uv export --frozen --no-dev --no-header --output-file "$build_dir/requirements.deploy.txt" >/dev/null
    chmod 600 "$build_dir/requirements.deploy.txt"
}

create_build_archive() {
    local build_dir="$1"
    local archive_path="$2"

    tar -C "$build_dir" \
        --exclude='.DS_Store' \
        --exclude='._*' \
        --exclude='__MACOSX' \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        -czf "$archive_path" .
}

build_tag() {
    local timestamp sha
    timestamp="$(date +%Y%m%d-%H%M%S)"
    sha="$(git -C "$ROOT_DIR" rev-parse --short HEAD 2>/dev/null || printf 'nogit')"
    printf '%s-%s\n' "$timestamp" "$sha"
}

main() {
    check_prerequisites

    local deploy_tag image_ref remote_env_file remote_env_backup remote_build_dir remote_archive_file
    deploy_tag="$(build_tag)"
    image_ref="${IMAGE_REPO}:${deploy_tag}"
    remote_env_file="${REMOTE_BASE_DIR}/.env"
    remote_env_backup="${REMOTE_BASE_DIR}/.env.previous.${deploy_tag}"
    remote_build_dir="${REMOTE_BUILD_ROOT}/${deploy_tag}"
    remote_archive_file="${REMOTE_BUILD_ROOT}/${deploy_tag}.tar.gz"
    BUILD_CONTEXT="$(mktemp -d)"
    BUILD_ARCHIVE="$(mktemp -t q-hunter-deploy)"

    log '组装本地构建上下文'
    prepare_build_context "$BUILD_CONTEXT"

    log '本地打包构建上下文'
    create_build_archive "$BUILD_CONTEXT" "$BUILD_ARCHIVE"

    log "准备远端构建目录: ${remote_build_dir}"
    ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" "mkdir -p '$REMOTE_BASE_DIR' '$REMOTE_BUILD_ROOT' '$remote_build_dir' && rm -f '$remote_archive_file' && if [ -f '$remote_env_file' ]; then cp '$remote_env_file' '$remote_env_backup'; fi"

    log "上传构建包到远端: ${remote_archive_file}"
    scp "${SSH_OPTS[@]}" "$BUILD_ARCHIVE" "${REMOTE_HOST}:${remote_archive_file}"

    log "上传 .env 到远端: ${remote_env_file}"
    scp "${SSH_OPTS[@]}" "$LOCAL_ENV_FILE" "${REMOTE_HOST}:${remote_env_file}"

    log "远端解包、构建并发布: ${image_ref}"
    ssh "${SSH_OPTS[@]}" "$REMOTE_HOST" \
        "IMAGE_REF='$image_ref' CONTAINER_NAME='$CONTAINER_NAME' NETWORK_NAME='$NETWORK_NAME' APP_PORT='$APP_PORT' IMAGE_REPO='$IMAGE_REPO' REMOTE_BASE_DIR='$REMOTE_BASE_DIR' REMOTE_BUILD_DIR='$remote_build_dir' REMOTE_ARCHIVE_FILE='$remote_archive_file' REMOTE_ENV_FILE='$remote_env_file' REMOTE_ENV_BACKUP='$remote_env_backup' PIP_INDEX_URL='$PIP_INDEX_URL' bash -s" <<'EOF'
set -euo pipefail

CURRENT_IMAGE_FILE="$REMOTE_BASE_DIR/current-image"
PREVIOUS_IMAGE_FILE="$REMOTE_BASE_DIR/previous-image"

cleanup_build_dir() {
    local ec=$?
    rm -rf "$REMOTE_BUILD_DIR" >/dev/null 2>&1 || true
    rm -f "$REMOTE_ARCHIVE_FILE" >/dev/null 2>&1 || true
    exit "$ec"
}
trap cleanup_build_dir EXIT

wait_health() {
    local port="$1"
    local retries=30
    local interval=2

    for ((i=1; i<=retries; i++)); do
        if [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)" != "true" ]]; then
            return 1
        fi
        if curl -fsS "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
            return 0
        fi
        sleep "$interval"
    done

    return 1
}

run_container() {
    local image="$1"
    docker run -d \
        --name "$CONTAINER_NAME" \
        --restart unless-stopped \
        --network "$NETWORK_NAME" \
        --add-host "host.docker.internal:host-gateway" \
        --env-file "$REMOTE_ENV_FILE" \
        -p "$APP_PORT:44000" \
        "$image" >/dev/null
}

rollback() {
    local previous_image="$1"

    if [[ -f "$REMOTE_ENV_BACKUP" ]]; then
        cp "$REMOTE_ENV_BACKUP" "$REMOTE_ENV_FILE"
    fi

    if [[ -z "$previous_image" ]]; then
        echo "回滚失败：没有可用的上一版镜像" >&2
        return 1
    fi

    docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
    run_container "$previous_image"

    if ! wait_health "$APP_PORT"; then
        echo "回滚失败：上一版镜像健康检查失败" >&2
        return 1
    fi

    printf '%s\n' "$previous_image" > "$CURRENT_IMAGE_FILE"
    rm -f "$REMOTE_ENV_BACKUP"
    echo "已回滚到上一版: $previous_image"
}

cleanup_images() {
    local current_image="$1"
    local previous_image="$2"
    local image_ref=""

    while IFS= read -r image_ref; do
        if [[ -z "$image_ref" || "$image_ref" == "<none>:<none>" ]]; then
            continue
        fi
        if [[ "$image_ref" == "$current_image" ]]; then
            continue
        fi
        if [[ -n "$previous_image" && "$image_ref" == "$previous_image" ]]; then
            continue
        fi
        docker image rm "$image_ref" >/dev/null 2>&1 || true
    done < <(docker image ls "$IMAGE_REPO" --format '{{.Repository}}:{{.Tag}}')
}

reuse_requirements_for_build_cache() {
    local requirements="$REMOTE_BUILD_DIR/requirements.deploy.txt"
    local previous="$requirements.previous"

    # 旧版 uv 生成头含随机路径。只在锁定内容完全相同时复用旧字节，
    # 让 Docker 自行判断基础镜像、构建指令和依赖层是否能命中缓存。
    if docker exec "$CONTAINER_NAME" cat /app/requirements.deploy.txt >"$previous" 2>/dev/null &&
        awk 'NR == 1 && $0 == "# This file was autogenerated by uv via the following command:" { header = 1; next }
             NR == 2 && header && /^#    uv export / { next }
             { print }' "$previous" | cmp -s "$requirements" -; then
        cat "$previous" >"$requirements"
        echo "[remote] 锁定依赖相同，复用现有构建清单"
    fi
    rm -f "$previous"
}

tar -xzf "$REMOTE_ARCHIVE_FILE" -C "$REMOTE_BUILD_DIR"
rm -f "$REMOTE_ARCHIVE_FILE"
reuse_requirements_for_build_cache

echo "[remote] 构建镜像 $IMAGE_REF"
DOCKER_BUILDKIT=0 docker build \
    --build-arg "PIP_INDEX_URL=$PIP_INDEX_URL" \
    -t "$IMAGE_REF" \
    "$REMOTE_BUILD_DIR"

if [[ -f "$CURRENT_IMAGE_FILE" ]]; then
    previous_image="$(cat "$CURRENT_IMAGE_FILE")"
else
    previous_image="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER_NAME" 2>/dev/null || true)"
fi

if [[ -n "$previous_image" ]]; then
    printf '%s\n' "$previous_image" > "$PREVIOUS_IMAGE_FILE"
fi

docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true

if ! run_container "$IMAGE_REF"; then
    docker logs --tail 50 "$CONTAINER_NAME" 2>&1 || true
    echo "新容器启动失败，开始回滚" >&2
    rollback "$previous_image"
    exit 1
fi

if ! wait_health "$APP_PORT"; then
    docker logs --tail 50 "$CONTAINER_NAME" 2>&1 || true
    echo "健康检查失败，开始回滚" >&2
    rollback "$previous_image"
    exit 1
fi

printf '%s\n' "$IMAGE_REF" > "$CURRENT_IMAGE_FILE"
if [[ -n "$previous_image" ]]; then
    printf '%s\n' "$previous_image" > "$PREVIOUS_IMAGE_FILE"
else
    rm -f "$PREVIOUS_IMAGE_FILE"
fi

cleanup_images "$IMAGE_REF" "$previous_image"
rm -f "$REMOTE_ENV_BACKUP"

if ! docker builder prune -af >/dev/null 2>&1; then
    echo "[remote] builder prune 失败，已忽略" >&2
fi

echo "发布成功: $IMAGE_REF"
EOF

    log "部署完成: ${image_ref}"
}

main "$@"
