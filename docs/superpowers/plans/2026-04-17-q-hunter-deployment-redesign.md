# q-hunter Deployment Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 q-hunter 部署链路改为“本地同步最小构建上下文到 ali，远端使用阿里云 pip 源构建镜像并发布”，保留健康检查、自动回滚与最近 2 个版本镜像保留策略。

**Architecture:** `deploy_remote.sh` 负责本地前置校验、导出 `requirements.deploy.txt`、组装最小同步上下文、上传 `.env`、同步远端临时构建目录并触发远端发布逻辑。远端负责 `docker build`、容器替换、健康检查、失败回滚、镜像清理和临时目录清理；`Dockerfile` 仅保留运行镜像职责，并通过阿里云 pip 源安装依赖。

**Tech Stack:** Bash、SSH/SCP、Docker、FastAPI/Uvicorn、Python 3.13 slim

---

### File Map

**Files:**
- Modify: `Dockerfile`
- Modify: `deploy_remote.sh`
- Modify: `.dockerignore`
- Modify: `.gitignore`
- Reference: `docs/superpowers/specs/2026-04-17-q-hunter-deployment-redesign-design.md`

- [ ] **Step 1: 锁定本轮改动边界**

本轮只改以下职责：

```text
Dockerfile:
- 保留 python:3.13-slim 运行镜像
- 增加阿里云 pip 源参数

deploy_remote.sh:
- 删除本地 docker buildx / docker save / docker load 路径
- 增加最小构建上下文同步与远端 docker build 路径
- 保留 .env 上传、current-image/previous-image、健康检查、回滚、镜像清理

.dockerignore / .gitignore:
- 仅清理与新部署路径相关的本地遗留
```

- [ ] **Step 2: 确认远端构建最小上下文**

同步到远端临时目录的内容限定为：

```text
Dockerfile
app/
requirements.deploy.txt
```

明确不进入远端构建上下文：

```text
.git/
.venv/
.venv.nosync/
.worktrees/
docs/
.env
node_modules/
dist/
```

### Task 1: 调整 Dockerfile 为远端构建版运行镜像

**Files:**
- Modify: `Dockerfile`

- [ ] **Step 1: 将 Dockerfile 改为显式接受阿里云 pip 源**

目标内容：

```dockerfile
FROM python:3.13-slim

ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL}

WORKDIR /app

COPY requirements.deploy.txt ./requirements.deploy.txt
RUN pip install --no-cache-dir -r requirements.deploy.txt

COPY app ./app

EXPOSE 44000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "44000"]
```

- [ ] **Step 2: 做最小静态构建校验**

Run:

```bash
tmp_dir="$(mktemp -d)" && \
uv export --frozen --no-dev --output-file "$tmp_dir/requirements.deploy.txt" >/dev/null && \
cp Dockerfile "$tmp_dir/Dockerfile" && \
cp -R app "$tmp_dir/app" && \
docker build -f "$tmp_dir/Dockerfile" "$tmp_dir" -t q-hunter:plan-check
```

Expected:

```text
本地出现 q-hunter:plan-check 镜像
```

### Task 2: 重写部署脚本为“本地同步 + 远端构建发布”

**Files:**
- Modify: `deploy_remote.sh`

- [ ] **Step 1: 固定脚本输入参数**

脚本保留并支持以下环境变量：

```bash
REMOTE_HOST=ali
REMOTE_BASE_DIR=/root/services/q-hunter
REMOTE_BUILD_ROOT=/root/services/q-hunter/builds
IMAGE_REPO=q-hunter
CONTAINER_NAME=q_hunter_app
NETWORK_NAME=q_hunter_net
APP_PORT=44000
LOCAL_ENV_FILE=.env
PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
```

- [ ] **Step 2: 删除本地镜像构建与传输逻辑**

必须删除的旧路径：

```bash
docker buildx build --platform linux/amd64 ...
docker save "$image_ref" | ssh "$REMOTE_HOST" docker load
```

- [ ] **Step 3: 增加本地最小构建上下文组装逻辑**

本地准备逻辑需要包含：

```bash
BUILD_CONTEXT="$(mktemp -d)"
mkdir -p "$BUILD_CONTEXT"
cp "$ROOT_DIR/Dockerfile" "$BUILD_CONTEXT/Dockerfile"
cp -R "$ROOT_DIR/app" "$BUILD_CONTEXT/app"
uv export --frozen --no-dev --output-file "$BUILD_CONTEXT/requirements.deploy.txt" >/dev/null
```

- [ ] **Step 4: 增加远端构建目录与文件同步逻辑**

本地同步逻辑需要包含：

