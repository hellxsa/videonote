# VideoNote Site

视频进，文字稿、关键帧、结构化笔记、PPT 出。基于 [VideoNote-MCP](https://github.com/HuangYincan/VideoNote-MCP) 流水线引擎的多用户网站。

完整方案见工作区 `../videonote-website-plan.md`；工程契约见 [docs/CONTRACTS.md](docs/CONTRACTS.md)；工程状态与运维备忘见 [docs/STATUS.md](docs/STATUS.md)。

## 功能

- **两种输入**：视频 URL（YouTube / Bilibili / 通用页面兜底）或本地文件上传（≤2GB）
- **五阶段流水线**：下载 → 转写 → 抽帧 → 笔记生成 → PPT 生成，SSE 实时进度，取消/重试/崩溃自动恢复
- **产物**：文字稿（SRT/VTT/JSON）、关键帧、**图文结构化笔记**（Markdown 渲染，关键帧图内嵌——自包含 .md，导出到哪图片都在）、PPT（deck.pptx 下载）
- **多用户**：注册/登录（JWT）、每用户配额与并发限制、API 限流
- **LLM 网关界面配置**：`/settings` 页改 base URL / API key / 模型 / 上下文窗口（默认 128k），下一个任务即生效，无需重启
- B 站 AI 字幕需登录态（SESSDATA cookie）；未配置时自动走语音识别

## 架构

| 层 | 技术 |
|----|------|
| API | FastAPI + SQLAlchemy + PostgreSQL 16（Alembic 迁移） |
| 任务 | RQ（Redis 7）worker——一个任务一个阶段，orphan sweeper 崩溃恢复，阶段间链式推进 |
| 前端 | React 19 + Vite 7 + Tailwind 4（TypeScript），SPA |
| 引擎 | vendored 自 VideoNote-MCP（47 文件，逐文件外科手术记录见 [engine/VENDOR.md](engine/VENDOR.md)） |
| 转写 | faster-whisper small（CPU，RTF≈0.5）；可选 Groq 双引擎 |
| LLM | OpenAI 兼容网关（笔记/PPT 生成；128k 上下文，分块预算 = 上下文 − 32k 余量） |

### 流水线与超时预算

| 阶段 | 状态转换 | RQ 任务预算 |
|------|---------|------------|
| download | pending → downloading | 600s |
| transcribe | downloading → transcribing | 7200s（长视频） |
| frames | transcribing → analyzing_frames | 900s |
| note | analyzing_frames → generating_note | 3600s |
| ppt | generating_note → generating_ppt → done | 3600s |

预算表在 `backend/app/queue.py:STATUS_STAGE_TIMEOUTS`（rq 按 per-job `job.timeout` 执行）。

## 快速开始

### 一键脚本（推荐）

```bash
./run.sh                # 起全栈 + 打开浏览器
./run.sh --no-browser   # 同上，不开浏览器
./run.sh status         # 查看栈与前端状态
./run.sh down           # 停止（容器处于 docker cp 补丁状态时慎用，见「注意」）
./run.sh --rebuild      # 重建镜像后启动
```

脚本自动处理：Docker Desktop 未运行则拉起、等后端健康检查、前端依赖缺失自动安装、dev server 以完全脱离方式启动（:5173）。

### 手动启动

```bash
docker compose up -d                          # postgres + redis + backend(:8000) + worker
curl localhost:8000/healthz                   # → {"status":"ok",...}
cd frontend && npm install && npm run dev     # SPA :5173（/api 与 /healthz 代理到 :8000）
```

### 配置

`.env`（已被 gitignore，永不提交）——LLM 网关的 env 兜底：

```bash
VNS_LLM_BASE_URL=http://192.168.31.111:8082/v1
VNS_LLM_API_KEY=***
VNS_LLM_MODEL=Qwen4-35B-A3B GSQ-RCO Q4_K_S DFlash2
```

**界面配置优先于 .env**：登录后进入 `/settings`（导航「设置」按钮）修改 base URL / API key / 模型 / 上下文窗口（4096–2000000，默认 131072）。API key 只写不读（界面显示掩码，留空 = 保持不变）。

其他配置（`backend/app/config.py`，均可 env 覆盖）：数据库/Redis URL、JWT 密钥与 TTL、上传上限 2GB、每用户并发 2、限流（API 120/min、auth 10/min）、产物 TTL 30 天、whisper 模型/设备、Groq key、`VNS_ADMIN_TOKEN`（设置后启用 `GET /api/admin/stats`，`X-Admin-Token` 头认证）。

## 开发

```bash
.venv/bin/python -m pytest          # 334 通过 + 1 跳过（backend + engine + API）
.venv/bin/ruff check backend engine # lint
cd frontend && npx tsc --noEmit     # 前端类型检查
cd frontend && npm run e2e          # Playwright 端到端（需栈在运行）
```

### 目录结构

```
backend/            FastAPI 应用 + RQ worker + Alembic 迁移
  app/              路由（auth/jobs/sse/costs/llm_config）/ 模型 / 清理
  workers/          runner（阶段调度）/ 各阶段 / sweeper
  alembic/          迁移脚本（head: b7c2e4a6f918）
engine/             流水线引擎门面 + vendored VideoNote-MCP
  vendor/           上游代码（外科手术记录见 VENDOR.md）
frontend/           React SPA（pages/ results/ components/ api/）
docs/               CONTRACTS.md（契约）/ STATUS.md（状态与运维备忘）
scripts/            性能/压测/预览脚本
run.sh              一键启动脚本
```

### API 一览

| 路由 | 说明 |
|------|------|
| `/api/auth/register` `/api/auth/login` | 注册/登录（JWT bearer） |
| `/api/jobs` | 任务 CRUD；`/url`、`/upload` 创建；`/{id}/retry`、`/{id}/cancel` |
| `/api/jobs/{id}/artifacts` | 产物列表；`/{kind}/content` 下载（note_md/pptx 为 attachment） |
| `/api/llm-config` | LLM 网关配置（JWT；GET 掩码、PUT 更新） |
| `/api/admin/stats` | 管理统计（`VNS_ADMIN_TOKEN` 启用时） |

## 注意

- **推理模型空内容**：网关模型响应含 `reasoning_content`；推理耗尽 max_tokens 时 content 为 null——引擎将其视为可重试失败（放大预算重试一次，仍空则报 `llm_empty_content`），绝不当成功。
- **无音轨媒体**：报 `no_audio_stream`；下载阶段对「已存在媒体」做充分性校验（可解析 且 有音轨或有字幕 sidecar），视频-only 旧文件会被重新下载。
- **容器补丁状态**：当前容器代码经 docker cp 热补（镜像重建被构建代理阻塞）。⚠ 容器启动脚本会跑 alembic——热补迁移文件时必须复制到**每个**容器（backend 和 worker），否则下次启动报 "Can't locate revision"。代理修复后 `docker compose up -d --build` 重建镜像脱离补丁状态。
- **B 站字幕**：AI 字幕需 SESSDATA cookie（MVP 未配置），公开视频自动降级语音识别。
- **前端 dev server**：由 run.sh 以完全脱离方式启动（改动启动方式前先读 run.sh 内注释——三个进程/描述符的坑都实测踩过）。