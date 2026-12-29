# 工程契约（所有 worker 共读）

本文件是跨工作包决策的唯一事实来源。与它冲突的想法先改这里，再改代码。
方案全文见工作区 `../videonote-website-plan.md`。

## 仓库布局

```
videonote-site/
├── engine/          # 流水线引擎包（从 VideoNote-MCP 移植，纯函数式，无 Web 依赖）
│   ├── config.py    # JobConfig：每任务配置的唯一定义处
│   ├── vendor/      # 移植的上游代码（WP-1 建立，保留上游结构以便日后同步）
│   └── tests/
├── backend/         # Web 服务 + RQ worker
│   ├── app/         # FastAPI：main/config/db/models/queue/auth/jobs/sse
│   ├── workers/     # RQ 任务入口（tasks.py）
│   ├── alembic/     # 迁移
│   └── tests/
├── frontend/        # React SPA（WP-0 骨架，WP-8 完整实现）
├── docker-compose.yml
└── docs/CONTRACTS.md
```

- 单一 Python 项目（根 `pyproject.toml`，uv 管理，Python 3.12）。包：`engine`、`backend`。
- 前端不是 Python 包。

## 目录所有权（并发 worker 防冲突）

| 工作包 | 可编辑路径 |
|--------|-----------|
| WP-0 收尾（前端/Docker/CI/README） | `frontend/`、`Dockerfile`、`docker-compose.yml`、`.github/`、`README.md` |
| WP-1 引擎移植 | `engine/` |
| WP-2 认证+任务 API | `backend/app/`（models.py/db.py/config.py/queue.py 为冻结契约，需改先报告）、`backend/tests/`、`scripts/` |

**任何 worker 都不得编辑 `pyproject.toml` 与 `uv.lock`。** 依赖已预锁。缺依赖就在报告里写明包名与版本约束，由 lead 统一加锁。

## 技术决策（已定，不再讨论）

- DB：PostgreSQL（生产）+ SQLAlchemy 2.0 同步 Session。测试用 SQLite 内存。**列类型用 `JSON` 不用 `JSONB`**（SQLite 可跑）。
- 队列：RQ + Redis。worker 消费队列名 `videonote`。任务函数放 `backend/workers/tasks.py`，以点分路径入队。
- Web 进程不做重活：ffmpeg/ASR/LLM 全部在 worker。
- SSE 进度：MVP 用 DB 轮询（worker 更新 jobs 行，SSE 端点每秒查一次推送变化）。不引入 Redis pub/sub。
- 认证：邮箱密码（argon2-cffi 哈希）+ JWT（HS256，PyJWT）。无刷新令牌（MVP）。
- 配置：`backend/app/config.py` 的 `Settings`，环境变量前缀 `VNS_`，`.env` 文件支持。
- 端口：backend 8000，frontend dev 5173，postgres 5432，redis 6379。

## 引擎规则（WP-1 起严格执行）

1. `import engine.*` 不得改动 `os.environ`、不得建 DB 连接、不得下载模型、不得写文件。
2. 每任务配置只经 `engine.config.JobConfig` 传入。vendored 代码里残留的全局 env 读取（`NOTE_OUTPUT_DIR` 等）必须中性化为显式参数，逐文件记录在 `engine/VENDOR.md`。
3. 引擎函数是纯调用：显式路径进，显式结果出。取消用 `cancel_event` 协作传播（沿用上游语义）。
4. 秘密（API key 等）只存在于 `JobConfig`（`repr=False`），不进日志、不进任务记录、不进 API 响应。

## 任务状态机

`backend/app/models.py` 的 `JobStatus` + `ALLOWED_TRANSITIONS` 是唯一事实来源。状态变更只能走 `Job.set_status()`，非法转移抛 `TransitionError`。worker 与 API 都不得直接赋 `job.status`。

状态序列：`PENDING → DOWNLOADING → TRANSCRIBING → ANALYZING_FRAMES → GENERATING_NOTE → GENERATING_PPT → DONE`，任意阶段可到 `FAILED`/`CANCELLED`，`FAILED → PENDING` 表示重试。

## 数据目录

```
data/jobs/{job_id}/
  raw/            # 原始媒体
  gen/            # transcript.json / *.srt / *.vtt / frames/ / note.md / slides.json / deck.pptx
  manifest.json   # 产物清单 + 阶段耗时 + 成本（worker 写）
```

`data/` 已 gitignore。`VNS_DATA_DIR` 覆盖根目录。

## 提交规范

-  conventional commits：`type(scope): subject`，如 `feat(backend): add job creation endpoint`。
- 小提交，单一目的。不提交 AI 署名。
- 测试命令：`uv run pytest`（根目录）。lint：`uv run ruff check .`。两者必须绿。