```bash
remote_build_dir="${REMOTE_BUILD_ROOT}/${deploy_tag}"
ssh "$REMOTE_HOST" "mkdir -p '$REMOTE_BASE_DIR' '$REMOTE_BUILD_ROOT' '$remote_build_dir'"
scp -r "$BUILD_CONTEXT/Dockerfile" "$BUILD_CONTEXT/app" "$BUILD_CONTEXT/requirements.deploy.txt" "${REMOTE_HOST}:${remote_build_dir}/"
scp "$LOCAL_ENV_FILE" "${REMOTE_HOST}:${REMOTE_BASE_DIR}/.env"
```

- [ ] **Step 5: 远端改为 docker build 后再切换容器**

远端发布主逻辑应包含：

```bash
docker build \
  --build-arg PIP_INDEX_URL="$PIP_INDEX_URL" \
  -t "$IMAGE_REF" \
  "$REMOTE_BUILD_DIR"

docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true

docker run -d \
  --name "$CONTAINER_NAME" \
  --restart unless-stopped \
  --network "$NETWORK_NAME" \
  --add-host "host.docker.internal:host-gateway" \
  --env-file "$REMOTE_ENV_FILE" \
  -p "$APP_PORT:44000" \
  "$IMAGE_REF" >/dev/null
```

- [ ] **Step 6: 保留回滚与清理，但补上远端临时目录清理**

远端清理逻辑必须同时包含：

```bash
cleanup_images "$IMAGE_REF" "$previous_image"
rm -rf "$REMOTE_BUILD_DIR"
rm -f "$REMOTE_ENV_BACKUP"
```

失败路径也必须清理远端临时目录：

```bash
trap 'rm -rf "$REMOTE_BUILD_DIR"' EXIT
```

- [ ] **Step 7: 做脚本语法校验**

Run:

```bash
bash -n deploy_remote.sh
```

Expected:

```text
无输出，退出码 0
```

### Task 3: 更新忽略规则，避免本地残留继续进入工作区或构建上下文

**Files:**
- Modify: `.dockerignore`
- Modify: `.gitignore`

- [ ] **Step 1: `.dockerignore` 保持最小构建上下文语义**

至少保证以下内容被忽略：

```text
.git
.venv
.venv.nosync
.worktrees
.env
docs
__pycache__
*.pyc
node_modules
dist
```

- [ ] **Step 2: `.gitignore` 明确忽略本地部署临时产物**

至少保证以下内容被忽略：

```text
requirements.deploy.txt
.venv
```

### Task 4: 验证远端构建部署链路并清理本地遗留

**Files:**
- Modify: `deploy_remote.sh`
- Modify: `Dockerfile`
- Modify: `.dockerignore`
- Modify: `.gitignore`

- [ ] **Step 1: 执行真实部署**

Run:

```bash
bash deploy_remote.sh
```

Expected:

```text
输出 deploy tag
输出远端构建阶段
输出发布成功
```

- [ ] **Step 2: 验证远端健康与版本元数据**

Run:

```bash
ssh ali "docker ps --filter name=q_hunter_app --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}' && echo '---' && curl -fsS http://127.0.0.1:44000/health && echo && echo '---' && cat /root/services/q-hunter/current-image && echo '---' && cat /root/services/q-hunter/previous-image"
```

Expected:

```text
q_hunter_app 处于 Up 状态
/health 返回包含 status=ok 的响应
current-image 指向本次部署标签
previous-image 指向上一版标签
```

- [ ] **Step 3: 验证远端镜像保留与临时目录清理**

Run:

```bash
ssh ali "docker image ls q-hunter --format '{{.Repository}}:{{.Tag}}' && echo '---' && ls -1 /root/services/q-hunter/builds"
```

Expected:

```text
仅保留当前版与上一版部署镜像
builds 目录下不残留本次部署目录
```

- [ ] **Step 4: 请 @oracle 做部署代码复核后再做本地清理**

复核范围：

```text
deploy_remote.sh 的远端构建/回滚/清理路径
Dockerfile 的阿里云 pip 源使用方式
本地遗留清理是否会误删仍需保留的镜像或文件
```

- [ ] **Step 5: 清理本地不再需要的残留**

清理目标限定为：

```bash
docker image rm q-hunter:plan-check q-hunter:local-check q-hunter:20260417-165500-47a5493 || true
git rm --cached .venv || true
```

如 `@oracle` 复核后确认上一版本地镜像也无保留价值，再额外清理：

```bash
docker image rm q-hunter:20260417-170437-47a5493 || true
```

- [ ] **Step 6: Git 提交步骤跳过**

本轮不创建 commit，因为当前会话未收到显式的 git 提交请求。
