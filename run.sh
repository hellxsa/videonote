#!/usr/bin/env bash
#
# VideoNote 一键运行脚本
#
# 用法:
#   ./run.sh                启动全栈（compose 后端 + 前端 dev server），打开浏览器
#   ./run.sh --no-browser   同上，但不打开浏览器
#   ./run.sh --rebuild      重建后端镜像再启动（docker 代理修好后用；构建失败不影响运行中的容器）
#   ./run.sh status         查看当前栈状态
#   ./run.sh down           停止前端 dev server + compose 栈
#   ./run.sh --help         显示本帮助
#
# ⚠ 重要：当前容器可能处于 docker cp 补丁状态（见 docs/STATUS.md「环境阻塞」）。
#   - 默认启动不重建镜像，对运行中的容器是 no-op，补丁安全。
#   - down 会删除容器 → 补丁丢失。补丁状态下优先用 status / 直接复用运行中的容器。
#   - 镜像重建成功（代理修复后）补丁就不再需要，down/up 恢复安全。
#
set -euo pipefail
cd "$(dirname "$0")"

RUN_DIR=".run"
mkdir -p "$RUN_DIR"

if [ -t 1 ]; then
  G='\033[1;32m'; Y='\033[1;33m'; R='\033[1;31m'; N='\033[0m'
else
  G=''; Y=''; R=''; N=''
fi
log()  { printf "${G}[run]${N} %s\n" "$*"; }
warn() { printf "${Y}[warn]${N} %s\n" "$*"; }
die()  { printf "${R}[fail]${N} %s\n" "$*" >&2; exit 1; }

# HTTP readiness probe. curl with a hard --max-time instead of nc: this
# machine's network stack has black-hole quirks (Docker publishes :8000 on
# IPv6 only; a dead system proxy), and nc without a timeout can block forever
# on a dropped SYN. curl tries localhost in the system's resolution order
# (::1 and 127.0.0.1), so an IPv6-only bind is still detected.
http_ready() { curl -s --max-time 2 -o /dev/null "http://localhost:$1/" >/dev/null 2>&1; }

