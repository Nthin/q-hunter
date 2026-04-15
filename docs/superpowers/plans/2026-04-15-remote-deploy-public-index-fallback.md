# Remote Deploy Public Index Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 `deploy_remote.sh` 在阿里云部署时绕过 `uv.lock` 中锁定的内网 Nexus URL，改为使用部署阶段导出的公网依赖清单完成镜像构建。

**Architecture:** 不直接编辑仓库根目录的 `uv.lock`，而是在 `deploy_remote.sh` 准备临时构建上下文时，用本地现有锁文件导出一个不带索引 URL 的 `requirements.deploy.txt`，再生成一个仅供远端构建使用的临时 Dockerfile，通过公网 index 安装固定版本依赖。这样本地开发仍保留原有 `uv.lock`/内网源，阿里云构建则完全不触碰内网 Nexus 域名。

**Tech Stack:** Bash、Docker、uv、pip requirements 导出

---

## 0. 约束与边界

1. 这是部署脚本/构建配置变更，按 TDD 技能的配置类例外处理：不新增测试文件，改做脚本级验证。
2. 仅修改远端部署路径；不改变本地直接 `uv sync` 的现有行为。
3. 不手工字符串替换 `uv.lock`，因为其中包含 wheel/sdist 完整 URL，简单替换域名不可靠。

**Modify:**

- `deploy_remote.sh` — 生成部署专用 requirements 和临时 Dockerfile。

---

### Task 1: 在部署上下文导出公网安装清单

**Files:**

- Modify: `deploy_remote.sh`

- [ ] 在 `prepare_qhunter_context()` 中，保留复制 `pyproject.toml`、`uv.lock`、`README.md`、`app/` 的现有逻辑。
- [ ] 在复制完 `uv.lock` 后，用本地 `uv export --frozen --no-dev --no-emit-index-url --output-file "$temp_dir/requirements.deploy.txt"` 生成部署专用依赖清单。
- [ ] 若本机未安装 `uv` 或导出失败，脚本直接退出并打印明确错误，避免上传半成品上下文。

---

### Task 2: 生成仅供远端构建的临时 Dockerfile

**Files:**

- Modify: `deploy_remote.sh`

- [ ] 在 `prepare_qhunter_context()` 中不再复制仓库根目录 `Dockerfile`，改为写入 `$temp_dir/Dockerfile`。
- [ ] 该临时 Dockerfile 包含以下核心结构：

```dockerfile
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple \
    UV_INDEX_URL=https://mirrors.aliyun.com/pypi/simple \
    UV_LINK_MODE=copy

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY requirements.deploy.txt README.md ./
COPY app ./app

RUN uv venv .venv && uv pip install --python .venv/bin/python -r requirements.deploy.txt

EXPOSE 44000

CMD [".venv/bin/python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "44000"]
```

- [ ] 保持容器运行入口与现有行为一致：仍然启动 `uvicorn app.main:app`。

---

### Task 3: 做最小脚本级验证

**Files:**

- Modify: `deploy_remote.sh`

- [ ] 本地运行 `bash -n deploy_remote.sh`，确认脚本语法无误。
- [ ] 本地运行一次 `uv export --frozen --no-dev --no-emit-index-url --output-file /tmp/qhunter-requirements.txt`，确认能成功导出且文件中不包含 `nexus.oss.asiainfo.com`。
- [ ] 静态检查临时 Dockerfile 模板文本，确认依赖安装阶段不再引用 `uv.lock`。
- [ ] 汇报新的部署路径：本地锁文件只用于导出版本，阿里云构建只消费 `requirements.deploy.txt`。
