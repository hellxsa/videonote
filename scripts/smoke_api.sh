#!/usr/bin/env bash
# Smoke test for the VideoNote API against a running server.
#
# Usage: scripts/smoke_api.sh [base_url]     (default: http://localhost:8000)
#
# No jq: JSON fields are extracted with `python3 -c`. Job-creating checks
# (URL job, ownership 404, cancel flow, SSE) need Redis for enqueueing; if
# Redis is unreachable they are skipped with a warning and the script still
# exits 0 for the paths that were covered. An unreachable server is a hard
# failure.
set -u

BASE="${1:-http://localhost:8000}"
BASE="${BASE%/}"
HOST="${BASE#*://}"
HOST="${HOST%%[:/]*}"
[ -n "$HOST" ] || HOST="127.0.0.1"

TMPDIR_SMOKE="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_SMOKE"' EXIT

pass() { printf 'PASS  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1" >&2; exit 1; }

# json_field <file> <python expression over `d`>
json_field() {
  python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print($2)" "$1"
}

# --- 0. server reachable ----------------------------------------------------
code=$(curl -s -o "$TMPDIR_SMOKE/health.json" -w '%{http_code}' --max-time 5 "$BASE/healthz") \
  || fail "server unreachable at $BASE (connection error)"
[ "$code" = "200" ] || fail "healthz returned HTTP $code"
pass "healthz 200"

# --- 1. register -------------------------------------------------------------
EMAIL="smoke-$(date +%s)-$RANDOM@example.com"
PASSWORD="smoke-password-123"

reg() { # reg <email> <password> <outfile>
  curl -s -o "$3" -w '%{http_code}' --max-time 10 -X POST "$BASE/api/auth/register" \
    -H 'Content-Type: application/json' \
    -d "{\"email\": \"$1\", \"password\": \"$2\"}"
}

code=$(reg "$EMAIL" "$PASSWORD" "$TMPDIR_SMOKE/reg_a.json") \
  || fail "register request failed (connection error)"
[ "$code" = "201" ] || fail "register returned HTTP $code: $(cat "$TMPDIR_SMOKE/reg_a.json")"
pass "register 201"

code=$(reg "$EMAIL" "$PASSWORD" "$TMPDIR_SMOKE/reg_dup.json") || fail "duplicate register failed"
[ "$code" = "409" ] || fail "duplicate register returned HTTP $code, expected 409"
pass "duplicate register 409"

code=$(reg "$EMAIL" "short" "$TMPDIR_SMOKE/reg_weak.json") || fail "weak-password register failed"
[ "$code" = "422" ] || fail "weak password returned HTTP $code, expected 422"
pass "weak password 422"

# --- 2. login ----------------------------------------------------------------
login() { # login <email> <password> <outfile>
  curl -s -o "$3" -w '%{http_code}' --max-time 10 -X POST "$BASE/api/auth/login" \
    -H 'Content-Type: application/json' \
    -d "{\"email\": \"$1\", \"password\": \"$2\"}"
}

code=$(login "$EMAIL" "$PASSWORD" "$TMPDIR_SMOKE/login_a.json") || fail "login request failed"
[ "$code" = "200" ] || fail "login returned HTTP $code: $(cat "$TMPDIR_SMOKE/login_a.json")"
TOKEN_A=$(json_field "$TMPDIR_SMOKE/login_a.json" 'd["access_token"]') \
  || fail "login response has no access_token"
[ -n "$TOKEN_A" ] || fail "empty access_token"
pass "login 200 + access_token"

code=$(login "$EMAIL" "wrong-password-9" "$TMPDIR_SMOKE/login_bad.json") || fail "bad login failed"
[ "$code" = "401" ] || fail "wrong password returned HTTP $code, expected 401"
pass "wrong password 401"

# --- 3. list jobs (authenticated, empty ok) ----------------------------------
code=$(curl -s -o "$TMPDIR_SMOKE/list.json" -w '%{http_code}' --max-time 10 \
  -H "Authorization: Bearer $TOKEN_A" "$BASE/api/jobs") || fail "list jobs failed"
[ "$code" = "200" ] || fail "list jobs returned HTTP $code"
pass "list jobs 200"

code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$BASE/api/jobs") \
  || fail "unauthenticated list failed"
[ "$code" = "401" ] || fail "unauthenticated list returned HTTP $code, expected 401"
pass "unauthenticated list 401"

# --- 4. Redis probe -----------------------------------------------------------
# Probe host/port default to the server host on 6379; override for local
# test setups that run Redis elsewhere (e.g. a throwaway container).
REDIS_HOST="${VNS_SMOKE_REDIS_HOST:-$HOST}"
REDIS_PORT="${VNS_SMOKE_REDIS_PORT:-6379}"
if python3 -c "import socket,sys; s=socket.socket(); s.settimeout(1); s.connect(('$REDIS_HOST', $REDIS_PORT)); s.close()" 2>/dev/null; then
  REDIS_UP=1
else
  REDIS_UP=0
fi

if [ "$REDIS_UP" != "1" ]; then
  echo "WARN  Redis not reachable at $REDIS_HOST:$REDIS_PORT — skipping job creation, ownership, cancel and SSE checks (enqueue would 502)."
  echo "WARN  Covered so far: healthz, register (ok/dup/weak), login (ok/wrong), list jobs."
  exit 0
fi

# --- 5. URL job creation ------------------------------------------------------
job_id=$(curl -s --max-time 10 -X POST "$BASE/api/jobs/url" \
  -H "Authorization: Bearer $TOKEN_A" -H 'Content-Type: application/json' \
  -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("job_id",""))') \
  || fail "url job creation failed"
[ -n "$job_id" ] || fail "url job response has no job_id"
pass "url job created ($job_id)"

code=$(curl -s -o "$TMPDIR_SMOKE/job.json" -w '%{http_code}' --max-time 10 \
  -H "Authorization: Bearer $TOKEN_A" "$BASE/api/jobs/$job_id") || fail "job detail failed"
[ "$code" = "200" ] || fail "job detail returned HTTP $code"
status=$(json_field "$TMPDIR_SMOKE/job.json" 'd["status"]')
[ "$status" = "pending" ] || fail "new job status is '$status', expected pending"
pass "job detail 200, status pending"

# --- 6. ownership: second user gets 404 ---------------------------------------
EMAIL_B="smoke-b-$(date +%s)-$RANDOM@example.com"
code=$(reg "$EMAIL_B" "$PASSWORD" "$TMPDIR_SMOKE/reg_b.json") || fail "register B failed"
[ "$code" = "201" ] || fail "register B returned HTTP $code"
code=$(login "$EMAIL_B" "$PASSWORD" "$TMPDIR_SMOKE/login_b.json") || fail "login B failed"
[ "$code" = "200" ] || fail "login B returned HTTP $code"
TOKEN_B=$(json_field "$TMPDIR_SMOKE/login_b.json" 'd["access_token"]')

code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
  -H "Authorization: Bearer $TOKEN_B" "$BASE/api/jobs/$job_id") \
  || fail "cross-user detail failed"
