# VideoNote Site

视频进，文字稿、关键帧、笔记、PPT 出。基于 [VideoNote-MCP](https://github.com/HuangYincan/VideoNote-MCP) 流水线引擎的多用户网站。

完整方案见工作区 `../videonote-website-plan.md`，工程契约见 [docs/CONTRACTS.md](docs/CONTRACTS.md)。

状态：WP-0 脚手架阶段。

## Dev quickstart

Requirements: Python 3.12 + [uv](https://docs.astral.sh/uv/)，Node 22 + npm。

```bash
uv sync                                  # Python dependencies
uv run pytest                            # tests (backend + engine)
uv run ruff check .                      # lint
uv run uvicorn backend.app.main:app --reload   # API on :8000

cd frontend
npm install
npm run dev                              # SPA on :5173, proxies /api and /healthz to :8000
```

The frontend is served by the vite dev server during development; there is no
nginx/frontend container in docker-compose yet (nginx lands in WP-8).

## Docker quickstart

Brings up postgres 16, redis 7, the FastAPI backend (:8000) and an RQ worker
consuming the `videonote` queue:

```bash
docker compose up --build -d
curl -s localhost:8000/healthz           # → {"status":"ok",...}
docker compose logs -f worker            # watch the queue consumer
docker compose down
```
