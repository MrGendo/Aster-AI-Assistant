#!/bin/bash
# 仅接管调用进程和审批对应的合并提交，不按端口清理其他服务。
set -eu
if [[ "${ASTER_ENABLE_SELF_IMPROVE:-}" != 1 ]]; then
  echo "自改脚本默认关闭，平台仅登记人工提案。" >&2
  exit 1
fi
TASK_ID="$1"
SERVER_PID="$2"
MERGE="$3"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${ASTER_SERVER_PYTHON:?}"
PORT="${ASTER_PORT:-8317}"
cd "$ROOT"

# 服务重启需要保留模型配置，构建脚本和 Git 不能继承。
run_clean() {
  env -i PATH="$PATH" HOME="$ASTER_DATA_DIR/self_improve/$TASK_ID" GIT_CONFIG_NOSYSTEM=1 \
    GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 "$@"
}

finish_task() {
  "$PY" - "$1" "$TASK_ID" "$2" <<'PYEOF'
import os, sqlite3, sys, time
status, tid, text = sys.argv[1], int(sys.argv[2]), sys.argv[3]
conn = sqlite3.connect(os.path.join(os.environ["ASTER_DATA_DIR"], "aster.db"))
now = int(time.time())
with conn:
    conn.execute("INSERT INTO notifications(kind,text,ref_task_id,created_at) VALUES('task_done',?,?,?)",
                 (text, tid, now))
    conn.execute("UPDATE tasks SET status=?,result_summary=?,error=?,updated_at=? "
                 "WHERE id=? AND intent='self_improve'",
                 (status, text, None if status == "completed" else text, now, tid))
PYEOF
}

start_server() {
  nohup "$PY" server/run.py >> "$ASTER_DATA_DIR/logs/server.log" 2>&1 &
  NEW_PID=$!
  for i in {1..15}; do
    sleep 2
    kill -0 "$NEW_PID" 2>/dev/null || return 1
    if run_clean curl --max-time 2 -fsS --noproxy '*' -o /dev/null "http://127.0.0.1:$PORT/api/system/status"; then
      return 0
    fi
  done
  kill "$NEW_PID" 2>/dev/null || true
  wait "$NEW_PID" 2>/dev/null || true
  return 1
}

rollback_merge() {
  if [[ "$(run_clean git rev-parse HEAD)" == "$MERGE" && -z "$(run_clean git status --porcelain)" ]] &&
     run_clean git -c user.name=Aster -c user.email=aster@local revert --no-edit -m 1 "$MERGE" &&
     (cd web && run_clean pnpm build); then
    return 0
  fi
  finish_task failed "自动回滚未完成，请人工核对仓库和服务"
  exit 1
}

sleep 2
if [[ ! "$SERVER_PID" =~ ^[1-9][0-9]+$ || "$SERVER_PID" -le 1 || "$(run_clean git rev-parse HEAD)" != "$MERGE" ]]; then
  finish_task failed "服务或提交不匹配，停止重启"
  exit 1
fi
if ! (cd web && run_clean pnpm build); then
  rollback_merge
  finish_task failed "构建失败，已回滚合并"
  exit 1
fi
if ! kill -0 "$SERVER_PID" 2>/dev/null || [[ "$(run_clean git rev-parse HEAD)" != "$MERGE" ]]; then
  finish_task failed "进程或提交已变，未重启"
  exit 1
fi
kill -TERM "$SERVER_PID"
for i in {1..30}; do
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then break; fi
  sleep 1
done
if kill -0 "$SERVER_PID" 2>/dev/null; then
  finish_task failed "原服务未停止，请人工检查"
  exit 1
fi
if start_server; then
  finish_task completed "已应用自改，重启健康检查通过"
else
  rollback_merge
  if start_server; then
    finish_task failed "健康检查失败，已回滚并恢复服务"
  else
    finish_task failed "合并已回滚，服务仍未恢复，请检查日志"
  fi
fi