[ "$code" = "404" ] || fail "cross-user job detail returned HTTP $code, expected 404"
pass "other user's job -> 404"

# --- 7. cancel flow -----------------------------------------------------------
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -X POST \
  -H "Authorization: Bearer $TOKEN_A" "$BASE/api/jobs/$job_id/cancel") \
  || fail "cancel failed"
[ "$code" = "200" ] || fail "cancel returned HTTP $code, expected 200"
status=$(curl -s --max-time 10 -H "Authorization: Bearer $TOKEN_A" "$BASE/api/jobs/$job_id" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')
[ "$status" = "cancelled" ] || fail "status after cancel is '$status', expected cancelled"
pass "cancel -> cancelled"

code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -X POST \
  -H "Authorization: Bearer $TOKEN_A" "$BASE/api/jobs/$job_id/cancel") || fail "re-cancel failed"
[ "$code" = "409" ] || fail "re-cancel returned HTTP $code, expected 409"
pass "cancel again -> 409"

code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -X POST \
  -H "Authorization: Bearer $TOKEN_A" "$BASE/api/jobs/$job_id/retry") || fail "retry failed"
[ "$code" = "409" ] || fail "retry on cancelled returned HTTP $code, expected 409"
pass "retry on cancelled -> 409"

# --- 8. artifacts + SSE -------------------------------------------------------
code=$(curl -s -o "$TMPDIR_SMOKE/artifacts.json" -w '%{http_code}' --max-time 10 \
  -H "Authorization: Bearer $TOKEN_A" "$BASE/api/jobs/$job_id/artifacts") \
  || fail "artifacts list failed"
[ "$code" = "200" ] || fail "artifacts list returned HTTP $code"
pass "artifacts list 200"

sse_out=$(curl -s -N --max-time 4 -H "Authorization: Bearer $TOKEN_A" \
  "$BASE/api/jobs/$job_id/events" || true)
printf '%s' "$sse_out" | grep -q "event: status" \
  || fail "SSE stream produced no 'event: status' (got: $sse_out)"
pass "SSE emits status event"

echo "ALL SMOKE CHECKS PASSED"