require_cmd() { command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1（请先安装）"; }

show_help() { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; }

ensure_docker() {
  docker info >/dev/null 2>&1 && return 0
  log "Docker daemon 未运行，尝试启动 Docker Desktop..."
  command -v open >/dev/null 2>&1 && open -a Docker || die "请手动启动 Docker"
  local i
  for i in $(seq 1 36); do
    docker info >/dev/null 2>&1 && { log "Docker 就绪"; return 0; }
    sleep 5
  done
  die "Docker 3 分钟内未就绪"
}

wait_backend_healthy() {
  local i
  for i in $(seq 1 60); do
    curl -fsS --max-time 2 http://localhost:8000/healthz >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

stop_dev_server() {
  local pids
  pids=$(lsof -ti tcp:5173 2>/dev/null || true)
  if [ -n "$pids" ]; then
    log "停止前端 dev server (pid: $(echo $pids | tr '\n' ' '))"
    # shellcheck disable=SC2086
    echo "$pids" | xargs kill 2>/dev/null || true
    sleep 1
    pids=$(lsof -ti tcp:5173 2>/dev/null || true)
    if [ -n "$pids" ]; then
      # shellcheck disable=SC2086
      echo "$pids" | xargs kill -9 2>/dev/null || true
    fi
  fi
}

start_frontend() {
  if http_ready 5173; then
    log "前端 dev server 已在 :5173 运行（复用）"
    return 0
  fi
  if [ ! -d frontend/node_modules ]; then
    log "安装前端依赖（首次较慢）..."
    (cd frontend && npm install --no-audit --no-fund) || die "npm install 失败"
  fi
  log "启动前端 dev server..."
  # 完全脱离启动，三个要点缺一不可（每个都是实测踩过的坑）：
  # 1) sh -c 内显式 exit 0 —— 否则 sh 会陪着后台的 npm 子列表不退出；
  # 2) sh 自身的 stdout/stderr 也重定向 —— 否则 sh 活着时会一直持有
  #    调用方的 stdout（管道场景下下游 tail/pipe 永远等不到 EOF）；
  # 3) npm 的 stdin 切断、日志接管 —— 不持有脚本任何描述符。
  # 结果：npm 树被 launchd 收养，脚本退出路径没有任何可等待对象。
  sh -c "cd '$PWD/frontend' && nohup npm run dev > '$PWD/$RUN_DIR/frontend-dev.log' 2>&1 < /dev/null & exit 0" >/dev/null 2>&1
  local i
  # 60 iterations: each probe is curl-capped at 2s, so worst case ~3min —
  # headroom for slow first boots on this machine.
  for i in $(seq 1 60); do
    http_ready 5173 && break
    sleep 1
  done
  http_ready 5173 || { tail -n 20 "$RUN_DIR/frontend-dev.log" 2>/dev/null || true; die "前端未在 :5173 启动（日志: $RUN_DIR/frontend-dev.log）"; }
  log "前端就绪: http://localhost:5173"
}

cmd_run() {
  local rebuild=0 no_browser=0 arg
  for arg in "$@"; do
    case "$arg" in
      --rebuild)    rebuild=1 ;;
      --no-browser) no_browser=1 ;;
      --help|-h)    show_help; exit 0 ;;
      *) die "未知参数: $arg（--help 查看用法）" ;;
    esac
  done

  require_cmd docker
  require_cmd curl
  require_cmd node
  require_cmd npm
  require_cmd lsof

  if [ ! -f .env ]; then
    warn "未找到 .env —— 笔记/PPT 生成阶段会失败 (llm_not_configured)，其余功能不受影响。"
  fi

  ensure_docker

  if [ "$rebuild" = 1 ]; then
    log "重建后端镜像..."
    if ! docker compose build backend; then
      warn "镜像构建失败（常见原因: docker 代理 127.0.0.1:7897 无监听，见 docs/STATUS.md）。继续用现有镜像启动。"
    fi
  fi

  log "启动 compose 栈..."
  docker compose up -d
  if ! wait_backend_healthy; then
    warn "后端 2 分钟内未健康，最近日志:"
    docker compose logs --tail 20 backend 2>/dev/null || true
    die "后端不健康（排查后重试，或看 docs/STATUS.md）"
  fi
  log "后端健康: http://localhost:8000/healthz"

  start_frontend

  echo
  log "=== VideoNote 就绪 ==="
  docker compose ps --format "table {{.Name}}\t{{.Status}}" 2>/dev/null | sed 's/^/    /' || true
  echo "    前端:   http://localhost:5173"
  echo "    后端:   http://localhost:8000/healthz"
  echo "    日志:   $RUN_DIR/frontend-dev.log ; docker compose logs -f worker"
  # open 在本机 Launch Services 异常时会阻塞（实测挂死脚本）——后台发射，绝不等待。
  if [ "$no_browser" = 0 ] && command -v open >/dev/null 2>&1; then
    ( open "http://localhost:5173" >/dev/null 2>&1 & )
  fi
}

cmd_status() {
  if docker info >/dev/null 2>&1; then
    docker compose ps --format "table {{.Name}}\t{{.Status}}" 2>/dev/null || true
  else
    warn "Docker daemon 未运行"
  fi
  if curl -fsS --max-time 2 http://localhost:8000/healthz >/dev/null 2>&1; then
    log "后端: 健康 (http://localhost:8000)"
  else
    warn "后端: 不可达"
  fi
  if http_ready 5173; then
    log "前端: 运行中 (http://localhost:5173)"
  else
    warn "前端: 未运行"
  fi
}

cmd_down() {
  stop_dev_server
  warn "docker compose down 将删除容器 —— 补丁状态下会丢失 docker cp 的改动（docs/STATUS.md）。卷数据（数据库/产物）保留。"
  docker compose down
  log "已停止"
}

main() {
  local cmd="${1:-run}"
  # 只传 flag（--no-browser 等）时默认子命令为 run，且不能 shift——
  # flag 就在 $1 位置，shift 会把它当子命令吞掉（曾导致 --no-browser 失效）。
  case "$cmd" in
    run|status|down|--help|-h) shift || true ;;
    *) cmd="run" ;;
  esac
  case "$cmd" in
    run)        cmd_run "$@" ;;
    status)     cmd_status ;;
    down)       cmd_down ;;
    --help|-h)  show_help ;;
  esac
}

main "$@"
exit 0