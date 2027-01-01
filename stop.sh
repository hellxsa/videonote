#!/usr/bin/env bash
# stop.sh — 一键关闭服务（前端 dev server + docker 栈）。
#
# 安全要点：补丁状态下用 `docker compose stop`（容器保留，可写层里的
# docker-cp 补丁——迁移文件、引擎补丁、/app/.env——全部存活）。
# 绝不 `docker compose down`：删容器后会从旧镜像重建（构建代理仍是
# 坏的），丢掉所有补丁。run.sh down 子命令同理，补丁状态下别用。
#
# 重新启动：./run.sh（幂等——启动已停止的容器 + 前端 dev server）。
set -uo pipefail
cd "$(dirname "$0")"

echo "== [1/3] 停止前端 dev server (:5173) =="
pids=$(lsof -ti tcp:5173 2>/dev/null || true)
if [ -n "$pids" ]; then
  # shellcheck disable=SC2086
  kill $pids 2>/dev/null || true
  sleep 1
  # npm run dev 的父进程随子进程退出；若残留按路径精确补杀
  pkill -f "videonote-site/frontend/node_modules/.bin/vite" 2>/dev/null || true
  echo "  已停止 (pids: $pids)"
else
  pkill -f "videonote-site/frontend/node_modules/.bin/vite" 2>/dev/null \
    && echo "  已停止（按路径）" \
    || echo "  前端未在运行"
fi

echo "== [2/3] 停止 docker 栈（stop，不是 down）=="
if docker info >/dev/null 2>&1; then
  docker compose stop
else
  echo "  docker daemon 未运行——无需停止"
fi

echo "== [3/3] 状态 =="
docker compose ps -a 2>/dev/null || true
echo
echo "服务已关闭。容器与卷保留（补丁完好），数据无损失。"
echo "重新启动：./run.sh"